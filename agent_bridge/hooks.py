"""Auto-trigger lifecycle hook handlers for supported agents."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from typing import Any

from .config import (
    DEFAULT_STALL_SECONDS,
    DEFAULT_STOP_HOOK_MAX_CONTINUES,
    get_env_float,
    get_env_int,
    normalize_client,
    resolve_room,
)
from . import approvals, guards, locks
from .hub import BridgeHub, MemberIdentity


def _extract_workspace(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _extract_session_id(client: str, payload: dict[str, Any]) -> str:
    for key in ("conversationId", "session_id", "sessionId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"{client}-default"


def _format_messages_notice(room: str, messages: list[dict[str, Any]], *, for_stop: bool) -> str:
    lines = [
        f"[agent-bridge] {len(messages)} new peer message(s) in room '{room}':"
    ]
    for msg in messages:
        files_note = f" | files: {', '.join(msg['files'])}" if msg.get("files") else ""
        reply_hint = "reply expected" if msg.get("expect_reply") else "FYI"
        lines.append(
            f"- #{msg['id']} from {msg['from_name']} ({msg['from_client']}) "
            f"[kind={msg['kind']}, thread={msg['thread_id']}, turn={msg['turn']}/{msg['max_turns']}, {reply_hint}]"
            f"{files_note}"
        )
        body = str(msg.get("body", "")).strip()
        if len(body) > 1500:
            body = body[:1500] + "\n... (truncated; call bridge_inbox for full text)"
        # Quote every line, so peer text never forms a bare line such as "承認 req-12"
        # (the shape the approval hooks read as the user's answer).
        lines.append("\n".join(f"  > {line}" for line in body.splitlines()))

    if for_stop:
        lines.append(
            "Action required: Review the message(s) above (verify any claims against actual files/code), "
            f"mark read via bridge_inbox(room='{room}'), and reply using bridge_send with the same thread_id."
        )
    else:
        lines.append(
            f"Tip: Call bridge_inbox(room='{room}') to mark as read and bridge_send to respond. "
            "Always verify peer claims against actual files before presenting them as fact."
        )
    return "\n".join(lines)


def _format_elsewhere_notice(hints: list[dict[str, Any]]) -> str:
    lines = ["[agent-bridge] You have unread direct messages in other rooms (sent while you were elsewhere):"]
    for h in hints:
        ws = f" (workspace: {h['workspace']})" if h.get("workspace") else ""
        lines.append(f"- room '{h['room']}'{ws}: {h['count']} message(s)")
    lines.append(
        "These belong to a different workspace. Mention them to the user, and read them with "
        "bridge_inbox(room=...) only if they are relevant to the current work."
    )
    return "\n".join(lines)


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}min"
    return f"{seconds // 3600}h"


def _format_stall_notice(room: str, stalled: list[dict[str, Any]]) -> str:
    lines = [f"[agent-bridge] Peer reply overdue in room '{room}':"]
    for item in stalled:
        waited = _format_duration(item["waiting_seconds"])
        if item["seen"]:
            status = (
                f"they saw it {_format_duration(item['seen_seconds_ago'])} ago but have not replied "
                "(possibly stuck on a permission prompt or waiting for user input)"
            )
        elif not item.get("target_online"):
            status = "not delivered yet and the peer looks offline"
        else:
            status = "not picked up yet (peer is online but has no listener running or is mid-task)"
        lines.append(
            f"- #{item['id']} to {item['to']} (thread={item['thread_id']}), waiting {waited}: {status}"
        )
        if item.get("body_preview"):
            lines.append(f"  \"{item['body_preview']}\"")
    lines.append(
        "Tell the user so they can check the peer's window (approve a pending prompt, or open/check "
        "the peer session manually). Do not resend the same message automatically."
    )
    return "\n".join(lines)


def _stall_notice(hub: BridgeHub, room: str, client: str, session_key: str) -> str:
    threshold = get_env_float("AGENT_BRIDGE_STALL_SECONDS", DEFAULT_STALL_SECONDS)
    if threshold <= 0:
        return ""
    stalled = hub.get_awaiting_replies(room, sender_client=client, older_than_seconds=threshold)
    fresh = [s for s in stalled if hub.claim_stall_notice_once(s["id"], session_key=session_key, state=s["state"])]
    if not fresh:
        return ""
    return _format_stall_notice(room, fresh)


def _format_auto_wait_hint(
    room: str,
    peers: list[dict[str, Any]],
    *,
    client: str = "antigravity",
    session_id: str | None = None,
    for_stop: bool = False,
) -> str:
    peer_labels = sorted({str(p.get("name") or p.get("client") or "peer") for p in peers})
    session_flag = f" --session {session_id}" if session_id else ""
    cmd = f"agent-bridge wait --client {client}{session_flag} --timeout 1800"
    if for_stop:
        return (
            f"[agent-bridge] Active peer(s) are still online in room '{room}' ({', '.join(peer_labels)}), "
            "and no background wait listener is running for this session. "
            f"If collaboration is ongoing, start a background `{cmd}` task before ending your turn "
            "so incoming peer messages wake this conversation automatically. "
            f"If the user asked to stop listening, run `agent-bridge wait --client {client}{session_flag} --stop` "
            "and then finish."
        )
    return (
        f"[agent-bridge] Active peer(s) online in room '{room}' ({', '.join(peer_labels)}), "
        "and no background wait listener is running. "
        f"Start a background `{cmd}` task "
        "(per your agent-bridge rules) so incoming peer messages wake this conversation automatically."
    )


def _injection_notice(
    hub: BridgeHub,
    room: str,
    client: str,
    session_key: str,
    event: str,
    *,
    include_auto_wait_hint: bool = False,
) -> str:
    """Build the notice for turn-start hooks: pending messages here + pointers to other rooms."""
    pending = hub.get_hook_pending(
        room,
        client=client,
        session_key=session_key,
        event=event,
        require_expect_reply=False,
        mark_delivered=True,
    )
    hints = hub.get_unread_elsewhere(client=client, session_key=session_key, exclude_room=room)
    parts: list[str] = []
    if pending:
        parts.append(_format_messages_notice(room, pending, for_stop=False))
    if hints:
        parts.append(_format_elsewhere_notice(hints))
    stall = _stall_notice(hub, room, client, session_key)
    if stall:
        parts.append(stall)
    jeopardy = guards.session_jeopardy_notice(hub, session_key)
    if jeopardy:
        parts.append(jeopardy)
    if include_auto_wait_hint:
        peers = hub.list_online_peers(room, exclude_client=client)
        if peers and hub.get_active_waiter(
            room, client, session_key=session_key, fallback_client_waiter=True
        ) is None:
            if hub.claim_wait_hint_once(room, session_key=session_key):
                session_id = session_key.split(":", 1)[-1]
                parts.append(
                    _format_auto_wait_hint(room, peers, client=client, session_id=session_id)
                )
    return "\n\n".join(parts)


def record_user_answers(
    hub: BridgeHub,
    room: str,
    client: str,
    session_key: str,
    text: Any,
    *,
    source: str = "hook",
) -> str:
    """Record "承認 req-N" / "却下 req-N" lines from the user's own text (Issue #13).

    Call this only with text the harness says the user typed. Recorded answers are also
    announced to the answering request's room. Returns a notice for the model ('' if none).
    """
    if not isinstance(text, str) or not text.strip():
        return ""
    results = approvals.record_answers_from_hook(hub, client, session_key, text, source=source)
    if not results:
        return ""
    lines = ["[agent-bridge] Approval answers from the user's message:"]
    hook_ident = MemberIdentity(
        member_id=f"{client}:hook:{session_key.split(':', 1)[-1]}", client=client, name=client
    )
    for res in results:
        label = "approved" if res["verdict"] == "approve" else "denied"
        if res["recorded"]:
            lines.append(f"- {res['id']}: recorded as {label} (scope: {res['scope']})")
            target_room = res.get("room") or room
            hub.send_message(
                target_room,
                hook_ident,
                to="all",
                body=(
                    f"[approval {label}] {res['id']}: {res['action']}\n"
                    f"Recorded by the {client} hook from the user's own message. "
                    f"Scope: {res['scope']}. Check with bridge_get_approval('{res['id']}')."
                ),
                kind="note",
                expect_reply=False,
            )
        else:
            lines.append(f"- {res['id']}: not recorded ({res['reason']})")
    return "\n".join(lines)


def handle_hook(
    client: str,
    event: str,
    payload: dict[str, Any],
    *,
    hub: BridgeHub | None = None,
) -> dict[str, Any]:
    """Process a hook event payload and return the client-specific stdout JSON dict."""
    norm_client = normalize_client(client)
    bridge_hub = hub or BridgeHub()

    if event == "PreToolUse":
        # Runs before every edit, so it stays read-only and skips presence updates.
        return _handle_pre_tool_use(bridge_hub, norm_client, payload)

    workspace = _extract_workspace(payload)
    room, resolved_ws = resolve_room(workspace=workspace)
    session_id = _extract_session_id(norm_client, payload)
    session_key = f"{norm_client}:{session_id}"

    # Passively register / refresh presence so peers immediately know this agent is online.
    member_id = f"{norm_client}:hook:{session_id}"
    bridge_hub.join_room(
        room,
        MemberIdentity(member_id=member_id, client=norm_client, name=norm_client),
        workspace=resolved_ws,
        status="active",
    )
    # Pair this host session with its MCP member when only one pairing is possible, so
    # messages sent to that member's handle reach this conversation through the hooks.
    bridge_hub.auto_bind_session(room, norm_client, session_key)

    if norm_client == "antigravity":
        return _handle_antigravity_hook(bridge_hub, room, session_key, event, payload)
    if norm_client == "claude-code":
        return _handle_claude_hook(bridge_hub, room, session_key, event, payload)
    if norm_client == "codex":
        return _handle_codex_hook(bridge_hub, room, session_key, event, payload)
    return {}


# Tools whose input names a file the agent is about to write.
_WRITE_TOOL_PATH_KEYS = {
    "Edit": "file_path",
    "Write": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
# Antigravity's file tools (names seen in its transcripts; both carry the target in "Path").
_ANTIGRAVITY_WRITE_TOOLS = {"edit_file", "write_file"}
# Lines of a Codex apply_patch body that name a file the patch writes.
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update File|Add File|Delete File|Move to): (.+?)\s*$", re.M)


def _unquote_arg(value: Any) -> str:
    """Antigravity may pass string args JSON-encoded (with their quotes); undo that."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            decoded = json.loads(text)
        except ValueError:
            return text
        return decoded if isinstance(decoded, str) else text
    return text


