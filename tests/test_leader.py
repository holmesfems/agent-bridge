"""Tests for temporary room leader election (Issue #4 Phase 3-A)."""

from __future__ import annotations

import asyncio
import http.client
import json
import threading
from pathlib import Path

import pytest

from agent_bridge import guards, leader, tasks
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.server import create_server
from agent_bridge.ui import UI_HTML, _list_tasks_readonly, create_ui_server


def _call_tool(mcp, name: str, args: dict) -> dict:
    raw = asyncio.run(mcp.call_tool(name, args))
    if hasattr(raw, "content"):
        contents = raw.content
    elif isinstance(raw, tuple):
        contents = raw[0]
    else:
        contents = raw
    text = contents[0].text if isinstance(contents, list) else str(contents)
    return json.loads(text)


def test_leader_elect_renew_step_down_and_monotonic_term(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "lead-room"
    alice = MemberIdentity("claude-code:mcp:aaa1", "claude-code", "claude-code")
    bob = MemberIdentity("antigravity:mcp:bbb1", "antigravity", "antigravity")
    hub.join_room(room, alice, workspace=str(tmp_path))
    hub.join_room(room, bob, workspace=str(tmp_path))

    # Read-only get_leader before tasks table exists must not mutate DB
    initial = leader.get_leader(hub, room, _now=1000.0)
    assert initial["has_leader"] is False
    assert initial["status"] == "none"
    assert initial["current_term"] == 0
    with hub._connect() as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is None

    # Alice claims leadership -> term 1
    res1 = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=300, workspace=str(tmp_path), _now=1000.0)
    assert res1["ok"] is True
    assert res1["elected"] is True
    assert res1["renewed"] is False
    assert res1["term"] == 1
    assert res1["claim_token"].startswith("ld-")
    assert res1["leader"]["has_leader"] is True
    assert res1["leader"]["handle"] == "claude-code#1"
    # Private claim_token must never appear in room message history
    history = hub.get_history(room, limit=10)
    assert any("[leader elected]" in m["body"] for m in history)
    assert all(res1["claim_token"] not in m["body"] for m in history)

    # Bob cannot take leadership while Alice's lease is active
    conflict = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=300, _now=1050.0)
    assert conflict["ok"] is False
    assert conflict["conflict"] is True
    assert conflict["reason"] == "already_led"
    assert conflict["leader"]["term"] == 1

    # Alice renewing keeps the same term and claim_token, extending lease_until
    bad_renew = leader.claim_or_renew_leader(
        hub, room, owner=alice, lease_seconds=300, claim_token="ld-wrong", _now=1100.0
    )
    assert bad_renew["ok"] is False
    assert bad_renew["reason"] == "invalid_token"

    renewed = leader.claim_or_renew_leader(
        hub, room, owner=alice, lease_seconds=400, claim_token=res1["claim_token"], _now=1100.0
    )
    assert renewed["ok"] is True
    assert renewed["elected"] is False
    assert renewed["renewed"] is True
    assert renewed["term"] == 1
    assert renewed["claim_token"] == res1["claim_token"]
    assert renewed["lease_until"] == pytest.approx(1500.0)

    # Non-leader cannot step down; wrong term/token rejected
    assert leader.release_leader(hub, room, owner=bob, _now=1150.0)["reason"] == "not_leader"
    assert leader.release_leader(hub, room, owner=alice, term=99, _now=1150.0)["reason"] == "stale_term"
    assert leader.release_leader(hub, room, owner=alice, claim_token="ld-wrong", _now=1150.0)["reason"] == "invalid_token"

    # Normal step-down frees leadership immediately with no lock-delay
    step = leader.release_leader(hub, room, owner=alice, claim_token=res1["claim_token"], reason="handing off", _now=1200.0)
    assert step["ok"] is True
    assert step["released"] is True
    assert step["ended_lock_delay"] is False
    assert step["term"] == 1
    assert step["leader"]["has_leader"] is False
    assert step["leader"]["status"] == "none"
    assert step["leader"]["current_term"] == 1

    # Bob takes over right away at term 2
    res2 = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=300, _now=1200.0)
    assert res2["ok"] is True
    assert res2["elected"] is True
    assert res2["term"] == 2
    assert res2["claim_token"] != res1["claim_token"]


