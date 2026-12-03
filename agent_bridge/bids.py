"""Time-bounded Contract Net task bidding (Issue #4 Phase 2b).

Implements FIPA Contract Net (cfp -> propose/refuse -> accept/reject) on top of the
SQLite WAL task board:
- Normal work still uses fast first-come-first-served ``bridge_claim``.
- Tasks where assignee suitability matters can enter ``bidding`` via ``open_cfp`` with
  a ``reply_by`` deadline (strictly separate from the task work lease).
- While a task is ``bidding``, regular ``claim_task`` calls are rejected.
- ``award_bid`` atomically accepts one in-deadline proposal, rejects the rest, and
  claims the task (issuing a private ``claim_token``, incremented ``generation``, and
  work lease) inside a single ``BEGIN IMMEDIATE`` SQLite transaction.
- Only the winning bidder receives ``claim_token``, through ``list_cfps``/``get_cfp``
  when ``viewer_member_id`` matches the winner. It is never put in a message, since
  room history shows every message, direct ones included.
- If ``reply_by`` passes with zero ``propose`` bids, the CFP closes as ``expired`` and
  the task transitions to the manager-chosen fallback (``open`` or ``escalated``).
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Callable

TxGuard = Callable[[sqlite3.Connection, float], "dict[str, Any] | None"]

from . import tasks
from .hub import BridgeHub, MemberIdentity, normalize_skills

DEFAULT_REPLY_BY_SECONDS = 300.0
MIN_REPLY_BY_SECONDS = 0.05
MAX_REPLY_BY_SECONDS = 24 * 3600.0

BID_ACTIONS: tuple[str, ...] = ("propose", "refuse")
ON_NO_BIDS_MODES: tuple[str, ...] = ("open", "escalated")
CFP_STATUSES: tuple[str, ...] = ("open", "awarded", "expired", "canceled")

BIDS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_cfps (
    id TEXT PRIMARY KEY,
    room TEXT NOT NULL,
    task_id TEXT NOT NULL,
    manager_member_id TEXT NOT NULL,
    manager_name TEXT NOT NULL DEFAULT '',
    criteria TEXT NOT NULL DEFAULT '',
    reply_by REAL NOT NULL,
    lease_seconds REAL NOT NULL,
    on_no_bids TEXT NOT NULL DEFAULT 'open',
    status TEXT NOT NULL DEFAULT 'open',
    awarded_bid_id TEXT,
    awarded_to_member_id TEXT,
    awarded_to_name TEXT,
    award_generation INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_task_cfps_room_status ON task_cfps(room, status, created_at);
CREATE INDEX IF NOT EXISTS idx_task_cfps_task ON task_cfps(room, task_id, created_at);

CREATE TABLE IF NOT EXISTS task_bids (
    id TEXT PRIMARY KEY,
    cfp_id TEXT NOT NULL REFERENCES task_cfps(id),
    room TEXT NOT NULL,
    task_id TEXT NOT NULL,
    bidder_member_id TEXT NOT NULL,
    bidder_name TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    estimate TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    submitted_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(cfp_id, bidder_member_id)
);

CREATE INDEX IF NOT EXISTS idx_task_bids_cfp ON task_bids(cfp_id, submitted_at);
"""


def _clamp_reply_by(seconds: float | int) -> float:
    return max(MIN_REPLY_BY_SECONDS, min(float(seconds), MAX_REPLY_BY_SECONDS))


