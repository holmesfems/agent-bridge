"""Command-line interface for agent-bridge (MCP server, hooks, inspection, launching, plugin install)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from . import __version__, tasks
from .config import (
    DEFAULT_STALL_SECONDS,
    get_bridge_home,
    get_env_float,
    normalize_client,
    resolve_room,
)
from .hooks import run_hook_stdio
from .hub import BridgeHub, MemberIdentity, normalize_session_ref, waiter_member_id
from .launcher import launch_session
from .watch import watch_messages


def _find_repo_plugins_dir() -> Path:
    """Locate the `plugins/` directory relative to the package root."""
    pkg_root = Path(__file__).resolve().parent.parent
    candidate = pkg_root / "plugins"
    if candidate.is_dir():
        return candidate
    raise FileNotFoundError(f"Bundled plugins directory not found at {candidate}")


def _resolve_bridge_command(explicit: str | None = None) -> tuple[str, list[str]]:
    """Resolve the most reliable way to invoke agent-bridge from plugins/hooks."""
    if explicit and explicit.strip():
        return explicit.strip(), []
    exe_name = "agent-bridge.exe" if sys.platform == "win32" else "agent-bridge"
    # Prefer the sibling console script next to the current Python interpreter (works inside venvs)
    venv_script = Path(sys.executable).resolve().parent / exe_name
    if venv_script.is_file():
        return str(venv_script), []
    on_path = shutil.which("agent-bridge")
    if on_path:
        return on_path, []
    return sys.executable, ["-m", "agent_bridge"]


def _format_shell_command(cmd: str, prefix_args: list[str], extra_args: list[str]) -> str:
    parts = [cmd, *prefix_args, *extra_args]
    quoted: list[str] = []
    for p in parts:
        if any(ch in p for ch in (' ', '\t', '"')):
            quoted.append('"' + p.replace('"', '\\"') + '"')
        else:
            quoted.append(p)
    return " ".join(quoted)


def _install_antigravity_plugin(
    src_root: Path,
    dest_dir: Path,
    cmd: str,
    prefix_args: list[str],
) -> Path:
    src = src_root / "antigravity"
    # Overwrite in place so live host processes holding dest_dir as CWD on Windows don't cause WinError 32.
    shutil.copytree(src, dest_dir, dirs_exist_ok=True)

    mcp_cfg = {
        "mcpServers": {
            "agent-bridge": {
                "command": cmd,
                "args": [*prefix_args, "serve", "--client", "antigravity"],
                "env": {
                    "AGENT_BRIDGE_CLIENT": "antigravity",
                },
            }
        }
    }
    (dest_dir / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    hooks_cfg = {
        "agent-bridge-auto-trigger": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": _format_shell_command(
                        cmd, prefix_args, ["hook", "antigravity", "SessionStart"]
                    ),
                    "timeout": 10,
                }
            ],
            "PreInvocation": [
                {
                    "type": "command",
                    "command": _format_shell_command(
                        cmd, prefix_args, ["hook", "antigravity", "PreInvocation"]
                    ),
                    "timeout": 10,
                }
            ],
            "PreToolUse": [
                {
                    # Checks bridge_lock locks before a file edit (Issue #4 Phase 2b).
                    "matcher": "edit_file|write_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _format_shell_command(
                                cmd, prefix_args, ["hook", "antigravity", "PreToolUse"]
                            ),
                            "timeout": 10,
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": _format_shell_command(
                        cmd, prefix_args, ["hook", "antigravity", "Stop"]
                    ),
                    "timeout": 10,
                }
            ],
        }
    }
    (dest_dir / "hooks.json").write_text(
        json.dumps(hooks_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    rendered_cmd = _format_shell_command(cmd, prefix_args, [])
    for rel in ("rules/AGENTS.md", "skills/agent-bridge/SKILL.md"):
        doc_path = dest_dir / rel
        if doc_path.is_file():
            content = doc_path.read_text(encoding="utf-8")
            doc_path.write_text(
                content.replace("{{AGENT_BRIDGE_CMD}}", rendered_cmd),
                encoding="utf-8",
            )
    return dest_dir


def _install_claude_plugin(
    src_root: Path,
    dest_dir: Path,
    cmd: str,
    prefix_args: list[str],
) -> Path:
    src = src_root / "claude-code"
    shutil.copytree(src, dest_dir, dirs_exist_ok=True)

    mcp_cfg = {
        "mcpServers": {
            "agent-bridge": {
                "command": cmd,
                "args": [*prefix_args, "serve", "--client", "claude-code"],
                "env": {
                    "AGENT_BRIDGE_CLIENT": "claude-code",
                },
            }
        }
    }
    (dest_dir / ".mcp.json").write_text(
        json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    hooks_cfg = {
        "hooks": {
            "SessionStart": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _format_shell_command(
                                cmd, prefix_args, ["hook", "claude-code", "SessionStart"]
                            ),
                        }
                    ],
                }
            ],
            "UserPromptSubmit": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _format_shell_command(
                                cmd, prefix_args, ["hook", "claude-code", "UserPromptSubmit"]
                            ),
                        }
                    ],
                }
            ],
            "PreToolUse": [
                {
                    # Checks bridge_lock locks before an edit (Issue #4 Phase 2b).
                    "matcher": "Edit|Write|MultiEdit|NotebookEdit",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _format_shell_command(
                                cmd, prefix_args, ["hook", "claude-code", "PreToolUse"]
                            ),
                        }
                    ],
                }
            ],
            "Stop": [
                {
                    "matcher": "",
                    "hooks": [
                        {
                            "type": "command",
                            "command": _format_shell_command(
                                cmd, prefix_args, ["hook", "claude-code", "Stop"]
                            ),
                        }
                    ],
                }
            ],
        }
    }
    hooks_dir = dest_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.json").write_text(
        json.dumps(hooks_cfg, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    skill_path = dest_dir / "skills" / "agent-bridge" / "SKILL.md"
    if skill_path.is_file():
        content = skill_path.read_text(encoding="utf-8")
        skill_path.write_text(
            content.replace("{{AGENT_BRIDGE_CMD}}", _format_shell_command(cmd, prefix_args, [])),
            encoding="utf-8",
        )
    return dest_dir


def _cmd_serve(args: argparse.Namespace) -> int:
    if args.client:
        os.environ["AGENT_BRIDGE_CLIENT"] = normalize_client(args.client)
    if args.name:
        os.environ["AGENT_BRIDGE_NAME"] = args.name
    if args.room:
        os.environ["AGENT_BRIDGE_ROOM"] = args.room
    if args.workspace:
        os.environ["AGENT_BRIDGE_WORKSPACE"] = args.workspace
    # Imported here: the MCP stack takes ~0.7 s to import, and every hook call (including
    # PreToolUse on each edit) goes through this module.
    from .server import run_server

    run_server()
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    return run_hook_stdio(args.client, args.event)


def _cmd_status(args: argparse.Namespace) -> int:
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    members = hub.list_members(room, include_offline=args.all)
    history = hub.get_history(room, limit=args.limit)
    threshold = get_env_float("AGENT_BRIDGE_STALL_SECONDS", DEFAULT_STALL_SECONDS)
    sender = args.sender or os.environ.get("AGENT_BRIDGE_CLIENT", "") or "claude-code"
    awaiting = (
        hub.get_awaiting_replies(room, sender_client=sender, older_than_seconds=threshold)
        if threshold > 0
        else []
    )
    out = {
        "room": room,
        "workspace": ws,
        "db_path": str(hub.db_path),
        "members": members,
        "awaiting_replies": awaiting,
        "recent_messages": history,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_rooms(args: argparse.Namespace) -> int:
    hub = BridgeHub()
    print(json.dumps({"rooms": hub.list_rooms(limit=args.limit)}, indent=2, ensure_ascii=False))
    return 0


def _cmd_tasks(args: argparse.Namespace) -> int:
    """Show the room's task board, or add a task with --add (for the human in the loop)."""
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    if args.add:
        result = tasks.create_task(
            hub, room, title=args.add, body=args.body or "", deps=args.deps,
            created_by=args.created_by, workspace=ws,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    items = tasks.list_tasks(hub, room, status=args.status, ready_only=args.ready)
    print(json.dumps({"room": room, "count": len(items), "tasks": items}, indent=2, ensure_ascii=False))
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    """Serve the local chat UI (loopback only) and open it in the browser."""
    from .ui import DEFAULT_UI_PORT, run_ui_server

    port = DEFAULT_UI_PORT if args.port is None else args.port
    try:
        return run_ui_server(
            host=args.host,
            port=port,
            room=args.room,
            workspace=args.workspace,
            open_browser=not args.no_browser,
        )
    except ValueError as exc:  # non-loopback host
        print(f"agent-bridge ui: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(
            f"agent-bridge ui: could not listen on {args.host}:{port} ({exc}). "
            "Another app may be using that port; try --port <number>.",
            file=sys.stderr,
        )
        return 1


def _cmd_send(args: argparse.Namespace) -> int:
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    sender_client = normalize_client(args.sender)
    ident = MemberIdentity(
        member_id=f"{sender_client}:cli",
        client=sender_client,
        name=args.name or sender_client,
    )
    hub.join_room(room, ident, workspace=ws, status="active")
    res = hub.send_message(
        room,
        ident,
        to=args.to,
        body=args.message,
        kind=args.kind,
        files=args.files,
        thread_id=args.thread_id,
        expect_reply=not args.no_reply,
        workspace=ws,
    )
    if res.get("ok"):
        to = res["message"]["to"]
        online = hub.is_target_online(room, to, exclude_member_id=ident.member_id)
        res["target_online"] = online
        if not online and to != "all":
            elsewhere = hub.find_target_rooms(to, exclude_room=room)
            if elsewhere:
                res["target_elsewhere"] = elsewhere
                res["warning"] = (
                    f"'{to}' is not online in room '{room}' but is online in "
                    f"{', '.join(repr(r['room']) for r in elsewhere)}. Resend with --room if it was meant there."
                )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _cmd_wait(args: argparse.Namespace) -> int:
    raw_client = args.client or os.environ.get("AGENT_BRIDGE_CLIENT", "").strip()
    if not raw_client:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "Specify --client (e.g. antigravity, claude-code) or set AGENT_BRIDGE_CLIENT.",
                },
                indent=2,
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2

    client = normalize_client(raw_client)
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    session_arg = (getattr(args, "session", None) or "").strip() or None
    session_key, _ = normalize_session_ref(client, session_arg)

    if getattr(args, "stop", False):
        if not session_key:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "--stop requires --session <session_id_or_key>.",
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            return 2
        hub.pause_wait_rearm(room, session_key, client=client, reason="user")
        print(
            json.dumps(
                {
                    "ok": True,
                    "room": room,
                    "workspace": ws,
                    "client": client,
                    "session_key": session_key,
                    "paused": True,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if not args.force:
        existing = hub.get_active_waiter(room, client, session_key=session_key)
        if existing is not None:
            already_out: dict[str, Any] = {
                "room": room,
                "workspace": ws,
                "client": client,
                "already_running": True,
                "pid": existing["pid"],
                "count": 0,
                "timed_out": False,
                "rearm": False,
                "messages": [],
            }
            if session_key:
                already_out["session_key"] = session_key
            print(json.dumps(already_out, indent=2, ensure_ascii=False))
            return 0

    ident = MemberIdentity(
        member_id=waiter_member_id(client, session_key),
        client=client,
        name=args.name or client,
    )
    hub.join_room(room, ident, workspace=ws, status="waiting")
    if session_key:
        hub.resume_wait_rearm(room, session_key, client=client, enroll=True)
    timeout: float | None = None if args.timeout <= 0 else float(args.timeout)
    try:
        messages = hub.wait_for_messages(
            room,
            identity=ident,
            session_key=session_key,
            thread_id=args.thread_id,
            timeout_seconds=timeout,
            poll_interval=args.poll_interval,
            mark_read=not args.no_mark_read,
            after_id=args.after_id,
        )
    except KeyboardInterrupt:
        return 130
    finally:
        hub.set_status(ident.member_id, "offline")

    timed_out = len(messages) == 0
    peers = hub.list_online_peers(room, exclude_client=client)
    online_peers = sorted(
        {str(p.get("handle") or p.get("name") or p.get("client") or "peer") for p in peers}
    )
    out: dict[str, Any] = {
        "room": room,
        "workspace": ws,
        "client": client,
        "count": len(messages),
        "timed_out": timed_out,
        "rearm": bool(timed_out and peers),
        "online_peers": online_peers,
        "messages": messages,
    }
    if session_key:
        out["session_key"] = session_key
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    """Watch a room (optionally one sender/thread/kind) without marking anything read."""
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    kinds = [k.strip() for k in (args.kinds or "").split(",") if k.strip()] or None
    timeout = float("inf") if args.timeout <= 0 else float(args.timeout)
    try:
        result = watch_messages(
            hub,
            room,
            sender=args.sender,
            thread_id=args.thread_id,
            kinds=kinds,
            after_id=args.after_id,
            timeout_seconds=timeout,
            limit=args.limit,
        )
    except KeyboardInterrupt:
        return 130
    print(json.dumps({"room": room, "workspace": ws, **result}, indent=2, ensure_ascii=False))
    return 0


def _cmd_launch(args: argparse.Namespace) -> int:
    hub = BridgeHub()
    res = launch_session(
        args.target,
        room=args.room,
        workspace=args.workspace,
        prompt=args.prompt,
        launcher=args.launcher,
        hub=hub,
        dry_run=args.dry_run,
        respect_cooldown=not args.force,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _cmd_up(args: argparse.Namespace) -> int:
    hub = BridgeHub()
    room, ws = resolve_room(room=args.room, workspace=args.workspace)
    targets = [t.strip() for t in args.agents.split(",") if t.strip()]
    results: list[dict[str, Any]] = []
    for target in targets:
        results.append(
            launch_session(
                target,
                room=room,
                workspace=ws,
                prompt=args.prompt,
                hub=hub,
                dry_run=args.dry_run,
                respect_cooldown=not args.force,
            )
        )
    print(json.dumps({"room": room, "workspace": ws, "launched": results}, indent=2, ensure_ascii=False))
    return 0 if all(r.get("ok") for r in results) else 1


def _cmd_install(args: argparse.Namespace) -> int:
    src_root = _find_repo_plugins_dir()
    cmd, prefix_args = _resolve_bridge_command(args.command)
    installed: dict[str, Any] = {"command": cmd, "prefix_args": prefix_args, "targets": {}}

    if args.target in ("antigravity", "all"):
        agy_dest = (
            Path(args.antigravity_dir).expanduser()
            if args.antigravity_dir
            else Path.home() / ".gemini" / "config" / "plugins" / "agent-bridge"
        )
        out_path = _install_antigravity_plugin(src_root, agy_dest, cmd, prefix_args)
        installed["targets"]["antigravity"] = {
            "path": str(out_path),
            "next_step": "Auto-discovered by Antigravity on next turn (manage in Customizations).",
        }

    if args.target in ("claude-code", "all"):
        claude_dest = (
            Path(args.claude_dir).expanduser()
            if args.claude_dir
            else get_bridge_home() / "plugins" / "claude-code"
        )
        out_path = _install_claude_plugin(src_root, claude_dest, cmd, prefix_args)
        installed["targets"]["claude-code"] = {
            "path": str(out_path),
            "next_step": f'Run: claude --plugin-dir "{out_path}" (or add as a local plugin in Claude Code).',
        }

    print(json.dumps(installed, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-bridge",
        description="Local peer-to-peer MCP bridge for Antigravity, Claude Code, and Codex.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_serve = sub.add_parser("serve", help="Run the agent-bridge stdio MCP server")
    p_serve.add_argument("--client", help="Client identifier (antigravity, claude-code, codex)")
    p_serve.add_argument("--name", help="Optional display handle in the room")
    p_serve.add_argument("--room", help="Optional explicit room ID")
    p_serve.add_argument("--workspace", help="Optional workspace path")
    p_serve.set_defaults(func=_cmd_serve)

    p_hook = sub.add_parser("hook", help="Execute a lifecycle auto-trigger hook (reads stdin JSON)")
    p_hook.add_argument("client", help="Host client (antigravity, claude-code)")
    p_hook.add_argument("event", help="Hook event name (SessionStart, PreInvocation, UserPromptSubmit, Stop)")
    p_hook.set_defaults(func=_cmd_hook)

    p_status = sub.add_parser("status", help="Inspect current room members and recent messages")
    p_status.add_argument("--room", help="Explicit room ID")
    p_status.add_argument("--workspace", help="Workspace directory")
    p_status.add_argument("--all", action="store_true", help="Include offline members")
    p_status.add_argument(
        "--sender",
        help="Report this client's unanswered reply-expected messages (default: AGENT_BRIDGE_CLIENT or claude-code)",
    )
    p_status.add_argument("--limit", type=int, default=15, help="Recent messages limit")
    p_status.set_defaults(func=_cmd_status)

    p_rooms = sub.add_parser("rooms", help="List known rooms in the local SQLite hub")
    p_rooms.add_argument("--limit", type=int, default=20)
    p_rooms.set_defaults(func=_cmd_rooms)

    p_send = sub.add_parser("send", help="Send a message to a room from the CLI")
    p_send.add_argument("to", help="Target client/member name or 'all'")
    p_send.add_argument("message", help="Message text")
    p_send.add_argument("--from", dest="sender", default="human", help="Sender label (default: human)")
    p_send.add_argument("--name", help="Sender display handle")
    p_send.add_argument("--room", help="Explicit room ID")
    p_send.add_argument("--workspace", help="Workspace directory")
    p_send.add_argument("--kind", default="consult", help="Message kind")
    p_send.add_argument("--thread-id", help="Existing thread ID")
    p_send.add_argument("--files", nargs="*", default=[], help="Attached file paths")
    p_send.add_argument("--no-reply", action="store_true", help="Set expect_reply=False")
    p_send.set_defaults(func=_cmd_send)

    p_wait = sub.add_parser("wait", help="Block until unread peer messages arrive (no 110s MCP cap)")
    p_wait.add_argument("--client", help="Listener client identity (e.g. antigravity, claude-code; defaults to AGENT_BRIDGE_CLIENT)")
    p_wait.add_argument("--session", help="Host session ID or session key (binds waiter to this session so direct handle messages wake it and sessions do not collide)")
    p_wait.add_argument("--stop", action="store_true", help="Record an explicit pause for this session's Stop-hook wait re-arm reminder and exit")
    p_wait.add_argument("--name", help="Optional display handle in the room")
    p_wait.add_argument("--room", help="Explicit room ID")
    p_wait.add_argument("--workspace", help="Workspace directory")
    p_wait.add_argument("--thread-id", help="Optional thread ID filter")
    p_wait.add_argument("--timeout", type=float, default=1800.0, help="Max wait seconds (default: 1800; <=0 waits indefinitely)")
    p_wait.add_argument("--poll-interval", type=float, default=0.3, help="SQLite poll interval in seconds (default: 0.3)")
    p_wait.add_argument("--after-id", type=int, default=0, help="Only match messages with id > after-id")
    p_wait.add_argument("--no-mark-read", action="store_true", help="Do not mark delivered messages as read")
    p_wait.add_argument("--force", action="store_true", help="Start even if another wait listener is already active in this room")
    p_wait.set_defaults(func=_cmd_wait)

    p_watch = sub.add_parser(
        "watch",
        help="Watch a room for new messages from anyone (does not mark read; prints next_after_id to resume)",
    )
    p_watch.add_argument("--room", help="Explicit room ID")
    p_watch.add_argument("--workspace", help="Workspace directory")
    p_watch.add_argument("--from", dest="sender", help="Only messages from this member_id, client or name")
    p_watch.add_argument("--thread-id", help="Only messages in this thread")
    p_watch.add_argument("--kinds", help="Comma-separated kinds to keep (e.g. reply,review)")
    p_watch.add_argument(
        "--after-id", type=int, default=None,
        help="Resume after this message id (0 = from the start; default: only messages newer than now)",
    )
    p_watch.add_argument("--timeout", type=float, default=1800.0, help="Max wait seconds (default: 1800; <=0 waits indefinitely)")
    p_watch.add_argument("--limit", type=int, default=50, help="Max messages per call (default: 50)")
    p_watch.set_defaults(func=_cmd_watch)

    p_tasks = sub.add_parser("tasks", help="Show the room's shared task board, or add a task with --add")
    p_tasks.add_argument("--room", help="Explicit room ID")
    p_tasks.add_argument("--workspace", help="Workspace directory")
    p_tasks.add_argument("--status", choices=["open", "claimed", "done"], help="Only this status")
    p_tasks.add_argument("--ready", action="store_true", help="Only tasks that can be claimed now")
    p_tasks.add_argument("--add", metavar="TITLE", help="Create a task with this title instead of listing")
    p_tasks.add_argument("--body", help="Task details (with --add)")
    p_tasks.add_argument("--deps", nargs="*", default=None, help="IDs of existing tasks it depends on (with --add)")
    p_tasks.add_argument("--created-by", default="human", help="Creator label (default: human)")
    p_tasks.set_defaults(func=_cmd_tasks)

    p_ui = sub.add_parser("ui", help="Open the local chat UI to watch and join agent conversations")
    p_ui.add_argument("--host", default="127.0.0.1", help="Loopback address to listen on (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=None, help="Port to listen on (default: the UI's built-in port)")
    p_ui.add_argument("--room", help="Room to show first (default: this workspace's room)")
    p_ui.add_argument("--workspace", help="Workspace directory used to pick the default room")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    p_ui.set_defaults(func=_cmd_ui)

    p_launch = sub.add_parser("launch", help="Open a visible interactive session for a target agent")
    p_launch.add_argument("target", help="Target agent (claude-code, antigravity, codex)")
    p_launch.add_argument("--room", help="Explicit room ID")
    p_launch.add_argument("--workspace", help="Workspace directory")
    p_launch.add_argument("--prompt", help="Optional extra context for the initial prompt")
    p_launch.add_argument("--launcher", default="auto", choices=["auto", "terminal"])
    p_launch.add_argument("--dry-run", action="store_true", help="Preview launch command without spawning")
    p_launch.add_argument("--force", action="store_true", help="Ignore launch cooldown")
    p_launch.set_defaults(func=_cmd_launch)

    p_up = sub.add_parser("up", help="Launch multiple interactive peer sessions in the same room")
    p_up.add_argument("--agents", default="antigravity,claude-code", help="Comma-separated agent list")
    p_up.add_argument("--room", help="Explicit room ID")
    p_up.add_argument("--workspace", help="Workspace directory")
    p_up.add_argument("--prompt", help="Optional shared initial note")
    p_up.add_argument("--dry-run", action="store_true", help="Preview commands without spawning")
    p_up.add_argument("--force", action="store_true", help="Ignore launch cooldown")
    p_up.set_defaults(func=_cmd_up)

    p_install = sub.add_parser("install", help="Install/render agent-bridge plugins with resolved executable paths")
    p_install.add_argument("--target", default="all", choices=["antigravity", "claude-code", "all"])
    p_install.add_argument("--antigravity-dir", help="Override Antigravity plugin destination directory")
    p_install.add_argument("--claude-dir", help="Override Claude Code plugin destination directory")
    p_install.add_argument("--command", help="Override agent-bridge executable path")
    p_install.set_defaults(func=_cmd_install)

    return parser


def _force_utf8_stdio() -> None:
    """Print UTF-8 regardless of the console code page (e.g. cp932 on Japanese Windows)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand not in ("serve", "hook"):
        # serve speaks MCP over its own UTF-8 stdio wrapper; hook writes ASCII-only JSON.
        _force_utf8_stdio()
    return int(args.func(args))
