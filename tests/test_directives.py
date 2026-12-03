"""Tests for term-fenced leader directives (Issue #4 Phase 3-B)."""

from __future__ import annotations

from pathlib import Path

from agent_bridge import leader, tasks
from agent_bridge.bids import open_cfp, submit_bid
from agent_bridge.directives import issue
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.tasks import claim_task, complete_task, create_task, list_tasks

T0 = 1_700_000_000.0
ROOM = "room-directives"


def _ident(client: str, suffix: str) -> MemberIdentity:
    return MemberIdentity(member_id=f"{client}:mcp:{suffix}", client=client, name=f"{client}-{suffix}")


def _setup(tmp_path: Path) -> tuple[BridgeHub, MemberIdentity, MemberIdentity, MemberIdentity]:
    hub = BridgeHub(tmp_path / "hub.db")
    alice, bob, carol = _ident("claude-code", "a"), _ident("antigravity", "b"), _ident("codex", "c")
    for m in (alice, bob, carol):
        hub.join_room(ROOM, m)
    return hub, alice, bob, carol


def _become_leader(hub: BridgeHub, who: MemberIdentity, *, now: float, lease: float = 120.0) -> int:
    """Take the room's leader task and return the term.

    Written against the 3-A stub (the leader task is a plain row in ``tasks``); switch to
    3-A's real lead function when the branches meet.
    """
    tasks.ensure_tasks_schema(hub)
    tid = leader.leader_task_id(ROOM)
    with tasks._immediate_tx(hub) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO tasks (id, room, title, created_at, updated_at) VALUES (?, ?, 'leader', ?, ?)",
            (tid, ROOM, now, now),
        )
    res = claim_task(hub, ROOM, owner_member_id=who.member_id, owner_name=who.name,
                     task_id=tid, lease_seconds=lease, _now=now)
    assert res["ok"] is True, res
    return int(res["generation"])


def test_old_leader_is_refused_even_if_nobody_heard_of_the_new_term(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term1 = _become_leader(hub, alice, now=T0, lease=60)

    # Alice's lease lapses; Bob takes over. Carol (the follower) is never told about term 2.
    term2 = _become_leader(hub, bob, now=T0 + 61)
    assert term2 == term1 + 1

    stale = issue(hub, ROOM, sender=alice, action="assign", term=term1,
                  task_id=work, member=carol.member_id, _now=T0 + 62)
    assert stale["ok"] is False
    assert stale["stale_leader"] is True
    assert stale["reason"] == "stale_term"
    assert stale["current_term"] == term2
    assert stale["current_leader_member_id"] == bob.member_id
    # Nothing changed on the board.
    row = next(t for t in list_tasks(hub, ROOM, _now=T0 + 62) if t["id"] == work)
    assert row["assigned_to"] is None

    # Alice guessing the new term does not help: she is not the leader of it.
    guess = issue(hub, ROOM, sender=alice, action="assign", term=term2,
                  task_id=work, member=carol.member_id, _now=T0 + 62)
    assert guess["ok"] is False and guess["reason"] == "not_leader"

    ok = issue(hub, ROOM, sender=bob, action="assign", term=term2,
               task_id=work, member=carol.member_id, _now=T0 + 63)
    assert ok["ok"] is True, ok
    assert ok["task"]["assigned_to"] == carol.member_id
    assert ok["task"]["assigned_term"] == term2


def test_expired_leader_lease_refuses_without_any_successor(tmp_path: Path) -> None:
    hub, alice, _, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0, lease=30)

    res = issue(hub, ROOM, sender=alice, action="assign", term=term,
                task_id=work, member=carol.member_id, _now=T0 + 31)
    assert res["ok"] is False
    assert res["stale_leader"] is True
    assert res["reason"] in {"expired", "no_leader"}