def ensure_bids_schema(hub: BridgeHub) -> None:
    """Create the CFP and bid tables if they do not already exist."""
    tasks.ensure_tasks_schema(hub)
    with hub._connect() as conn:
        conn.executescript(BIDS_SCHEMA_SQL)
        conn.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_cfps)")}
        if "desired_skills_json" not in columns:
            conn.execute("ALTER TABLE task_cfps ADD COLUMN desired_skills_json TEXT NOT NULL DEFAULT '[]'")


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _expire_empty_cfps_in_tx(conn: sqlite3.Connection, room: str, now: float) -> list[dict[str, Any]]:
    """Close open CFPs in ``room`` whose ``reply_by`` passed with zero proposals."""
    if not _table_exists(conn, "task_cfps"):
        return []
    overdue = conn.execute(
        """
        SELECT c.*
        FROM task_cfps c
        WHERE c.room = ?
          AND c.status = 'open'
          AND c.reply_by < ?
          AND NOT EXISTS (
              SELECT 1 FROM task_bids b
              WHERE b.cfp_id = c.id AND b.status = 'proposed'
          )
        ORDER BY c.reply_by ASC, c.id ASC
        """,
        (room, now),
    ).fetchall()

    expired_events: list[dict[str, Any]] = []
    for cfp in overdue:
        cfp_id = str(cfp["id"])
        task_id = str(cfp["task_id"])
        fallback = str(cfp["on_no_bids"] or "open")
        if fallback not in ON_NO_BIDS_MODES:
            fallback = "open"

        cur_cfp = conn.execute(
            """
            UPDATE task_cfps
            SET status = 'expired',
                version = version + 1,
                updated_at = ?,
                closed_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'open'
              AND version = ?
            """,
            (now, now, cfp_id, room, int(cfp["version"])),
        )
        if cur_cfp.rowcount != 1:
            continue

        if fallback == "escalated":
            reason = f"CFP '{cfp_id}' expired with no proposals; escalated to user."
            conn.execute(
                """
                UPDATE tasks
                SET status = 'escalated',
                    owner_member_id = NULL,
                    owner_name = NULL,
                    claim_token = NULL,
                    lease_until = NULL,
                    lease_seconds = NULL,
                    status_reason = ?,
                    version = version + 1,
                    updated_at = ?,
                    completed_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status = 'bidding'
                """,
                (reason, now, now, task_id, room),
            )
        else:
            reason = f"CFP '{cfp_id}' expired with no proposals; reopened to open."
            conn.execute(
                """
                UPDATE tasks
                SET status = 'open',
                    owner_member_id = NULL,
                    owner_name = NULL,
                    claim_token = NULL,
                    lease_until = NULL,
                    lease_seconds = NULL,
                    status_reason = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status = 'bidding'
                """,
                (reason, now, task_id, room),
            )

        expired_events.append(
            {
                "cfp_id": cfp_id,
                "task_id": task_id,
                "on_no_bids": fallback,
            }
        )
    return expired_events


