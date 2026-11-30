"""Tests for the decentralized SQLite task board (Issue #4 Phase 1)."""

from __future__ import annotations

import threading
from pathlib import Path

from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.tasks import (
    DEFAULT_LEASE_SECONDS,
    MAX_LEASE_SECONDS,
    claim_task,
    complete_task,
    create_task,
    heartbeat_member_tasks,
    list_tasks,
    reclaim_expired_tasks,
    release_task,
    renew_task,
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
