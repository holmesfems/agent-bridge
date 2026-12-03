"""Tests for the decentralized SQLite task board (Issue #4 Phase 1)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from agent_bridge import approvals
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.server import create_server
from agent_bridge.tasks import (
    DEFAULT_LEASE_SECONDS,
    MAX_LEASE_SECONDS,
    claim_task,
    complete_task,
    create_task,
    end_task,
    heartbeat_member_tasks,
    list_tasks,
    reclaim_expired_tasks,
    release_task,
    renew_task,
    resume_task,
    wait_task,
)


def _ident(client: str, suffix: str) -> MemberIdentity:
    return MemberIdentity(member_id=f"{client}:mcp:{suffix}", client=client, name=f"{client}-{suffix}")


def test_create_list_and_dependency_validation(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-alpha"

    bad_empty = create_task(hub, room, title="   ")
    assert bad_empty["ok"] is False

    bad_dep = create_task(hub, room, title="Needs ghost", deps=["task-nonexistent"])
    assert bad_dep["ok"] is False
    assert bad_dep["missing_deps"] == ["task-nonexistent"]

    t1 = create_task(hub, room, title="Design API", body="Write schema", created_by="claude")
    assert t1["ok"] is True
    t1_id = t1["task"]["id"]
    assert t1["task"]["ready"] is True
    assert t1["task"]["unmet_deps"] == []

    # Cross-room dependency must be rejected (room isolation)
    cross = create_task(hub, "room-beta", title="Cross room", deps=[t1_id])
    assert cross["ok"] is False
    assert cross["missing_deps"] == [t1_id]

    # Duplicate deps are deduplicated; dependent task starts blocked
    t2 = create_task(hub, room, title="Implement API", deps=[t1_id, t1_id])
    assert t2["ok"] is True
    t2_id = t2["task"]["id"]
    assert t2["task"]["deps"] == [t1_id]
    assert t2["task"]["unmet_deps"] == [t1_id]
    assert t2["task"]["ready"] is False

    all_tasks = list_tasks(hub, room)
    assert [t["id"] for t in all_tasks] == [t1_id, t2_id]
    assert all("claim_token" not in t for t in all_tasks)

    ready_tasks = list_tasks(hub, room, ready_only=True)
    assert [t["id"] for t in ready_tasks] == [t1_id]

    assert list_tasks(hub, "room-beta") == []


def test_dependency_chain_claim_complete_and_room_notification(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-chain"
    alice = _ident("claude-code", "a1")
    bob = _ident("antigravity", "b1")

    t1_id = create_task(hub, room, title="Step 1")["task"]["id"]
    t2_id = create_task(hub, room, title="Step 2", deps=[t1_id])["task"]["id"]
    t3_id = create_task(hub, room, title="Step 3", deps=[t2_id])["task"]["id"]

    # Explicit claim of blocked task fails
    blocked = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t2_id)
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert blocked["unmet_deps"] == [t1_id]

    # Auto-claim picks the only ready task (Step 1)
    c1 = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name)
    assert c1["ok"] is True
    assert c1["task"]["id"] == t1_id
    assert c1["task"]["status"] == "claimed"
    assert c1["claim_token"].startswith("ct-")

    # No other ready tasks right now
    c_none = claim_task(hub, room, owner_member_id=bob.member_id, owner_name=bob.name)
    assert c_none["ok"] is False
    assert c_none["empty"] is True

    # Wrong sender cannot complete Alice's task even with the token
    wrong_owner = complete_task(
        hub,
        room,
        task_id=t1_id,
        claim_token=c1["claim_token"],
        sender=bob,
        summary="Trying to hijack",
    )
    assert wrong_owner["ok"] is False
    assert wrong_owner["stale_claim"] is True

    # Alice completes Step 1 -> unblocks Step 2 and posts a kind='task' message
    done1 = complete_task(
        hub,
        room,
        task_id=t1_id,
        claim_token=c1["claim_token"],
        sender=alice,
        summary="Schema finalized",
        files=["agent_bridge/tasks.py"],
    )
    assert done1["ok"] is True
    assert done1["task"]["status"] == "done"
    assert done1["task"]["result_summary"] == "Schema finalized"
    assert done1["task"]["result_files"] == ["agent_bridge/tasks.py"]
    assert done1["unblocked_task_ids"] == [t2_id]
    assert done1["message"] is not None
    assert done1["message"]["kind"] == "task"
    assert done1["message"]["to"] == "all"
    assert done1["message"]["expect_reply"] is False
    assert done1["message"]["files"] == ["agent_bridge/tasks.py"]
    assert t1_id in done1["message"]["body"]
    assert t2_id in done1["message"]["body"]

    history = hub.get_history(room)
    assert len(history) == 1
    assert history[0]["kind"] == "task"

    # Step 2 is now ready, Step 3 still blocked
    tasks_now = {t["id"]: t for t in list_tasks(hub, room)}
    assert tasks_now[t2_id]["ready"] is True
    assert tasks_now[t2_id]["unmet_deps"] == []
    assert tasks_now[t3_id]["ready"] is False
    assert tasks_now[t3_id]["unmet_deps"] == [t2_id]

    # Bob auto-claims Step 2
    c2 = claim_task(hub, room, owner_member_id=bob.member_id, owner_name=bob.name)
    assert c2["ok"] is True
    assert c2["task"]["id"] == t2_id


def test_lease_expiration_reclaim_and_fencing_token(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-lease"
    alice = _ident("claude-code", "a1")
    bob = _ident("codex", "b1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Long job", _now=t0)["task"]["id"]

    # Alice claims with a 100s lease
    c_alice = claim_task(
        hub,
        room,
        owner_member_id=alice.member_id,
        owner_name=alice.name,
        lease_seconds=100,
        _now=t0,
    )
    assert c_alice["ok"] is True
    old_token = c_alice["claim_token"]

    # Before expiration, Bob cannot claim it
    c_bob_early = claim_task(
        hub,
        room,
        owner_member_id=bob.member_id,
        owner_name=bob.name,
        task_id=tid,
        _now=t0 + 50,
    )
    assert c_bob_early["ok"] is False
    assert c_bob_early["conflict"] is True

    # After expiration (even before anyone re-claims), Alice's stale token cannot complete or renew
    stale_renew = renew_task(
        hub,
        room,
        task_id=tid,
        claim_token=old_token,
        owner_member_id=alice.member_id,
        _now=t0 + 101,
    )
    assert stale_renew["ok"] is False
    assert stale_renew["stale_claim"] is True

    # Task is now reclaimed back to open
    listed = list_tasks(hub, room, _now=t0 + 101)
    assert listed[0]["status"] == "open"
    assert listed[0]["owner_member_id"] is None
    assert listed[0]["ready"] is True

    # Bob claims the reclaimed task and gets a fresh token
    c_bob = claim_task(
        hub,
        room,
        owner_member_id=bob.member_id,
        owner_name=bob.name,
        _now=t0 + 102,
    )
    assert c_bob["ok"] is True
    assert c_bob["claim_token"] != old_token

    # Alice's stale token cannot release or complete Bob's claim
    stale_release = release_task(
        hub,
        room,
        task_id=tid,
        claim_token=old_token,
        owner_member_id=alice.member_id,
        _now=t0 + 103,
    )
    assert stale_release["ok"] is False
    assert stale_release["stale_claim"] is True

    stale_complete = complete_task(
        hub,
        room,
        task_id=tid,
        claim_token=old_token,
        sender=alice,
        summary="Late completion must be rejected",
        _now=t0 + 103,
    )
    assert stale_complete["ok"] is False
    assert stale_complete["stale_claim"] is True

    # Bob can complete normally
    done_bob = complete_task(
        hub,
        room,
        task_id=tid,
        claim_token=c_bob["claim_token"],
        sender=bob,
        summary="Completed by Bob",
        _now=t0 + 110,
    )
    assert done_bob["ok"] is True
    assert done_bob["task"]["status"] == "done"


def test_renew_heartbeat_and_release(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-renew"
    alice = _ident("antigravity", "a1")
    bob = _ident("claude-code", "b1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Maintain lease", _now=t0)["task"]["id"]
    c = claim_task(
        hub,
        room,
        owner_member_id=alice.member_id,
        owner_name=alice.name,
        lease_seconds=120,
        _now=t0,
    )
    assert c["ok"] is True
    token = c["claim_token"]

    # Renew clamps to MAX_LEASE_SECONDS
    r = renew_task(
        hub,
        room,
        task_id=tid,
        claim_token=token,
        owner_member_id=alice.member_id,
        lease_seconds=99_999,
        _now=t0 + 60,
    )
    assert r["ok"] is True
    assert r["lease_until"] == t0 + 60 + MAX_LEASE_SECONDS

    # Heartbeat extends active claims (without shortening a longer lease)
    extended = heartbeat_member_tasks(
        hub,
        room,
        owner_member_id=alice.member_id,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        _now=t0 + 100,
    )
    assert extended == 1
    assert list_tasks(hub, room, _now=t0 + 100)[0]["lease_until"] == t0 + 60 + MAX_LEASE_SECONDS

    # Explicit release returns task to open so Bob can pick it up
    rel = release_task(
        hub,
        room,
        task_id=tid,
        claim_token=token,
        owner_member_id=alice.member_id,
        reason="Switching focus",
        _now=t0 + 120,
    )
    assert rel["ok"] is True
    assert rel["released"] is True
    assert rel["task"]["status"] == "open"
    assert rel["task"]["owner_member_id"] is None

    # Bob claims it, then lets it expire; heartbeat after expiry must not resurrect it
    c_bob = claim_task(
        hub,
        room,
        owner_member_id=bob.member_id,
        owner_name=bob.name,
        lease_seconds=60,
        _now=t0 + 130,
    )
    assert c_bob["ok"] is True
    assert (
        heartbeat_member_tasks(
            hub,
            room,
            owner_member_id=bob.member_id,
            lease_seconds=600,
            _now=t0 + 200,
        )
        == 0
    )
    assert list_tasks(hub, room, _now=t0 + 200)[0]["status"] == "open"
    assert reclaim_expired_tasks(hub, room, _now=t0 + 200) == 0


def test_concurrent_claims_never_double_assign(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-race"

    # Part 1: 10 threads race for a single explicit task
    single_id = create_task(hub, room, title="Contested single task")["task"]["id"]
    barrier = threading.Barrier(10)
    results: list[dict] = []
    lock = threading.Lock()

    def worker_single(idx: int) -> None:
        barrier.wait()
        res = claim_task(
            hub,
            room,
            owner_member_id=f"agent:mcp:{idx}",
            owner_name=f"agent-{idx}",
            task_id=single_id,
        )
        with lock:
            results.append(res)

    threads = [threading.Thread(target=worker_single, args=(i,)) for i in range(10)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)

    winners = [r for r in results if r.get("ok")]
    assert len(winners) == 1
    assert len(results) == 10

    # Part 2: 12 threads auto-claim across 4 ready tasks -> exactly 4 distinct winners
    room2 = "room-race-multi"
    created_ids = [create_task(hub, room2, title=f"Job {i}")["task"]["id"] for i in range(4)]
    barrier2 = threading.Barrier(12)
    results2: list[dict] = []

    def worker_auto(idx: int) -> None:
        barrier2.wait()
        res = claim_task(
            hub,
            room2,
            owner_member_id=f"worker:mcp:{idx}",
            owner_name=f"worker-{idx}",
        )
        with lock:
            results2.append(res)

    threads2 = [threading.Thread(target=worker_auto, args=(i,)) for i in range(12)]
    for th in threads2:
        th.start()
    for th in threads2:
        th.join(timeout=10.0)

    winners2 = [r for r in results2 if r.get("ok")]
    assert len(winners2) == 4
    claimed_ids = [r["task"]["id"] for r in winners2]
    assert sorted(claimed_ids) == sorted(created_ids)
    assert len({r["claim_token"] for r in winners2}) == 4


def test_per_task_generation_fencing_and_isolation(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-gen"
    alice = _ident("claude-code", "a1")
    bob = _ident("antigravity", "b1")
    t0 = 1_700_000_000.0

    ta = create_task(hub, room, title="Task A", _now=t0)["task"]
    tb = create_task(hub, room, title="Task B", _now=t0)["task"]
    assert ta["generation"] == 0
    assert tb["generation"] == 0

    # Claim Task A -> generation 1
    ca1 = claim_task(
        hub, room, owner_member_id=alice.member_id, owner_name=alice.name,
        task_id=ta["id"], lease_seconds=100, _now=t0,
    )
    assert ca1["ok"] is True
    assert ca1["generation"] == 1
    assert ca1["task"]["generation"] == 1
    assert ca1["task"]["lease_seconds"] == 100.0

    # Claim/release Task B multiple times in the same room -> bumps Task B's generation only
    for expected_gen in (1, 2, 3):
        cb = claim_task(
            hub, room, owner_member_id=bob.member_id, owner_name=bob.name,
            task_id=tb["id"], lease_seconds=100, _now=t0 + expected_gen,
        )
        assert cb["ok"] is True
        assert cb["generation"] == expected_gen
        rel_b = release_task(
            hub, room, task_id=tb["id"], claim_token=cb["claim_token"],
            owner_member_id=bob.member_id, generation=expected_gen, _now=t0 + expected_gen + 0.5,
        )
        assert rel_b["ok"] is True

    # Wrong generation on Task A is rejected even with valid claim_token
    bad_renew = renew_task(
        hub, room, task_id=ta["id"], claim_token=ca1["claim_token"],
        owner_member_id=alice.member_id, generation=99, _now=t0 + 10,
    )
    assert bad_renew["ok"] is False
    assert bad_renew["stale_claim"] is True
    assert bad_renew["current_generation"] == 1

    bad_release = release_task(
        hub, room, task_id=ta["id"], claim_token=ca1["claim_token"],
        owner_member_id=alice.member_id, generation=0, _now=t0 + 10,
    )
    assert bad_release["ok"] is False
    assert bad_release["stale_claim"] is True

    bad_complete = complete_task(
        hub, room, task_id=ta["id"], claim_token=ca1["claim_token"],
        sender=alice, generation=2, summary="Wrong gen", _now=t0 + 10,
    )
    assert bad_complete["ok"] is False
    assert bad_complete["stale_claim"] is True

    # Task A still completes cleanly with generation=1 despite Task B's claims in the same room
    ok_complete = complete_task(
        hub, room, task_id=ta["id"], claim_token=ca1["claim_token"],
        sender=alice, generation=1, summary="Unaffected by Task B", _now=t0 + 15,
    )
    assert ok_complete["ok"] is True
    assert ok_complete["generation"] == 1
    assert ok_complete["task"]["status"] == "done"

    # Expired lease on Task B -> old generation/token rejected even before and after re-claim
    cb4 = claim_task(
        hub, room, owner_member_id=alice.member_id, owner_name=alice.name,
        task_id=tb["id"], lease_seconds=30, _now=t0 + 20,
    )
    assert cb4["ok"] is True
    assert cb4["generation"] == 4

    expired_complete = complete_task(
        hub, room, task_id=tb["id"], claim_token=cb4["claim_token"],
        sender=alice, generation=4, summary="Too late", _now=t0 + 60,
    )
    assert expired_complete["ok"] is False
    assert expired_complete["stale_claim"] is True

    cb5 = claim_task(
        hub, room, owner_member_id=bob.member_id, owner_name=bob.name,
        task_id=tb["id"], lease_seconds=60, _now=t0 + 61,
    )
    assert cb5["ok"] is True
    assert cb5["generation"] == 5

    stale_after_reclaim = complete_task(
        hub, room, task_id=tb["id"], claim_token=cb4["claim_token"],
        sender=alice, generation=4, summary="Stale gen 4", _now=t0 + 62,
    )
    assert stale_after_reclaim["ok"] is False
    assert stale_after_reclaim["stale_claim"] is True
    assert stale_after_reclaim["current_generation"] == 5


def test_waiting_user_invalidates_claim_not_reclaimed_and_resumes(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-wait-user"
    alice = _ident("antigravity", "a1")
    bob = _ident("claude-code", "b1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Choose architecture", _now=t0)["task"]["id"]
    c1 = claim_task(
        hub, room, owner_member_id=alice.member_id, owner_name=alice.name,
        task_id=tid, lease_seconds=60, _now=t0,
    )
    assert c1["ok"] is True
    assert c1["generation"] == 1

    # Enter waiting_user -> claim is invalidated
    w = wait_task(
        hub, room, task_id=tid, claim_token=c1["claim_token"],
        status="waiting_user", generation=1, reason="Need user choice between A and B",
        sender=alice, _now=t0 + 10,
    )
    assert w["ok"] is True
    assert w["task"]["status"] == "waiting_user"
    assert w["task"]["owner_member_id"] is None
    assert w["task"]["lease_until"] is None
    assert w["task"]["status_reason"] == "Need user choice between A and B"
    assert w["task"]["generation"] == 1
    assert w["message"] is not None
    assert "[task waiting_user]" in w["message"]["body"]

    # Old claim_token cannot renew, release, or complete
    assert renew_task(hub, room, task_id=tid, claim_token=c1["claim_token"], _now=t0 + 15)["stale_claim"] is True
    assert complete_task(hub, room, task_id=tid, claim_token=c1["claim_token"], sender=alice, _now=t0 + 15)["stale_claim"] is True

    # Far in the future, waiting_user is NEVER reclaimed back to open
    assert reclaim_expired_tasks(hub, room, _now=t0 + 100_000) == 0
    listed = list_tasks(hub, room, _now=t0 + 100_000)
    assert listed[0]["status"] == "waiting_user"
    assert listed[0]["ready"] is False

    # Normal claim_task cannot take a waiting_user task directly
    direct_claim = claim_task(
        hub, room, owner_member_id=bob.member_id, owner_name=bob.name,
        task_id=tid, _now=t0 + 100_001,
    )
    assert direct_claim["ok"] is False
    assert direct_claim["conflict"] is True
    assert direct_claim["status"] == "waiting_user"

    # Explicit resume with claim=True acquires a fresh claim & increments generation to 2
    resumed = resume_task(
        hub, room, task_id=tid, owner_member_id=bob.member_id, owner_name=bob.name,
        claim=True, lease_seconds=300, reason="User chose option A", _now=t0 + 100_010,
    )
    assert resumed["ok"] is True
    assert resumed["resumed"] is True
    assert resumed["generation"] == 2
    assert resumed["claim_token"] != c1["claim_token"]
    assert resumed["task"]["status"] == "claimed"
    assert resumed["task"]["owner_member_id"] == bob.member_id

    # Pause again and explicitly reopen to open (claim=False)
    w2 = wait_task(
        hub, room, task_id=tid, claim_token=resumed["claim_token"],
        status="waiting_user", generation=2, owner_member_id=bob.member_id,
        reason="Another question", _now=t0 + 100_020,
    )
    assert w2["ok"] is True
    reopened = resume_task(
        hub, room, task_id=tid, claim=False, reason="Reopening to board", _now=t0 + 100_030,
    )
    assert reopened["ok"] is True
    assert reopened["reopened"] is True
    assert reopened["task"]["status"] == "open"
    assert reopened["task"]["ready"] is True
    assert reopened["generation"] == 2


def test_waiting_approval_denied_becomes_rejected_and_expired_stays_paused(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-approval"
    alice = _ident("antigravity", "a1")
    t0 = 1_700_000_000.0

    # Case 1: pending -> denied -> resume_task refuses and transitions to rejected
    req1 = approvals.request_approval(hub, room, alice.member_id, "Push release", "tag v1 only")["approval"]["id"]
    t1_id = create_task(hub, room, title="Release v1", _now=t0)["task"]["id"]
    c1 = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t1_id, _now=t0)
    w1 = wait_task(
        hub, room, task_id=t1_id, claim_token=c1["claim_token"],
        status="waiting_approval", approval_id=req1, generation=1,
        owner_member_id=alice.member_id, reason="Waiting for push approval", _now=t0 + 5,
    )
    assert w1["ok"] is True
    assert w1["task"]["status"] == "waiting_approval"
    assert w1["task"]["approval_id"] == req1
    assert w1["approval_state"] == "pending"

    # Reclaim does not touch waiting_approval
    assert reclaim_expired_tasks(hub, room, _now=t0 + 50_000) == 0
    assert list_tasks(hub, room, _now=t0 + 50_000)[0]["status"] == "waiting_approval"

    # Hook records user denial
    approvals.record_answers_from_hook(hub, "antigravity", "antigravity:s1", f"却下 {req1}")
    # Even when MCP answer writes are blocked (#13), tasks only reads via get_approval
    approvals.block_answer_writes()

    res_denied = resume_task(
        hub, room, task_id=t1_id, owner_member_id=alice.member_id, owner_name=alice.name,
        claim=True, _now=t0 + 50_010,
    )
    assert res_denied["ok"] is False
    assert res_denied["rejected"] is True
    assert res_denied["approval_state"] == "denied"
    assert res_denied["task"]["status"] == "rejected"
    assert res_denied["task"]["completed_at"] is not None

    # Case 2: denied approval is also synced automatically by list_tasks
    approvals._answer_writes_blocked = False
    req2 = approvals.request_approval(hub, room, alice.member_id, "Drop table", "staging only")["approval"]["id"]
    t2_id = create_task(hub, room, title="Drop staging", _now=t0 + 10)["task"]["id"]
    t2_child_id = create_task(hub, room, title="Post-drop check", deps=[t2_id], _now=t0 + 11)["task"]["id"]
    c2 = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t2_id, _now=t0 + 12)
    wait_task(
        hub, room, task_id=t2_id, claim_token=c2["claim_token"],
        status="waiting_approval", approval_id=req2, owner_member_id=alice.member_id, _now=t0 + 13,
    )
    approvals.record_answers_from_hook(hub, "claude-code", "claude-code:s2", f"deny {req2}")
    approvals.block_answer_writes()

    tasks_map = {t["id"]: t for t in list_tasks(hub, room, _now=t0 + 20)}
    assert tasks_map[t2_id]["status"] == "rejected"
    assert tasks_map[t2_child_id]["ready"] is False
    assert tasks_map[t2_child_id]["stopped_deps"] == [{"id": t2_id, "status": "rejected"}]

    # Case 3: already-denied approval passed to wait_task immediately ends as rejected
    t3_id = create_task(hub, room, title="Already denied", _now=t0 + 30)["task"]["id"]
    c3 = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t3_id, _now=t0 + 31)
    w3 = wait_task(
        hub, room, task_id=t3_id, claim_token=c3["claim_token"],
        status="waiting_approval", approval_id=req2, owner_member_id=alice.member_id, _now=t0 + 32,
    )
    assert w3["ok"] is True
    assert w3["approval_state"] == "denied"
    assert w3["task"]["status"] == "rejected"

    # Case 4: expired approval stays in waiting_approval until explicitly resumed/released/canceled
    req4 = approvals.request_approval(hub, room, alice.member_id, "Merge PR", "PR #99")["approval"]["id"]
    with hub._connect() as conn:
        conn.execute("UPDATE approvals SET expires_at = 1.0 WHERE id = ?", (approvals.parse_id(req4),))
    t4_id = create_task(hub, room, title="Merge PR #99", _now=t0 + 40)["task"]["id"]
    c4 = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t4_id, _now=t0 + 41)
    w4 = wait_task(
        hub, room, task_id=t4_id, claim_token=c4["claim_token"],
        status="waiting_approval", approval_id=req4, owner_member_id=alice.member_id, _now=t0 + 42,
    )
    assert w4["ok"] is True
    assert w4["task"]["status"] == "waiting_approval"
    assert w4["approval_state"] == "expired"

    # Listing does not auto-reopen or auto-reject expired approvals
    tasks_after = {t["id"]: t for t in list_tasks(hub, room, _now=t0 + 50)}
    assert tasks_after[t4_id]["status"] == "waiting_approval"

    # Explicit reopen (claim=False) works and warns that approval is not usable
    reopen4 = resume_task(hub, room, task_id=t4_id, claim=False, reason="Approval expired", _now=t0 + 55)
    assert reopen4["ok"] is True
    assert reopen4["reopened"] is True
    assert reopen4["approval_state"] == "expired"
    assert reopen4["approval_usable"] is False
    assert "approval_note" in reopen4
    assert reopen4["task"]["status"] == "open"


def test_non_done_terminal_states_and_stopped_deps(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-term"
    alice = _ident("antigravity", "a1")
    t0 = 1_700_000_000.0

    # Upstream tasks ended in each non-done terminal state
    t_fail = create_task(hub, room, title="Will fail", _now=t0)["task"]["id"]
    t_cancel = create_task(hub, room, title="Will cancel", _now=t0)["task"]["id"]
    t_wait = create_task(hub, room, title="Will pause", _now=t0)["task"]["id"]
    t_esc = create_task(hub, room, title="Will escalate", _now=t0)["task"]["id"]
    child = create_task(
        hub, room, title="Downstream", deps=[t_fail, t_cancel, t_wait, t_esc], _now=t0 + 1
    )["task"]["id"]

    # End claimed task as failed (requires valid claim_token & generation)
    cf = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t_fail, _now=t0 + 2)
    bad_end = end_task(hub, room, task_id=t_fail, status="failed", reason="No token", sender=alice, _now=t0 + 3)
    assert bad_end["ok"] is False
    assert bad_end["stale_claim"] is True

    ok_fail = end_task(
        hub, room, task_id=t_fail, status="failed", reason="Build error",
        claim_token=cf["claim_token"], generation=1, sender=alice, _now=t0 + 4,
    )
    assert ok_fail["ok"] is True
    assert ok_fail["task"]["status"] == "failed"
    assert ok_fail["task"]["status_reason"] == "Build error"
    assert ok_fail["affected_dependent_ids"] == [child]
    assert ok_fail["message"] is not None
    assert "[task failed]" in ok_fail["message"]["body"]

    # End open task as canceled (no token needed)
    ok_cancel = end_task(hub, room, task_id=t_cancel, status="canceled", reason="Duplicate", sender=alice, _now=t0 + 5)
    assert ok_cancel["ok"] is True
    assert ok_cancel["task"]["status"] == "canceled"

    # Pause t_wait (waiting_user is unmet, NOT stopped_deps)
    cw = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t_wait, _now=t0 + 6)
    wait_task(hub, room, task_id=t_wait, claim_token=cw["claim_token"], owner_member_id=alice.member_id, _now=t0 + 7)

    # Pause t_esc then end from waiting_user as escalated (no token needed)
    ce = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=t_esc, _now=t0 + 8)
    wait_task(hub, room, task_id=t_esc, claim_token=ce["claim_token"], owner_member_id=alice.member_id, _now=t0 + 9)
    ok_esc = end_task(hub, room, task_id=t_esc, status="escalated", reason="Handed to user", sender=alice, _now=t0 + 10)
    assert ok_esc["ok"] is True
    assert ok_esc["task"]["status"] == "escalated"

    # Already terminal task cannot be ended again
    again = end_task(hub, room, task_id=t_esc, status="canceled", reason="Too late", _now=t0 + 11)
    assert again["ok"] is False
    assert again["conflict"] is True

    # Downstream task is NOT ready, lists all 4 in unmet_deps, and only the 3 ended ones in stopped_deps
    tasks_map = {t["id"]: t for t in list_tasks(hub, room, _now=t0 + 12)}
    c_row = tasks_map[child]
    assert c_row["ready"] is False
    assert c_row["unmet_deps"] == [t_fail, t_cancel, t_wait, t_esc]
    assert c_row["stopped_deps"] == [
        {"id": t_fail, "status": "failed"},
        {"id": t_cancel, "status": "canceled"},
        {"id": t_esc, "status": "escalated"},
    ]

    # Explicit claim on downstream returns blocked with stopped_deps
    blocked = claim_task(hub, room, owner_member_id=alice.member_id, owner_name=alice.name, task_id=child, _now=t0 + 13)
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert blocked["stopped_deps"] == c_row["stopped_deps"]


def test_schema_migration_adds_phase2a_columns(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "legacy.db")
    room = "room-legacy"
    with hub._connect() as conn:
        conn.execute(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                room TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                deps_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'open',
                owner_member_id TEXT,
                owner_name TEXT,
                claim_token TEXT,
                lease_until REAL,
                version INTEGER NOT NULL DEFAULT 1,
                created_by TEXT NOT NULL DEFAULT '',
                result_summary TEXT NOT NULL DEFAULT '',
                result_files_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO tasks (id, room, title, created_at, updated_at)
            VALUES ('task-old1', ?, 'Legacy task', 100.0, 100.0)
            """,
            (room,),
        )

    listed = list_tasks(hub, room)
    assert len(listed) == 1
    assert listed[0]["generation"] == 0
    assert listed[0]["approval_id"] is None
    assert listed[0]["stopped_deps"] == []

    claimed = claim_task(hub, room, owner_member_id="antigravity:mcp:1", owner_name="agy", task_id="task-old1")
    assert claimed["ok"] is True
    assert claimed["generation"] == 1


