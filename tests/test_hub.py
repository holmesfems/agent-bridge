"""Tests for SQLite WAL hub, room derivation, N-agent routing, turn caps, and long-polling."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from agent_bridge.config import derive_room_from_workspace, resolve_room
from agent_bridge.hub import BridgeHub, MemberIdentity


def test_room_derivation_matches_across_git_subdirectories(tmp_path: Path) -> None:
    repo = tmp_path / "my-project"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "src" / "pkg"
    nested.mkdir(parents=True)

    r1 = derive_room_from_workspace(repo)
    r2 = derive_room_from_workspace(nested)
    assert r1 == r2
    assert r1.startswith("my-project-")


def test_n_agent_routing_and_read_isolation(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "demo-room"
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    claude = MemberIdentity("claude:1", "claude-code", "claude-code")
    codex = MemberIdentity("codex:1", "codex", "codex")

    hub.join_room(room, agy, workspace=str(tmp_path))
    hub.join_room(room, claude, workspace=str(tmp_path))
    hub.join_room(room, codex, workspace=str(tmp_path))

    assert len(hub.list_members(room)) == 3
    assert hub.is_target_online(room, "claude")  # alias normalization
    assert hub.is_target_online(room, "codex")

    # Direct message to claude-code (via alias 'claude')
    res1 = hub.send_message(room, agy, to="claude", body="Please review auth.py", files=["auth.py"])
    assert res1["ok"] is True
    assert res1["message"]["to"] == "claude-code"

    # Broadcast to all
    res2 = hub.send_message(room, agy, to="all", body="Spec updated", expect_reply=False)
    assert res2["ok"] is True

    # Codex sees only broadcast
    codex_inbox = hub.get_inbox(room, client=codex.client, name=codex.name, member_id=codex.member_id)
    assert [m["body"] for m in codex_inbox] == ["Spec updated"]

    # Claude sees both direct and broadcast
    claude_inbox = hub.get_inbox(room, client=claude.client, name=claude.name, member_id=claude.member_id)
    assert [m["body"] for m in claude_inbox] == ["Please review auth.py", "Spec updated"]
    assert claude_inbox[0]["files"] == ["auth.py"]

    # Marked read: second call returns empty
    assert hub.get_inbox(room, client=claude.client, name=claude.name, member_id=claude.member_id) == []


def test_thread_turn_limit_prevents_infinite_ping_pong(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "cap-room"
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    claude = MemberIdentity("claude:1", "claude-code", "claude-code")

    r1 = hub.send_message(room, agy, to="claude-code", body="turn 1", max_turns=2)
    tid = r1["message"]["thread_id"]
    assert r1["ok"] is True
    assert r1["message"]["turn"] == 1
    assert r1["message"]["expect_reply"] is True

    # Turn 2 hits max_turns=2 -> expect_reply forced to False with warning
    r2 = hub.send_message(room, claude, to="antigravity", body="turn 2", thread_id=tid, expect_reply=True)
    assert r2["ok"] is True
    assert r2["message"]["turn"] == 2
    assert r2["message"]["expect_reply"] is False
    assert "turn_limit_warning" in r2

    # Turn 3 rejected
    r3 = hub.send_message(room, agy, to="claude-code", body="turn 3", thread_id=tid)
    assert r3["ok"] is False
    assert r3["turn_limit_reached"] is True


def test_wait_for_messages_wakes_up_on_peer_send(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "wait-room"
    agy = MemberIdentity("agy:1", "antigravity", "antigravity")
    claude = MemberIdentity("claude:1", "claude-code", "claude-code")
    hub.join_room(room, agy)
    hub.join_room(room, claude)

    def delayed_send() -> None:
        time.sleep(0.25)
        hub.send_message(room, claude, to="antigravity", body="Wake up!")

    t = threading.Thread(target=delayed_send, daemon=True)
    t.start()

    start = time.monotonic()
    msgs = hub.wait_for_messages(room, identity=agy, timeout_seconds=5.0, poll_interval=0.05)
    elapsed = time.monotonic() - start
    t.join(timeout=2.0)

    assert len(msgs) == 1
    assert msgs[0]["body"] == "Wake up!"
    assert elapsed < 2.0


def test_launch_cooldown(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    allowed1, rem1 = hub.check_and_record_launch("r1", "claude", "windows-terminal", "claude", cooldown_seconds=30.0)
    assert allowed1 is True
    assert rem1 == 0.0

    allowed2, rem2 = hub.check_and_record_launch("r1", "claude-code", "windows-terminal", "claude", cooldown_seconds=30.0)
    assert allowed2 is False
    assert rem2 > 0.0


def test_resolve_room_explicit_override(tmp_path: Path) -> None:
    room, ws = resolve_room(room="Design Review!!", workspace=str(tmp_path))
    assert room == "Design-Review"
    assert Path(ws).resolve() == tmp_path.resolve()