def test_unrelated_claims_do_not_invalidate_the_leader(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    other = create_task(hub, ROOM, title="Other", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0)

    # Someone claims, releases and re-claims an unrelated task, bumping its generation.
    first = claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=other, _now=T0 + 1)
    tasks.release_task(hub, ROOM, task_id=other, claim_token=first["claim_token"],
                       owner_member_id=bob.member_id, _now=T0 + 2)
    again = claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=other, _now=T0 + 3)
    assert again["generation"] > term

    res = issue(hub, ROOM, sender=alice, action="assign", term=term,
                task_id=work, member=carol.member_id, _now=T0 + 4)
    assert res["ok"] is True, res


def test_assign_reserves_the_task_for_one_member(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0, lease=600)
    assert issue(hub, ROOM, sender=alice, action="assign", term=term,
                 task_id=work, member=carol.member_id, _now=T0 + 1)["ok"] is True

    explicit = claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=work, _now=T0 + 2)
    assert explicit["ok"] is False and explicit["forbidden"] is True
    assert explicit["assigned_to"] == carol.member_id
    auto = claim_task(hub, ROOM, owner_member_id=bob.member_id, _now=T0 + 2)
    assert auto["ok"] is False and auto.get("empty") is True

    mine = claim_task(hub, ROOM, owner_member_id=carol.member_id, task_id=work, _now=T0 + 3)
    assert mine["ok"] is True
    assert mine["task"]["assigned_to"] is None  # the reservation is used up by the claim

    # A handle or a unique client name also works as the target.
    other = create_task(hub, ROOM, title="Other", _now=T0)["task"]["id"]
    by_client = issue(hub, ROOM, sender=alice, action="assign", term=term,
                      task_id=other, member="antigravity", _now=T0 + 4)
    assert by_client["ok"] is True and by_client["task"]["assigned_to"] == bob.member_id

    # The effect of a directive outlives the term that issued it.
    assigned_term = by_client["task"]["assigned_term"]
    _become_leader(hub, carol, now=T0 + 700)
    still = next(t for t in list_tasks(hub, ROOM, _now=T0 + 701) if t["id"] == other)
    assert still["assigned_to"] == bob.member_id and still["assigned_term"] == assigned_term


def test_assign_needs_an_open_task_and_a_known_member(tmp_path: Path) -> None:
    hub, alice, bob, _ = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0)
    claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=work, _now=T0 + 1)

    busy = issue(hub, ROOM, sender=alice, action="assign", term=term,
                 task_id=work, member=bob.member_id, _now=T0 + 2)
    assert busy["ok"] is False and busy["conflict"] is True
    ghost = issue(hub, ROOM, sender=alice, action="assign", term=term,
                  task_id=work, member="nobody#9", _now=T0 + 2)
    assert ghost["ok"] is False and ghost["not_found"] is True


def test_revoke_kills_the_old_claim_and_cancel_ends_the_task(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0, lease=600)
    held = claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=work, _now=T0 + 1)

    no_reason = issue(hub, ROOM, sender=alice, action="revoke", term=term, task_id=work, _now=T0 + 2)
    assert no_reason["ok"] is False
    rev = issue(hub, ROOM, sender=alice, action="revoke", term=term, task_id=work,
                reason="Bob is stuck; handing to Carol", _now=T0 + 2)
    assert rev["ok"] is True and rev["task"]["status"] == "open"

    late = complete_task(hub, ROOM, task_id=work, claim_token=held["claim_token"], sender=bob,
                         _now=T0 + 3)
    assert late["ok"] is False
    nxt = claim_task(hub, ROOM, owner_member_id=carol.member_id, task_id=work, _now=T0 + 4)
    assert nxt["generation"] == held["generation"] + 1

    cancel = issue(hub, ROOM, sender=alice, action="cancel", term=term, task_id=work,
                   reason="Out of scope", _now=T0 + 5)
    assert cancel["ok"] is True and cancel["task"]["status"] == "canceled"
    again = issue(hub, ROOM, sender=alice, action="cancel", term=term, task_id=work,
                  reason="twice", _now=T0 + 6)
    assert again["ok"] is False and again["conflict"] is True


