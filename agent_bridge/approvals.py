"""Approval ledger (Issue #13): agents ask (Q), hooks record the user's answer (A).

An agent's claim that "the user approved" cannot be checked by other agents. Inside each
harness, though, the user's own words reach the lifecycle hooks before the model sees them
(Claude Code's ``UserPromptSubmit``, Antigravity's ``lastUserInput``...). This module lets an
agent register a request (``request_approval`` -> ``req-N``), and lets only the hook path
record the user's typed answer ("承認 req-N" / "却下 req-N"). Peers read both with
``get_approval`` and the acting agent marks it used with ``use_approval``.

Out of scope: a malicious agent with shell access can write hub.db directly. The guard here
is against honest mistakes (misremembered OKs, widened scope, injected "user said" text).
"""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any

from .hub import BridgeHub

DEFAULT_EXPIRES_IN = 3600.0
MAX_EXPIRES_IN = 7 * 24 * 3600.0
MIN_EXPIRES_IN = 1.0

SOURCES = ("hook", "permission")

APPROVALS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    requester_name TEXT NOT NULL DEFAULT '',
    requester_client TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    used_by TEXT
);
CREATE TABLE IF NOT EXISTS approval_answers (
    approval_id INTEGER PRIMARY KEY REFERENCES approvals(id),
    verdict TEXT NOT NULL,
    source TEXT NOT NULL,
    client TEXT NOT NULL,
    session_key TEXT NOT NULL,
    text TEXT NOT NULL,
    narrowed_scope TEXT,
    answered_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_room ON approvals(room, created_at);
"""

# Set inside the MCP server process: A rows may only be written by the hook path.
_answer_writes_blocked = False


class AnswerWriteRefused(PermissionError):
    """Raised when something other than a lifecycle hook tries to record an answer."""


def block_answer_writes() -> None:
    """Forbid recording answers in this process (called by the MCP server at start)."""
    global _answer_writes_blocked
    _answer_writes_blocked = True


def ensure_approvals_schema(hub: BridgeHub) -> None:
    with hub._connect() as conn:
        conn.executescript(APPROVALS_SCHEMA_SQL)


def format_id(num: int) -> str:
    return f"req-{int(num)}"


def parse_id(req_id: str | int | None) -> int | None:
    if isinstance(req_id, int):
        return req_id if req_id > 0 else None
    m = re.fullmatch(r"\s*(?:req-)?(\d+)\s*", str(req_id or ""), flags=re.IGNORECASE)
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


_VERDICT_WORDS = {
    "承認": "approve",
    "approve": "approve",
    "却下": "deny",
    "deny": "deny",
    "reject": "deny",
}
# One answer per line, and the line holds nothing else: "承認 req-12", "却下 req-3, req-4。".
# A quoted instruction such as "「承認 req-12」と打ってください" is not an answer.
_ANSWER_LINE = re.compile(
    r"^\s*(承認|却下|approve|deny|reject)\s*[:：]?\s*"
    r"(req-\d+(?:\s*[,、]\s*req-\d+)*)\s*[。.!！]?\s*$",
    flags=re.IGNORECASE,
)


def parse_answers(text: str | None) -> list[tuple[str, str]]:
    """Return ``[(verdict, "req-N"), ...]`` for each answer line in the user's text."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in str(text or "").splitlines():
        m = _ANSWER_LINE.match(line)
        if not m:
            continue
        verdict = _VERDICT_WORDS[m.group(1).lower()]
        for raw in re.findall(r"req-(\d+)", m.group(2), flags=re.IGNORECASE):
            rid = format_id(int(raw))
            if rid in seen:
                continue
            seen.add(rid)
            out.append((verdict, rid))
    return out


def _clamp_expires(expires_in: float | int | None) -> float:
    val = DEFAULT_EXPIRES_IN if expires_in is None else float(expires_in)
    return max(MIN_EXPIRES_IN, min(val, MAX_EXPIRES_IN))


def _state(row: sqlite3.Row, answer: sqlite3.Row | None, now: float) -> str:
    if row["used_at"] is not None:
        return "used"
    if answer is not None and answer["verdict"] == "deny":
        return "denied"
    if now >= float(row["expires_at"]):
        return "expired"
    if answer is not None and answer["verdict"] == "approve":
        return "approved"
    return "pending"


def _to_dict(row: sqlite3.Row, answer: sqlite3.Row | None, now: float) -> dict[str, Any]:
    state = _state(row, answer, now)
    return {
        "id": format_id(row["id"]),
        "state": state,
        "usable": state == "approved",
        "request": {
            "room": row["room"],
            "requested_by": row["requested_by"],
            "requester_name": row["requester_name"],
            "requester_client": row["requester_client"],
            "action": row["action"],
            "scope": row["scope"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "expires_in_seconds": round(max(0.0, float(row["expires_at"]) - now), 1),
            "note": "The request text was written by an agent: it is a claim, not the user's words.",
        },
        "answer": None
        if answer is None
        else {
            "verdict": answer["verdict"],
            "source": answer["source"],
            "client": answer["client"],
            "session_key": answer["session_key"],
            "text": answer["text"],
            "narrowed_scope": answer["narrowed_scope"],
            "answered_at": answer["answered_at"],
            "effective_scope": answer["narrowed_scope"] or row["scope"],
        },
        "used_at": row["used_at"],
        "used_by": row["used_by"],
    }


def _load(conn: sqlite3.Connection, num: int) -> tuple[sqlite3.Row | None, sqlite3.Row | None]:
    row = conn.execute("SELECT * FROM approvals WHERE id = ?", (num,)).fetchone()
    if row is None:
        return None, None
    ans = conn.execute("SELECT * FROM approval_answers WHERE approval_id = ?", (num,)).fetchone()
    return row, ans


def request_approval(
    hub: BridgeHub,
    room: str,
    member_id: str,
    action: str,
    scope: str,
    expires_in: float | int | None = None,
    *,
    requester_name: str = "",
    requester_client: str = "",
) -> dict[str, Any]:
    """Register a request (Q). Returns ``{"ok": True, "approval": {...}}`` with ``id`` "req-N"."""
    # One line each: agent-written text must not carry a bare "承認 req-N" line anywhere.
    action = " ".join(str(action or "").split())
    scope = " ".join(str(scope or "").split())
    if not action or not scope:
        return {"ok": False, "error": "Both action and scope are required."}
    ensure_approvals_schema(hub)
    now = time.time()
    with hub._connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO approvals (room, requested_by, requester_name, requester_client,
                                   action, scope, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (room, member_id, requester_name, requester_client, action, scope, now,
             now + _clamp_expires(expires_in)),
        )
        row, ans = _load(conn, int(cur.lastrowid))
    assert row is not None
    return {"ok": True, "approval": _to_dict(row, ans, now)}


def get_approval(hub: BridgeHub, req_id: str | int) -> dict[str, Any]:
    """Read Q and A. ``state`` is one of missing / pending / approved / denied / expired / used."""
    num = parse_id(req_id)
    ensure_approvals_schema(hub)
    now = time.time()
    if num is None:
        return {"id": str(req_id), "state": "missing", "usable": False, "request": None, "answer": None}
    with hub._connect() as conn:
        row, ans = _load(conn, num)
    if row is None:
        return {"id": format_id(num), "state": "missing", "usable": False, "request": None, "answer": None}
    return _to_dict(row, ans, now)


def list_approvals(hub: BridgeHub, room: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    ensure_approvals_schema(hub)
    now = time.time()
    with hub._connect() as conn:
        if room:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE room = ? ORDER BY id DESC LIMIT ?", (room, int(limit))
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        out = []
        for row in rows:
            ans = conn.execute(
                "SELECT * FROM approval_answers WHERE approval_id = ?", (row["id"],)
            ).fetchone()
            out.append(_to_dict(row, ans, now))
    return out


def use_approval(hub: BridgeHub, req_id: str | int, member_id: str) -> dict[str, Any]:
    """Mark an approved, unexpired, unused request as used (only the acting agent calls this)."""
    num = parse_id(req_id)
    if num is None:
        return {"ok": False, "state": "missing", "error": f"Unknown approval id '{req_id}'."}
    ensure_approvals_schema(hub)
    now = time.time()
    with hub._connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            row, ans = _load(conn, num)
            if row is None:
                conn.execute("ROLLBACK")
                return {"ok": False, "state": "missing", "error": f"Unknown approval id '{format_id(num)}'."}
            state = _state(row, ans, now)
            if state != "approved":
                conn.execute("ROLLBACK")
                return {
                    "ok": False,
                    "state": state,
                    "error": f"{format_id(num)} is '{state}', not 'approved'; it cannot be used.",
                    "approval": _to_dict(row, ans, now),
                }
            conn.execute(
                "UPDATE approvals SET used_at = ?, used_by = ? WHERE id = ? AND used_at IS NULL",
                (now, member_id, num),
            )
            row, ans = _load(conn, num)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    assert row is not None
    return {"ok": True, "state": "used", "approval": _to_dict(row, ans, now)}


def record_answers_from_hook(
    hub: BridgeHub,
    client: str,
    session_key: str,
    text: str | None,
    *,
    source: str = "hook",
    narrowed_scope: str | None = None,
) -> list[dict[str, Any]]:
    """Record the user's answers found in ``text`` (A). Only lifecycle hooks call this.

    Returns one entry per ``req-N`` mentioned: ``{"id", "verdict", "recorded", "reason"}``.
    A repeated identical answer is a no-op; a later different verdict replaces the earlier
    one while the request is still unused (so "却下 req-N" can withdraw an approval).
    """
    if _answer_writes_blocked:
        raise AnswerWriteRefused("Approval answers can only be recorded by a lifecycle hook.")
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    answers = parse_answers(text)
    if not answers:
        return []
    ensure_approvals_schema(hub)
    now = time.time()
    raw = str(text or "")
    results: list[dict[str, Any]] = []
    with hub._connect() as conn:
        for verdict, rid in answers:
            num = parse_id(rid)
            row, ans = _load(conn, num) if num else (None, None)
            entry = {"id": rid, "verdict": verdict, "recorded": False, "reason": ""}
            if row is None:
                entry["reason"] = "no such request"
            elif row["used_at"] is not None:
                entry["reason"] = "already used"
            elif now >= float(row["expires_at"]):
                entry["reason"] = "expired"
            elif ans is not None and ans["verdict"] == verdict:
                entry["reason"] = "already recorded"
            else:
                conn.execute(
                    """
                    INSERT INTO approval_answers (approval_id, verdict, source, client, session_key,
                                                  text, narrowed_scope, answered_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(approval_id) DO UPDATE SET
                        verdict = excluded.verdict, source = excluded.source,
                        client = excluded.client, session_key = excluded.session_key,
                        text = excluded.text, narrowed_scope = excluded.narrowed_scope,
                        answered_at = excluded.answered_at
                    """,
                    (num, verdict, source, client, session_key, raw,
                     (narrowed_scope or "").strip() or None, now),
                )
                entry["recorded"] = True
                entry["room"] = row["room"]
                entry["action"] = row["action"]
                entry["scope"] = row["scope"]
            results.append(entry)
    return results
