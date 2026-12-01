"""Tests for Antigravity and Claude Code auto-trigger hooks."""

from __future__ import annotations

from pathlib import Path

from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity


def test_antigravity_preinvocation_and_deduplication(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude:1", "claude-code", "claude-code")
    hub.send_message(room, claude, to="antigravity", body="Check login.py line 42", files=["login.py"])

    payload = {
        "conversationId": "conv-abc",
        "cwd": ws,
        "hookEventName": "PreInvocation",
    }
    res1 = handle_hook("antigravity", "PreInvocation", payload, hub=hub)
    assert "injectSteps" in res1
    msg_text = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Check login.py line 42" in msg_text
    assert "login.py" in msg_text

    # Passive presence registered automatically
    assert hub.is_target_online(room, "antigravity")

    # Second invocation in same session must NOT re-inject the same message
    res2 = handle_hook("antigravity", "PreInvocation", payload, hub=hub)
    assert res2 == {}


def test_antigravity_stop_hook_auto_trigger_and_guards(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude:1", "claude-code", "claude-code")

    # FYI message (expect_reply=False) should NOT block Stop
    hub.send_message(room, claude, to="antigravity", body="Just an FYI", expect_reply=False)
    stop_payload = {
        "conversationId": "conv-stop",
        "cwd": ws,
        "terminationReason": "NO_TOOL_CALL",
        "lastUserInput": "Run build",
        "continuationActive": False,
    }
    assert handle_hook("antigravity", "Stop", stop_payload, hub=hub) == {}

    # Consultation requiring reply SHOULD trigger decision="continue"
    hub.send_message(room, claude, to="antigravity", body="Can you verify the UI?", expect_reply=True)
    res = handle_hook("antigravity", "Stop", stop_payload, hub=hub)
    assert res["decision"] == "continue"
    assert "Can you verify the UI?" in res["reason"]

    # USER_CANCELED must NEVER be blocked even if new message arrives
    hub.send_message(room, claude, to="antigravity", body="Another ping", expect_reply=True)
    canceled_payload = dict(stop_payload, terminationReason="USER_CANCELED")
    assert handle_hook("antigravity", "Stop", canceled_payload, hub=hub) == {}


def test_claude_code_hooks_prompt_and_stop(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    hub.send_message(room, agy, to="claude-code", body="UI screenshot looks clipped")

    prompt_payload = {"session_id": "sess-1", "cwd": ws, "prompt": "continue"}
    res = handle_hook("claude-code", "UserPromptSubmit", prompt_payload, hub=hub)
    assert res["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "UI screenshot looks clipped" in res["hookSpecificOutput"]["additionalContext"]

    # New message arrives while Claude is working -> Stop hook blocks stop
    hub.send_message(room, agy, to="claude-code", body="Also check padding on mobile", expect_reply=True)
    stop_payload = {"session_id": "sess-1", "cwd": ws, "stop_hook_active": False}
    stop_res = handle_hook("claude-code", "Stop", stop_payload, hub=hub)
    assert stop_res["decision"] == "block"
    assert "Also check padding on mobile" in stop_res["reason"]

    # When stop_hook_active=True, never block again (loop guard)
    hub.send_message(room, agy, to="claude-code", body="One more thing", expect_reply=True)
    active_stop = {"session_id": "sess-1", "cwd": ws, "stop_hook_active": True}
    assert handle_hook("claude-code", "Stop", active_stop, hub=hub) == {}


def test_hook_silent_after_mcp_inbox_marks_read(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    hub.send_message(room, agy, to="claude-code", body="Already read via MCP")

    # Claude MCP reads it
    msgs = hub.get_inbox(room, client="claude-code", name="claude-code", member_id="claude:mcp:1")
    assert len(msgs) == 1

    # Subsequent Claude hook must see nothing pending
    res = handle_hook(
        "claude-code",
        "UserPromptSubmit",
        {"session_id": "sess-2", "cwd": ws, "prompt": "hi"},
        hub=hub,
    )
    assert res == {}


def test_antigravity_auto_wait_hint_fires_once_when_peer_online(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))

    # No peer online -> no auto-wait hint
    payload_1 = {"conversationId": "conv-wait-1", "cwd": ws, "hookEventName": "SessionStart"}
    assert handle_hook("antigravity", "SessionStart", payload_1, hub=hub) == {}

    # Peer comes online -> fires once
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    hub.join_room(room, claude, workspace=ws, status="active")
    res1 = handle_hook("antigravity", "PreInvocation", payload_1, hub=hub)
    assert "injectSteps" in res1
    hint_text = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "claude-code" in hint_text
    assert "agent-bridge wait" in hint_text

    # Same session should NOT be nudged again
    assert handle_hook("antigravity", "PreInvocation", payload_1, hub=hub) == {}

    # New session when a live waiter is already running -> suppressed
    waiter = MemberIdentity("antigravity:wait", "antigravity", "antigravity")
    hub.join_room(room, waiter, workspace=ws, status="waiting")
    payload_2 = {"conversationId": "conv-wait-2", "cwd": ws, "hookEventName": "SessionStart"}
    assert handle_hook("antigravity", "SessionStart", payload_2, hub=hub) == {}


def _age_message(hub: BridgeHub, message_id: int, seconds: float) -> None:
    import time

    with hub._connect() as conn:
        conn.execute(
            "UPDATE messages SET created_at = ? WHERE id = ?",
            (time.time() - seconds, message_id),
        )


def test_stall_notice_reports_seen_but_unanswered(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    agy = MemberIdentity("antigravity:mcp:1", "antigravity", "antigravity")
    hub.join_room(room, agy, workspace=ws)

    sent = hub.send_message(room, claude, to="antigravity", body="Please review hub.py")
    msg_id = sent["message"]["id"]
    payload = {"session_id": "sess-1", "cwd": ws}

    # Fresh message: nothing to report yet.
    assert hub.get_awaiting_replies(room, sender_client="claude-code") == []

    _age_message(hub, msg_id, 400)
    stalled = hub.get_awaiting_replies(room, sender_client="claude-code")
    assert [s["id"] for s in stalled] == [msg_id]
    assert stalled[0]["state"] == "unseen"
    assert stalled[0]["target_online"] is True

    # Antigravity reads it (e.g. its wait listener fired) but never replies.
    hub.get_inbox(room, client="antigravity", member_id=agy.member_id)
    stalled = hub.get_awaiting_replies(room, sender_client="claude-code")
    assert stalled[0]["state"] == "seen_no_reply"

    res = handle_hook("claude-code", "UserPromptSubmit", payload, hub=hub)
    ctx = res["hookSpecificOutput"]["additionalContext"]
    assert "Peer reply overdue" in ctx
    assert f"#{msg_id}" in ctx
    assert "permission prompt" in ctx

    # Shown once per session and state.
    assert handle_hook("claude-code", "UserPromptSubmit", payload, hub=hub) == {}

    # A reply in the thread clears it.
    hub.send_message(
        room, agy, to="claude-code", body="LGTM", thread_id=sent["message"]["thread_id"], kind="reply"
    )
    assert hub.get_awaiting_replies(room, sender_client="claude-code") == []


def test_stall_notice_ignores_fyi_and_can_be_disabled(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    fyi = hub.send_message(room, claude, to="antigravity", body="FYI only", expect_reply=False)
    _age_message(hub, fyi["message"]["id"], 400)
    assert hub.get_awaiting_replies(room, sender_client="claude-code") == []

    ask = hub.send_message(room, claude, to="antigravity", body="Question?")
    _age_message(hub, ask["message"]["id"], 400)
    monkeypatch.setenv("AGENT_BRIDGE_STALL_SECONDS", "0")
    res = handle_hook("claude-code", "UserPromptSubmit", {"session_id": "s", "cwd": ws}, hub=hub)
    assert "Peer reply overdue" not in str(res)


def test_stall_notice_escalates_from_unseen_to_seen(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    sent = hub.send_message(room, claude, to="antigravity", body="ping")
    _age_message(hub, sent["message"]["id"], 400)
    payload = {"session_id": "sess-1", "cwd": ws}

    first = handle_hook("claude-code", "UserPromptSubmit", payload, hub=hub)
    assert "not delivered yet" in first["hookSpecificOutput"]["additionalContext"]

    hub.get_inbox(room, client="antigravity", member_id="antigravity:wait")
    second = handle_hook("claude-code", "UserPromptSubmit", payload, hub=hub)
    assert "permission prompt" in second["hookSpecificOutput"]["additionalContext"]


def test_stall_broadcast_ignores_sender_side_reads_and_presence(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    other_claude = MemberIdentity("claude-code:mcp:2", "claude-code", "claude-code")
    hub.join_room(room, claude, workspace=ws)
    hub.join_room(room, other_claude, workspace=ws)
    sent = hub.send_message(room, claude, to="all", body="anyone?")
    _age_message(hub, sent["message"]["id"], 400)

    # Another Claude Code session reading the broadcast is not the peer seeing it.
    hub.get_inbox(room, client="claude-code", member_id=other_claude.member_id)
    stalled = hub.get_awaiting_replies(room, sender_client="claude-code")
    assert stalled[0]["state"] == "unseen"
    # Only Claude Code sessions are online, so no peer can pick up the broadcast.
    assert stalled[0]["target_online"] is False


class _RearmStubHub(BridgeHub):
    """BridgeHub with a scripted ``claim_rearm_prompt`` (the shared #9 contract)."""

    def __init__(self, path: Path, peers: list[dict]) -> None:
        super().__init__(path)
        self.rearm_peers = peers
        self.rearm_calls: list[tuple[str, str, str]] = []

    def claim_rearm_prompt(self, room: str, client: str, session_key: str, **_: object) -> list[dict]:
        self.rearm_calls.append((room, client, session_key))
        peers, self.rearm_peers = self.rearm_peers, []
        return peers


def test_claude_code_stop_asks_to_start_background_wait(tmp_path: Path) -> None:
    hub = _RearmStubHub(tmp_path / "hub.db", [{"client": "antigravity", "name": "antigravity"}])
    room, ws = resolve_room(workspace=str(tmp_path))
    stop_payload = {"session_id": "sess-9", "cwd": ws, "stop_hook_active": False}

    res = handle_hook("claude-code", "Stop", stop_payload, hub=hub)
    assert res["decision"] == "block"
    assert "wait --client claude-code --session sess-9 --timeout 1800" in res["reason"]
    assert "run_in_background" in res["reason"]
    assert "antigravity" in res["reason"]
    assert hub.rearm_calls == [(room, "claude-code", "claude-code:sess-9")]

    # The hub claims the prompt once per room state: no peers back means let the stop through.
    assert handle_hook("claude-code", "Stop", stop_payload, hub=hub) == {}


def test_claude_code_stop_rearm_respects_guards(tmp_path: Path, monkeypatch) -> None:
    peers = [{"client": "codex", "name": "codex"}]
    room, ws = resolve_room(workspace=str(tmp_path))

    # A stop the hook already continued is never blocked again.
    hub = _RearmStubHub(tmp_path / "a.db", list(peers))
    active = {"session_id": "sess-a", "cwd": ws, "stop_hook_active": True}
    assert handle_hook("claude-code", "Stop", active, hub=hub) == {}
    assert hub.rearm_calls == []

    # Turning Stop continuations off also turns the re-arm prompt off.
    monkeypatch.setenv("AGENT_BRIDGE_STOP_MAX_CONTINUES", "0")
    hub = _RearmStubHub(tmp_path / "b.db", list(peers))
    idle = {"session_id": "sess-b", "cwd": ws, "stop_hook_active": False}
    assert handle_hook("claude-code", "Stop", idle, hub=hub) == {}
    assert hub.rearm_calls == []


def test_claude_code_stop_prefers_pending_messages_over_rearm(tmp_path: Path) -> None:
    hub = _RearmStubHub(tmp_path / "hub.db", [{"client": "antigravity", "name": "antigravity"}])
    room, ws = resolve_room(workspace=str(tmp_path))
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    hub.send_message(room, agy, to="claude-code", body="Please review", expect_reply=True)

    res = handle_hook("claude-code", "Stop", {"session_id": "s", "cwd": ws}, hub=hub)
    assert res["decision"] == "block"
    assert "Please review" in res["reason"]
    assert hub.rearm_calls == []


def test_claude_code_stop_rearm_with_real_hub(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    agy = MemberIdentity("antigravity:mcp:1", "antigravity", "antigravity")
    hub.join_room(room, agy, workspace=ws, status="active")
    hub.send_message(room, agy, to="all", body="FYI: merged", expect_reply=False)
    stop_payload = {"session_id": "sess-real", "cwd": ws, "stop_hook_active": False}

    res = handle_hook("claude-code", "Stop", stop_payload, hub=hub)
    assert res["decision"] == "block"
    assert "--session sess-real --timeout 1800" in res["reason"]

    # Same room state: prompted already, so the stop goes through.
    assert handle_hook("claude-code", "Stop", stop_payload, hub=hub) == {}

    # The user asked to stop listening: new activity no longer prompts.
    hub.pause_wait_rearm(room, "claude-code:sess-real")
    hub.send_message(room, agy, to="all", body="Another note", expect_reply=False)
    assert handle_hook("claude-code", "Stop", stop_payload, hub=hub) == {}


def test_antigravity_preinvocation_records_approval_once_without_repeat_spam(tmp_path: Path) -> None:
    from agent_bridge import approvals

    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    rid = approvals.request_approval(hub, room, "claude:1", "Merge PR #10", "PR #10 merge only")["approval"]["id"]

    payload = {
        "conversationId": "conv-appr-1",
        "cwd": ws,
        "hookEventName": "PreInvocation",
        "invocationNum": 0,
        "lastUserInput": f"承認 {rid}",
    }
    first = handle_hook("antigravity", "PreInvocation", payload, hub=hub)
    assert "injectSteps" in first
    msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert f"{rid}: recorded as approved" in msg

    got = approvals.get_approval(hub, rid)
    assert got["state"] == "approved"
    assert got["answer"]["client"] == "antigravity"
    assert got["answer"]["session_key"] == "antigravity:conv-appr-1"
    assert any(f"[approval approved] {rid}" in m["body"] for m in hub.get_history(room, limit=5))

    # Subsequent PreInvocation and Stop steps in the same turn repeat lastUserInput:
    # must not inject repeated "already recorded" notices.
    second = handle_hook("antigravity", "PreInvocation", dict(payload, invocationNum=1), hub=hub)
    assert second == {}
    stop = handle_hook(
        "antigravity",
        "Stop",
        {
            "conversationId": "conv-appr-1",
            "cwd": ws,
            "terminationReason": "NO_TOOL_CALL",
            "lastUserInput": f"承認 {rid}",
            "continuationActive": False,
        },
        hub=hub,
    )
    assert stop == {}


def test_antigravity_stale_last_user_input_does_not_overwrite_newer_verdict(tmp_path: Path) -> None:
    from agent_bridge import approvals

    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    rid = approvals.request_approval(hub, room, "codex:1", "Push tag", "v1.0 tag only")["approval"]["id"]

    # Turn 1: user approves in Antigravity.
    p_approve = {
        "conversationId": "conv-appr-2",
        "cwd": ws,
        "hookEventName": "PreInvocation",
        "lastUserInput": f"承認 {rid}",
    }
    handle_hook("antigravity", "PreInvocation", p_approve, hub=hub)
    assert approvals.get_approval(hub, rid)["state"] == "approved"

    # User withdraws in Claude Code.
    approvals.record_answers_from_hook(hub, "claude-code", "claude-code:s1", f"却下 {rid}")
    assert approvals.get_approval(hub, rid)["state"] == "denied"

    # Background wakeup re-triggers PreInvocation in Antigravity while lastUserInput is still stale:
    # must NOT overwrite the newer denial.
    res_stale = handle_hook("antigravity", "PreInvocation", p_approve, hub=hub)
    assert res_stale == {}
    assert approvals.get_approval(hub, rid)["state"] == "denied"

    # A genuinely new user input in Antigravity updates the seen hash and records a new verdict.
    rid2 = approvals.request_approval(hub, room, "codex:1", "Merge", "merge only")["approval"]["id"]
    p_deny = dict(p_approve, lastUserInput=f"却下 {rid2}")
    res_new = handle_hook("antigravity", "PreInvocation", p_deny, hub=hub)
    assert f"{rid2}: recorded as denied" in res_new["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert approvals.get_approval(hub, rid2)["state"] == "denied"


def test_antigravity_approval_stop_fallback_and_plain_text_ignored(tmp_path: Path) -> None:
    from agent_bridge import approvals

    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    rid = approvals.request_approval(hub, room, "claude:1", "Release", "release only")["approval"]["id"]

    # Plain text without an id records nothing.
    res_plain = handle_hook(
        "antigravity",
        "PreInvocation",
        {"conversationId": "conv-appr-3", "cwd": ws, "lastUserInput": "はい、OK です"},
        hub=hub,
    )
    assert res_plain == {}
    assert approvals.get_approval(hub, rid)["state"] == "pending"

    # USER_CANCELED Stop must not record an answer.
    handle_hook(
        "antigravity",
        "Stop",
        {
            "conversationId": "conv-appr-4",
            "cwd": ws,
            "terminationReason": "USER_CANCELED",
            "lastUserInput": f"承認 {rid}",
        },
        hub=hub,
    )
    assert approvals.get_approval(hub, rid)["state"] == "pending"

    # Normal Stop fallback records if PreInvocation saw empty lastUserInput.
    handle_hook(
        "antigravity",
        "PreInvocation",
        {"conversationId": "conv-appr-5", "cwd": ws, "lastUserInput": ""},
        hub=hub,
    )
    handle_hook(
        "antigravity",
        "Stop",
        {
            "conversationId": "conv-appr-5",
            "cwd": ws,
            "terminationReason": "NO_TOOL_CALL",
            "lastUserInput": f"承認 {rid}",
        },
        hub=hub,
    )
    assert approvals.get_approval(hub, rid)["state"] == "approved"


def test_antigravity_approval_coexists_with_peer_messages(tmp_path: Path) -> None:
    from agent_bridge import approvals

    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    rid = approvals.request_approval(hub, room, "claude:1", "Merge", "merge only")["approval"]["id"]
    hub.send_message(room, MemberIdentity("claude:1", "claude-code", "claude-code"), to="antigravity", body="Ready?")

    res = handle_hook(
        "antigravity",
        "PreInvocation",
        {"conversationId": "conv-appr-6", "cwd": ws, "lastUserInput": f"承認 {rid}"},
        hub=hub,
    )
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert f"{rid}: recorded as approved" in msg
    assert "Ready?" in msg