def sync_expired_cfps(
    hub: BridgeHub,
    room: str,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Close any open CFPs in ``room`` past ``reply_by`` with zero proposals."""
    ts = time.time() if now is None else float(now)
    with hub._connect() as conn:
        if not _table_exists(conn, "task_cfps"):
            return []
        has_due = conn.execute(
            "SELECT 1 FROM task_cfps WHERE room = ? AND status = 'open' AND reply_by < ? LIMIT 1",
            (room, ts),
        ).fetchone()
        if not has_due:
            return []
    with tasks._immediate_tx(hub) as conn:
        return _expire_empty_cfps_in_tx(conn, room, ts)


def _row_to_bid(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "cfp_id": row["cfp_id"],
        "room": row["room"],
        "task_id": row["task_id"],
        "bidder_member_id": row["bidder_member_id"],
        "bidder_name": row["bidder_name"],
        "action": row["action"],
        "rationale": row["rationale"],
        "estimate": row["estimate"],
        "status": row["status"],
        "submitted_at": float(row["submitted_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _row_to_cfp(
    row: sqlite3.Row,
    *,
    bids: list[dict[str, Any]],
    now: float,
    task_row: sqlite3.Row | None = None,
    viewer_member_id: str | None = None,
) -> dict[str, Any]:
    reply_by = float(row["reply_by"])
    status = str(row["status"])
    remaining = round(max(0.0, reply_by - now), 1) if status == "open" else 0.0
    my_claim: dict[str, Any] | None = None
    if (
        status == "awarded"
        and viewer_member_id
        and row["awarded_to_member_id"] == viewer_member_id
        and task_row is not None
        and task_row["status"] == "claimed"
        and task_row["owner_member_id"] == viewer_member_id
        and task_row["claim_token"]
        and (
            row["award_generation"] is None
            or int(task_row["generation"]) == int(row["award_generation"])
        )
    ):
        my_claim = {
            "task_id": str(task_row["id"]),
            "claim_token": str(task_row["claim_token"]),
            "generation": int(task_row["generation"]),
            "lease_until": float(task_row["lease_until"]) if task_row["lease_until"] is not None else None,
            "lease_seconds": float(task_row["lease_seconds"]) if task_row["lease_seconds"] is not None else None,
        }

    return {
        "id": row["id"],
        "room": row["room"],
        "task_id": row["task_id"],
        "manager_member_id": row["manager_member_id"],
        "manager_name": row["manager_name"],
        "criteria": row["criteria"],
        "desired_skills": json.loads(row["desired_skills_json"]),
        "reply_by": reply_by,
        "reply_by_remaining_seconds": remaining,
        "deadline_passed": now > reply_by,
        "lease_seconds": float(row["lease_seconds"]),
        "on_no_bids": row["on_no_bids"],
        "status": status,
        "awarded_bid_id": row["awarded_bid_id"],
        "awarded_to_member_id": row["awarded_to_member_id"],
        "awarded_to_name": row["awarded_to_name"],
        "award_generation": int(row["award_generation"]) if row["award_generation"] is not None else None,
        "proposal_count": sum(1 for b in bids if b["action"] == "propose"),
        "refusal_count": sum(1 for b in bids if b["action"] == "refuse"),
        "bids": bids,
        "my_claim": my_claim,
        "version": int(row["version"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "closed_at": float(row["closed_at"]) if row["closed_at"] is not None else None,
    }


def open_cfp(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    manager: MemberIdentity,
    criteria: str = "",
    desired_skills: list[str] | None = None,
    reply_by_seconds: float = DEFAULT_REPLY_BY_SECONDS,
    lease_seconds: float = tasks.DEFAULT_LEASE_SECONDS,
    on_no_bids: str = "open",
    workspace: str = "",
    guard: TxGuard | None = None,
    _now: float | None = None,
) -> dict[str, Any]:
    """Open a Call for Proposals (CFP) on a ready ``open`` task, putting it in ``bidding``.

    ``guard`` (Phase 3-B) runs first inside the transaction; a dict it returns is returned
    as-is and nothing changes. Leader directives use it to fence the CFP by leader term.
    """
    fallback = (on_no_bids or "open").strip().lower()
    if fallback not in ON_NO_BIDS_MODES:
        return {
            "ok": False,
            "error": f"Invalid on_no_bids '{on_no_bids}'. Must be one of: {', '.join(ON_NO_BIDS_MODES)}.",
        }

    reply_window = _clamp_reply_by(reply_by_seconds)
    work_lease = tasks._clamp_lease(lease_seconds)
    skills = normalize_skills(desired_skills or [])
    clean_criteria = criteria.strip() if criteria else ""

    ensure_bids_schema(hub)
    now = time.time() if _now is None else float(_now)
    reply_by = now + reply_window
    cfp_id = f"cfp-{uuid.uuid4().hex[:8]}"

    tasks._sync_denied_approvals(hub, room, now=now)

    with tasks._immediate_tx(hub) as conn:
        if guard is not None:
            refused = guard(conn, now)
            if refused is not None:
                return refused
        _expire_empty_cfps_in_tx(conn, room, now)
        tasks._reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in rows}
        task_row = next((r for r in rows if r["id"] == task_id), None)
        if task_row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"Task '{task_id}' not found in room '{room}'.",
            }
        if task_row["status"] != "open":
            return {
                "ok": False,
                "conflict": True,
                "status": task_row["status"],
                "error": f"Task '{task_id}' is not open (status={task_row['status']}).",
            }
        deps = tasks._parse_json_list(task_row["deps_json"])
        unmet = [d for d in deps if status_by_id.get(d) != "done"]
        if unmet:
            return {
                "ok": False,
                "blocked": True,
                "unmet_deps": unmet,
                "stopped_deps": tasks._stopped_deps_for(deps, status_by_id),
                "error": f"Task '{task_id}' is blocked by unmet dependencies: {', '.join(unmet)}.",
            }
        existing_cfp = conn.execute(
            "SELECT id FROM task_cfps WHERE room = ? AND task_id = ? AND status = 'open'",
            (room, task_id),
        ).fetchone()
        if existing_cfp is not None:
            return {
                "ok": False,
                "conflict": True,
                "cfp_id": existing_cfp["id"],
                "error": f"Task '{task_id}' already has an open CFP ('{existing_cfp['id']}').",
            }

        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'bidding',
                owner_member_id = NULL,
                owner_name = NULL,
                claim_token = NULL,
                lease_until = NULL,
                lease_seconds = NULL,
                status_reason = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'open'
              AND version = ?
            """,
            (f"Open for bids ({cfp_id})", now, task_id, room, int(task_row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "conflict": True,
                "error": f"Task '{task_id}' was modified concurrently.",
            }

        conn.execute(
            """
            INSERT INTO task_cfps (
                id, room, task_id, manager_member_id, manager_name, criteria, desired_skills_json,
                reply_by, lease_seconds, on_no_bids, status, version, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 1, ?, ?)
            """,
            (
                cfp_id,
                room,
                task_id,
                manager.member_id,
                manager.name,
                clean_criteria,
                json.dumps(skills),
                reply_by,
                work_lease,
                fallback,
                now,
                now,
            ),
        )
        updated_task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        cfp_row = conn.execute("SELECT * FROM task_cfps WHERE id = ?", (cfp_id,)).fetchone()
        status_by_id[task_id] = "bidding"

    task_dict = tasks._row_to_task(updated_task, status_by_id=status_by_id, now=now)
    cfp_dict = _row_to_cfp(
        cfp_row, bids=[], now=now, task_row=updated_task, viewer_member_id=manager.member_id
    )

    body_lines = [
        f"[cfp open] {cfp_id} for {task_id}: {task_dict['title']}",
        f"Reply-by: {round(reply_window, 1)}s | Work lease: {round(work_lease, 1)}s | On no bids: {fallback}",
    ]
    if skills:
        body_lines.append("Desired skills: " + ", ".join(skills))
    if clean_criteria:
        body_lines.append(f"Criteria: {clean_criteria}")
    msg_res = hub.send_message(
        room,
        manager,
        to="all",
        body="\n".join(body_lines),
        kind="task",
        expect_reply=False,
        workspace=workspace,
    )

    return {
        "ok": True,
        "cfp": cfp_dict,
        "task": task_dict,
        "message": msg_res.get("message") if msg_res.get("ok") else None,
    }


def submit_bid(
    hub: BridgeHub,
    room: str,
    *,
    cfp_id: str,
    bidder: MemberIdentity,
    action: str = "propose",
    rationale: str = "",
    estimate: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Submit a ``propose`` or ``refuse`` response to an open CFP before ``reply_by``."""
    clean_action = (action or "propose").strip().lower()
    if clean_action not in BID_ACTIONS:
        return {
            "ok": False,
            "error": f"Invalid bid action '{action}'. Must be one of: {', '.join(BID_ACTIONS)}.",
        }
    clean_rationale = rationale.strip() if rationale else ""
    clean_estimate = estimate.strip() if estimate else ""
    if clean_action == "propose" and not clean_rationale and not clean_estimate:
        return {
            "ok": False,
            "error": "A 'propose' bid must include rationale or estimate.",
        }

    ensure_bids_schema(hub)
    now = time.time() if _now is None else float(_now)
    bid_id = f"bid-{uuid.uuid4().hex[:8]}"

    with tasks._immediate_tx(hub) as conn:
        _expire_empty_cfps_in_tx(conn, room, now)
        cfp_row = conn.execute(
            "SELECT * FROM task_cfps WHERE room = ? AND id = ?",
            (room, cfp_id),
        ).fetchone()
        if cfp_row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"CFP '{cfp_id}' not found in room '{room}'.",
            }
        if cfp_row["status"] != "open":
            return {
                "ok": False,
                "closed": True,
                "deadline_passed": cfp_row["status"] == "expired",
                "status": cfp_row["status"],
                "error": f"CFP '{cfp_id}' is not open (status={cfp_row['status']}).",
            }
        if now > float(cfp_row["reply_by"]):
            return {
                "ok": False,
                "deadline_passed": True,
                "reply_by": float(cfp_row["reply_by"]),
                "error": f"CFP '{cfp_id}' reply-by deadline has passed.",
            }

        task_row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, cfp_row["task_id"]),
        ).fetchone()
        if task_row is None or task_row["status"] != "bidding":
            return {
                "ok": False,
                "conflict": True,
                "error": f"Task '{cfp_row['task_id']}' is no longer in bidding state.",
            }

        existing = conn.execute(
            "SELECT id, action FROM task_bids WHERE cfp_id = ? AND bidder_member_id = ?",
            (cfp_id, bidder.member_id),
        ).fetchone()
        if existing is not None:
            return {
                "ok": False,
                "conflict": True,
                "bid_id": existing["id"],
                "error": f"Member '{bidder.member_id}' already submitted a bid ('{existing['id']}') for '{cfp_id}'.",
            }

        bid_status = "proposed" if clean_action == "propose" else "refused"
        conn.execute(
            """
            INSERT INTO task_bids (
                id, cfp_id, room, task_id, bidder_member_id, bidder_name,
                action, rationale, estimate, status, submitted_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bid_id,
                cfp_id,
                room,
                cfp_row["task_id"],
                bidder.member_id,
                bidder.name,
                clean_action,
                clean_rationale,
                clean_estimate,
                bid_status,
                now,
                now,
            ),
        )
        bid_rows = conn.execute(
            "SELECT * FROM task_bids WHERE cfp_id = ? ORDER BY submitted_at ASC, id ASC",
            (cfp_id,),
        ).fetchall()
        bid_row = next(r for r in bid_rows if r["id"] == bid_id)
        bids_list = [_row_to_bid(r) for r in bid_rows]

    return {
        "ok": True,
        "bid": _row_to_bid(bid_row),
        "cfp": _row_to_cfp(
            cfp_row, bids=bids_list, now=now, task_row=task_row, viewer_member_id=bidder.member_id
        ),
    }


def award_bid(
    hub: BridgeHub,
    room: str,
    *,
    cfp_id: str,
    bid_id: str,
    manager: MemberIdentity,
    lease_seconds: float | None = None,
    reason: str = "",
    workspace: str = "",
    guard: TxGuard | None = None,
    manager_override: bool = False,
    _now: float | None = None,
) -> dict[str, Any]:
    """Award an open CFP to one in-deadline proposal and claim the task atomically.

    ``guard`` runs first inside the transaction (see ``open_cfp``). ``manager_override``
    lets someone other than the CFP manager award; only pass it together with a guard
    that proves the caller's authority (Phase 3-B: the current leader).

    Acceptance and task assignment (``claim_token``, ``generation + 1``, ``lease_until``)
    happen in a single ``BEGIN IMMEDIATE`` transaction. ``claim_token`` is delivered
    privately to the winning bidder (through ``list_cfps`` when queried by the winner;
    the direct message only tells them to fetch it) and is only included in this return value if the manager
    awarded to themselves; other members never see the token.
    """
    ensure_bids_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_reason = reason.strip() if reason else ""

    with tasks._immediate_tx(hub) as conn:
        if guard is not None:
            refused = guard(conn, now)
            if refused is not None:
                return refused
        _expire_empty_cfps_in_tx(conn, room, now)
        cfp_row = conn.execute(
            "SELECT * FROM task_cfps WHERE room = ? AND id = ?",
            (room, cfp_id),
        ).fetchone()
        if cfp_row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"CFP '{cfp_id}' not found in room '{room}'.",
            }
        if cfp_row["manager_member_id"] != manager.member_id and not (manager_override and guard is not None):
            return {
                "ok": False,
                "forbidden": True,
                "error": (
                    f"Only the CFP manager ('{cfp_row['manager_member_id']}') can award '{cfp_id}'."
                ),
            }
        if cfp_row["status"] != "open" or cfp_row["awarded_bid_id"] is not None:
            return {
                "ok": False,
                "conflict": True,
                "status": cfp_row["status"],
                "awarded_bid_id": cfp_row["awarded_bid_id"],
                "error": f"CFP '{cfp_id}' cannot be awarded (status={cfp_row['status']}).",
            }

        bid_row = conn.execute(
            "SELECT * FROM task_bids WHERE room = ? AND cfp_id = ? AND id = ?",
            (room, cfp_id, bid_id),
        ).fetchone()
        if bid_row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"Bid '{bid_id}' not found on CFP '{cfp_id}'.",
            }
        if bid_row["action"] != "propose" or bid_row["status"] != "proposed":
            return {
                "ok": False,
                "conflict": True,
                "error": f"Bid '{bid_id}' is not an eligible proposal (action={bid_row['action']}, status={bid_row['status']}).",
            }
        if float(bid_row["submitted_at"]) > float(cfp_row["reply_by"]):
            return {
                "ok": False,
                "deadline_passed": True,
                "error": f"Bid '{bid_id}' was submitted after the reply-by deadline.",
            }

        task_id = str(cfp_row["task_id"])
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        if task_row is None or task_row["status"] != "bidding":
            return {
                "ok": False,
                "conflict": True,
                "status": task_row["status"] if task_row else "missing",
                "error": f"Task '{task_id}' is not in bidding state.",
            }

        work_lease = tasks._clamp_lease(
            lease_seconds if lease_seconds is not None else float(cfp_row["lease_seconds"])
        )
        lease_until = now + work_lease
        claim_token = f"ct-{uuid.uuid4().hex[:16]}"
        winner_member_id = str(bid_row["bidder_member_id"])
        winner_name = str(bid_row["bidder_name"] or winner_member_id)

        cur_cfp = conn.execute(
            """
            UPDATE task_cfps
            SET status = 'awarded',
                awarded_bid_id = ?,
                awarded_to_member_id = ?,
                awarded_to_name = ?,
                version = version + 1,
                updated_at = ?,
                closed_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'open'
              AND awarded_bid_id IS NULL
              AND version = ?
            """,
            (
                bid_id,
                winner_member_id,
                winner_name,
                now,
                now,
                cfp_id,
                room,
                int(cfp_row["version"]),
            ),
        )
        if cur_cfp.rowcount != 1:
            return {
                "ok": False,
                "conflict": True,
                "error": f"CFP '{cfp_id}' was awarded or modified concurrently.",
            }

        cur_task = conn.execute(
            """
            UPDATE tasks
            SET status = 'claimed',
                owner_member_id = ?,
                owner_name = ?,
                claim_token = ?,
                lease_until = ?,
                lease_seconds = ?,
                generation = generation + 1,
                approval_id = NULL,
                status_reason = ?,
                assigned_to = NULL,
                assigned_name = NULL,
                assigned_term = NULL,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'bidding'
              AND version = ?
            """,
            (
                winner_member_id,
                winner_name,
                claim_token,
                lease_until,
                work_lease,
                clean_reason,
                now,
                task_id,
                room,
                int(task_row["version"]),
            ),
        )
        if cur_task.rowcount != 1:
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "conflict": True,
                "error": f"Task '{task_id}' modified concurrently during award.",
            }

        updated_task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        new_generation = int(updated_task["generation"])
        conn.execute(
            "UPDATE task_cfps SET award_generation = ? WHERE id = ?",
            (new_generation, cfp_id),
        )
        conn.execute(
            "UPDATE task_bids SET status = 'accepted', updated_at = ? WHERE id = ?",
            (now, bid_id),
        )
        conn.execute(
            """
            UPDATE task_bids
            SET status = 'rejected', updated_at = ?
            WHERE cfp_id = ? AND id != ? AND status = 'proposed'
            """,
            (now, cfp_id, bid_id),
        )

        status_by_id = tasks._status_by_id_in_room(conn, room)
        updated_cfp = conn.execute("SELECT * FROM task_cfps WHERE id = ?", (cfp_id,)).fetchone()
        bid_rows = conn.execute(
            "SELECT * FROM task_bids WHERE cfp_id = ? ORDER BY submitted_at ASC, id ASC",
            (cfp_id,),
        ).fetchall()

    bids_list = [_row_to_bid(r) for r in bid_rows]
    awarded_bid = next(b for b in bids_list if b["id"] == bid_id)
    task_dict = tasks._row_to_task(updated_task, status_by_id=status_by_id, now=now)
    cfp_dict = _row_to_cfp(
        updated_cfp,
        bids=bids_list,
        now=now,
        task_row=updated_task,
        viewer_member_id=manager.member_id,
    )

    # Tell the winner it owns the task. The claim_token is not written here: messages are
    # visible to the whole room through bridge_history, so the winner fetches it from
    # bridge_bids (my_claim), which only shows it to the winner.
    dm_lines = [
        f"[bid accepted] {cfp_id} / {bid_id} -> you now own {task_id}: {task_dict['title']}",
        f"Call bridge_bids(cfp_id='{cfp_id}') to get your claim_token (my_claim).",
        f"generation: {new_generation}",
        f"lease_seconds: {round(work_lease, 1)}",
    ]
    if clean_reason:
        dm_lines.append(f"Manager note: {clean_reason}")
    dm_res = hub.send_message(
        room,
        manager,
        to=winner_member_id,
        body="\n".join(dm_lines),
        kind="task",
        expect_reply=False,
        workspace=workspace,
    )

    # Public room announcement without exposing claim_token.
    pub_lines = [
        f"[cfp awarded] {cfp_id} for {task_id}: awarded to {winner_name} "
        f"(bid={bid_id}, generation={new_generation})"
    ]
    if clean_reason:
        pub_lines.append(clean_reason)
    pub_res = hub.send_message(
        room,
        manager,
        to="all",
        body="\n".join(pub_lines),
        kind="task",
        expect_reply=False,
        workspace=workspace,
    )

    out: dict[str, Any] = {
        "ok": True,
        "cfp": cfp_dict,
        "awarded_bid": awarded_bid,
        "awarded_to_member_id": winner_member_id,
        "generation": new_generation,
        "lease_until": lease_until,
        "lease_seconds": work_lease,
        "task": task_dict,
        "direct_message_id": (dm_res.get("message") or {}).get("id") if dm_res.get("ok") else None,
        "message": pub_res.get("message") if pub_res.get("ok") else None,
        "note": (
            "Bid award assigns task ownership between agents; heavy operations still require "
            "user approval via the #13 approval ledger (req-N)."
        ),
    }
    # Only expose claim_token directly in the return value when the caller is the winner.
    if manager.member_id == winner_member_id:
        out["claim_token"] = claim_token
    return out