def test_leader_expiry_lock_delay_and_early_release(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_LEADER_LOCK_DELAY_SECONDS", "60")
    hub = BridgeHub(tmp_path / "hub.db")
    room = "delay-room"
    alice = MemberIdentity("claude-code:mcp:aaa1", "claude-code", "claude-code")
    bob = MemberIdentity("antigravity:mcp:bbb1", "antigravity", "antigravity")

    res1 = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=10, _now=1000.0)
    assert res1["ok"] is True
    assert res1["term"] == 1

    # Lease expires at 1010; lock-delay lasts until 1070
    status_delay = leader.get_leader(hub, room, _now=1015.0)
    assert status_delay["has_leader"] is False
    assert status_delay["status"] == "lock_delay"
    assert status_delay["in_lock_delay"] is True
    assert status_delay["current_term"] == 1
    assert status_delay["lock_delay_remaining_seconds"] == pytest.approx(55.0)

    # Regular task reclamation must not wipe the reserved leader row during lock-delay
    assert tasks.reclaim_expired_tasks(hub, room, _now=1015.0) == 0

    # Neither Bob nor Alice can claim while in lock-delay
    bob_blocked = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=30, _now=1015.0)
    assert bob_blocked["ok"] is False
    assert bob_blocked["in_lock_delay"] is True
    assert bob_blocked["reason"] == "lock_delay"
    assert bob_blocked["retry_in_seconds"] == pytest.approx(55.0)

    alice_blocked = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=30, _now=1015.0)
    assert alice_blocked["ok"] is False
    assert alice_blocked["in_lock_delay"] is True

    # Once lock-delay finishes (1070), Bob can become term 2
    res2 = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=10, _now=1070.0)
    assert res2["ok"] is True
    assert res2["elected"] is True
    assert res2["term"] == 2

    # Bob expires at 1080; Bob stepping down during lock-delay ends it early for Alice
    assert leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=30, _now=1085.0)["in_lock_delay"] is True
    early = leader.release_leader(hub, room, owner=bob, _now=1085.0)
    assert early["ok"] is True
    assert early["ended_lock_delay"] is True

    res3 = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=30, _now=1085.0)
    assert res3["ok"] is True
    assert res3["elected"] is True
    assert res3["term"] == 3

    # Setting lock-delay to 0 allows immediate takeover after expiry
    monkeypatch.setenv("AGENT_BRIDGE_LEADER_LOCK_DELAY_SECONDS", "0")
    res4 = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=30, _now=1115.0)
    assert res4["ok"] is True
    assert res4["term"] == 4