def test_server_mcp_task_state_tools(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "mcp.db"
    monkeypatch.setenv("AGENT_BRIDGE_DB", str(db_path))
    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "antigravity")
    mcp = create_server()
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}

    room = "room-mcp-2a"
    created = json.loads(tools["bridge_task_create"](title="MCP task", room=room))
    assert created["ok"] is True
    tid = created["task"]["id"]

    claimed = json.loads(tools["bridge_claim"](task_id=tid, room=room))
    assert claimed["ok"] is True
    assert claimed["generation"] == 1

    paused = json.loads(
        tools["bridge_task_wait"](
            task_id=tid,
            claim_token=claimed["claim_token"],
            status="waiting_user",
            reason="Need confirmation",
            generation=1,
            room=room,
        )
    )
    assert paused["ok"] is True
    assert paused["task"]["status"] == "waiting_user"

    resumed = json.loads(tools["bridge_task_resume"](task_id=tid, claim=True, room=room))
    assert resumed["ok"] is True
    assert resumed["generation"] == 2

    ended = json.loads(
        tools["bridge_task_end"](
            task_id=tid,
            status="escalated",
            reason="Handed to human",
            claim_token=resumed["claim_token"],
            generation=2,
            room=room,
        )
    )
    assert ended["ok"] is True
    assert ended["task"]["status"] == "escalated"

    listed = json.loads(tools["bridge_tasks"](room=room, status="escalated"))
    assert listed["count"] == 1
    assert listed["tasks"][0]["id"] == tid