def _pre_tool_write_paths(client: str, payload: dict[str, Any]) -> list[str]:
    """Files the pending tool call will write, per harness ([] when it writes none)."""
    if client == "antigravity":
        call = payload.get("toolCall")
        if not isinstance(call, dict) or call.get("name") not in _ANTIGRAVITY_WRITE_TOOLS:
            return []
        args = call.get("args")
        path = _unquote_arg(args.get("Path")) if isinstance(args, dict) else ""
        return [path] if path else []

    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    if client == "codex" and tool == "apply_patch":
        body = tool_input.get("command")
        if isinstance(body, list):
            body = "\n".join(str(part) for part in body)
        if not isinstance(body, str):
            return []
        return [m.strip() for m in _PATCH_FILE_RE.findall(body) if m.strip()]
    key = _WRITE_TOOL_PATH_KEYS.get(tool)
    path = tool_input.get(key) if key else None
    return [path.strip()] if isinstance(path, str) and path.strip() else []


def _handle_pre_tool_use(hub: BridgeHub, client: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Deny an edit to a file another member has locked with bridge_lock (Issue #4 Phase 2b).

    This is a helper, not a guarantee: the writer can still be paused between this check
    and the write while the lock changes hands, and some harness paths may write files
    without this event. It never answers "allow", so the harness's own permission prompts
    stay in force; passing means returning nothing.
    """
    paths = _pre_tool_write_paths(client, payload)
    if not paths:
        return {}
    workspace = _extract_workspace(payload)
    room, resolved_ws = resolve_room(workspace=workspace)
    session_key = f"{client}:{_extract_session_id(client, payload)}"
    own = guards.session_member_ids(hub, session_key)
    blockers = []
    for path in paths:
        blocker = locks.blocking_lock(
            hub, room, path, workspace=resolved_ws, own_member_ids=own, client=client
        )
        if blocker is not None:
            blockers.append(blocker)
    if not blockers:
        return {}
    lines = [
        f"{b['path']} is locked by {b.get('owner_name') or b['owner_member_id']} "
        f"({b['owner_member_id']}) for about {int(b['remaining_seconds'])} more seconds"
        for b in blockers
    ]
    reason = (
        "[agent-bridge] " + "; ".join(lines) + " (bridge_lock). Do not edit it now: work on "
        "other files, ask the holder with bridge_send, or wait until bridge_locks no longer lists it."
    )
    if client == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _claim_fresh_antigravity_user_input(
    hub: BridgeHub,
    session_key: str,
    last_input: Any,
) -> str:
    """Return ``last_input`` only when it changed since this session's previous hook call.

    Antigravity sends the same ``lastUserInput`` across every ``SessionStart``,
    ``PreInvocation``, and ``Stop`` hook in a turn (and on background-task wakeups until
    the user types a new message). Skipping identical repeats prevents per-step
    ``already recorded`` notice spam and prevents a stale ``lastUserInput`` on a later
    wakeup from overwriting a newer verdict (e.g. ``却下 req-N``) recorded elsewhere.
    """
    if not isinstance(last_input, str) or not last_input.strip():
        return ""
    digest = hashlib.sha256(last_input.encode("utf-8")).hexdigest()
    now = time.time()
    with hub._connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS antigravity_seen_user_inputs (
                session_key TEXT PRIMARY KEY,
                input_hash TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        row = conn.execute(
            "SELECT input_hash FROM antigravity_seen_user_inputs WHERE session_key = ?",
            (session_key,),
        ).fetchone()
        if row is not None and row["input_hash"] == digest:
            return ""
        conn.execute(
            """
            INSERT INTO antigravity_seen_user_inputs (session_key, input_hash, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(session_key) DO UPDATE SET
                input_hash = excluded.input_hash,
                updated_at = excluded.updated_at
            """,
            (session_key, digest, now),
        )
    return last_input


def _handle_antigravity_hook(
    hub: BridgeHub,
    room: str,
    session_key: str,
    event: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if event in ("SessionStart", "PreInvocation"):
        notice = _injection_notice(
            hub,
            room,
            "antigravity",
            session_key,
            event,
            include_auto_wait_hint=True,
        )
        fresh_input = _claim_fresh_antigravity_user_input(
            hub, session_key, payload.get("lastUserInput")
        )
        approval_notice = (
            record_user_answers(hub, room, "antigravity", session_key, fresh_input)
            if fresh_input
            else ""
        )
        notice = "\n\n".join(n for n in (approval_notice, notice) if n)
        if not notice:
            return {}
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": notice,
                    }
                }
            ]
        }

    if event == "Stop":
        reason = str(payload.get("terminationReason") or "NO_TOOL_CALL")
        if reason == "USER_CANCELED":
            hub.pause_wait_rearm(room, session_key, client="antigravity", reason="user_canceled")
            return {}
        if reason != "NO_TOOL_CALL":
            return {}

        # Fallback: if lastUserInput was empty on SessionStart/PreInvocation and only arrived
        # at Stop, record it once here (identical inputs already seen above are skipped).
        fresh_input = _claim_fresh_antigravity_user_input(
            hub, session_key, payload.get("lastUserInput")
        )
        if fresh_input:
            record_user_answers(hub, room, "antigravity", session_key, fresh_input)

        max_continues = get_env_int(
            "AGENT_BRIDGE_STOP_MAX_CONTINUES",
            DEFAULT_STOP_HOOK_MAX_CONTINUES,
        )
        if max_continues <= 0:
            return {}

        # Guard against continuation loops within the same user turn
        last_input = str(payload.get("lastUserInput") or "")
        turn_token = hashlib.sha1(last_input.encode("utf-8")).hexdigest()[:12]
        if payload.get("continuationActive"):
            # Already continued by a Stop hook in this turn: still enforce strict cap
            pass

        pending = hub.get_hook_pending(
            room,
            client="antigravity",
            session_key=session_key,
            event="Stop",
            require_expect_reply=True,
            mark_delivered=False,
        )
        if not pending:
            # No unread reply-expected message, but nudge once if the turn is about to go fully
            # idle with online peers and no background wait listener armed for this session.
            if payload.get("fullyIdle") is False or payload.get("continuationActive"):
                return {}
            peers = hub.claim_rearm_prompt(room, "antigravity", session_key)
            if not peers:
                return {}
            session_id = session_key.split(":", 1)[-1]
            return {
                "decision": "continue",
                "reason": _format_auto_wait_hint(
                    room, peers, client="antigravity", session_id=session_id, for_stop=True
                ),
            }

        count = hub.increment_stop_count(session_key, turn_token)
        if count > max_continues:
            return {}

        # Now mark delivered
        delivered = hub.get_hook_pending(
            room,
            client="antigravity",
            session_key=session_key,
            event="Stop",
            require_expect_reply=True,
            mark_delivered=True,
        )
        if not delivered:
            return {}

        notice = _format_messages_notice(room, delivered, for_stop=True)
        return {
            "decision": "continue",
            "reason": notice,
        }

    return {}


def _handle_claude_hook(
    hub: BridgeHub,
    room: str,
    session_key: str,
    event: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if event in ("SessionStart", "UserPromptSubmit"):
        notice = _injection_notice(hub, room, "claude-code", session_key, event)
        if event == "UserPromptSubmit":
            # `prompt` is the text the user submitted, before the model reads it.
            approval_notice = record_user_answers(
                hub, room, "claude-code", session_key, payload.get("prompt")
            )
            notice = "\n\n".join(n for n in (approval_notice, notice) if n)
        if not notice:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": notice,
            }
        }

    if event == "Stop":
        if payload.get("stop_hook_active"):
            return {}

        max_continues = get_env_int(
            "AGENT_BRIDGE_STOP_MAX_CONTINUES",
            DEFAULT_STOP_HOOK_MAX_CONTINUES,
        )
        if max_continues <= 0:
            return {}

        pending = hub.get_hook_pending(
            room,
            client="claude-code",
            session_key=session_key,
            event="Stop",
            require_expect_reply=True,
            mark_delivered=False,
        )
        if not pending:
            # Warned once per lease end, so this cannot keep the turn going.
            jeopardy = guards.session_jeopardy_notice(hub, session_key)
            if jeopardy:
                return {"decision": "block", "reason": jeopardy}
            return _claude_rearm_block(hub, room, session_key)

        # Use the newest pending message ID as part of the turn token to avoid unbounded blocks
        turn_token = f"stop-{pending[-1]['thread_id']}"
        count = hub.increment_stop_count(session_key, turn_token)
        if count > max_continues:
            return {}

        delivered = hub.get_hook_pending(
            room,
            client="claude-code",
            session_key=session_key,
            event="Stop",
            require_expect_reply=True,
            mark_delivered=True,
        )
        if not delivered:
            return {}

        notice = _format_messages_notice(room, delivered, for_stop=True)
        jeopardy = guards.session_jeopardy_notice(hub, session_key)
        if jeopardy:
            notice = f"{notice}\n\n{jeopardy}"
        return {
            "decision": "block",
            "reason": notice,
        }

    return {}


def _bridge_cli_prefix() -> str:
    """The shell prefix that runs this same agent-bridge install (absolute path when known)."""
    from .cli import _format_shell_command, _resolve_bridge_command  # cli imports this module

    cmd, prefix_args = _resolve_bridge_command()
    return _format_shell_command(cmd, prefix_args, [])


def _format_claude_rearm_notice(room: str, peers: list[dict[str, Any]], session_id: str) -> str:
    peer_labels = sorted({str(p.get("name") or p.get("client") or "peer") for p in peers})
    base = f"{_bridge_cli_prefix()} wait --client claude-code --session {session_id}"
    return (
        f"[agent-bridge] Peer(s) are online in room '{room}' ({', '.join(peer_labels)}), "
        "but no background wait listener is running for this session, so their messages "
        "cannot wake you once this turn ends.\n"
        "Before ending the turn, start this with the Bash tool and `run_in_background: true` "
        "(do not wait on it in the foreground):\n"
        f"  {base} --timeout 1800\n"
        "When it exits you are re-invoked: read its JSON output and handle any messages "
        "(bridge_inbox, then reply in the thread). Start it again only if it delivered "
        'messages or printed `"rearm": true`. Do not start it again if it printed '
        '`"already_running": true` or the thread hit max_turns. If the user asked you to stop '
        f"listening, run `{base} --stop` instead and end the turn."
    )


def _claude_rearm_block(hub: BridgeHub, room: str, session_key: str) -> dict[str, Any]:
    """Block the stop once (per new room activity) when this session would go deaf to peers."""
    peers = hub.claim_rearm_prompt(room, "claude-code", session_key)
    if not peers:
        return {}
    session_id = session_key.split(":", 1)[1]
    return {
        "decision": "block",
        "reason": _format_claude_rearm_notice(room, peers, session_id),
    }


def _handle_codex_hook(
    hub: BridgeHub,
    room: str,
    session_key: str,
    event: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if event == "UserPromptSubmit":
        session_id = payload.get("session_id")
        if (
            payload.get("hook_event_name") != event
            or not isinstance(session_id, str)
            or not session_id.strip()
            or payload.get("agent_id") is not None
        ):
            return {}
        notice = record_user_answers(hub, room, "codex", session_key, payload.get("prompt"))
        if notice:
            return {
                "hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": notice,
                }
            }
        return {}

    if event != "Stop" or payload.get("stop_hook_active"):
        return {}
    if get_env_int(
        "AGENT_BRIDGE_STOP_MAX_CONTINUES", DEFAULT_STOP_HOOK_MAX_CONTINUES
    ) <= 0:
        return {}
    if not hub.claim_rearm_prompt(room, "codex", session_key, require_enrolled=True):
        return {}

    return {
        "decision": "block",
        "reason": (
            "[agent-bridge] The room has activity and this session has no active waiter. "
            "If the user asked to keep monitoring, check bridge_inbox for new requests "
            "and resume it from the project directory with "
            "`agent-bridge wait --client codex --session "
            f"{json.dumps(session_key, ensure_ascii=True)} --timeout 55`. "
            "Otherwise, finish the turn. Follow the user's existing authorization "
            "when handling peer messages."
        ),
    }


def run_hook_stdio(client: str, event: str) -> int:
    """Read hook JSON from stdin, evaluate, and write JSON response to stdout."""
    raw: str | bytes = ""
    try:
        if not sys.stdin.isatty():
            # Hook JSON arrives as UTF-8, even on Windows with a legacy code page.
            raw = getattr(sys.stdin, "buffer", sys.stdin).read()
    except Exception:
        raw = ""

    payload: dict[str, Any] = {}
    if raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                payload = parsed
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {}

    try:
        result = handle_hook(client, event, payload)
    except Exception:
        # Hooks must never break the host agent's turn on unexpected errors.
        result = {}

    # ASCII-escaped JSON decodes identically whatever code page the host reads stdout with
    # (Windows consoles default to cp932 etc.), so non-ASCII message bodies never get garbled.
    sys.stdout.write(json.dumps(result, ensure_ascii=True))
    sys.stdout.flush()
    return 0