def test_non_leaders_and_the_leader_task_itself_are_refused(tmp_path: Path) -> None:
    hub, alice, bob, _ = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]

    nobody = issue(hub, ROOM, sender=bob, action="cancel", term=0, task_id=work,
                   reason="x", _now=T0)
    assert nobody["ok"] is False and nobody["reason"] == "no_leader"

    term = _become_leader(hub, alice, now=T0)
    usurp = issue(hub, ROOM, sender=bob, action="cancel", term=term, task_id=work,
                  reason="x", _now=T0 + 1)
    assert usurp["ok"] is False and usurp["reason"] == "not_leader"

    self_target = issue(hub, ROOM, sender=alice, action="revoke", term=term,
                        task_id=leader.leader_task_id(ROOM), reason="x", _now=T0 + 1)
    assert self_target["ok"] is False and self_target["forbidden"] is True

    bad = issue(hub, ROOM, sender=alice, action="promote", term=term, _now=T0 + 1)
    assert bad["ok"] is False


def test_directive_message_carries_the_term_and_no_token(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    term = _become_leader(hub, alice, now=T0, lease=600)
    held = claim_task(hub, ROOM, owner_member_id=bob.member_id, task_id=work, _now=T0 + 1)
    res = issue(hub, ROOM, sender=alice, action="revoke", term=term, task_id=work,
                reason="rebalancing", _now=T0 + 2)
    msg = res["message"]
    assert msg["kind"] == "directive"
    assert f"[directive term {term}] revoke" in msg["body"]
    assert held["claim_token"] not in msg["body"]


def test_leader_cfp_and_award_are_fenced_and_survive_a_leader_change(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    spare = create_task(hub, ROOM, title="Spare", _now=T0)["task"]["id"]
    term1 = _become_leader(hub, alice, now=T0, lease=60)

    cfp = issue(hub, ROOM, sender=alice, action="cfp", term=term1, task_id=work,
                criteria="SQLite", reply_by_seconds=300, _now=T0 + 1)
    assert cfp["ok"] is True, cfp
    cfp_id = cfp["cfp"]["id"]
    bid = submit_bid(hub, ROOM, cfp_id=cfp_id, bidder=carol, action="propose",
                     rationale="I know WAL", _now=T0 + 2)
    assert bid["ok"] is True, bid

    # Alice's leadership lapses and Bob takes over before the award.
    term2 = _become_leader(hub, bob, now=T0 + 61)
    stale_award = issue(hub, ROOM, sender=alice, action="award", term=term1,
                        cfp_id=cfp_id, bid_id=bid["bid"]["id"], _now=T0 + 62)
    assert stale_award["ok"] is False and stale_award["stale_leader"] is True

    stale_cfp = issue(hub, ROOM, sender=alice, action="cfp", term=term1, task_id=spare, _now=T0 + 62)
    assert stale_cfp["ok"] is False
    assert next(t for t in list_tasks(hub, ROOM, _now=T0 + 62) if t["id"] == spare)["status"] == "open"

    # Bob can award the CFP Alice opened, so it is not orphaned.
    award = issue(hub, ROOM, sender=bob, action="award", term=term2,
                  cfp_id=cfp_id, bid_id=bid["bid"]["id"], _now=T0 + 63)
    assert award["ok"] is True, award
    assert award["task"]["owner_member_id"] == carol.member_id


def test_plain_award_still_requires_the_cfp_manager(tmp_path: Path) -> None:
    hub, alice, bob, carol = _setup(tmp_path)
    work = create_task(hub, ROOM, title="Work", _now=T0)["task"]["id"]
    from agent_bridge.bids import award_bid

    cfp = open_cfp(hub, ROOM, task_id=work, manager=alice, _now=T0)
    bid = submit_bid(hub, ROOM, cfp_id=cfp["cfp"]["id"], bidder=carol, action="propose", rationale="me", _now=T0 + 1)
    # manager_override without a guard proves nothing, so it is ignored.
    res = award_bid(hub, ROOM, cfp_id=cfp["cfp"]["id"], bid_id=bid["bid"]["id"], manager=bob,
                    manager_override=True, _now=T0 + 2)
    assert res["ok"] is False and res["forbidden"] is True