def test_concurrent_leader_claims_elect_exactly_one(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "race-room"
    barrier = threading.Barrier(6)
    results: list[dict] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        ident = MemberIdentity(f"codex:mcp:{idx:04d}", "codex", f"worker-{idx}")
        barrier.wait()
        res = leader.claim_or_renew_leader(hub, room, owner=ident, lease_seconds=60, announce=False)
        with lock:
            results.append(res)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    winners = [r for r in results if r.get("ok")]
    losers = [r for r in results if not r.get("ok")]
    assert len(winners) == 1
    assert winners[0]["elected"] is True
    assert winners[0]["term"] == 1
    assert len(losers) == 5
    assert all(r.get("conflict") is True for r in losers)


def test_check_leader_in_tx_contract_and_isolation_from_other_tasks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_LEADER_LOCK_DELAY_SECONDS", "60")
    hub = BridgeHub(tmp_path / "hub.db")
    room = "tx-room"
    alice = MemberIdentity("claude-code:mcp:aaa1", "claude-code", "claude-code")
    bob = MemberIdentity("antigravity:mcp:bbb1", "antigravity", "antigravity")

    # No leader yet (even before tasks table exists)
    with tasks._immediate_tx(hub) as conn:
        chk0 = leader.check_leader_in_tx(conn, room, member_id=alice.member_id, term=1, now=1000.0)
    assert chk0["ok"] is False
    assert chk0["stale_leader"] is True
    assert chk0["reason"] == "no_leader"
    assert chk0["current_term"] == 0
    assert chk0["current_leader_member_id"] is None

    # Alice becomes leader (term 1)
    res1 = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=100, _now=1000.0)
    assert res1["term"] == 1

    # Unrelated regular task claims must not affect leader term or check_leader_in_tx
    regular = tasks.create_task(hub, room, title="Normal job", _now=1001.0)["task"]
    regular_claim = tasks.claim_task(
        hub, room, owner_member_id=bob.member_id, owner_name=bob.name, task_id=regular["id"], _now=1002.0
    )
    assert regular_claim["ok"] is True

    # Valid leader check succeeds and does NOT extend lease_until
    with tasks._immediate_tx(hub) as conn:
        ok_chk = leader.check_leader_in_tx(
            conn, room, member_id=alice.member_id, term=1, now=1050.0, claim_token=res1["claim_token"]
        )
    assert ok_chk["ok"] is True
    assert ok_chk["term"] == 1
    assert ok_chk["leader_member_id"] == alice.member_id
    assert ok_chk["lease_until"] == pytest.approx(1100.0)
    assert ok_chk["lease_remaining_seconds"] == pytest.approx(50.0)

    # Wrong term, non-leader, and invalid claim_token are rejected
    with tasks._immediate_tx(hub) as conn:
        stale_t = leader.check_leader_in_tx(conn, room, member_id=alice.member_id, term=2, now=1050.0)
        not_ld = leader.check_leader_in_tx(conn, room, member_id=bob.member_id, term=1, now=1050.0)
        bad_tok = leader.check_leader_in_tx(
            conn, room, member_id=alice.member_id, term=1, now=1050.0, claim_token="ld-bad"
        )
    assert stale_t["ok"] is False and stale_t["reason"] == "stale_term" and stale_t["current_term"] == 1
    assert not_ld["ok"] is False and not_ld["reason"] == "not_leader" and not_ld["current_leader_member_id"] == alice.member_id
    assert bad_tok["ok"] is False and bad_tok["reason"] == "invalid_token"

    # Immediately upon lease expiry (even during lock-delay), check_leader_in_tx rejects as expired
    with tasks._immediate_tx(hub) as conn:
        exp_chk = leader.check_leader_in_tx(conn, room, member_id=alice.member_id, term=1, now=1100.0)
    assert exp_chk["ok"] is False
    assert exp_chk["reason"] == "expired"
    assert exp_chk["current_term"] == 1
    assert exp_chk["current_leader_member_id"] is None

    # After Bob takes term 2, Alice's old term 1 is rejected with stale_term + Bob as current leader
    res2 = leader.claim_or_renew_leader(hub, room, owner=bob, lease_seconds=100, _now=1160.0)
    assert res2["term"] == 2
    with tasks._immediate_tx(hub) as conn:
        old_alice = leader.check_leader_in_tx(conn, room, member_id=alice.member_id, term=1, now=1170.0)
    assert old_alice["ok"] is False
    assert old_alice["reason"] == "stale_term"
    assert old_alice["current_term"] == 2
    assert old_alice["current_leader_member_id"] == bob.member_id


