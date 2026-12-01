"""Tests for hook/MCP identity folding, cross-room hints, and hook JSON encoding."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from agent_bridge import hooks
from agent_bridge.approvals import get_approval, request_approval
from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity


def test_linked_worktree_shares_primary_checkout_room(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_ROOM", raising=False)
    primary = tmp_path / "main checkout"
    linked = tmp_path / "codex worktree"
    admin = primary / ".git" / "worktrees" / "codex"
    admin.mkdir(parents=True)
    (linked / "nested").mkdir(parents=True)
    (linked / ".git").write_text(f"gitdir: {os.path.relpath(admin, linked)}\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")

    room, _ = resolve_room(workspace=str(primary))
    monkeypatch.chdir(linked / "nested")
    assert resolve_room() == (room, str(linked.resolve()))
    assert resolve_room(room="private")[0] == "private"


def test_hook_and_mcp_entries_fold_into_one_member(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "r"
    hub.join_room(room, MemberIdentity("antigravity:mcp:aaaa", "antigravity", "antigravity"))
    hub.join_room(room, MemberIdentity("antigravity:hook:sess-1", "antigravity", "antigravity"))
    hub.join_room(room, MemberIdentity("claude-code:cli", "claude-code", "claude-code"))

    members = hub.list_members(room)
    agy = [m for m in members if m["client"] == "antigravity"]
    assert len(agy) == 1
    assert agy[0]["member_id"] == "antigravity:mcp:aaaa"
    assert agy[0]["hook_sessions"] == ["antigravity:hook:sess-1"]
    assert len(members) == 2


def test_hook_only_sessions_stay_separate(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    hub.join_room("r", MemberIdentity("antigravity:hook:s1", "antigravity", "antigravity"))
    hub.join_room("r", MemberIdentity("antigravity:hook:s2", "antigravity", "antigravity"))
    assert len(hub.list_members("r")) == 2


def test_find_target_rooms_reports_other_room(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    hub.join_room("proj-b", MemberIdentity("antigravity:hook:s1", "antigravity", "antigravity"), workspace="B")
    found = hub.find_target_rooms("agy", exclude_room="proj-a")
    assert [f["room"] for f in found] == ["proj-b"]
    assert found[0]["workspace"] == "B"
    assert hub.find_target_rooms("antigravity", exclude_room="proj-b") == []


def test_hook_hints_unread_messages_in_other_rooms_once(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    claude = MemberIdentity("claude-code:cli", "claude-code", "claude-code")
    hub.send_message("old-room", claude, to="antigravity", body="SECRET body from other project")
    hub.send_message("old-room", claude, to="all", body="broadcast is not hinted")

    room, ws = resolve_room(workspace=str(tmp_path))
    payload = {"conversationId": "conv-1", "cwd": ws}
    res = handle_hook("antigravity", "PreInvocation", payload, hub=hub)
    text = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "old-room" in text and "1 message(s)" in text
    assert "SECRET" not in text  # bodies never leak across rooms

    assert handle_hook("antigravity", "PreInvocation", payload, hub=hub) == {}


def test_hook_stdout_is_ascii_json(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.send_message(room, MemberIdentity("c:1", "claude-code", "claude-code"), to="antigravity", body="こんばんは")
    monkeypatch.setattr(hooks, "BridgeHub", lambda: hub)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"conversationId": "x", "cwd": ws})))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    hooks.run_hook_stdio("antigravity", "PreInvocation")
    raw = out.getvalue()
    assert raw.isascii()
    assert "こんばんは" in json.loads(raw)["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_claude_hook_cli_reads_utf8_with_legacy_stdio_encoding(tmp_path: Path) -> None:
    db = tmp_path / "hub.db"
    hub = BridgeHub(db)
    room, _ = resolve_room(workspace=str(tmp_path))
    request = request_approval(hub, room, "peer", "Publish the notes", "Notes only")
    req_id = request["approval"]["id"]
    prompt = f"承認 {req_id}"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "claude-session",
        "cwd": str(tmp_path),
        "prompt": prompt,
    }
    result = subprocess.run(
        [sys.executable, "-m", "agent_bridge", "hook", "claude-code", "UserPromptSubmit"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "AGENT_BRIDGE_DB": str(db), "PYTHONIOENCODING": "cp932"},
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=15,
    )

    assert result.stdout.isascii()
    approved = get_approval(hub, req_id)
    assert approved["state"] == "approved"
    assert approved["answer"]["text"] == prompt
    assert approved["answer"]["session_key"] == "claude-code:claude-session"
