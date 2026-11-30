"""Tests for the Codex Stop hook."""

from pathlib import Path
from unittest.mock import Mock

from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity


def test_codex_stop_requires_enrolled_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_STOP_MAX_CONTINUES", raising=False)
    hub = BridgeHub(tmp_path / "hub.db")
    room, workspace = resolve_room(workspace=str(tmp_path))
    peer = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    hub.join_room(room, peer, workspace=workspace, status="active")
    hub.send_message(room, peer, to="codex", body="Check the current build", expect_reply=True)
    payload = {"session_id": "codex-thread-1", "cwd": str(tmp_path)}

    assert handle_hook("codex", "Stop", payload, hub=hub) == {}
    hub.resume_wait_rearm(room, "codex:some-other-session")
    assert handle_hook("codex", "Stop", payload, hub=hub) == {}

    session_key = "codex:codex-thread-1"
    hub.resume_wait_rearm(room, session_key)
    result = handle_hook("codex", "Stop", payload, hub=hub)
    assert result["decision"] == "block"
    assert "bridge_inbox" in result["reason"]
    assert session_key in result["reason"]
    assert "Check the current build" not in result["reason"]
    assert handle_hook("codex", "Stop", payload, hub=hub) == {}

    hub.pause_wait_rearm(room, session_key)
    hub.send_message(room, peer, to="codex", body="New request while paused", expect_reply=True)
    assert handle_hook("codex", "Stop", payload, hub=hub) == {}


def test_codex_stop_skips_existing_continuation_and_disabled_hooks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_STOP_MAX_CONTINUES", raising=False)
    hub = BridgeHub(tmp_path / "hub.db")
    claim = Mock(return_value=[{"name": "claude-code"}])
    monkeypatch.setattr(hub, "claim_rearm_prompt", claim)
    payload = {"session_id": "codex-thread-1", "cwd": str(tmp_path)}

    assert handle_hook("codex", "SessionStart", payload, hub=hub) == {}
    assert handle_hook("codex", "Stop", dict(payload, stop_hook_active=True), hub=hub) == {}
    monkeypatch.setenv("AGENT_BRIDGE_STOP_MAX_CONTINUES", "0")
    assert handle_hook("codex", "Stop", payload, hub=hub) == {}
    claim.assert_not_called()
