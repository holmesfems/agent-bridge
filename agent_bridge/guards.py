"""Runaway guards (Issue #4 Phase 2a): tell a task owner its lease is about to run out.

A lease that lapses silently lets a peer re-claim the task while the first owner keeps
working on it unaware (the paused-holder problem from Kleppmann's "How to do distributed
locking" and Chubby's "jeopardy" state). This module only reads the task board: it never
changes a task, so it cannot extend or release a lease by itself.

The soft cap on opening new threads lives in ``BridgeHub.send_message``.
"""

from __future__ import annotations

import time
from typing import Any

from .config import DEFAULT_LEASE_JEOPARDY_SECONDS, get_env_float
from .hub import BridgeHub
from .tasks import ensure_tasks_schema

GUARDS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS guard_notices (
    session_key TEXT NOT NULL,
    notice_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_key, notice_key)
);
"""


def jeopardy_threshold() -> float:
    """Seconds of lease left at which the owner is warned (<= 0 turns the warning off)."""
    return get_env_float("AGENT_BRIDGE_LEASE_JEOPARDY_SECONDS", DEFAULT_LEASE_JEOPARDY_SECONDS)


def leases_in_jeopardy(
    hub: BridgeHub,
    member_ids: list[str],
    *,
    room: str | None = None,
    _now: float | None = None,
) -> list[dict[str, Any]]:
    """Claimed tasks owned by ``member_ids`` whose lease ends within the jeopardy threshold.

    Leases already past their end are left out: those tasks are being returned to 'open'
    and the token no longer works, so there is nothing left to renew.
    """
    owners = [m for m in member_ids if m]
    threshold = jeopardy_threshold()
    if not owners or threshold <= 0:
        return []
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    placeholders = ",".join("?" for _ in owners)
    sql = (
        "SELECT id, room, title, owner_member_id, lease_until FROM tasks "
        f"WHERE status = 'claimed' AND owner_member_id IN ({placeholders}) "
        "AND lease_until IS NOT NULL AND lease_until > ? AND lease_until <= ?"
    )
    params: list[Any] = [*owners, now, now + threshold]
    if room is not None:
        sql += " AND room = ?"
        params.append(room)
    sql += " ORDER BY lease_until ASC"
    with hub._connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [
        {
            "task_id": r["id"],
            "room": r["room"],
            "title": r["title"],
            "owner_member_id": r["owner_member_id"],
            "lease_until": float(r["lease_until"]),
            "remaining_seconds": round(float(r["lease_until"]) - now, 1),
        }
        for r in rows
    ]


def session_member_ids(hub: BridgeHub, session_key: str) -> list[str]:
    """MCP/CLI members bound to a host session (the ones that can own tasks)."""
    with hub._connect() as conn:
        rows = conn.execute(
            "SELECT member_id FROM members WHERE session_key = ?", (session_key,)
        ).fetchall()
    return [str(r["member_id"]) for r in rows]


def claim_jeopardy_notices(
    hub: BridgeHub, session_key: str, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep only the items this session has not been told about for the same lease end.

    A renewed lease has a new end time, so it can be warned about again later.
    """
    if not items:
        return []
    now = time.time()
    fresh: list[dict[str, Any]] = []
    with hub._connect() as conn:
        conn.executescript(GUARDS_SCHEMA_SQL)
        for item in items:
            key = f"jeopardy:{item['task_id']}:{item['lease_until']:.3f}"
            cur = conn.execute(
                "INSERT OR IGNORE INTO guard_notices (session_key, notice_key, created_at) VALUES (?, ?, ?)",
                (session_key, key, now),
            )
            if cur.rowcount == 1:
                fresh.append(item)
    return fresh


def format_jeopardy_notice(items: list[dict[str, Any]]) -> str:
    lines = ["[agent-bridge] Task lease running out:"]
    for item in items:
        secs = max(0, int(item["remaining_seconds"]))
        left = f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"
        lines.append(
            f"- {item['task_id']} \"{item['title']}\" (room {item['room']}): about {left} left"
        )
    lines.append(
        "If you are still working on it, call bridge_renew with its claim_token (any bridge task "
        "tool also extends it). If not, bridge_release it so a peer can take it. Once the lease "
        "ends, a peer may claim the task and your claim_token stops working."
    )
    return "\n".join(lines)


def session_jeopardy_notice(hub: BridgeHub, session_key: str) -> str:
    """The once-per-lease warning for a hook session ('' when there is nothing new)."""
    items = leases_in_jeopardy(hub, session_member_ids(hub, session_key))
    fresh = claim_jeopardy_notices(hub, session_key, items)
    return format_jeopardy_notice(fresh) if fresh else ""
