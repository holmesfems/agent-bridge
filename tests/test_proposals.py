from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_bridge import proposals
from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.server import create_server


ROOM = "research"
ALICE = MemberIdentity("alice", "codex", "Alice")
BOB = MemberIdentity("bob", "claude-code", "Bob")
CAROL = MemberIdentity("carol", "antigravity", "Carol")


@pytest.fixture
def board(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(proposals, "time", SimpleNamespace(time=lambda: clock.now))
    hub = BridgeHub(db_path=tmp_path / "hub.db")
    for member in (ALICE, BOB, CAROL):
        hub.join_room(ROOM, member)
    return proposals.ProposalBoard(hub), clock


def start(board, *, participants=None, choices=None, rounds=1):
    result = board.create(
        ROOM, ALICE, question="Which design?", participants=participants or [ALICE.member_id, BOB.member_id],
        reply_by=200, choices=choices, review_rounds=rounds,
    )
    return result["proposal"]["id"]


def test_initial_drafts_are_private_until_every_participant_submits(board):
    proposals_board, _ = board
    identifier = start(proposals_board, participants=[BOB.member_id, CAROL.member_id])

    saved = proposals_board.draft(ROOM, BOB, identifier, "Bob's private draft")
    assert saved["ok"]
    assert saved["proposal"]["drafts"] == {BOB.member_id: "Bob's private draft"}
    assert proposals_board.get(ROOM, ALICE, identifier)["proposal"]["drafts"] == {}
    assert proposals_board.get(ROOM, CAROL, identifier)["proposal"]["drafts"] == {}
    assert "private draft" not in json.dumps(proposals_board.list(ROOM, ALICE))
    assert "private draft" not in json.dumps(proposals_board.draft(ROOM, ALICE, identifier, "Invalid"))
    assert proposals_board.get("other", ALICE, identifier)["ok"] is False

    revealed = proposals_board.draft(ROOM, CAROL, identifier, "Carol's draft")["proposal"]
    assert revealed["state"] == "reviewing"
    assert revealed["drafts"] == {BOB.member_id: "Bob's private draft", CAROL.member_id: "Carol's draft"}
    assert revealed["version"] == 3
    assert proposals_board.get(ROOM, ALICE, identifier)["proposal"]["drafts"] == revealed["drafts"]
    history = proposals_board.hub.get_history(ROOM)
    assert [m["body"] for m in history] == [f"Drafts revealed: {identifier}"]
    assert not history[0]["expect_reply"]


def test_deadline_reveals_partial_drafts_and_escalates_without_any_drafts(board):
    proposals_board, clock = board
    partial = start(proposals_board)
    empty = start(proposals_board)
    proposals_board.draft(ROOM, ALICE, partial, "Only draft")
    clock.now = 200

    items = {item["id"]: item for item in proposals_board.list(ROOM, BOB)["proposals"]}
    assert items[partial]["state"] == "reviewing"
    assert items[empty]["state"] == "escalated"
    assert proposals_board.get(ROOM, BOB, partial)["proposal"]["drafts"] == {ALICE.member_id: "Only draft"}
    assert not proposals_board.draft(ROOM, BOB, partial, "Late draft")["ok"]
    history = proposals_board.hub.get_history(ROOM)
    assert {m["body"] for m in history} == {f"Drafts revealed: {partial}", f"Proposal escalated: {empty}"}


def test_concurrent_drafts_update_one_record_and_reveal_once(board):
    proposals_board, _ = board
    identifier = start(proposals_board)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(proposals_board.draft, ROOM, participant, identifier, participant.name)
            for participant in (ALICE, BOB)
        ]
        states = {future.result()["proposal"]["state"] for future in results}

    assert states == {"collecting_drafts", "reviewing"}
    proposal = proposals_board.get(ROOM, CAROL, identifier)["proposal"]
    assert set(proposal["drafts"]) == {ALICE.member_id, BOB.member_id}
    assert len(proposals_board.hub.get_history(ROOM)) == 1


def test_unresolved_evidence_escalates_and_extra_reviews_are_refused(board):
    proposals_board, _ = board
    identifier = start(proposals_board, choices=["A", "B"])
    proposals_board.draft(ROOM, ALICE, identifier, "Choose A")
    proposals_board.draft(ROOM, BOB, identifier, "Choose B")

    assert not proposals_board.review(ROOM, BOB, identifier, 1, "Risk", blocking=True)["ok"]
    assert not proposals_board.review(ROOM, BOB, identifier, 2, "Future review")["ok"]
    assert proposals_board.review(ROOM, BOB, identifier, 1, "Test fails for A", ["tests/test_example.py"], True)["ok"]
    assert not proposals_board.review(ROOM, BOB, identifier, 1, "Duplicate")["ok"]
    result = proposals_board.review(ROOM, ALICE, identifier, 1, "")["proposal"]
    assert result["state"] == "escalated"
    assert result["decision"]["choice"] is None
    assert result["decision"]["user_approval"] is False
    assert result["reviews"][0][BOB.member_id]["evidence"] == ["tests/test_example.py"]
    assert not proposals_board.vote(ROOM, ALICE, identifier, "A", "My reason")["ok"]
    assert not proposals_board.review(ROOM, ALICE, identifier, 2, "Late review")["ok"]


