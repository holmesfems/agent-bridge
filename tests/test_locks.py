"""Cooperative file locks (Issue #4 Phase 2b) and the PreToolUse check."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_bridge import locks
from agent_bridge.cli import _find_repo_plugins_dir, _install_claude_plugin
from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity

CLAUDE = MemberIdentity("claude-code:mcp:aaa", "claude-code", "claude-code")
CODEX = MemberIdentity("codex:mcp:bbb", "codex", "codex")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_BRIDGE_LOCK_DELAY_SECONDS", raising=False)


def _lock(hub, ws, owner, paths, **kw):
    return locks.lock_paths(hub, "r", owner, paths, workspace=str(ws), **kw)


def test_lock_is_all_or_nothing(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    first = _lock(hub, tmp_path, CODEX, ["src/b.py"])
    assert first["ok"] is True

    res = _lock(hub, tmp_path, CLAUDE, ["src/a.py", "src/b.py"])
    assert res["ok"] is False and res["conflict"] is True
    assert [c["path"] for c in res["conflicts"]] == ["src/b.py"]
    # src/a.py was not taken either, so Codex can lock it.
    assert _lock(hub, tmp_path, CODEX, ["src/a.py"])["ok"] is True


def test_path_spellings_name_the_same_lock(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    assert _lock(hub, tmp_path, CODEX, ["src/a.py"])["ok"] is True
    for spelling in ["./src/a.py", "src\\a.py", str(tmp_path / "src" / "a.py"), "src/../src/a.py"]:
        res = _lock(hub, tmp_path, CLAUDE, [spelling])
        assert res["ok"] is False, spelling


def test_generation_grows_and_tokens_do_not_leak(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a = _lock(hub, tmp_path, CODEX, ["a.txt"])
    assert a["paths"] == [{"path": "a.txt", "generation": 1}]
    assert locks.unlock(hub, "r", CODEX, a["lock_token"])["ok"] is True
    b = _lock(hub, tmp_path, CLAUDE, ["a.txt"])
    assert b["paths"] == [{"path": "a.txt", "generation": 2}]
    listed = locks.list_locks(hub, "r")
    assert listed[0]["owner_member_id"] == CLAUDE.member_id
    assert "lock_token" not in json.dumps(listed)


def test_normal_unlock_frees_at_once(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a = _lock(hub, tmp_path, CODEX, ["a.txt"])
    assert _lock(hub, tmp_path, CLAUDE, ["a.txt"])["ok"] is False
    assert locks.unlock(hub, "r", CODEX, a["lock_token"])["released"] == ["a.txt"]
    assert _lock(hub, tmp_path, CLAUDE, ["a.txt"])["ok"] is True


def test_expired_lease_waits_out_lock_delay(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_LOCK_DELAY_SECONDS", "60")
    hub = BridgeHub(tmp_path / "hub.db")
    a = _lock(hub, tmp_path, CODEX, ["a.txt"], lease_seconds=10, _now=1000.0)
    assert a["ok"] is True

    during = _lock(hub, tmp_path, CLAUDE, ["a.txt"], _now=1030.0)  # lease over, delay running
    assert during["ok"] is False
    assert during["conflicts"][0]["state"] == "delayed"
    assert during["conflicts"][0]["retry_in_seconds"] == 40.0

    after = _lock(hub, tmp_path, CLAUDE, ["a.txt"], _now=1071.0)
    assert after["ok"] is True
    assert after["paths"][0]["generation"] == 2


def test_lock_delay_is_capped(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_LOCK_DELAY_SECONDS", "99999")
    assert locks.lock_delay_seconds() == locks.MAX_LOCK_DELAY_SECONDS


def test_unlock_and_renew_check_the_holder(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a = _lock(hub, tmp_path, CODEX, ["a.txt"], lease_seconds=10, _now=1000.0)
    token = a["lock_token"]
    assert locks.unlock(hub, "r", CLAUDE, token, _now=1001.0)["ok"] is False
    assert locks.renew(hub, "r", CLAUDE, token, _now=1001.0)["ok"] is False
    assert locks.unlock(hub, "r", CODEX, "lk-nope", _now=1001.0)["ok"] is False

    renewed = locks.renew(hub, "r", CODEX, token, lease_seconds=100, _now=1005.0)
    assert renewed["ok"] is True and renewed["lease_until"] == 1105.0
    expired = locks.renew(hub, "r", CODEX, token, _now=1200.0)
    assert expired["ok"] is False and expired["expired"] is True
    # The holder may still release an expired lock, which ends its lock-delay early.
    assert locks.unlock(hub, "r", CODEX, token, _now=1200.0)["ok"] is True
    assert _lock(hub, tmp_path, CLAUDE, ["a.txt"], _now=1201.0)["ok"] is True


def test_relocking_your_own_path_is_a_conflict_marked_yours(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    _lock(hub, tmp_path, CLAUDE, ["a.txt"])
    res = _lock(hub, tmp_path, CLAUDE, ["a.txt"])
    assert res["ok"] is False and res["conflicts"][0]["yours"] is True


# --- PreToolUse ---------------------------------------------------------------------


def _pretool(ws: str, session: str, path: str, tool: str = "Edit") -> dict:
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    return {"session_id": session, "cwd": ws, "tool_name": tool, "tool_input": {key: path}}


def test_pretool_denies_peer_locked_file_and_passes_others(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.join_room(room, CLAUDE, workspace=ws)
    hub.bind_session(CLAUDE.member_id, "claude-code:s1")
    assert locks.lock_paths(hub, room, CODEX, ["src/a.py"], workspace=ws)["ok"] is True

    out = handle_hook("claude-code", "PreToolUse", _pretool(ws, "s1", str(Path(ws) / "src" / "a.py")), hub=hub)
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert "src/a.py" in spec["permissionDecisionReason"]

    assert handle_hook("claude-code", "PreToolUse", _pretool(ws, "s1", str(Path(ws) / "src" / "b.py")), hub=hub) == {}
    nb = _pretool(ws, "s1", "src/a.py", tool="NotebookEdit")
    assert handle_hook("claude-code", "PreToolUse", nb, hub=hub)["hookSpecificOutput"]["permissionDecision"] == "deny"
    read = dict(_pretool(ws, "s1", "src/a.py"), tool_name="Read")
    assert handle_hook("claude-code", "PreToolUse", read, hub=hub) == {}


def test_pretool_passes_your_own_lock(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.join_room(room, CLAUDE, workspace=ws)
    hub.bind_session(CLAUDE.member_id, "claude-code:s2")
    assert locks.lock_paths(hub, room, CLAUDE, ["a.txt"], workspace=ws)["ok"] is True
    assert handle_hook("claude-code", "PreToolUse", _pretool(ws, "s2", "a.txt"), hub=hub) == {}


def test_pretool_unbound_session_is_not_stopped_by_its_own_client(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    assert locks.lock_paths(hub, room, CLAUDE, ["a.txt"], workspace=ws)["ok"] is True
    assert locks.lock_paths(hub, room, CODEX, ["b.txt"], workspace=ws)["ok"] is True
    assert handle_hook("claude-code", "PreToolUse", _pretool(ws, "loose", "a.txt"), hub=hub) == {}
    out = handle_hook("claude-code", "PreToolUse", _pretool(ws, "loose", "b.txt"), hub=hub)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_pretool_ignores_expired_locks_and_empty_db(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    assert handle_hook("claude-code", "PreToolUse", _pretool(ws, "s3", "a.txt"), hub=hub) == {}
    locks.lock_paths(hub, room, CODEX, ["a.txt"], workspace=ws, lease_seconds=0.05)
    import time

    time.sleep(0.1)
    # Lock-delay keeps others from *locking*; it does not block writes.
    assert handle_hook("claude-code", "PreToolUse", _pretool(ws, "s3", "a.txt"), hub=hub) == {}


def test_pretool_does_not_register_presence(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    handle_hook("claude-code", "PreToolUse", _pretool(ws, "quiet", "a.txt"), hub=hub)
    assert not hub.is_target_online(room, "claude-code")


def test_installed_claude_plugin_has_pretool_hook(tmp_path: Path) -> None:
    dest = _install_claude_plugin(_find_repo_plugins_dir(), tmp_path / "plugin", "agent-bridge", [])
    cfg = json.loads((dest / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    entry = cfg["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    assert "PreToolUse" in entry["hooks"][0]["command"]


def test_hook_entry_does_not_import_the_mcp_server() -> None:
    import subprocess
    import sys

    code = "import sys, agent_bridge.cli; print('agent_bridge.server' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "False"


# --- Antigravity and Codex pre-edit checks -------------------------------------------


def test_antigravity_pretool_denies_peer_lock_and_never_allows(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    assert locks.lock_paths(hub, room, CODEX, ["src/a.py"], workspace=ws)["ok"] is True
    target = str(Path(ws) / "src" / "a.py")

    def call(name: str, path_arg: str) -> dict:
        payload = {
            "conversationId": "agy-1",
            "cwd": ws,
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "t1", "name": name, "args": {"Path": path_arg}},
        }
        return handle_hook("antigravity", "PreToolUse", payload, hub=hub)

    out = call("edit_file", target)
    assert out["decision"] == "deny" and "src/a.py" in out["reason"]
    # Args can arrive JSON-encoded, quotes included.
    assert call("write_file", json.dumps(target))["decision"] == "deny"
    # Passing returns nothing: answering "allow" would skip Antigravity's own permission prompt.
    assert call("edit_file", str(Path(ws) / "src" / "b.py")) == {}
    assert call("read_file", target) == {}


def test_codex_pretool_reads_files_from_apply_patch(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    assert locks.lock_paths(hub, room, CLAUDE, ["docs/x.md"], workspace=ws)["ok"] is True
    patch = (
        "*** Begin Patch\n"
        "*** Update File: src/free.py\n@@\n-a\n+b\n"
        "*** Add File: docs/x.md\n+hello\n"
        "*** End Patch\n"
    )
    payload = {"session_id": "cx", "cwd": ws, "tool_name": "apply_patch", "tool_input": {"command": patch}}
    out = handle_hook("codex", "PreToolUse", payload, hub=hub)
    spec = out["hookSpecificOutput"]
    assert spec["permissionDecision"] == "deny"
    assert "docs/x.md" in spec["permissionDecisionReason"]
    assert "src/free.py" not in spec["permissionDecisionReason"]

    free = dict(payload, tool_input={"command": "*** Begin Patch\n*** Delete File: src/free.py\n*** End Patch\n"})
    assert handle_hook("codex", "PreToolUse", free, hub=hub) == {}
    moved = dict(payload, tool_input={"command": "*** Update File: a.py\n*** Move to: docs/x.md\n"})
    assert handle_hook("codex", "PreToolUse", moved, hub=hub)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_shipped_hook_configs_register_pretool(tmp_path: Path) -> None:
    from agent_bridge.cli import _install_antigravity_plugin

    root = _find_repo_plugins_dir()
    codex = json.loads((root / "codex" / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    assert codex["hooks"]["PreToolUse"][0]["matcher"] == "^apply_patch$"
    agy = json.loads((root / "antigravity" / "hooks.json").read_text(encoding="utf-8"))
    assert agy["agent-bridge-auto-trigger"]["PreToolUse"][0]["matcher"] == "edit_file|write_file"
    dest = _install_antigravity_plugin(root, tmp_path / "agy", "agent-bridge", [])
    installed = json.loads((dest / "hooks.json").read_text(encoding="utf-8"))
    entry = installed["agent-bridge-auto-trigger"]["PreToolUse"][0]
    assert "PreToolUse" in entry["hooks"][0]["command"]
