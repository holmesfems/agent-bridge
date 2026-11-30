"""Tests for Issue #9: session-bound wait listeners, timeout re-arm hints, and Stop-hook re-arm prompts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_bridge import cli
from agent_bridge.config import resolve_room
from agent_bridge.hooks import handle_hook
from agent_bridge.hub import BridgeHub, MemberIdentity, normalize_session_ref, waiter_member_id


def test_normalize_session_ref_and_waiter_handle_exclusion(tmp_path: Path) -> None:
    assert normalize_session_ref("antigravity", "conv-1") == ("antigravity:conv-1", "conv-1")
    assert normalize_session_ref("antigravity", "antigravity:conv-1") == ("antigravity:conv-1", "conv-1")
    assert normalize_session_ref("agy", "antigravity:conv-1") == ("antigravity:conv-1", "conv-1")
    assert normalize_session_ref("antigravity", "") == (None, None)
    assert waiter_member_id("antigravity") == "antigravity:wait"
    assert waiter_member_id("antigravity", "conv-1") == "antigravity:wait:conv-1"
    assert waiter_member_id("antigravity", "antigravity:conv-1") == "antigravity:wait:conv-1"

    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))

    # Session-bound wait row must not consume a handle or block auto_bind_session for MCP.
    waiter = MemberIdentity("antigravity:wait:conv-1", "antigravity", "antigravity")
    joined_waiter = hub.join_room(room, waiter, workspace=ws, status="waiting")
    assert joined_waiter["handle"] is None

    mcp = MemberIdentity("antigravity:mcp:aaa", "antigravity", "antigravity")
    joined_mcp = hub.join_room(room, mcp, workspace=ws, status="active")
    assert joined_mcp["handle"] == "antigravity#1"

    hook_row = MemberIdentity("antigravity:hook:conv-1", "antigravity", "antigravity")
    hub.join_room(room, hook_row, workspace=ws, status="active")
    assert hub.auto_bind_session(room, "antigravity", "antigravity:conv-1") == "antigravity:mcp:aaa"


def test_session_bound_wait_receives_direct_handle_messages_and_isolates_sessions(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))

    mcp_a = MemberIdentity("antigravity:mcp:aaa", "antigravity", "antigravity")
    mcp_b = MemberIdentity("antigravity:mcp:bbb", "antigravity", "antigravity")
    ja = hub.join_room(room, mcp_a, workspace=ws, session_key="antigravity:sess-a")
    jb = hub.join_room(room, mcp_b, workspace=ws, session_key="antigravity:sess-b")
    assert ja["handle"] == "antigravity#1"
    assert jb["handle"] == "antigravity#2"

    # Waiters for two sessions of the same client do not collide.
    wait_a = MemberIdentity(waiter_member_id("antigravity", "sess-a"), "antigravity", "antigravity")
    hub.join_room(room, wait_a, workspace=ws, status="waiting")
    assert hub.get_active_waiter(room, "antigravity", session_key="sess-a") is not None
    assert hub.get_active_waiter(room, "antigravity", session_key="sess-b") is None

    # Direct message from peer to antigravity#2 AND same-client message from #1 to #2.
    claude = MemberIdentity("claude-code:mcp:111", "claude-code", "claude-code")
    hub.join_room(room, claude, workspace=ws)
    hub.send_message(room, claude, to="antigravity#2", body="Ping for session B")
    hub.send_message(room, mcp_a, to="antigravity#2", body="Same-client ping for B")

    # Session A's waiter must NOT wake on messages addressed to session B.
    msgs_a = hub.wait_for_messages(
        room, identity=wait_a, session_key="antigravity:sess-a", timeout_seconds=0.05
    )
    assert msgs_a == []

    # Session B's waiter wakes on both direct messages and marks them read for session B only.
    wait_b = MemberIdentity(waiter_member_id("antigravity", "sess-b"), "antigravity", "antigravity")
    hub.join_room(room, wait_b, workspace=ws, status="waiting")
    msgs_b = hub.wait_for_messages(
        room, identity=wait_b, session_key="antigravity:sess-b", timeout_seconds=0.1
    )
    assert [m["body"] for m in msgs_b] == ["Ping for session B", "Same-client ping for B"]

    # Hook delivery for session B must not double-inject messages already read by its waiter.
    assert (
        hub.get_hook_pending(
            room, client="antigravity", session_key="antigravity:sess-b", event="PreInvocation"
        )
        == []
    )


def test_claim_rearm_prompt_lifecycle_and_guards(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    skey = "claude-code:sess-1"

    # 1. No online peers -> empty.
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []

    # 2. Online peer present, no waiter -> prompts once, then suppresses until a new message arrives.
    agy = MemberIdentity("antigravity:mcp:1", "antigravity", "antigravity")
    hub.join_room(room, agy, workspace=ws)
    first = hub.claim_rearm_prompt(room, "claude-code", skey)
    assert len(first) == 1
    assert first[0]["client"] == "antigravity"
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []

    # New message arrives -> eligible again once.
    sent = hub.send_message(room, agy, to="all", body="Follow-up topic", max_turns=2)
    second = hub.claim_rearm_prompt(room, "claude-code", skey)
    assert len(second) == 1
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []

    # 3. Active waiter for THIS session suppresses prompt; another session's waiter does not.
    hub.send_message(room, agy, to="all", body="Another message")
    other_waiter = MemberIdentity(waiter_member_id("claude-code", "sess-2"), "claude-code", "claude-code")
    hub.join_room(room, other_waiter, workspace=ws, status="waiting")
    assert len(hub.claim_rearm_prompt(room, "claude-code", skey)) == 1

    hub.send_message(room, agy, to="all", body="Waiter active now")
    own_waiter = MemberIdentity(waiter_member_id("claude-code", "sess-1"), "claude-code", "claude-code")
    hub.join_room(room, own_waiter, workspace=ws, status="waiting")
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []
    hub.set_status(own_waiter.member_id, "offline")

    # 4. Explicit pause suppresses even when new messages arrive; resume re-enables.
    hub.pause_wait_rearm(room, skey, reason="user")
    hub.send_message(room, agy, to="all", body="While paused")
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []

    hub.resume_wait_rearm(room, skey, enroll=True)
    assert len(hub.claim_rearm_prompt(room, "claude-code", skey)) == 1

    # 5. require_enrolled=True skips sessions that never opted in.
    assert hub.claim_rearm_prompt(room, "claude-code", "claude-code:never-enrolled", require_enrolled=True) == []
    hub.resume_wait_rearm(room, "claude-code:never-enrolled", enroll=True)
    assert len(hub.claim_rearm_prompt(room, "claude-code", "claude-code:never-enrolled", require_enrolled=True)) == 1

    # 6. Thread hitting max_turns (turn >= max_turns and expect_reply=False) suppresses re-arm.
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    cap_msg = hub.send_message(
        room,
        claude,
        to="antigravity",
        body="Final turn",
        thread_id=sent["message"]["thread_id"],
        expect_reply=True,
    )
    assert cap_msg["message"]["turn"] == cap_msg["message"]["max_turns"]
    assert cap_msg["message"]["expect_reply"] is False
    assert hub.claim_rearm_prompt(room, "claude-code", skey) == []

    # A brand new thread after a capped thread re-enables re-arm.
    hub.send_message(room, agy, to="all", body="Brand new thread")
    assert len(hub.claim_rearm_prompt(room, "claude-code", skey)) == 1


def test_cli_wait_timeout_rearm_flag_and_stop_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "hub.db"
    monkeypatch.setenv("AGENT_BRIDGE_DB", str(db_path))
    hub = BridgeHub(db_path)
    room, ws = resolve_room(workspace=str(tmp_path))

    # No online peers -> timed_out=True, rearm=False.
    rc = cli.main(["wait", "--client", "antigravity", "--session", "conv-1", "--workspace", ws, "--timeout", "0.05"])
    assert rc == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["timed_out"] is True
    assert out1["rearm"] is False
    assert out1["online_peers"] == []
    assert out1["session_key"] == "antigravity:conv-1"

    # Online peer present -> timed_out=True, rearm=True.
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    hub.join_room(room, claude, workspace=ws)
    rc = cli.main(["wait", "--client", "antigravity", "--session", "conv-1", "--workspace", ws, "--timeout", "0.05"])
    assert rc == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["timed_out"] is True
    assert out2["rearm"] is True
    assert "claude-code#1" in out2["online_peers"]

    # Direct handle message wakes the session-bound CLI wait with rearm=False.
    agy_mcp = MemberIdentity("antigravity:mcp:1", "antigravity", "antigravity")
    hub.join_room(room, agy_mcp, workspace=ws, session_key="antigravity:conv-1")
    hub.send_message(room, claude, to="antigravity#1", body="Direct CLI wake")
    rc = cli.main(["wait", "--client", "antigravity", "--session", "conv-1", "--workspace", ws, "--timeout", "0.2"])
    assert rc == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["timed_out"] is False
    assert out3["rearm"] is False
    assert out3["count"] == 1
    assert out3["messages"][0]["body"] == "Direct CLI wake"

    # --stop requires --session.
    rc_err = cli.main(["wait", "--client", "antigravity", "--workspace", ws, "--stop"])
    assert rc_err == 2
    capsys.readouterr()

    # --stop with --session records explicit pause.
    rc_stop = cli.main(["wait", "--client", "antigravity", "--session", "conv-1", "--workspace", ws, "--stop"])
    assert rc_stop == 0
    out_stop = json.loads(capsys.readouterr().out)
    assert out_stop["ok"] is True
    assert out_stop["paused"] is True
    assert hub.claim_rearm_prompt(room, "antigravity", "antigravity:conv-1") == []


def test_antigravity_stop_hook_rearm_prompt_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room, ws = resolve_room(workspace=str(tmp_path))
    claude = MemberIdentity("claude-code:mcp:1", "claude-code", "claude-code")
    hub.join_room(room, claude, workspace=ws)

    base_payload = {
        "conversationId": "conv-rearm",
        "cwd": ws,
        "terminationReason": "NO_TOOL_CALL",
        "lastUserInput": "Check board",
        "continuationActive": False,
        "fullyIdle": True,
    }

    # If background tasks are still running (fullyIdle=False), do not prompt.
    assert handle_hook("antigravity", "Stop", dict(base_payload, fullyIdle=False), hub=hub) == {}

    # If continuationActive=True, do not loop.
    assert handle_hook("antigravity", "Stop", dict(base_payload, continuationActive=True), hub=hub) == {}

    # Going fully idle with online peer and no waiter -> prompts once with --session and --stop hint.
    res1 = handle_hook("antigravity", "Stop", base_payload, hub=hub)
    assert res1["decision"] == "continue"
    assert "--session conv-rearm" in res1["reason"]
    assert "--stop" in res1["reason"]
    assert "claude-code" in res1["reason"]

    # Calling Stop again without new messages does not nag again.
    assert handle_hook("antigravity", "Stop", base_payload, hub=hub) == {}

    # New FYI message arrives in room -> Stop prompts once again if waiter is still missing.
    hub.send_message(room, claude, to="all", body="Status note", expect_reply=False)
    res2 = handle_hook("antigravity", "Stop", base_payload, hub=hub)
    assert res2["decision"] == "continue"

    # Active waiter for this session suppresses the Stop re-arm prompt.
    hub.send_message(room, claude, to="all", body="Another note", expect_reply=False)
    waiter = MemberIdentity(waiter_member_id("antigravity", "conv-rearm"), "antigravity", "antigravity")
    hub.join_room(room, waiter, workspace=ws, status="waiting")
    assert handle_hook("antigravity", "Stop", base_payload, hub=hub) == {}
    hub.set_status(waiter.member_id, "offline")

    # AGENT_BRIDGE_STOP_MAX_CONTINUES=0 disables Stop re-arm prompt.
    monkeypatch.setenv("AGENT_BRIDGE_STOP_MAX_CONTINUES", "0")
    assert handle_hook("antigravity", "Stop", base_payload, hub=hub) == {}
    monkeypatch.delenv("AGENT_BRIDGE_STOP_MAX_CONTINUES")

    # USER_CANCELED records explicit pause so subsequent normal Stop does not nag either.
    assert (
        handle_hook("antigravity", "Stop", dict(base_payload, terminationReason="USER_CANCELED"), hub=hub)
        == {}
    )
    hub.send_message(room, claude, to="all", body="After cancel", expect_reply=False)
    assert handle_hook("antigravity", "Stop", base_payload, hub=hub) == {}
