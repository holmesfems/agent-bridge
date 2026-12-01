"""Tests for Codex lifecycle hooks."""

import io
import json
import sys
from pathlib import Path
from unittest.mock import Mock

from agent_bridge import hooks
from agent_bridge.approvals import get_approval, request_approval
from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity


def test_codex_user_prompt_records_utf8_answer(tmp_path: Path, monkeypatch, capsys) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, _ = resolve_room(workspace=str(tmp_path))
    request = request_approval(hub, room, "peer", "Publish the notes", "Notes only")
    req_id = request["approval"]["id"]
    prompt = f"承認 {req_id}\n\n"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "codex-thread-1",
        "cwd": str(tmp_path),
        "prompt": prompt,
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with io.TextIOWrapper(io.BytesIO(raw), encoding="cp932") as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(hooks, "BridgeHub", lambda: hub)
        assert hooks.run_hook_stdio("codex", "UserPromptSubmit") == 0

    stdout = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert stdout["hookEventName"] == "UserPromptSubmit"
    assert f"{req_id}: recorded as approved" in stdout["additionalContext"]
    approved = get_approval(hub, req_id)
    assert approved["state"] == "approved"
    assert approved["answer"]["text"] == prompt
    assert approved["answer"]["session_key"] == "codex:codex-thread-1"
    assert approved["answer"]["source"] == "hook"
    assert approved["answer"]["client"] == "codex"
    assert approved["answer"]["effective_scope"] == "Notes only"


def test_codex_ignores_non_user_approval_text(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, _ = resolve_room(workspace=str(tmp_path))
    request = request_approval(hub, room, "peer", "Publish the notes", "Notes only")
    req_id = request["approval"]["id"]
    approval = f"approve {req_id}"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "codex-thread-1",
        "cwd": str(tmp_path),
    }

    for prompt in (None, ["approve", req_id], "OK", f'Please type "{approval}".'):
        data = dict(
            payload, prompt=prompt, tool_response=approval, last_assistant_message=approval
        )
        assert handle_hook("codex", "UserPromptSubmit", data, hub=hub) == {}
    assert handle_hook("codex", "PostToolUse", dict(payload, prompt=approval), hub=hub) == {}
    assert handle_hook("codex", "Stop", dict(payload, prompt=approval), hub=hub) == {}
    assert handle_hook(
        "codex", "UserPromptSubmit", dict(payload, prompt=approval, agent_id="subagent"), hub=hub
    ) == {}
    assert handle_hook(
        "codex", "UserPromptSubmit", dict(payload, prompt=approval, session_id=""), hub=hub
    ) == {}
    assert handle_hook(
        "codex", "UserPromptSubmit", dict(payload, prompt=approval, hook_event_name="Stop"), hub=hub
    ) == {}
    assert get_approval(hub, req_id)["state"] == "pending"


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
