"""Runaway guards (Issue #4 Phase 2a): new-thread soft cap and lease jeopardy notices."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agent_bridge import guards
from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.tasks import claim_task, create_task, renew_task

CLAUDE = MemberIdentity("claude-code:mcp:aaa", "claude-code", "claude-code")
CODEX = MemberIdentity("codex:mcp:bbb", "codex", "codex")


@pytest.fixture(autouse=True)
def _clean_guard_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENT_BRIDGE_THREAD_RATE_LIMIT",
        "AGENT_BRIDGE_THREAD_RATE_WINDOW_SECONDS",
        "AGENT_BRIDGE_LEASE_JEOPARDY_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


# --- new-thread soft cap ---------------------------------------------------------------


def test_new_threads_within_limit_get_no_notice(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_LIMIT", "3")
    hub = BridgeHub(tmp_path / "hub.db")
    for i in range(3):
        res = hub.send_message("r", CLAUDE, to="codex", body=f"q{i}")
        assert res["ok"] is True
        assert "thread_rate_warning" not in res
        assert not res["message"]["body"].startswith("[agent-bridge notice]")


def test_new_thread_over_limit_is_sent_with_notice(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_LIMIT", "3")
    hub = BridgeHub(tmp_path / "hub.db")
    for i in range(3):
        hub.send_message("r", CLAUDE, to="codex", body=f"q{i}")

    res = hub.send_message("r", CLAUDE, to="codex", body="q3")
    assert res["ok"] is True  # a soft cap: the message still goes out
    assert "4 new reply-expected threads" in res["thread_rate_warning"]
    body = res["message"]["body"]
    assert body.startswith("[agent-bridge notice]")
    assert body.endswith("\nq3")  # the original text is kept after the notice line

    inbox = hub.get_inbox("r", client="codex", member_id=CODEX.member_id)
    assert any(m["body"].startswith("[agent-bridge notice]") for m in inbox)


def test_replies_fyi_and_other_senders_do_not_count(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_LIMIT", "2")
    hub = BridgeHub(tmp_path / "hub.db")
    first = hub.send_message("r", CLAUDE, to="codex", body="q0")
    tid = first["message"]["thread_id"]
    # Replies in an existing thread, FYI notes and other members' threads are not counted.
    hub.send_message("r", CLAUDE, to="codex", body="more", thread_id=tid)
    for i in range(5):
        hub.send_message("r", CLAUDE, to="all", body=f"fyi{i}", expect_reply=False)
        hub.send_message("r", CODEX, to="claude-code", body=f"c{i}")
    res = hub.send_message("r", CLAUDE, to="codex", body="q1")
    assert "thread_rate_warning" not in res

    over = hub.send_message("r", CLAUDE, to="codex", body="q2")
    assert "thread_rate_warning" in over


def test_old_threads_fall_out_of_the_window(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_LIMIT", "1")
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_WINDOW_SECONDS", "60")
    hub = BridgeHub(tmp_path / "hub.db")
    hub.send_message("r", CLAUDE, to="codex", body="old")
    with hub._connect() as conn:
        conn.execute("UPDATE messages SET created_at = created_at - 120")
    res = hub.send_message("r", CLAUDE, to="codex", body="new")
    assert "thread_rate_warning" not in res


def test_thread_rate_limit_can_be_turned_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_THREAD_RATE_LIMIT", "0")
    hub = BridgeHub(tmp_path / "hub.db")
    for i in range(10):
        res = hub.send_message("r", CLAUDE, to="codex", body=f"q{i}")
    assert "thread_rate_warning" not in res


# --- lease jeopardy --------------------------------------------------------------------


def _claimed(
    hub: BridgeHub, room: str, owner: MemberIdentity, lease: float, *, left: float | None = 20
) -> dict:
    """Claim a new task; with ``left``, move its lease end to ``left`` seconds from now."""
    task = create_task(hub, room, title="Write docs")["task"]
    res = claim_task(hub, room, owner_member_id=owner.member_id, task_id=task["id"], lease_seconds=lease)
    assert res["ok"] is True
    if left is not None:
        _set_left(hub, task["id"], left)
    return res


def _set_left(hub: BridgeHub, task_id: str, left: float) -> None:
    with hub._connect() as conn:
        conn.execute("UPDATE tasks SET lease_until = ? WHERE id = ?", (time.time() + left, task_id))


def test_jeopardy_reports_only_low_leases_of_the_owner(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    low = _claimed(hub, "r", CLAUDE, lease=600, left=150)  # under a third of 600 s
    _claimed(hub, "r", CLAUDE, lease=600, left=250)  # over a third: not yet
    _claimed(hub, "r", CODEX, lease=600, left=10)  # someone else's task

    items = guards.leases_in_jeopardy(hub, [CLAUDE.member_id])
    assert [i["task_id"] for i in items] == [low["task"]["id"]]
    assert 0 < items[0]["remaining_seconds"] <= 150
    assert items[0]["lease_seconds"] == 600
    assert guards.leases_in_jeopardy(hub, ["nobody:mcp:x"]) == []


def test_jeopardy_threshold_is_a_third_of_the_lease(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    short = _claimed(hub, "r", CLAUDE, lease=60, left=25)  # a third of 60 s is 20 s
    assert guards.leases_in_jeopardy(hub, [CLAUDE.member_id]) == []
    _set_left(hub, short["task"]["id"], 15)
    assert [i["task_id"] for i in guards.leases_in_jeopardy(hub, [CLAUDE.member_id])] == [
        short["task"]["id"]
    ]


def test_jeopardy_skips_expired_leases_and_respects_override(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    res = _claimed(hub, "r", CLAUDE, lease=100)
    _set_left(hub, res["task"]["id"], -1)
    assert guards.leases_in_jeopardy(hub, [CLAUDE.member_id]) == []

    _set_left(hub, res["task"]["id"], 50)  # over a third of 100 s
    assert guards.leases_in_jeopardy(hub, [CLAUDE.member_id]) == []
    monkeypatch.setenv("AGENT_BRIDGE_LEASE_JEOPARDY_SECONDS", "60")  # fixed value wins
    assert len(guards.leases_in_jeopardy(hub, [CLAUDE.member_id])) == 1
    monkeypatch.setenv("AGENT_BRIDGE_LEASE_JEOPARDY_SECONDS", "0")  # turned off
    assert guards.leases_in_jeopardy(hub, [CLAUDE.member_id]) == []


def test_jeopardy_notice_once_per_lease_end(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    hub.join_room("r", CLAUDE)
    res = _claimed(hub, "r", CLAUDE, lease=100)
    hub.bind_session(CLAUDE.member_id, "claude-code:sess-1")

    first = guards.session_jeopardy_notice(hub, "claude-code:sess-1")
    assert res["task"]["id"] in first
    assert "bridge_renew" in first
    assert guards.session_jeopardy_notice(hub, "claude-code:sess-1") == ""

    # A renewed lease that runs low again is a new lease end, so it is reported again.
    renew_task(
        hub, "r", task_id=res["task"]["id"], claim_token=res["claim_token"], lease_seconds=150
    )
    _set_left(hub, res["task"]["id"], 30)
    assert res["task"]["id"] in guards.session_jeopardy_notice(hub, "claude-code:sess-1")


def test_claude_stop_hook_warns_about_running_out_lease_once(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.join_room(room, CLAUDE, workspace=ws)
    res = _claimed(hub, room, CLAUDE, lease=100)
    hub.bind_session(CLAUDE.member_id, "claude-code:sess-9")

    stop = {"session_id": "sess-9", "cwd": ws, "stop_hook_active": False}
    out = handle_hook("claude-code", "Stop", stop, hub=hub)
    assert out["decision"] == "block"
    assert res["task"]["id"] in out["reason"]
    # Told once: the next Stop does not block for the same lease.
    assert handle_hook("claude-code", "Stop", stop, hub=hub) == {}


def test_claude_stop_hook_adds_jeopardy_to_pending_messages(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.join_room(room, CLAUDE, workspace=ws)
    res = _claimed(hub, room, CLAUDE, lease=100)
    hub.bind_session(CLAUDE.member_id, "claude-code:sess-7")
    hub.send_message(room, CODEX, to="claude-code", body="Can you check the docs?")

    out = handle_hook("claude-code", "Stop", {"session_id": "sess-7", "cwd": ws}, hub=hub)
    assert out["decision"] == "block"
    assert "Can you check the docs?" in out["reason"]
    assert res["task"]["id"] in out["reason"]


def test_prompt_hook_includes_jeopardy(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    hub.join_room(room, CLAUDE, workspace=ws)
    res = _claimed(hub, room, CLAUDE, lease=100)
    hub.bind_session(CLAUDE.member_id, "claude-code:sess-3")

    out = handle_hook(
        "claude-code", "UserPromptSubmit", {"session_id": "sess-3", "cwd": ws, "prompt": "go"}, hub=hub
    )
    assert res["task"]["id"] in out["hookSpecificOutput"]["additionalContext"]


def test_unbound_session_gets_no_jeopardy(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    _claimed(hub, room, CLAUDE, lease=100)
    # No MCP member is bound to this session, so it owns no tasks.
    assert guards.session_jeopardy_notice(hub, "claude-code:other") == ""
