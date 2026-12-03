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


def _call_proposal_tool(server, tool_name, **args):
    response = asyncio.run(server.call_tool(tool_name, {"room": ROOM, **args}))
    if hasattr(response, "content"):
        content = response.content
    elif isinstance(response, tuple):
        content = response[0]
    else:
        content = response
    return json.loads(content[0].text)


def test_mcp_tool_path_enforces_private_drafts(board, monkeypatch):
    proposals_board, _ = board
    monkeypatch.setenv("AGENT_BRIDGE_MEMBER_ID", ALICE.member_id)
    alice_server = create_server(proposals_board.hub)
    monkeypatch.setenv("AGENT_BRIDGE_MEMBER_ID", BOB.member_id)
    bob_server = create_server(proposals_board.hub)

    result = _call_proposal_tool(
        alice_server, "bridge_propose", question="Architecture?",
        participants=[ALICE.member_id, BOB.member_id], reply_by=200,
    )
    identifier = result["proposal"]["id"]
    _call_proposal_tool(alice_server, "bridge_draft", proposal_id=identifier, body="Private from Bob")
    assert _call_proposal_tool(bob_server, "bridge_proposal", proposal_id=identifier)["proposal"]["drafts"] == {}
    assert "Private from Bob" not in json.dumps(_call_proposal_tool(bob_server, "bridge_proposals"))
    revealed = _call_proposal_tool(bob_server, "bridge_draft", proposal_id=identifier, body="Bob's draft")
    assert revealed["proposal"]["drafts"][ALICE.member_id] == "Private from Bob"


def test_vote_deadline_counts_only_votes_cast_and_rejects_late_ballot(board):
    proposals_board, clock = board
    created = proposals_board.create(
        ROOM, ALICE, question="Select?", participants=[ALICE.member_id, BOB.member_id],
        reply_by=200, choices=["A", "B"], review_rounds=0, vote_seconds=20,
    )
    identifier = created["proposal"]["id"]
    assert created["proposal"]["vote_by"] is None
    proposals_board.draft(ROOM, ALICE, identifier, "A")
    clock.now = 150
    opened = proposals_board.draft(ROOM, BOB, identifier, "B")["proposal"]
    assert opened["vote_by"] == 170

    clock.now = 169
    assert proposals_board.vote(ROOM, ALICE, identifier, "A", "A fits")["ok"]
    clock.now = 170
    late = proposals_board.vote(ROOM, BOB, identifier, "B", "Late ballot")
    assert not late["ok"]
    final = late["proposal"]
    assert final["state"] == "decided"
    assert final["decision"]["choice"] == "A"
    assert final["decision"]["tally"] == {"A": 1, "B": 0}
    assert BOB.member_id not in final["votes"]
    history = proposals_board.hub.get_history(ROOM)
    assert [m["body"] for m in history].count(f"Proposal decided: {identifier}") == 1


@pytest.mark.parametrize("ballots", [[], [(ALICE, "A"), (BOB, "B")]])
def test_vote_deadline_escalates_when_cast_votes_have_no_majority(board, ballots):
    proposals_board, clock = board
    identifier = start(
        proposals_board, participants=[ALICE.member_id, BOB.member_id, CAROL.member_id],
        choices=["A", "B"], rounds=0,
    )
    for member in (ALICE, BOB, CAROL):
        proposals_board.draft(ROOM, member, identifier, "Initial draft")
    opened = proposals_board.get(ROOM, ALICE, identifier)["proposal"]
    assert opened["vote_by"] == 200  # 100-second draft window starting at vote opening
    for member, choice in ballots:
        proposals_board.vote(ROOM, member, identifier, choice, "Reason")
    clock.now = opened["vote_by"]
    listed = proposals_board.list(ROOM, ALICE)["proposals"][0]
    assert listed["state"] == "escalated"
    assert sum(listed["decision"]["tally"].values()) == len(ballots)


def test_existing_open_vote_gets_full_window_on_first_access_after_upgrade(board):
    proposals_board, clock = board
    identifier = start(proposals_board, choices=["A", "B"], rounds=0)
    proposals_board.draft(ROOM, ALICE, identifier, "A")
    proposals_board.draft(ROOM, BOB, identifier, "B")
    with proposals_board.hub._connect() as conn:
        raw = conn.execute("SELECT record_json FROM proposals WHERE id = ?", (identifier,)).fetchone()
        legacy = json.loads(raw["record_json"])
        legacy.pop("vote_by")
        legacy.pop("vote_seconds")
        conn.execute("UPDATE proposals SET record_json = ? WHERE id = ?", (json.dumps(legacy), identifier))

    clock.now = 1_000
    assert proposals_board.get(ROOM, ALICE, identifier)["proposal"]["vote_by"] == 1_100
    clock.now = 1_005
    assert proposals_board.get(ROOM, ALICE, identifier)["proposal"]["vote_by"] == 1_100