def test_reserved_leader_task_isolated_from_task_board_and_triggers_jeopardy(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "iso-room"
    alice = MemberIdentity("claude-code:mcp:aaa1", "claude-code", "claude-code")

    res = leader.claim_or_renew_leader(hub, room, owner=alice, lease_seconds=90, _now=1000.0)
    assert res["ok"] is True
    tid = leader.leader_task_id(room)

    # Hidden from list_tasks and readonly UI task listing
    assert tasks.list_tasks(hub, room, _now=1005.0) == []
    assert _list_tasks_readonly(hub, room) == []

    # Regular task APIs refuse to touch the reserved leader task
    assert tasks.claim_task(hub, room, owner_member_id=alice.member_id, _now=1005.0)["empty"] is True
    assert tasks.claim_task(hub, room, owner_member_id=alice.member_id, task_id=tid, _now=1005.0)["reserved"] is True
    assert tasks.renew_task(hub, room, task_id=tid, claim_token=res["claim_token"], _now=1005.0)["reserved"] is True
    assert tasks.release_task(hub, room, task_id=tid, claim_token=res["claim_token"], _now=1005.0)["reserved"] is True
    assert tasks.wait_task(hub, room, task_id=tid, claim_token=res["claim_token"], _now=1005.0)["reserved"] is True
    assert tasks.end_task(hub, room, task_id=tid, status="canceled", claim_token=res["claim_token"], _now=1005.0)["reserved"] is True
    assert tasks.complete_task(hub, room, task_id=tid, claim_token=res["claim_token"], sender=alice, _now=1005.0)["reserved"] is True
    dep_err = tasks.create_task(hub, room, title="Cannot depend on leader", deps=[tid], _now=1005.0)
    assert dep_err["ok"] is False and tid in dep_err["missing_deps"]

    # Heartbeat for normal tasks must NOT extend the leader lease
    assert tasks.heartbeat_member_tasks(hub, room, owner_member_id=alice.member_id, lease_seconds=600, _now=1010.0) == 0
    assert leader.get_leader(hub, room, _now=1010.0)["lease_until"] == pytest.approx(1090.0)

    # Jeopardy guard automatically notices when < 1/3 of leader lease remains (30s of 90s)
    assert guards.leases_in_jeopardy(hub, [alice.member_id], room=room, _now=1050.0) == []
    jeop = guards.leases_in_jeopardy(hub, [alice.member_id], room=room, _now=1070.0)
    assert len(jeop) == 1
    assert jeop[0]["task_id"] == tid


def test_mcp_leader_tools_bridge_who_and_ui_state(tmp_path: Path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    ws = str(tmp_path)

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "claude-code")
    monkeypatch.delenv("AGENT_BRIDGE_NAME", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_MEMBER_ID", raising=False)
    claude_mcp = create_server(hub=hub)

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "antigravity")
    agy_mcp = create_server(hub=hub)

    j1 = _call_tool(claude_mcp, "bridge_join", {"workspace": ws})
    j2 = _call_tool(agy_mcp, "bridge_join", {"workspace": ws})
    room = j1["room"]
    assert room == j2["room"]

    # Before election
    who0 = _call_tool(agy_mcp, "bridge_who", {"workspace": ws})
    assert who0["leader"]["has_leader"] is False
    assert who0["leader"]["current_term"] == 0

    # Claude Code takes leadership via bridge_lead
    led = _call_tool(claude_mcp, "bridge_lead", {"lease_seconds": 300, "workspace": ws})
    assert led["ok"] is True
    assert led["elected"] is True
    assert led["term"] == 1

    # bridge_leader and bridge_who both reflect the active leader & term
    info = _call_tool(agy_mcp, "bridge_leader", {"workspace": ws})
    assert info["has_leader"] is True
    assert info["term"] == 1
    assert info["member_id"] == j1["me"]["member_id"]
    assert "claim_token" not in info

    who1 = _call_tool(agy_mcp, "bridge_who", {"workspace": ws})
    assert who1["leader"]["has_leader"] is True
    assert who1["leader"]["term"] == 1
    by_id = {m["member_id"]: m for m in who1["members"]}
    assert by_id[j1["me"]["member_id"]].get("is_leader") is True
    assert by_id[j1["me"]["member_id"]].get("leader_term") == 1
    assert by_id[j2["me"]["member_id"]].get("is_leader") is None

    # UI /api/rooms/<room>/state and SSE state event expose leader & exclude reserved leader task
    assert "leaderBadge" in UI_HTML
    assert "innerHTML" not in UI_HTML
    server = create_ui_server(
        hub=hub,
        host="127.0.0.1",
        port=0,
        default_room=room,
        workspace=ws,
        sse_poll_seconds=0.1,
        sse_heartbeat_seconds=1.0,
        sse_state_interval_seconds=0.2,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.bound_port, timeout=5.0)
        try:
            conn.request("GET", f"/api/rooms/{room}/state")
            resp = conn.getresponse()
            assert resp.status == 200
            state = json.loads(resp.read().decode("utf-8"))
            assert state["leader"]["has_leader"] is True
            assert state["leader"]["term"] == 1
            assert state["leader"]["member_id"] == j1["me"]["member_id"]
            assert state["tasks"] == []

            conn.request("GET", f"/api/rooms/{room}/events?once=1&after_id=0")
            sse_resp = conn.getresponse()
            assert sse_resp.status == 200
            raw_sse = sse_resp.read().decode("utf-8")
            assert "event: state" in raw_sse
            assert '"has_leader": true' in raw_sse
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)

    # Step down via bridge_step_down
    down = _call_tool(
        claude_mcp,
        "bridge_step_down",
        {"claim_token": led["claim_token"], "term": 1, "reason": "done coordinating", "workspace": ws},
    )
    assert down["ok"] is True
    assert down["released"] is True
    who2 = _call_tool(agy_mcp, "bridge_who", {"workspace": ws})
    assert who2["leader"]["has_leader"] is False
    assert who2["leader"]["current_term"] == 1
