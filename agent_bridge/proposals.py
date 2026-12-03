"""Room-scoped proposals with independent drafts and evidence-backed review."""

from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import closing
from typing import Any, Callable

from .hub import BridgeHub, MemberIdentity


_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    room TEXT NOT NULL,
    id TEXT NOT NULL,
    created_at REAL NOT NULL,
    record_json TEXT NOT NULL,
    PRIMARY KEY (room, id)
);
CREATE INDEX IF NOT EXISTS idx_proposals_room_created ON proposals(room, created_at, id);
"""
_TERMINAL_STATES = {"decided", "escalated"}
_APPROVAL_NOTICE = "This is an agent decision. User approval is recorded separately in the approval ledger (req-N)."
Proposal = dict[str, Any]
Action = Callable[[Proposal], str | None]


def _view(record: Proposal, member_id: str, *, detail: bool) -> Proposal:
    view = {
        key: value
        for key, value in record.items()
        if key not in {"drafts", "reviews", "votes"}
    }
    view["draft_count"] = len(record["drafts"])
    view["vote_count"] = len(record["votes"])
    if detail:
        revealed = record["revealed_at"] is not None
        view["drafts"] = {
            author: draft for author, draft in record["drafts"].items()
            if revealed or author == member_id
        }
        view["reviews"] = record["reviews"]
        view["votes"] = {
            author: vote for author, vote in record["votes"].items()
            if record["state"] in _TERMINAL_STATES or author == member_id
        }
    return view


def _finish(
    record: Proposal,
    state: str,
    reason: str,
    *,
    choice: str | None = None,
    tally: dict[str, int] | None = None,
    outcome: str | None = None,
) -> None:
    record["state"] = state
    record["decision"] = {
        "choice": choice,
        "outcome": outcome,
        "reason": reason,
        "tally": tally,
        "user_approval": False,
        "notice": _APPROVAL_NOTICE,
    }


def _ready_to_decide(record: Proposal) -> None:
    # A later review by the same author can mark an earlier objection resolved.
    latest = {
        author: review
        for round_reviews in record["reviews"]
        for author, review in round_reviews.items()
    }
    if any(review["blocking"] for review in latest.values()):
        _finish(record, "escalated", "A blocking objection remains after review.")
    else:
        record["state"] = "voting" if record["choices"] else "awaiting_decision"


def _reveal(record: Proposal, now: float) -> None:
    if not record["drafts"]:
        _finish(record, "escalated", "No draft was submitted by reply-by.")
        return
    record["revealed_at"] = now
    if record["review_rounds"]:
        record["state"] = "reviewing"
        record["reviews"].append({})
    else:
        _ready_to_decide(record)


def _advance_review(record: Proposal) -> None:
    if len(record["reviews"]) < record["review_rounds"]:
        record["reviews"].append({})
    else:
        _ready_to_decide(record)


class ProposalBoard:
    def __init__(self, hub: BridgeHub) -> None:
        self.hub = hub

    def create(
        self,
        room: str,
        sender: MemberIdentity,
        *,
        question: str,
        participants: list[str],
        reply_by: float,
        choices: list[str] | None = None,
        review_rounds: int = 1,
    ) -> Proposal:
        question = question.strip()
        if not question:
            return {"ok": False, "error": "Question is required."}
        if not participants:
            return {"ok": False, "error": "At least one participant is required."}
        if not math.isfinite(reply_by) or reply_by <= time.time():
            return {"ok": False, "error": "reply_by must be a future Unix timestamp in seconds."}
        if review_rounds < 0:
            return {"ok": False, "error": "review_rounds must be non-negative."}

        members = []
        for participant in participants:
            member_id = self.hub.resolve_member(room, participant.strip())
            if member_id is None:
                return {"ok": False, "error": f"Unknown member in this room: {participant!r}."}
            if member_id not in members:
                members.append(member_id)

        options = [choice.strip() for choice in (choices or [])]
        if options and (len(options) < 2 or "" in options or len(set(options)) != len(options)):
            return {"ok": False, "error": "Provide at least two distinct non-empty choices or omit choices."}

        now = time.time()
        record = {
            "id": f"proposal-{uuid.uuid4().hex[:12]}",
            "version": 1,
            "room": room,
            "question": question,
            "choices": options,
            "proposer": sender.member_id,
            "participants": members,
            "state": "collecting_drafts",
            "reply_by": reply_by,
            "review_rounds": review_rounds,
            "created_at": now,
            "revealed_at": None,
            "drafts": {},
            "reviews": [],
            "votes": {},
            "decision": None,
        }
        with closing(self.hub._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT INTO proposals (room, id, created_at, record_json) VALUES (?, ?, ?, ?)",
                (room, record["id"], now, json.dumps(record, ensure_ascii=False)),
            )
        return {"ok": True, "proposal": _view(record, sender.member_id, detail=True)}

    def _access(
        self,
        room: str,
        sender: MemberIdentity,
        proposal_id: str | None,
        *,
        action: Action | None = None,
    ) -> Proposal:
        notices = []
        views = []
        error = None
        with closing(self.hub._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            if proposal_id is None:
                rows = conn.execute(
                    "SELECT id, record_json FROM proposals WHERE room = ? ORDER BY created_at, id",
                    (room,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, record_json FROM proposals WHERE room = ? AND id = ?",
                    (room, proposal_id),
                ).fetchall()
                if not rows:
                    return {"ok": False, "error": "Proposal not found in this room."}

            now = time.time()
            for row in rows:
                record = json.loads(row["record_json"])
                before_state = record["state"]
                was_revealed = record["revealed_at"] is not None
                if before_state == "collecting_drafts" and now >= record["reply_by"]:
                    _reveal(record, now)
                advanced_at_deadline = before_state != record["state"]
                if action is not None:
                    error = action(record)
                if advanced_at_deadline or (action is not None and error is None):
                    record["version"] += 1
                    conn.execute(
                        "UPDATE proposals SET record_json = ? WHERE room = ? AND id = ?",
                        (json.dumps(record, ensure_ascii=False), room, row["id"]),
                    )
                if not was_revealed and record["revealed_at"] is not None:
                    notices.append((row["id"], "Drafts revealed"))
                if before_state != record["state"] and record["state"] in _TERMINAL_STATES:
                    notices.append((row["id"], f"Proposal {record['state']}"))
                views.append(_view(record, sender.member_id, detail=proposal_id is not None))

        result = {"ok": error is None}
        if proposal_id is None:
            result.update({"room": room, "count": len(views), "proposals": views})
        else:
            result["proposal"] = views[0]
        if error is not None:
            result["error"] = error
        for identifier, notice in notices:
            try:
                posted = self.hub.send_message(
                    room, sender, to="all", kind="note",
                    body=f"{notice}: {identifier}", expect_reply=False,
                )
                if posted.get("ok"):
                    continue
            except sqlite3.Error:
                pass
            result["notice_warning"] = "The proposal was saved, but a room notification could not be posted."
        return result

    def list(self, room: str, sender: MemberIdentity) -> Proposal:
        return self._access(room, sender, None)

    def get(self, room: str, sender: MemberIdentity, proposal_id: str) -> Proposal:
        return self._access(room, sender, proposal_id)

    def draft(self, room: str, sender: MemberIdentity, proposal_id: str, body: str) -> Proposal:
        def submit(record: Proposal) -> str | None:
            if sender.member_id not in record["participants"]:
                return "Only listed participants may submit drafts."
            if record["state"] != "collecting_drafts":
                return "Draft submissions have closed."
            if sender.member_id in record["drafts"]:
                return "You already submitted a draft."
            if not body.strip():
                return "Draft text is required."
            record["drafts"][sender.member_id] = body.strip()
            if len(record["drafts"]) == len(record["participants"]):
                _reveal(record, time.time())
            return None

        return self._access(room, sender, proposal_id, action=submit)

    def review(
        self,
        room: str,
        sender: MemberIdentity,
        proposal_id: str,
        review_round: int,
        body: str,
        evidence: list[str] | None = None,
        blocking: bool = False,
    ) -> Proposal:
        references = [value.strip() for value in (evidence or []) if value.strip()]

        def submit(record: Proposal) -> str | None:
            if sender.member_id not in record["participants"]:
                return "Only listed participants may review."
            if record["state"] != "reviewing" or review_round != len(record["reviews"]):
                return "The requested review round is not open."
            round_reviews = record["reviews"][-1]
            if sender.member_id in round_reviews:
                return "You already reviewed this round."
            if blocking and (not body.strip() or not references):
                return "A blocking objection needs a description and supporting evidence."
            round_reviews[sender.member_id] = {
                "body": body.strip(), "evidence": references, "blocking": blocking,
            }
            if len(round_reviews) == len(record["participants"]):
                _advance_review(record)
            return None

        return self._access(room, sender, proposal_id, action=submit)

    def close_review(
        self, room: str, sender: MemberIdentity, proposal_id: str, review_round: int,
    ) -> Proposal:
        def close(record: Proposal) -> str | None:
            if record["proposer"] != sender.member_id:
                return "Only the proposer may close a review round early."
            if record["state"] != "reviewing" or review_round != len(record["reviews"]):
                return "The requested review round is not open."
            _advance_review(record)
            return None

        return self._access(room, sender, proposal_id, action=close)

    def vote(
        self, room: str, sender: MemberIdentity, proposal_id: str, choice: str, reason: str,
    ) -> Proposal:
        def submit(record: Proposal) -> str | None:
            if sender.member_id not in record["participants"]:
                return "Only listed participants may vote."
            if record["state"] != "voting":
                return "Voting is not open."
            if sender.member_id in record["votes"]:
                return "You already voted."
            if choice not in record["choices"] or not reason.strip():
                return "Choose a listed option and explain your vote."
            record["votes"][sender.member_id] = {"choice": choice, "reason": reason.strip()}
            if len(record["votes"]) == len(record["participants"]):
                counts = Counter(vote["choice"] for vote in record["votes"].values())
                winner, votes = counts.most_common(1)[0]
                tally = {option: counts[option] for option in record["choices"]}
                if votes * 2 > len(record["votes"]):
                    _finish(record, "decided", "A majority selected this choice.", choice=winner, tally=tally)
                else:
                    _finish(record, "escalated", "Voting ended without a majority.", tally=tally)
            return None

        return self._access(room, sender, proposal_id, action=submit)

    def decide(
        self,
        room: str,
        sender: MemberIdentity,
        proposal_id: str,
        reason: str,
        *,
        escalate: bool = False,
        outcome: str = "",
    ) -> Proposal:
        def finish(record: Proposal) -> str | None:
            if record["proposer"] != sender.member_id:
                return "Only the proposer may record the decision or escalate."
            if not reason.strip():
                return "A decision or escalation reason is required."
            if escalate and record["state"] in {"reviewing", "voting", "awaiting_decision"}:
                _finish(record, "escalated", reason.strip())
            elif not escalate and record["state"] == "awaiting_decision":
                if not outcome.strip():
                    return "A free-form decision needs an outcome."
                _finish(record, "decided", reason.strip(), outcome=outcome.strip())
            else:
                return "The proposal is not in a state that permits this decision."
            return None

        return self._access(room, sender, proposal_id, action=finish)