def test_reconnect_token_preserves_slot_without_exposing_or_reusing_token(board):
    proposals_board, _ = board
    identifier = start(proposals_board)
    other = start(proposals_board)
    proposals_board.draft(ROOM, ALICE, identifier, "Alice's private draft")
    result = proposals_board.reconnect_token(ROOM, ALICE, identifier)
    token = result["reconnect_token"]
    assert token not in json.dumps(result["proposal"])
    assert "reconnect_hashes" not in json.dumps(proposals_board.get(ROOM, CAROL, identifier))
    assert not proposals_board.reconnect_token(ROOM, CAROL, identifier)["ok"]
    assert not proposals_board.reconnect(ROOM, CAROL, other, token)["ok"]
    assert not proposals_board.reconnect(ROOM, CAROL, identifier, "invalid")["ok"]
    assert not proposals_board.reconnect(ROOM, BOB, identifier, token)["ok"]  # an existing slot

    new_alice = MemberIdentity("alice-reconnected", ALICE.client, ALICE.name)
    rebound = proposals_board.reconnect(ROOM, new_alice, identifier, token)
    assert rebound["ok"]
    assert rebound["proposal"]["drafts"] == {ALICE.member_id: "Alice's private draft"}
    assert rebound["proposal"]["rebindings"] == [{
        "participant_id": ALICE.member_id,
        "previous_member_id": ALICE.member_id,
        "member_id": new_alice.member_id,
        "method": "private_token",
        "at": 100,
    }]
    assert not proposals_board.reconnect(ROOM, CAROL, identifier, token)["ok"]
    assert not proposals_board.draft(ROOM, new_alice, identifier, "Duplicate")["ok"]
    assert proposals_board.get(ROOM, ALICE, identifier)["proposal"]["drafts"] == {}
    assert not proposals_board.reconnect_token(ROOM, ALICE, identifier)["ok"]
    assert token not in json.dumps(proposals_board.hub.get_history(ROOM))


def test_only_host_environment_session_can_rebind_through_mcp(board, monkeypatch):
    proposals_board, _ = board

    def make_server(member_id, host_session=None):
        monkeypatch.setenv("AGENT_BRIDGE_CLIENT", "codex")
        monkeypatch.setenv("AGENT_BRIDGE_MEMBER_ID", member_id)
        if host_session is None:
            monkeypatch.delenv("AGENT_BRIDGE_SESSION_ID", raising=False)
        else:
            monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", host_session)
        return create_server(proposals_board.hub)

    original = make_server("original-mcp", "private-host-session")
    _call_proposal_tool(original, "bridge_join", name="Reusable handle")
    proposal = _call_proposal_tool(
        original, "bridge_propose", question="Architecture?",
        participants=["original-mcp", BOB.member_id], reply_by=200,
    )["proposal"]
    identifier = proposal["id"]
    with proposals_board.hub._connect() as conn:
        conn.execute("UPDATE members SET status = 'offline' WHERE member_id = ?", ("original-mcp",))

    impostor = make_server("unrelated-mcp")
    impersonated = _call_proposal_tool(impostor, "bridge_join", name="Reusable handle", session_id="private-host-session")
    assert impersonated["me"]["handle"] == "Reusable handle"
    assert not _call_proposal_tool(impostor, "bridge_proposal_reconnect", proposal_id=identifier)["ok"]
    assert not _call_proposal_tool(impostor, "bridge_draft", proposal_id=identifier, body="Unrelated draft")["ok"]

    resumed = make_server("reconnected-mcp", "private-host-session")
    rebound = _call_proposal_tool(resumed, "bridge_proposal_reconnect", proposal_id=identifier)
    assert rebound["ok"]
    assert rebound["proposal"]["rebindings"][0]["method"] == "host_session"
    accepted = _call_proposal_tool(resumed, "bridge_draft", proposal_id=identifier, body="Draft after reconnect")
    assert accepted["proposal"]["drafts"] == {"original-mcp": "Draft after reconnect"}
    assert not _call_proposal_tool(original, "bridge_proposal_reconnect", proposal_id=identifier)["ok"]
