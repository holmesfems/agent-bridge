"""STUB for Phase 3-A (owned by Antigravity on feature/4-3-leader).

Only the interface agreed on thread t-44d21e86 lives here, so Phase 3-B (directives) can be
built and tested in parallel. Replace this file with Antigravity's real module when merging.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import tasks
from .hub import BridgeHub

LEADER_TASK_PREFIX = "leader:"


def leader_task_id(room: str) -> str:
    return f"{LEADER_TASK_PREFIX}{room}"


def ensure_leader_schema(hub: BridgeHub) -> None:
    tasks.ensure_tasks_schema(hub)


def check_leader_in_tx(
    conn: sqlite3.Connection,
    room: str,
    *,
    member_id: str,
    term: int,
    now: float | None = None,
    claim_token: str | None = None,
) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    tid = leader_task_id(room)
    row = conn.execute("SELECT * FROM tasks WHERE room = ? AND id = ?", (room, tid)).fetchone()
    current_term = int(row["generation"]) if row is not None else 0
    holder = row["owner_member_id"] if row is not None and row["status"] == "claimed" else None
    holder_name = row["owner_name"] if holder else None

    def _bad(reason: str, error: str) -> dict[str, Any]:
        return {
            "ok": False,
            "stale_leader": True,
            "reason": reason,
            "current_term": current_term,
            "current_leader_member_id": holder,
            "current_leader_name": holder_name,
            "error": error,
        }

    if row is None or holder is None:
        return _bad("no_leader", f"Room '{room}' has no leader.")
    lease_until = float(row["lease_until"] or 0.0)
    if lease_until <= now:
        return _bad("expired", f"The leader lease for term {current_term} has expired.")
    if int(term) != current_term:
        return _bad("stale_term", f"Term {term} is stale (current term is {current_term}).")
    if holder != member_id:
        return _bad("not_leader", f"'{member_id}' is not the leader of term {current_term}.")
    if claim_token is not None and claim_token != row["claim_token"]:
        return _bad("invalid_token", "The leader claim_token does not match.")
    return {
        "ok": True,
        "room": room,
        "task_id": tid,
        "leader_member_id": holder,
        "leader_name": holder_name,
        "term": current_term,
        "lease_until": lease_until,
        "lease_remaining_seconds": max(0.0, lease_until - now),
    }
