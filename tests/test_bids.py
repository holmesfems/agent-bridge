"""Tests for time-bounded Contract Net task bidding (Issue #4 Phase 2b)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from agent_bridge.bids import (
    award_bid,
    list_cfps,
    open_cfp,
    submit_bid,
)
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.server import create_server
from agent_bridge.tasks import (
    claim_task,
    complete_task,
    create_task,
    list_tasks,
)


def _ident(client: str, suffix: str) -> MemberIdentity:
    return MemberIdentity(member_id=f"{client}:mcp:{suffix}", client=client, name=f"{client}-{suffix}")


def test_bidding_blocks_regular_claim_and_rejects_late_bids(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-bid-guard"
    manager = _ident("claude-code", "m1")
    bob = _ident("antigravity", "b1")
    carol = _ident("codex", "c1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Tricky refactor", _now=t0)["task"]["id"]

    # Open CFP with 60s reply-by and separate 900s work lease
    cfp_res = open_cfp(
        hub, room, task_id=tid, manager=manager,
        criteria="Familiar with SQLite WAL",
        reply_by_seconds=60, lease_seconds=900, on_no_bids="open", _now=t0,
    )
    assert cfp_res["ok"] is True
    cfp_id = cfp_res["cfp"]["id"]
    assert cfp_res["task"]["status"] == "bidding"
    assert cfp_res["task"]["ready"] is False
    assert cfp_res["cfp"]["reply_by"] == t0 + 60
    assert cfp_res["cfp"]["lease_seconds"] == 900.0

    # Regular claim (both explicit and auto) is blocked while bidding
    explicit = claim_task(hub, room, owner_member_id=bob.member_id, owner_name=bob.name, task_id=tid, _now=t0 + 5)
    assert explicit["ok"] is False
    assert explicit["conflict"] is True
    assert explicit["status"] == "bidding"

    auto = claim_task(hub, room, owner_member_id=bob.member_id, owner_name=bob.name, _now=t0 + 5)
    assert auto["ok"] is False
    assert auto["empty"] is True

    # In-deadline proposal succeeds (including exact boundary now == reply_by)
    b1 = submit_bid(
        hub, room, cfp_id=cfp_id, bidder=bob, action="propose",
        rationale="Wrote tasks.py WAL transactions", estimate="10 min", _now=t0 + 60,
    )
    assert b1["ok"] is True
    assert b1["bid"]["status"] == "proposed"

    # Duplicate bid from same bidder is rejected
    dup = submit_bid(
        hub, room, cfp_id=cfp_id, bidder=bob, action="propose",
        rationale="Second try", _now=t0 + 60,
    )
    assert dup["ok"] is False
    assert dup["conflict"] is True

    # Late bid after reply_by is rejected
    late = submit_bid(
        hub, room, cfp_id=cfp_id, bidder=carol, action="propose",
        rationale="Too late", estimate="5 min", _now=t0 + 60.1,
    )
    assert late["ok"] is False
    assert late["deadline_passed"] is True

    # Manager can still award the in-deadline proposal after reply_by, with independent lease
    aw = award_bid(
        hub, room, cfp_id=cfp_id, bid_id=b1["bid"]["id"], manager=manager,
        reason="Best fit", _now=t0 + 70,
    )
    assert aw["ok"] is True
    assert aw["generation"] == 1
    assert aw["lease_until"] == t0 + 70 + 900.0
    assert aw["task"]["status"] == "claimed"
    assert aw["task"]["owner_member_id"] == bob.member_id


def test_award_only_once_concurrent_and_private_claim_token(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-bid-award"
    manager = _ident("claude-code", "m1")
    bob = _ident("antigravity", "b1")
    carol = _ident("codex", "c1")
    dave = _ident("antigravity", "d1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Specialized review", _now=t0)["task"]["id"]
    cfp_id = open_cfp(
        hub, room, task_id=tid, manager=manager,
        reply_by_seconds=120, lease_seconds=600, _now=t0,
    )["cfp"]["id"]

    bid_bob = submit_bid(hub, room, cfp_id=cfp_id, bidder=bob, action="propose", rationale="Bob fits", _now=t0 + 5)["bid"]["id"]
    bid_carol = submit_bid(hub, room, cfp_id=cfp_id, bidder=carol, action="propose", rationale="Carol fits", _now=t0 + 6)["bid"]["id"]
    bid_dave = submit_bid(hub, room, cfp_id=cfp_id, bidder=dave, action="refuse", rationale="Busy", _now=t0 + 7)["bid"]["id"]

    # Non-manager cannot award
    forbid = award_bid(hub, room, cfp_id=cfp_id, bid_id=bid_bob, manager=bob, _now=t0 + 10)
    assert forbid["ok"] is False
    assert forbid["forbidden"] is True

    # Cannot award a 'refuse' bid
    refuse_aw = award_bid(hub, room, cfp_id=cfp_id, bid_id=bid_dave, manager=manager, _now=t0 + 10)
    assert refuse_aw["ok"] is False
    assert refuse_aw["conflict"] is True

    # Race 6 threads attempting to award bid_bob and bid_carol concurrently -> strictly 1 succeeds
    targets = [bid_bob, bid_carol, bid_bob, bid_carol, bid_bob, bid_carol]
    barrier = threading.Barrier(len(targets))
    results: list[dict] = []
    lock = threading.Lock()

    def racer(target_bid: str) -> None:
        barrier.wait()
        res = award_bid(hub, room, cfp_id=cfp_id, bid_id=target_bid, manager=manager, _now=t0 + 20)
        with lock:
            results.append(res)

    threads = [threading.Thread(target=racer, args=(tb,)) for tb in targets]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10.0)

    winners = [r for r in results if r.get("ok")]
    assert len(winners) == 1
    assert len(results) == 6
    win_res = winners[0]
    winner_id = win_res["awarded_to_member_id"]
    winner_ident = bob if winner_id == bob.member_id else carol
    loser_ident = carol if winner_id == bob.member_id else bob

    # Manager (not the winner) and public broadcast must NOT receive claim_token
    assert "claim_token" not in win_res
    assert win_res["message"] is not None
    assert "ct-" not in win_res["message"]["body"]

    # Winner receives claim_token via list_cfps (my_claim) and via direct inbox message
    winner_view = list_cfps(hub, room, cfp_id=cfp_id, viewer_member_id=winner_ident.member_id, _now=t0 + 21)
    assert len(winner_view) == 1
    my_claim = winner_view[0]["my_claim"]
    assert my_claim is not None
    assert my_claim["claim_token"].startswith("ct-")
    assert my_claim["generation"] == 1
    token = my_claim["claim_token"]

    winner_inbox = hub.get_inbox(
        room, client=winner_ident.client, name=winner_ident.name,
        member_id=winner_ident.member_id, unread_only=False, mark_read=False,
    )
    # The winner is told to fetch the token; the token itself is never put in a message,
    # because bridge_history shows every message in the room, direct ones included.
    assert any("bridge_bids" in m["body"] for m in winner_inbox)
    assert all(token not in m["body"] for m in hub.get_history(room, limit=200))

    # Loser and non-winner manager NEVER see claim_token in list_cfps or inbox
    loser_view = list_cfps(hub, room, cfp_id=cfp_id, viewer_member_id=loser_ident.member_id, _now=t0 + 21)
    assert loser_view[0]["my_claim"] is None
    assert token not in json.dumps(loser_view)

    mgr_view = list_cfps(hub, room, cfp_id=cfp_id, viewer_member_id=manager.member_id, _now=t0 + 21)
    assert mgr_view[0]["my_claim"] is None
    assert token not in json.dumps(mgr_view)

    loser_inbox = hub.get_inbox(
        room, client=loser_ident.client, name=loser_ident.name,
        member_id=loser_ident.member_id, unread_only=False, mark_read=False,
    )
    assert all(token not in m["body"] for m in loser_inbox)

    # Losing bid is marked rejected; winner can complete the task using the received claim_token & generation
    bid_statuses = {b["bidder_member_id"]: b["status"] for b in winner_view[0]["bids"]}
    assert bid_statuses[winner_ident.member_id] == "accepted"
    assert bid_statuses[loser_ident.member_id] == "rejected"
    assert bid_statuses[dave.member_id] == "refused"

    done = complete_task(
        hub, room, task_id=tid, claim_token=token, generation=1,
        sender=winner_ident, summary="Done by awarded winner", _now=t0 + 30,
    )
    assert done["ok"] is True
    assert done["task"]["status"] == "done"


def test_self_award_returns_claim_token_to_manager(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-self-award"
    alice = _ident("antigravity", "a1")
    t0 = 1_700_000_000.0

    tid = create_task(hub, room, title="Self bid", _now=t0)["task"]["id"]
    cfp_id = open_cfp(hub, room, task_id=tid, manager=alice, reply_by_seconds=60, _now=t0)["cfp"]["id"]
    bid_id = submit_bid(hub, room, cfp_id=cfp_id, bidder=alice, action="propose", rationale="Can take it", _now=t0 + 5)["bid"]["id"]
    aw = award_bid(hub, room, cfp_id=cfp_id, bid_id=bid_id, manager=alice, _now=t0 + 10)
    assert aw["ok"] is True
    assert aw["claim_token"].startswith("ct-")
    assert aw["generation"] == 1


def test_no_bids_deadline_reopens_or_escalates_as_configured(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room-no-bids"
    manager = _ident("claude-code", "m1")
    bob = _ident("codex", "b1")
    t0 = 1_700_000_000.0

    # Case 1: on_no_bids='open' (even if someone explicitly refused, 0 proposals -> reopens)
    t_open = create_task(hub, room, title="Reopen on no bids", _now=t0)["task"]["id"]
    cfp_open = open_cfp(
        hub, room, task_id=t_open, manager=manager,
        reply_by_seconds=30, on_no_bids="open", _now=t0,
    )["cfp"]["id"]
    submit_bid(hub, room, cfp_id=cfp_open, bidder=bob, action="refuse", rationale="No bandwidth", _now=t0 + 5)

    # Before deadline, still bidding
    assert list_tasks(hub, room, _now=t0 + 30)[0]["status"] == "bidding"

    # After deadline, claim_task auto-closes empty CFP -> task reopens and is claimed immediately
    claimed = claim_task(hub, room, owner_member_id=bob.member_id, owner_name=bob.name, task_id=t_open, _now=t0 + 31)
    assert claimed["ok"] is True
    assert claimed["task"]["status"] == "claimed"
    assert list_cfps(hub, room, cfp_id=cfp_open, _now=t0 + 31)[0]["status"] == "expired"

    # Case 2: on_no_bids='escalated' -> task escalates and blocks downstream with stopped_deps
    t_esc = create_task(hub, room, title="Escalate on no bids", _now=t0 + 40)["task"]["id"]
    t_child = create_task(hub, room, title="Needs escalated parent", deps=[t_esc], _now=t0 + 41)["task"]["id"]
    cfp_esc = open_cfp(
        hub, room, task_id=t_esc, manager=manager,
        reply_by_seconds=30, on_no_bids="escalated", _now=t0 + 42,
    )["cfp"]["id"]

    tasks_after = {t["id"]: t for t in list_tasks(hub, room, _now=t0 + 73)}
    assert tasks_after[t_esc]["status"] == "escalated"
    assert tasks_after[t_esc]["completed_at"] is not None
    assert tasks_after[t_child]["ready"] is False
    assert tasks_after[t_child]["stopped_deps"] == [{"id": t_esc, "status": "escalated"}]
    assert list_cfps(hub, room, cfp_id=cfp_esc, _now=t0 + 73)[0]["status"] == "expired"


def test_server_mcp_contract_net_tools_end_to_end(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "mcp-bids.db"
    monkeypatch.setenv("AGENT_BRIDGE_DB", str(db_path))

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "claude-code")
    mgr_mcp = create_server()
    mgr_tools = {t.name: t.fn for t in mgr_mcp._tool_manager.list_tools()}

    monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "antigravity")
    bidder_mcp = create_server()
    bidder_tools = {t.name: t.fn for t in bidder_mcp._tool_manager.list_tools()}

    room = "room-mcp-bids"
    profile = json.loads(bidder_tools["bridge_join"](room=room, skills=[" Python ", "", "Python"]))
    assert profile["me"]["skills"] == ["Python"]
    assert json.loads(bidder_tools["bridge_join"](room=room))["me"]["skills"] == ["Python"]
    members = json.loads(mgr_tools["bridge_who"](room=room))["members"]
    assert next(m for m in members if m["member_id"] == profile["me"]["member_id"])["skills"] == ["Python"]
    tid = json.loads(mgr_tools["bridge_task_create"](title="MCP bid task", room=room))["task"]["id"]

    cfp_res = json.loads(
        mgr_tools["bridge_cfp"](
            task_id=tid, criteria="Needs MCP tool expertise", desired_skills=[" MCP ", "MCP"],
            reply_by_seconds=120, lease_seconds=600, on_no_bids="escalated", room=room,
        )
    )
    assert cfp_res["ok"] is True
    cfp_id = cfp_res["cfp"]["id"]

    assert cfp_res["cfp"]["desired_skills"] == ["MCP"]
    assert "Desired skills: MCP" in cfp_res["message"]["body"]

    # Bidder cannot regular-claim while bidding
    blocked_claim = json.loads(bidder_tools["bridge_claim"](task_id=tid, room=room))
    assert blocked_claim["ok"] is False
    assert blocked_claim["status"] == "bidding"

    # Bidder submits proposal
    bid_res = json.loads(
        bidder_tools["bridge_bid"](
            cfp_id=cfp_id, action="propose",
            rationale="Implemented Phase 2a tasks", estimate="5 min", room=room,
        )
    )
    assert bid_res["ok"] is True
    bid_id = bid_res["bid"]["id"]

    # Manager awards bid; manager does NOT receive claim_token
    award_res = json.loads(mgr_tools["bridge_award"](cfp_id=cfp_id, bid_id=bid_id, reason="Great fit", room=room))
    assert award_res["ok"] is True
    assert "claim_token" not in award_res
    assert award_res["generation"] == 1

    # Winning bidder reads private claim_token via bridge_bids and completes task
    bidder_cfps = json.loads(bidder_tools["bridge_bids"](cfp_id=cfp_id, room=room))
    assert bidder_cfps["cfps"][0]["desired_skills"] == ["MCP"]
    assert bidder_cfps["count"] == 1
    my_claim = bidder_cfps["cfps"][0]["my_claim"]
    assert my_claim is not None
    assert my_claim["claim_token"].startswith("ct-")

    done = json.loads(
        bidder_tools["bridge_complete"](
            task_id=tid, claim_token=my_claim["claim_token"],
            generation=my_claim["generation"], summary="Completed via CFP", room=room,
        )
    )
    assert done["ok"] is True
    assert done["task"]["status"] == "done"

    assert json.loads(bidder_tools["bridge_join"](room=room, skills=[]))["me"]["skills"] == []
