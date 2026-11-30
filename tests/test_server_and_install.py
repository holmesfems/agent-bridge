"""Integration tests for MCP server tools and plugin installation rendering."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from agent_bridge.cli import main as cli_main
from agent_bridge.hub import BridgeHub
from agent_bridge.server import create_server


def _call_tool(mcp, name: str, args: dict) -> dict:
    raw = asyncio.run(mcp.call_tool(name, args))
    # Support mcp 2.x CallToolResult (.content) and mcp 1.x list/tuple return shapes
    if hasattr(raw, "content"):
        contents = raw.content
    elif isinstance(raw, tuple):
        contents = raw[0]
    else:
        contents = raw
    text = contents[0].text if isinstance(contents, list) else str(contents)
    return json.loads(text)


def test_mcp_peer_to_peer_round_trip(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "antigravity")
    monkeypatch.delenv("AGENT_BRIDGE_NAME", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_MEMBER_ID", raising=False)
    agy_mcp = create_server(hub=hub)

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "claude-code")
    claude_mcp = create_server(hub=hub)

    ws = str(tmp_path)
    j1 = _call_tool(agy_mcp, "bridge_join", {"workspace": ws})
    j2 = _call_tool(claude_mcp, "bridge_join", {"workspace": ws})
    assert j1["room"] == j2["room"]

    who = _call_tool(agy_mcp, "bridge_who", {"workspace": ws})
    clients = {m["client"] for m in who["members"]}
    assert clients == {"antigravity", "claude-code"}

    sent = _call_tool(
        agy_mcp,
        "bridge_send",
        {
            "to": "claude-code",
            "message": "Could you check the edge case in hub.py?",
            "files": ["agent_bridge/hub.py"],
            "workspace": ws,
        },
    )
    assert sent["ok"] is True
    assert sent["target_online"] is True
    tid = sent["message"]["thread_id"]

    inbox = _call_tool(claude_mcp, "bridge_inbox", {"workspace": ws})
    assert inbox["count"] == 1
    assert inbox["messages"][0]["thread_id"] == tid

    reply = _call_tool(
        claude_mcp,
        "bridge_send",
        {
            "to": "antigravity",
            "message": "Looks solid; verified WAL busy_timeout.",
            "thread_id": tid,
            "kind": "reply",
            "expect_reply": False,
            "workspace": ws,
        },
    )
    assert reply["ok"] is True
    assert reply["message"]["turn"] == 2

    hist = _call_tool(agy_mcp, "bridge_history", {"workspace": ws, "thread_id": tid})
    assert hist["count"] == 2

    rooms = _call_tool(agy_mcp, "bridge_rooms", {})
    assert rooms["count"] >= 1


def test_mcp_launch_disabled_by_default_and_opt_in(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    ws = str(tmp_path)

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "claude-code")
    monkeypatch.delenv("AGENT_BRIDGE_ENABLE_LAUNCH", raising=False)
    mcp_default = create_server(hub=hub)
    default_tools = {t.name for t in asyncio.run(mcp_default.list_tools())}
    assert "bridge_launch" not in default_tools

    # auto_launch=True on bridge_send must NOT spawn a session when disabled
    sent = _call_tool(
        mcp_default,
        "bridge_send",
        {
            "to": "antigravity",
            "message": "ping",
            "auto_launch": True,
            "workspace": ws,
        },
    )
    assert sent["ok"] is True
    assert sent["launch"]["ok"] is False
    assert sent["launch"]["disabled"] is True

    # Opt-in via AGENT_BRIDGE_ENABLE_LAUNCH=1 exposes bridge_launch again
    monkeypatch.setenv("AGENT_BRIDGE_ENABLE_LAUNCH", "1")
    mcp_opt_in = create_server(hub=hub)
    opt_in_tools = {t.name for t in asyncio.run(mcp_opt_in.list_tools())}
    assert "bridge_launch" in opt_in_tools


def test_cli_install_renders_both_plugins(tmp_path: Path) -> None:
    agy_out = tmp_path / "agy-plugin"
    claude_out = tmp_path / "claude-plugin"
    rc = cli_main(
        [
            "install",
            "--target",
            "all",
            "--antigravity-dir",
            str(agy_out),
            "--claude-dir",
            str(claude_out),
            "--command",
            "C:\\fake\\agent-bridge.exe",
        ]
    )
    assert rc == 0

    agy_manifest = json.loads((agy_out / "plugin.json").read_text(encoding="utf-8"))
    assert agy_manifest["name"] == "agent-bridge"
    agy_mcp = json.loads((agy_out / "mcp_config.json").read_text(encoding="utf-8"))
    assert agy_mcp["mcpServers"]["agent-bridge"]["command"] == "C:\\fake\\agent-bridge.exe"
    agy_hooks = json.loads((agy_out / "hooks.json").read_text(encoding="utf-8"))
    assert "SessionStart" in agy_hooks["agent-bridge-auto-trigger"]
    assert "PreInvocation" in agy_hooks["agent-bridge-auto-trigger"]
    assert "Stop" in agy_hooks["agent-bridge-auto-trigger"]
    agy_rules = (agy_out / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    agy_skill = (agy_out / "skills" / "agent-bridge" / "SKILL.md").read_text(encoding="utf-8")
    assert "C:\\fake\\agent-bridge.exe" in agy_rules
    assert "{{AGENT_BRIDGE_CMD}}" not in agy_rules
    assert "C:\\fake\\agent-bridge.exe" in agy_skill
    assert "{{AGENT_BRIDGE_CMD}}" not in agy_skill

    claude_manifest = json.loads((claude_out / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert claude_manifest["name"] == "agent-bridge"
    claude_mcp = json.loads((claude_out / ".mcp.json").read_text(encoding="utf-8"))
    assert claude_mcp["mcpServers"]["agent-bridge"]["command"] == "C:\\fake\\agent-bridge.exe"
    claude_hooks = json.loads((claude_out / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    assert "UserPromptSubmit" in claude_hooks["hooks"]
    assert "Stop" in claude_hooks["hooks"]
    claude_skill = (claude_out / "skills" / "agent-bridge" / "SKILL.md").read_text(encoding="utf-8")
    assert "{{AGENT_BRIDGE_CMD}}" not in claude_skill
    assert "C:\\fake\\agent-bridge.exe wait --client claude-code" in claude_skill


def test_cli_wait_receives_message_and_times_out(tmp_path: Path, monkeypatch, capsys) -> None:
    import threading
    import time

    db_path = tmp_path / "hub.db"
    monkeypatch.setenv("AGENT_BRIDGE_DB", str(db_path))
    monkeypatch.delenv("AGENT_BRIDGE_CLIENT", raising=False)
    ws = str(tmp_path)

    # Missing --client returns usage error
    rc_missing = cli_main(["wait", "--workspace", ws, "--timeout", "0.1"])
    assert rc_missing == 2
    capsys.readouterr()

    # Short timeout with no messages returns timed_out=True and exits 0
    rc_timeout = cli_main(
        ["wait", "--client", "antigravity", "--workspace", ws, "--timeout", "0.15", "--poll-interval", "0.05"]
    )
    assert rc_timeout == 0
    timeout_out = json.loads(capsys.readouterr().out)
    assert timeout_out["timed_out"] is True
    assert timeout_out["count"] == 0

    # Indefinite wait (--timeout 0) wakes up immediately when a peer sends a message
    def _send_later() -> None:
        from agent_bridge.hub import MemberIdentity

        time.sleep(0.15)
        sender_hub = BridgeHub(db_path)
        sender_hub.send_message(
            timeout_out["room"],
            MemberIdentity(member_id="claude-code:test", client="claude-code", name="claude-code"),
            to="antigravity",
            body="wake up!",
            workspace=ws,
        )

    t = threading.Thread(target=_send_later, daemon=True)
    t.start()
    rc_msg = cli_main(
        ["wait", "--client", "antigravity", "--workspace", ws, "--timeout", "0", "--poll-interval", "0.05"]
    )
    t.join(timeout=3.0)
    assert rc_msg == 0
    msg_out = json.loads(capsys.readouterr().out)
    assert msg_out["timed_out"] is False
    assert msg_out["count"] == 1
    assert msg_out["messages"][0]["body"] == "wake up!"

    # Listener member should cleanly transition to offline after exit
    hub = BridgeHub(db_path)
    online_ids = [m["member_id"] for m in hub.list_members(timeout_out["room"], include_offline=False)]
    assert "antigravity:wait" not in online_ids

    # Singleton guard: if a live waiter is registered, a second wait exits immediately with already_running=True
    from agent_bridge.hub import MemberIdentity

    hub.join_room(
        timeout_out["room"],
        MemberIdentity(member_id="antigravity:wait", client="antigravity", name="antigravity"),
        workspace=ws,
        status="waiting",
    )
    rc_dup = cli_main(
        ["wait", "--client", "antigravity", "--workspace", ws, "--timeout", "10", "--poll-interval", "0.05"]
    )
    assert rc_dup == 0
    dup_out = json.loads(capsys.readouterr().out)
    assert dup_out["already_running"] is True
    assert dup_out["timed_out"] is False