def test_two_rounds_can_resolve_an_objection_and_minority_votes_are_kept(board):
    proposals_board, _ = board
    identifier = start(
        proposals_board, participants=[ALICE.member_id, BOB.member_id, CAROL.member_id],
        choices=["A", "B"], rounds=2,
    )
    for member in (ALICE, BOB, CAROL):
        proposals_board.draft(ROOM, member, identifier, f"{member.name}'s draft")

    proposals_board.review(ROOM, BOB, identifier, 1, "Missing test", ["test log"], True)
    assert not proposals_board.close_review(ROOM, CAROL, identifier, 1)["ok"]
    assert proposals_board.close_review(ROOM, ALICE, identifier, 1)["ok"]
    assert not proposals_board.review(ROOM, CAROL, identifier, 1, "Late first review")["ok"]
    proposals_board.review(ROOM, BOB, identifier, 2, "Fixed", ["passing test log"])
    proposals_board.close_review(ROOM, ALICE, identifier, 2)

    proposals_board.vote(ROOM, ALICE, identifier, "A", "Better fit")
    assert proposals_board.get(ROOM, BOB, identifier)["proposal"]["votes"] == {}
    proposals_board.vote(ROOM, BOB, identifier, "B", "Simpler implementation")
    result = proposals_board.vote(ROOM, CAROL, identifier, "A", "Better tested")["proposal"]
    assert result["state"] == "decided"
    assert result["decision"]["choice"] == "A"
    assert result["decision"]["tally"] == {"A": 2, "B": 1}
    assert result["votes"][BOB.member_id]["reason"] == "Simpler implementation"
    assert result["reviews"][0][BOB.member_id]["blocking"] is True
    assert result["reviews"][1][BOB.member_id]["blocking"] is False


def test_no_review_rounds_allows_a_free_form_decision_or_escalates_a_tie(board):
    proposals_board, _ = board
    free_form = start(proposals_board, rounds=0)
    vote = start(proposals_board, choices=["A", "B"], rounds=0)

    for identifier in (free_form, vote):
        proposals_board.draft(ROOM, ALICE, identifier, "A")
        proposals_board.draft(ROOM, BOB, identifier, "B")

    assert not proposals_board.review(ROOM, ALICE, free_form, 1, "")["ok"]
    assert not proposals_board.decide(ROOM, BOB, free_form, "Pick B")["ok"]
    assert not proposals_board.decide(ROOM, ALICE, free_form, "Because it is tested.")["ok"]
    result = proposals_board.decide(ROOM, ALICE, free_form, "Because it is tested.", outcome="Pick A")["proposal"]
    assert result["state"] == "decided"
    assert result["decision"]["reason"] == "Because it is tested."
    assert result["decision"]["outcome"] == "Pick A"

    proposals_board.vote(ROOM, ALICE, vote, "A", "My reason")
    tied = proposals_board.vote(ROOM, BOB, vote, "B", "Another reason")["proposal"]
    assert tied["state"] == "escalated"
    assert tied["decision"]["tally"] == {"A": 1, "B": 1}


def test_mcp_tool_path_enforces_private_drafts(board, monkeypatch):
    proposals_board, _ = board
    monkeypatch.setenv("AGENT_BRIDGE_MEMBER_ID", ALICE.member_id)
    alice_server = create_server(proposals_board.hub)
    monkeypatch.setenv("AGENT_BRIDGE_MEMBER_ID", BOB.member_id)
    bob_server = create_server(proposals_board.hub)

    def call(server, name, **args):
        response = asyncio.run(server.call_tool(name, {"room": ROOM, **args}))
        if hasattr(response, "content"):
            content = response.content
        elif isinstance(response, tuple):
            content = response[0]
        else:
            content = response
        return json.loads(content[0].text)

    result = call(
        alice_server, "bridge_propose", question="Architecture?",
        participants=[ALICE.member_id, BOB.member_id], reply_by=200,
    )
    identifier = result["proposal"]["id"]
    call(alice_server, "bridge_draft", proposal_id=identifier, body="Private from Bob")
    assert call(bob_server, "bridge_proposal", proposal_id=identifier)["proposal"]["drafts"] == {}
    assert "Private from Bob" not in json.dumps(call(bob_server, "bridge_proposals"))
    revealed = call(bob_server, "bridge_draft", proposal_id=identifier, body="Bob's draft")
    assert revealed["proposal"]["drafts"][ALICE.member_id] == "Private from Bob"