def test_end_task_without_a_claim_requires_creator_or_public_reason(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-end-authority"
    creator = _ident("codex", "creator")
    peer = _ident("claude-code", "peer")

    opened = create_task(hub, room, title="Open work", created_by=creator.member_id)["task"]["id"]
    paused = create_task(hub, room, title="Paused work", created_by=creator.member_id)["task"]["id"]
    claimed = claim_task(hub, room, task_id=paused, owner_member_id=peer.member_id)
    assert wait_task(
        hub, room, task_id=paused, claim_token=claimed["claim_token"],
        owner_member_id=peer.member_id,
    )["ok"]

    for task_id in (opened, paused):
        denied = end_task(hub, room, task_id=task_id, status="canceled", reason="    ", sender=peer)
        assert denied["forbidden"]
        assert not denied["ok"]
        assert end_task(hub, room, task_id=task_id, status="canceled", reason="No sender")["forbidden"]

    assert end_task(hub, room, task_id=opened, status="canceled", sender=creator)["ok"]
    ended = end_task(hub, room, task_id=paused, status="escalated", reason="Decision is required", sender=peer)
    assert ended["ok"]
    assert ended["task"]["status_reason"] == "Decision is required"
    assert ended["message"]["from_member_id"] == peer.member_id
    assert ended["message"]["to"] == "all"
    assert "Decision is required" in ended["message"]["body"]



def test_end_task_rejects_work_in_another_workflow(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-bidding"
    creator = _ident("codex", "creator")
    task_id = create_task(hub, room, title="Bidding work", created_by=creator.member_id)["task"]["id"]
    # The bid workflow adds this status in a separate integration branch.
    with hub._connect() as conn:
        conn.execute("UPDATE tasks SET status = 'bidding' WHERE id = ?", (task_id,))

    result = end_task(hub, room, task_id=task_id, status="canceled", reason="Withdraw", sender=creator)
    assert not result["ok"]
    assert result["conflict"]
    assert result["status"] == "bidding"
    assert list_tasks(hub, room)[0]["status"] == "bidding"
    assert hub.get_history(room) == []
