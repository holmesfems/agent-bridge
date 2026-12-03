"""Room-scoped proposals with independent drafts and evidence-backed review."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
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
CREATE TABLE IF NOT EXISTS proposal_host_sessions (
    room TEXT NOT NULL,
    member_id TEXT NOT NULL,
    proof TEXT NOT NULL,
    PRIMARY KEY (room, member_id)
);
CREATE INDEX IF NOT EXISTS idx_proposal_host_proof ON proposal_host_sessions(room, proof);
"""
_TERMINAL_STATES = {"decided", "escalated"}
_APPROVAL_NOTICE = "This is an agent decision. User approval is recorded separately in the approval ledger (req-N)."
Proposal = dict[str, Any]
Action = Callable[[Proposal, str | None, float], str | None]


def _view(record: Proposal, member_id: str | None, *, detail: bool) -> Proposal:
    view = {
        key: value
        for key, value in record.items()
        if key not in {"drafts", "reviews", "votes", "reconnect_hashes"}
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


def _finish_vote(record: Proposal) -> None:
    counts = Counter(vote["choice"] for vote in record["votes"].values())
    tally = {option: counts[option] for option in record["choices"]}
    winner = max(tally, key=tally.__getitem__)
    if tally[winner] * 2 > len(record["votes"]):
        _finish(record, "decided", "A majority selected this choice.", choice=winner, tally=tally)
    else:
        _finish(record, "escalated", "Voting ended without a majority.", tally=tally)


def _vote_duration(record: Proposal) -> float:
    # Older records have no configured voting duration. Give them a full window
    # when their voting state is first observed by an upgraded server.
    return record.get("vote_seconds", max(1.0, record["reply_by"] - record["created_at"]))


def _proposal_slots(record: Proposal) -> dict[str, str]:
    slots = dict.fromkeys([record["proposer"], *record["participants"]])
    bindings = record.get("member_bindings", {})
    return {slot: bindings.get(slot, slot) for slot in slots}


def _slot_for_member(record: Proposal, member_id: str) -> str | None:
    return next((slot for slot, active in _proposal_slots(record).items() if active == member_id), None)


def _ready_to_decide(record: Proposal, now: float) -> None:
    # A later review by the same author can mark an earlier objection resolved.
    latest = {
        author: review
        for round_reviews in record["reviews"]
        for author, review in round_reviews.items()
    }
    if any(review["blocking"] for review in latest.values()):
        _finish(record, "escalated", "A blocking objection remains after review.")
    elif record["choices"]:
        record["state"] = "voting"
        record["vote_by"] = now + _vote_duration(record)
    else:
        record["state"] = "awaiting_decision"


def _reveal(record: Proposal, now: float) -> None:
    if not record["drafts"]:
        _finish(record, "escalated", "No draft was submitted by reply-by.")
        return
    record["revealed_at"] = now
    if record["review_rounds"]:
        record["state"] = "reviewing"
        record["reviews"].append({})
    else:
        _ready_to_decide(record, now)


def _advance_review(record: Proposal, now: float) -> None:
    if len(record["reviews"]) < record["review_rounds"]:
        record["reviews"].append({})
    else:
        _ready_to_decide(record, now)


class ProposalBoard:
    def __init__(self, hub: BridgeHub, *, host_session_id: str = "") -> None:
        self.hub = hub
        self.host_session_id = host_session_id.strip()

    def register_host_session(self, room: str, sender: MemberIdentity) -> None:
        # The ID comes from the MCP process environment. The public bridge_join
        # session_id is a routing hint and must never authorize a proposal rebind.
        if not self.host_session_id:
            return
        proof = hashlib.sha256(f"{sender.client}\0{self.host_session_id}".encode()).hexdigest()
        with closing(self.hub._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO proposal_host_sessions (room, member_id, proof) VALUES (?, ?, ?)",
                (room, sender.member_id, proof),
            )

    def _same_host_members(self, room: str, member_id: str) -> set[str]:
        if not self.host_session_id:
            return set()
        with closing(self.hub._connect()) as conn:
            conn.executescript(_SCHEMA)
            rows = conn.execute(
                """SELECT member_id FROM proposal_host_sessions
                   WHERE room = ? AND proof = (
                       SELECT proof FROM proposal_host_sessions WHERE room = ? AND member_id = ?
                   )""",
                (room, room, member_id),
            )
            return {row["member_id"] for row in rows}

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
        vote_seconds: float | None = None,
    ) -> Proposal:
        question = question.strip()
        if not question:
            return {"ok": False, "error": "Question is required."}
        if not participants:
            return {"ok": False, "error": "At least one participant is required."}
        now = time.time()
        if not math.isfinite(reply_by) or reply_by <= now:
            return {"ok": False, "error": "reply_by must be a future Unix timestamp in seconds."}
        if review_rounds < 0:
            return {"ok": False, "error": "review_rounds must be non-negative."}
        duration = reply_by - now if vote_seconds is None else vote_seconds
        if not math.isfinite(duration) or duration <= 0 or not math.isfinite(reply_by + duration):
            return {"ok": False, "error": "vote_seconds must be a finite positive duration."}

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
            "vote_seconds": duration,
            "vote_by": None,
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
                deadline_added = record["state"] == "voting" and record.get("vote_by") is None
                if deadline_added:
                    record["vote_by"] = now + _vote_duration(record)
                if record["state"] == "voting" and now >= record["vote_by"]:
                    _finish_vote(record)

                changed = deadline_added or before_state != record["state"]
                if action is not None:
                    actor = _slot_for_member(record, sender.member_id)
                    error = action(record, actor, now)
                    changed = changed or error is None
                if changed:
                    record["version"] += 1
                    conn.execute(
                        "UPDATE proposals SET record_json = ? WHERE room = ? AND id = ?",
                        (json.dumps(record, ensure_ascii=False), room, row["id"]),
                    )
                if not was_revealed and record["revealed_at"] is not None:
                    notices.append((row["id"], "Drafts revealed"))
                if before_state != record["state"] and record["state"] in _TERMINAL_STATES:
                    notices.append((row["id"], f"Proposal {record['state']}"))
                # Render after the action, since reconnect can replace the active member.
                detail = proposal_id is not None
                viewer = _slot_for_member(record, sender.member_id) if detail else None
                views.append(_view(record, viewer, detail=detail))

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

    def reconnect_token(self, room: str, sender: MemberIdentity, proposal_id: str) -> Proposal:
        token = secrets.token_urlsafe(32)

        def issue(record: Proposal, member_id: str | None, _now: float) -> str | None:
            if member_id is None or record["state"] in _TERMINAL_STATES:
                return "Only an active proposal member may request a reconnect token."
            record.setdefault("reconnect_hashes", {})[member_id] = hashlib.sha256(token.encode()).hexdigest()
            return None

        result = self._access(room, sender, proposal_id, action=issue)
        if result["ok"]:
            result["reconnect_token"] = token
        return result

    def reconnect(
        self, room: str, sender: MemberIdentity, proposal_id: str, token: str | None = None,
    ) -> Proposal:
        digest = hashlib.sha256(token.encode()).hexdigest() if token else None
        same_host = self._same_host_members(room, sender.member_id) if digest is None else set()

        def rebind(record: Proposal, member_id: str | None, now: float) -> str | None:
            if record["state"] in _TERMINAL_STATES:
                return "The proposal has ended."
            if member_id is not None:
                return "Your current member ID is already bound to this proposal."
            history = record.get("rebindings", [])
            if any(event["previous_member_id"] == sender.member_id for event in history):
                return "This member ID has already been replaced in this proposal."

            slots = _proposal_slots(record)
            hashes = record.get("reconnect_hashes", {})
            if digest is not None:
                matches = [slot for slot, stored in hashes.items() if secrets.compare_digest(stored, digest)]
                method = "private_token"
            else:
                matches = [slot for slot, active in slots.items() if active in same_host]
                method = "host_session"
            if len(matches) != 1:
                return "No unique proposal member could be verified. Use your private reconnect token."

            slot = matches[0]
            record.setdefault("member_bindings", {})[slot] = sender.member_id
            record.setdefault("rebindings", []).append({
                "participant_id": slot,
                "previous_member_id": slots[slot],
                "member_id": sender.member_id,
                "method": method,
                "at": now,
            })
            hashes.pop(slot, None)
            return None

        return self._access(room, sender, proposal_id, action=rebind)

    def draft(self, room: str, sender: MemberIdentity, proposal_id: str, body: str) -> Proposal:
        def submit(record: Proposal, member_id: str | None, now: float) -> str | None:
            if member_id not in record["participants"]:
                return "Only listed participants may submit drafts."
            if record["state"] != "collecting_drafts":
                return "Draft submissions have closed."
            if member_id in record["drafts"]:
                return "You already submitted a draft."
            if not body.strip():
                return "Draft text is required."
            record["drafts"][member_id] = body.strip()
            if len(record["drafts"]) == len(record["participants"]):
                _reveal(record, now)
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

        def submit(record: Proposal, member_id: str | None, now: float) -> str | None:
            if member_id not in record["participants"]:
                return "Only listed participants may review."
            if record["state"] != "reviewing" or review_round != len(record["reviews"]):
                return "The requested review round is not open."
            round_reviews = record["reviews"][-1]
            if member_id in round_reviews:
                return "You already reviewed this round."
            if blocking and (not body.strip() or not references):
                return "A blocking objection needs a description and supporting evidence."
            round_reviews[member_id] = {
                "body": body.strip(), "evidence": references, "blocking": blocking,
            }
            if len(round_reviews) == len(record["participants"]):
                _advance_review(record, now)
            return None

        return self._access(room, sender, proposal_id, action=submit)

    def close_review(
        self, room: str, sender: MemberIdentity, proposal_id: str, review_round: int,
    ) -> Proposal:
        def close(record: Proposal, member_id: str | None, now: float) -> str | None:
            if record["proposer"] != member_id:
                return "Only the proposer may close a review round early."
            if record["state"] != "reviewing" or review_round != len(record["reviews"]):
                return "The requested review round is not open."
            _advance_review(record, now)
            return None

        return self._access(room, sender, proposal_id, action=close)

    def vote(
        self, room: str, sender: MemberIdentity, proposal_id: str, choice: str, reason: str,
    ) -> Proposal:
        def submit(record: Proposal, member_id: str | None, now: float) -> str | None:
            if member_id not in record["participants"]:
                return "Only listed participants may vote."
            deadline = record.get("vote_by")
            if deadline is not None and now >= deadline:
                return "The voting deadline has passed."
            if record["state"] != "voting":
                return "Voting is not open."
            if member_id in record["votes"]:
                return "You already voted."
            if choice not in record["choices"] or not reason.strip():
                return "Choose a listed option and explain your vote."
            record["votes"][member_id] = {"choice": choice, "reason": reason.strip()}
            if len(record["votes"]) == len(record["participants"]):
                _finish_vote(record)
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
        def finish(record: Proposal, member_id: str | None, _now: float) -> str | None:
            if record["proposer"] != member_id:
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