def list_cfps(
    hub: BridgeHub,
    room: str,
    *,
    cfp_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
    viewer_member_id: str | None = None,
    _now: float | None = None,
) -> list[dict[str, Any]]:
    """List CFPs and bids in ``room``.

    ``my_claim`` (containing ``claim_token`` and ``generation``) is only populated for an
    awarded CFP when ``viewer_member_id`` matches the winning bidder.
    """
    ensure_bids_schema(hub)
    now = time.time() if _now is None else float(_now)

    with tasks._immediate_tx(hub) as conn:
        _expire_empty_cfps_in_tx(conn, room, now)
        tasks._reclaim_expired_in_tx(conn, room, now)

        clauses = ["room = ?"]
        params: list[Any] = [room]
        if cfp_id and cfp_id.strip():
            clauses.append("id = ?")
            params.append(cfp_id.strip())
        if task_id and task_id.strip():
            clauses.append("task_id = ?")
            params.append(task_id.strip())
        if status and status.strip():
            clauses.append("status = ?")
            params.append(status.strip().lower())

        cfp_rows = conn.execute(
            f"SELECT * FROM task_cfps WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, id ASC",
            params,
        ).fetchall()
        if not cfp_rows:
            return []

        cfp_ids = [str(r["id"]) for r in cfp_rows]
        task_ids = list({str(r["task_id"]) for r in cfp_rows})

        bid_placeholders = ",".join("?" for _ in cfp_ids)
        bid_rows = conn.execute(
            f"SELECT * FROM task_bids WHERE cfp_id IN ({bid_placeholders}) ORDER BY submitted_at ASC, id ASC",
            cfp_ids,
        ).fetchall()
        bids_by_cfp: dict[str, list[dict[str, Any]]] = {cid: [] for cid in cfp_ids}
        for b in bid_rows:
            bids_by_cfp[str(b["cfp_id"])].append(_row_to_bid(b))

        task_placeholders = ",".join("?" for _ in task_ids)
        task_rows = conn.execute(
            f"SELECT * FROM tasks WHERE room = ? AND id IN ({task_placeholders})",
            (room, *task_ids),
        ).fetchall()
        task_by_id = {str(t["id"]): t for t in task_rows}

    return [
        _row_to_cfp(
            r,
            bids=bids_by_cfp.get(str(r["id"]), []),
            now=now,
            task_row=task_by_id.get(str(r["task_id"])),
            viewer_member_id=viewer_member_id,
        )
        for r in cfp_rows
    ]
