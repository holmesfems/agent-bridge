"""Decentralized shared task board (Issue #4 Phase 1 & 2a) backed by the SQLite WAL hub.

Provides atomic task claiming with lease expiration, per-task monotonic fencing generations
(``generation`` + ``claim_token``), waiting/terminal task states (``waiting_user``,
``waiting_approval``, ``failed``, ``canceled``, ``rejected``, ``escalated``), read-only
approval ledger checks (Issue #13), same-room DAG dependencies, and room broadcasts on
task transitions.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from . import approvals
from .hub import BridgeHub, MemberIdentity

DEFAULT_LEASE_SECONDS = 600.0
MAX_LEASE_SECONDS = 1800.0
MIN_LEASE_SECONDS = 0.05
RESERVED_LEADER_PREFIX = "leader:"


def _is_leader_task_id(task_id: str | None) -> bool:
    return bool(task_id) and str(task_id).startswith(RESERVED_LEADER_PREFIX)


def _reserved_leader_error(task_id: str) -> dict[str, Any]:
    return {
        "ok": False,
        "reserved": True,
        "error": (
            f"Task '{task_id}' is a reserved room leader task; "
            "manage leadership with bridge_lead / bridge_step_down / bridge_leader."
        ),
    }

WAITING_STATUSES: tuple[str, ...] = ("waiting_user", "waiting_approval")
NON_DONE_TERMINAL_STATUSES: tuple[str, ...] = ("failed", "canceled", "rejected", "escalated")
TERMINAL_STATUSES: tuple[str, ...] = ("done", *NON_DONE_TERMINAL_STATUSES)
ALL_STATUSES: tuple[str, ...] = ("open", "bidding", "claimed", *WAITING_STATUSES, *TERMINAL_STATUSES)

TASKS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    room TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    deps_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    owner_member_id TEXT,
    owner_name TEXT,
    claim_token TEXT,
    lease_until REAL,
    lease_seconds REAL,
    generation INTEGER NOT NULL DEFAULT 0,
    approval_id TEXT,
    status_reason TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL DEFAULT '',
    result_files_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_tasks_room_status ON tasks(room, status, created_at);
"""


def _clamp_lease(lease_seconds: float | int) -> float:
    return max(MIN_LEASE_SECONDS, min(float(lease_seconds), MAX_LEASE_SECONDS))


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if str(x).strip()]


def _dedupe_strings(items: list[str] | None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items or []:
        val = str(raw).strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def ensure_tasks_schema(hub: BridgeHub) -> None:
    """Create the tasks table and index if they do not already exist, migrating older DBs."""
    with hub._connect() as conn:
        conn.executescript(TASKS_SCHEMA_SQL)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "lease_seconds" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN lease_seconds REAL")
        if "generation" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
        if "approval_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN approval_id TEXT")
        if "status_reason" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN status_reason TEXT NOT NULL DEFAULT ''")
        # Phase 3-B: a leader directive can reserve an open task for one member.
        if "assigned_to" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN assigned_to TEXT")
        if "assigned_name" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN assigned_name TEXT")
        if "assigned_term" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN assigned_term INTEGER")


@contextmanager
def _immediate_tx(hub: BridgeHub) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection and run an explicit BEGIN IMMEDIATE transaction."""
    conn = hub._connect()
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        else:
            if conn.in_transaction:
                conn.execute("COMMIT")
    finally:
        conn.close()


def _reclaim_expired_in_tx(conn: sqlite3.Connection, room: str, now: float) -> int:
    """Return expired claimed tasks in ``room`` to open state within an active transaction.

    Tasks in ``waiting_user`` / ``waiting_approval`` have ``status != 'claimed'`` and are
    never reclaimed back to ``open``.
    """
    cur = conn.execute(
        """
        UPDATE tasks
        SET status = 'open',
            owner_member_id = NULL,
            owner_name = NULL,
            claim_token = NULL,
            lease_until = NULL,
            lease_seconds = NULL,
            version = version + 1,
            updated_at = ?
        WHERE room = ?
          AND status = 'claimed'
          AND id NOT LIKE 'leader:%'
          AND lease_until IS NOT NULL
          AND lease_until <= ?
        """,
        (now, room, now),
    )
    return int(cur.rowcount)


def _sync_denied_approvals(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str | None = None,
    now: float,
) -> dict[str, dict[str, Any]]:
    """Read approval state via ``approvals.get_approval`` and reject denied waiting tasks.

    Runs outside any open write transaction on ``tasks`` so ``approvals.get_approval`` never
    contends on SQLite locks. Never writes to the approvals ledger (Issue #13).
    Returns a map ``{task_id: approval_dict}`` for inspected ``waiting_approval`` tasks.
    """
    with hub._connect() as conn:
        if task_id is not None:
            waiting_rows = conn.execute(
                """
                SELECT id, approval_id, status_reason, version
                FROM tasks
                WHERE room = ? AND id = ? AND status = 'waiting_approval' AND approval_id IS NOT NULL
                """,
                (room, task_id),
            ).fetchall()
        else:
            waiting_rows = conn.execute(
                """
                SELECT id, approval_id, status_reason, version
                FROM tasks
                WHERE room = ? AND status = 'waiting_approval' AND approval_id IS NOT NULL
                """,
                (room,),
            ).fetchall()

    inspected: dict[str, dict[str, Any]] = {}
    denied_targets: list[tuple[str, str, str, int]] = []
    for row in waiting_rows:
        tid = str(row["id"])
        req_id = str(row["approval_id"])
        appr = approvals.get_approval(hub, req_id)
        inspected[tid] = appr
        if appr.get("state") == "denied":
            prior = str(row["status_reason"] or "").strip()
            note = f"Approval {req_id} was denied."
            reason = f"{prior} ({note})" if prior and note not in prior else (prior or note)
            denied_targets.append((tid, req_id, reason, int(row["version"])))

    if denied_targets:
        with _immediate_tx(hub) as conn:
            for tid, req_id, reason, expected_version in denied_targets:
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'rejected',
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
                      AND status = 'waiting_approval'
                      AND approval_id = ?
                      AND version = ?
                    """,
                    (reason, now, now, tid, room, req_id, expected_version),
                )
    return inspected


def _status_by_id_in_room(conn: sqlite3.Connection, room: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT id, status FROM tasks WHERE room = ?",
        (room,),
    ).fetchall()
    return {str(r["id"]): str(r["status"]) for r in rows}


def _stopped_deps_for(deps: list[str], status_by_id: dict[str, str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for dep_id in deps:
        dep_status = status_by_id.get(dep_id)
        if dep_status in NON_DONE_TERMINAL_STATUSES:
            out.append({"id": dep_id, "status": dep_status})
    return out


def _row_to_task(
    row: sqlite3.Row,
    *,
    status_by_id: dict[str, str],
    now: float,
) -> dict[str, Any]:
    """Serialize a task row without exposing the private ``claim_token``."""
    deps = _parse_json_list(row["deps_json"])
    unmet_deps = [d for d in deps if status_by_id.get(d) != "done"]
    stopped_deps = _stopped_deps_for(deps, status_by_id)
    status = str(row["status"])
    lease_until = float(row["lease_until"]) if row["lease_until"] is not None else None
    lease_remaining = (
        round(max(0.0, lease_until - now), 1)
        if status == "claimed" and lease_until is not None
        else None
    )
    return {
        "id": row["id"],
        "room": row["room"],
        "title": row["title"],
        "body": row["body"],
        "deps": deps,
        "unmet_deps": unmet_deps,
        "stopped_deps": stopped_deps,
        "ready": status == "open" and len(unmet_deps) == 0,
        "status": status,
        "owner_member_id": row["owner_member_id"],
        "owner_name": row["owner_name"],
        "lease_until": lease_until,
        "lease_seconds": float(row["lease_seconds"]) if row["lease_seconds"] is not None else None,
        "lease_remaining_seconds": lease_remaining,
        "generation": int(row["generation"]),
        "approval_id": row["approval_id"],
        "status_reason": str(row["status_reason"] or ""),
        "assigned_to": row["assigned_to"],
        "assigned_name": row["assigned_name"],
        "assigned_term": int(row["assigned_term"]) if row["assigned_term"] is not None else None,
        "version": int(row["version"]),
        "created_by": row["created_by"],
        "result_summary": row["result_summary"],
        "result_files": _parse_json_list(row["result_files_json"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
    }


def reclaim_expired_tasks(
    hub: BridgeHub,
    room: str,
    *,
    _now: float | None = None,
) -> int:
    """Reclaim all lease-expired tasks in ``room`` and return how many were released."""
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    with _immediate_tx(hub) as conn:
        return _reclaim_expired_in_tx(conn, room, now)


def create_task(
    hub: BridgeHub,
    room: str,
    *,
    title: str,
    body: str = "",
    deps: list[str] | None = None,
    created_by: str = "",
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Create a task in ``room``.

    Dependencies must already exist in the same ``room`` and are immutable after
    creation, which structurally guarantees an acyclic dependency graph (DAG).
    """
    clean_title = title.strip() if title else ""
    if not clean_title:
        return {"ok": False, "error": "Task title must not be empty."}

    dep_list = _dedupe_strings(deps)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    task_id = f"task-{uuid.uuid4().hex[:8]}"

    with _immediate_tx(hub) as conn:
        hub._ensure_room(conn, room, workspace, now)

        if dep_list:
            placeholders = ",".join("?" for _ in dep_list)
            existing_rows = conn.execute(
                f"SELECT id FROM tasks WHERE room = ? AND id NOT LIKE 'leader:%' AND id IN ({placeholders})",
                (room, *dep_list),
            ).fetchall()
            existing_ids = {str(r["id"]) for r in existing_rows}
            missing = [d for d in dep_list if d not in existing_ids]
            if missing:
                return {
                    "ok": False,
                    "missing_deps": missing,
                    "error": (
                        f"Dependencies not found in room '{room}': {', '.join(missing)}. "
                        "Dependencies must reference existing tasks in the same room."
                    ),
                }

        conn.execute(
            """
            INSERT INTO tasks (
                id, room, title, body, deps_json, status,
                generation, version, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'open', 0, 1, ?, ?, ?)
            """,
            (
                task_id,
                room,
                clean_title,
                body or "",
                json.dumps(dep_list, ensure_ascii=False),
                created_by.strip() if created_by else "",
                now,
                now,
            ),
        )
        status_by_id = _status_by_id_in_room(conn, room)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "task": _row_to_task(row, status_by_id=status_by_id, now=now),
    }


def list_tasks(
    hub: BridgeHub,
    room: str,
    *,
    status: str | None = None,
    ready_only: bool = False,
    _now: float | None = None,
) -> list[dict[str, Any]]:
    """List tasks in ``room`` after syncing denied approvals and reclaiming expired claims."""
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    status_filter = status.strip().lower() if status and status.strip() else None

    _sync_denied_approvals(hub, room, now=now)
    from .bids import sync_expired_cfps

    sync_expired_cfps(hub, room, now=now)

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id NOT LIKE 'leader:%' ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()

    status_by_id = {str(r["id"]): str(r["status"]) for r in rows}
    tasks = [_row_to_task(r, status_by_id=status_by_id, now=now) for r in rows]
    if status_filter:
        tasks = [t for t in tasks if t["status"] == status_filter]
    if ready_only:
        tasks = [t for t in tasks if t["ready"]]
    return tasks


def claim_task(
    hub: BridgeHub,
    room: str,
    *,
    owner_member_id: str,
    owner_name: str = "",
    task_id: str | None = None,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    _now: float | None = None,
) -> dict[str, Any]:
    """Atomically claim a ready open task in ``room`` and return ``claim_token`` + ``generation``."""
    owner_id = owner_member_id.strip() if owner_member_id else ""
    if not owner_id:
        return {"ok": False, "error": "owner_member_id is required."}

    lease = _clamp_lease(lease_seconds)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    target_id = task_id.strip() if task_id and task_id.strip() else None
    if _is_leader_task_id(target_id):
        assert target_id is not None
        return _reserved_leader_error(target_id)

    _sync_denied_approvals(hub, room, now=now)
    from .bids import sync_expired_cfps

    sync_expired_cfps(hub, room, now=now)

    with _immediate_tx(hub) as conn:
        reclaimed = _reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id NOT LIKE 'leader:%' ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in rows}

        chosen: sqlite3.Row | None = None
        if target_id is not None:
            for r in rows:
                if r["id"] == target_id:
                    chosen = r
                    break
            if chosen is None:
                return {
                    "ok": False,
                    "not_found": True,
                    "error": f"Task '{target_id}' not found in room '{room}'.",
                }
            if chosen["status"] != "open":
                return {
                    "ok": False,
                    "conflict": True,
                    "status": chosen["status"],
                    "owner_member_id": chosen["owner_member_id"],
                    "error": f"Task '{target_id}' is not open (status={chosen['status']}).",
                }
            if chosen["assigned_to"] and chosen["assigned_to"] != owner_id:
                return {
                    "ok": False,
                    "forbidden": True,
                    "assigned_to": chosen["assigned_to"],
                    "assigned_term": chosen["assigned_term"],
                    "error": (
                        f"Task '{target_id}' is assigned to '{chosen['assigned_name'] or chosen['assigned_to']}' "
                        f"by the leader (term {chosen['assigned_term']})."
                    ),
                }
            deps = _parse_json_list(chosen["deps_json"])
            unmet = [d for d in deps if status_by_id.get(d) != "done"]
            if unmet:
                stopped = _stopped_deps_for(deps, status_by_id)
                out_blocked: dict[str, Any] = {
                    "ok": False,
                    "blocked": True,
                    "unmet_deps": unmet,
                    "stopped_deps": stopped,
                    "error": f"Task '{target_id}' is blocked by unmet dependencies: {', '.join(unmet)}.",
                }
                return out_blocked
        else:
            for r in rows:
                if r["status"] != "open":
                    continue
                if r["assigned_to"] and r["assigned_to"] != owner_id:
                    continue
                unmet = [d for d in _parse_json_list(r["deps_json"]) if status_by_id.get(d) != "done"]
                if not unmet:
                    chosen = r
                    break
            if chosen is None:
                return {
                    "ok": False,
                    "empty": True,
                    "reclaimed_count": reclaimed,
                    "error": f"No ready open tasks available in room '{room}'.",
                }

        claim_token = f"ct-{uuid.uuid4().hex[:16]}"
        lease_until = now + lease
        clean_owner_name = owner_name.strip() if owner_name else owner_id
        cur = conn.execute(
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
                status_reason = '',
                assigned_to = NULL,
                assigned_name = NULL,
                assigned_term = NULL,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'open'
              AND version = ?
            """,
            (
                owner_id,
                clean_owner_name,
                claim_token,
                lease_until,
                lease,
                now,
                chosen["id"],
                room,
                int(chosen["version"]),
            ),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "conflict": True,
                "error": f"Task '{chosen['id']}' was modified concurrently.",
            }

        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (chosen["id"],)).fetchone()
        status_by_id[str(updated["id"])] = "claimed"

    generation = int(updated["generation"])
    return {
        "ok": True,
        "claim_token": claim_token,
        "generation": generation,
        "lease_until": lease_until,
        "reclaimed_count": reclaimed,
        "task": _row_to_task(updated, status_by_id=status_by_id, now=now),
    }


def _validate_claim_row(
    row: sqlite3.Row | None,
    *,
    room: str,
    task_id: str,
    claim_token: str,
    owner_member_id: str | None = None,
    generation: int | None = None,
) -> dict[str, Any] | None:
    """Return an error dict if the task row does not match an active claim token & generation."""
    if row is None:
        return {
            "ok": False,
            "not_found": True,
            "error": f"Task '{task_id}' not found in room '{room}'.",
        }
    current_gen = int(row["generation"])
    if row["status"] != "claimed":
        return {
            "ok": False,
            "stale_claim": True,
            "status": row["status"],
            "current_generation": current_gen,
            "error": (
                f"Task '{task_id}' is not actively claimed (status={row['status']}); "
                "lease may have expired or task was paused/released/ended."
            ),
        }
    if not claim_token or row["claim_token"] != claim_token:
        return {
            "ok": False,
            "stale_claim": True,
            "current_generation": current_gen,
            "error": f"Invalid or expired claim_token for task '{task_id}'.",
        }
    if generation is not None and current_gen != int(generation):
        return {
            "ok": False,
            "stale_claim": True,
            "current_generation": current_gen,
            "error": (
                f"Stale generation {generation} for task '{task_id}' "
                f"(current generation is {current_gen})."
            ),
        }
    if owner_member_id and row["owner_member_id"] != owner_member_id:
        return {
            "ok": False,
            "stale_claim": True,
            "current_generation": current_gen,
            "error": f"Task '{task_id}' is owned by '{row['owner_member_id']}', not '{owner_member_id}'.",
        }
    return None


def renew_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    owner_member_id: str | None = None,
    generation: int | None = None,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    _now: float | None = None,
) -> dict[str, Any]:
    """Extend the lease for an actively claimed task using its ``claim_token`` and ``generation``."""
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    lease = _clamp_lease(lease_seconds)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        err = _validate_claim_row(
            row,
            room=room,
            task_id=task_id,
            claim_token=claim_token,
            owner_member_id=owner_member_id,
            generation=generation,
        )
        if err is not None:
            return err

        assert row is not None
        current_gen = int(row["generation"])
        lease_until = now + lease
        cur = conn.execute(
            """
            UPDATE tasks
            SET lease_until = ?,
                lease_seconds = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND generation = ?
              AND version = ?
            """,
            (lease_until, lease, now, task_id, room, claim_token, current_gen, int(row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }
        status_by_id = _status_by_id_in_room(conn, room)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "claim_token": claim_token,
        "generation": int(updated["generation"]),
        "lease_until": lease_until,
        "task": _row_to_task(updated, status_by_id=status_by_id, now=now),
    }


def heartbeat_member_tasks(
    hub: BridgeHub,
    room: str,
    *,
    owner_member_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    _now: float | None = None,
) -> int:
    """Extend leases for all currently valid claims held by ``owner_member_id`` in ``room``.

    Expired leases are reclaimed first so stale claims are never resurrected.
    """
    owner_id = owner_member_id.strip() if owner_member_id else ""
    if not owner_id:
        return 0

    lease = _clamp_lease(lease_seconds)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    new_until = now + lease

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        cur = conn.execute(
            """
            UPDATE tasks
            SET lease_until = CASE
                    WHEN lease_until IS NULL OR lease_until < ? THEN ?
                    ELSE lease_until
                END,
                lease_seconds = CASE
                    WHEN lease_until IS NULL OR lease_until < ? THEN ?
                    ELSE lease_seconds
                END,
                updated_at = ?
            WHERE room = ?
              AND status = 'claimed'
              AND id NOT LIKE 'leader:%'
              AND owner_member_id = ?
              AND lease_until > ?
            """,
            (new_until, new_until, new_until, lease, now, room, owner_id, now),
        )
        return int(cur.rowcount)


def release_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    owner_member_id: str | None = None,
    generation: int | None = None,
    reason: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Release a claimed task back to ``open`` status after verifying ``claim_token`` & ``generation``."""
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_reason = reason.strip() if reason else ""

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        err = _validate_claim_row(
            row,
            room=room,
            task_id=task_id,
            claim_token=claim_token,
            owner_member_id=owner_member_id,
            generation=generation,
        )
        if err is not None:
            return err

        assert row is not None
        current_gen = int(row["generation"])
        cur = conn.execute(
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
              AND status = 'claimed'
              AND claim_token = ?
              AND generation = ?
              AND version = ?
            """,
            (clean_reason, now, task_id, room, claim_token, current_gen, int(row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }
        status_by_id = _status_by_id_in_room(conn, room)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "released": True,
        "generation": int(updated["generation"]),
        "reason": clean_reason,
        "task": _row_to_task(updated, status_by_id=status_by_id, now=now),
    }


def wait_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    status: str = "waiting_user",
    owner_member_id: str | None = None,
    generation: int | None = None,
    approval_id: str | None = None,
    reason: str = "",
    sender: MemberIdentity | None = None,
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Pause a claimed task in ``waiting_user`` or ``waiting_approval`` and invalidate its claim.

    When pausing in ``waiting_approval``, ``approval_id`` (``req-N``) is read via
    ``approvals.get_approval`` (read-only; never writes answers). If that approval is already
    ``denied``, the task immediately transitions to ``rejected`` instead of waiting.
    """
    target_status = (status or "").strip().lower()
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    if target_status not in WAITING_STATUSES:
        return {
            "ok": False,
            "error": (
                f"Invalid wait status '{status}'. "
                f"Must be one of: {', '.join(WAITING_STATUSES)}."
            ),
        }

    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_reason = reason.strip() if reason else ""

    norm_req_id: str | None = None
    appr: dict[str, Any] | None = None
    final_status = target_status
    if target_status == "waiting_approval":
        num = approvals.parse_id(approval_id)
        if num is None:
            return {
                "ok": False,
                "error": "approval_id (e.g. 'req-1') is required for waiting_approval.",
            }
        norm_req_id = approvals.format_id(num)
        appr = approvals.get_approval(hub, norm_req_id)
        if appr.get("state") == "missing":
            return {
                "ok": False,
                "approval_state": "missing",
                "error": f"Approval '{norm_req_id}' not found.",
            }
        appr_room = (appr.get("request") or {}).get("room")
        if appr_room and appr_room != room:
            return {
                "ok": False,
                "error": f"Approval '{norm_req_id}' belongs to room '{appr_room}', not '{room}'.",
            }
        if appr.get("state") == "denied":
            final_status = "rejected"
            note = f"Approval {norm_req_id} was denied."
            clean_reason = f"{clean_reason} ({note})" if clean_reason else note

    check_owner = owner_member_id or (sender.member_id if sender is not None else None)
    completed_at = now if final_status == "rejected" else None

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        err = _validate_claim_row(
            row,
            room=room,
            task_id=task_id,
            claim_token=claim_token,
            owner_member_id=check_owner,
            generation=generation,
        )
        if err is not None:
            return err

        assert row is not None
        current_gen = int(row["generation"])
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = ?,
                owner_member_id = NULL,
                owner_name = NULL,
                claim_token = NULL,
                lease_until = NULL,
                lease_seconds = NULL,
                approval_id = ?,
                status_reason = ?,
                version = version + 1,
                updated_at = ?,
                completed_at = COALESCE(?, completed_at)
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND generation = ?
              AND version = ?
            """,
            (
                final_status,
                norm_req_id,
                clean_reason,
                now,
                completed_at,
                task_id,
                room,
                claim_token,
                current_gen,
                int(row["version"]),
            ),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }
        status_by_id = _status_by_id_in_room(conn, room)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    task_dict = _row_to_task(updated, status_by_id=status_by_id, now=now)
    msg_obj: dict[str, Any] | None = None
    if sender is not None:
        header = f"[task {final_status}] {task_id}: {task_dict['title']}"
        if norm_req_id:
            header += f" ({norm_req_id})"
        body_lines = [header]
        if clean_reason:
            body_lines.append(clean_reason)
        msg_res = hub.send_message(
            room,
            sender,
            to="all",
            body="\n".join(body_lines),
            kind="task",
            expect_reply=False,
            workspace=workspace,
        )
        msg_obj = msg_res.get("message") if msg_res.get("ok") else None

    out: dict[str, Any] = {
        "ok": True,
        "task": task_dict,
        "message": msg_obj,
    }
    if appr is not None:
        out["approval_state"] = appr["state"]
        out["approval_usable"] = appr["usable"]
    return out


def resume_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    owner_member_id: str | None = None,
    owner_name: str = "",
    claim: bool = True,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    reason: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Resume a paused task (``waiting_user`` / ``waiting_approval``).

    If ``waiting_approval`` is linked to a ``denied`` approval, the task transitions to
    ``rejected`` and cannot be resumed. Otherwise, when ``claim=True`` (default) the caller
    immediately acquires a fresh claim (new ``claim_token`` and ``generation + 1``); when
    ``claim=False`` the task is explicitly reopened to ``open``.
    """
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_reason = reason.strip() if reason else ""

    if claim:
        owner_id = owner_member_id.strip() if owner_member_id else ""
        if not owner_id:
            return {"ok": False, "error": "owner_member_id is required when claim=True."}
    else:
        owner_id = ""

    inspected = _sync_denied_approvals(hub, room, task_id=task_id, now=now)
    appr = inspected.get(task_id)

    lease = _clamp_lease(lease_seconds)

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id NOT LIKE 'leader:%' ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in rows}
        row = next((r for r in rows if r["id"] == task_id), None)
        if row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"Task '{task_id}' not found in room '{room}'.",
            }
        if appr is not None and appr.get("state") == "denied":
            return {
                "ok": False,
                "rejected": True,
                "status": str(row["status"]),
                "approval_id": row["approval_id"],
                "approval_state": "denied",
                "task": _row_to_task(row, status_by_id=status_by_id, now=now),
                "error": (
                    f"Task '{task_id}' was rejected because approval '{row['approval_id']}' "
                    "was denied; do not retry automatically."
                ),
            }
        if row["status"] not in WAITING_STATUSES:
            return {
                "ok": False,
                "conflict": True,
                "status": row["status"],
                "error": (
                    f"Task '{task_id}' is not paused "
                    f"(status={row['status']}; expected one of {', '.join(WAITING_STATUSES)})."
                ),
            }

        prev_approval_id = row["approval_id"]
        if claim:
            deps = _parse_json_list(row["deps_json"])
            unmet = [d for d in deps if status_by_id.get(d) != "done"]
            if unmet:
                return {
                    "ok": False,
                    "blocked": True,
                    "unmet_deps": unmet,
                    "stopped_deps": _stopped_deps_for(deps, status_by_id),
                    "error": f"Task '{task_id}' is blocked by unmet dependencies: {', '.join(unmet)}.",
                }
            claim_token = f"ct-{uuid.uuid4().hex[:16]}"
            lease_until = now + lease
            clean_owner_name = owner_name.strip() if owner_name else owner_id
            cur = conn.execute(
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
                    version = version + 1,
                    updated_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status IN ('waiting_user', 'waiting_approval')
                  AND version = ?
                """,
                (
                    owner_id,
                    clean_owner_name,
                    claim_token,
                    lease_until,
                    lease,
                    clean_reason,
                    now,
                    task_id,
                    room,
                    int(row["version"]),
                ),
            )
            if cur.rowcount != 1:
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Task '{task_id}' was modified concurrently.",
                }
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            status_by_id[task_id] = "claimed"
            res: dict[str, Any] = {
                "ok": True,
                "resumed": True,
                "claim_token": claim_token,
                "generation": int(updated["generation"]),
                "lease_until": lease_until,
                "task": _row_to_task(updated, status_by_id=status_by_id, now=now),
            }
        else:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'open',
                    owner_member_id = NULL,
                    owner_name = NULL,
                    claim_token = NULL,
                    lease_until = NULL,
                    lease_seconds = NULL,
                    approval_id = NULL,
                    status_reason = ?,
                    version = version + 1,
                    updated_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status IN ('waiting_user', 'waiting_approval')
                  AND version = ?
                """,
                (clean_reason, now, task_id, room, int(row["version"])),
            )
            if cur.rowcount != 1:
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Task '{task_id}' was modified concurrently.",
                }
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            status_by_id[task_id] = "open"
            res = {
                "ok": True,
                "resumed": False,
                "reopened": True,
                "generation": int(updated["generation"]),
                "task": _row_to_task(updated, status_by_id=status_by_id, now=now),
            }

    if appr is not None:
        res["approval_id"] = prev_approval_id
        res["approval_state"] = appr["state"]
        res["approval_usable"] = appr["usable"]
        if appr["state"] != "approved":
            res["approval_note"] = (
                f"Approval '{prev_approval_id}' is '{appr['state']}' (not approved); "
                "do not execute approval-gated operations without a fresh 'approved' req-N."
            )
    return res


def end_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    status: str,
    reason: str = "",
    claim_token: str | None = None,
    owner_member_id: str | None = None,
    generation: int | None = None,
    sender: MemberIdentity | None = None,
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Terminate a task in ``failed``, ``canceled``, ``rejected``, or ``escalated``.

    Ending a ``claimed`` task requires its valid ``claim_token`` (and ``generation`` if given).
    The creator can end an open or paused task directly. Any other caller must have a room
    identity and provide a reason, which is stored and announced to the room.
    Downstream tasks will remain blocked and list this task under ``stopped_deps``.
    """
    target_status = (status or "").strip().lower()
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    if target_status not in NON_DONE_TERMINAL_STATUSES:
        return {
            "ok": False,
            "error": (
                f"Invalid terminal status '{status}'. "
                f"Must be one of: {', '.join(NON_DONE_TERMINAL_STATUSES)} (use complete_task for 'done')."
            ),
        }

    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_reason = reason.strip() if reason else ""
    actor_id = sender.member_id if sender is not None else owner_member_id

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"Task '{task_id}' not found in room '{room}'.",
            }
        if row["status"] in TERMINAL_STATUSES:
            return {
                "ok": False,
                "conflict": True,
                "status": row["status"],
                "error": f"Task '{task_id}' is already in terminal state '{row['status']}'.",
            }

        if row["status"] not in {"claimed", "open", *WAITING_STATUSES}:
            return {
                "ok": False,
                "conflict": True,
                "status": row["status"],
                "error": f"Task '{task_id}' cannot be ended while its status is '{row['status']}'.",
            }

        if row["status"] == "claimed":
            err = _validate_claim_row(
                row,
                room=room,
                task_id=task_id,
                claim_token=claim_token or "",
                owner_member_id=actor_id,
                generation=generation,
            )
            if err is not None:
                return err
            current_gen = int(row["generation"])
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    claim_token = NULL,
                    lease_until = NULL,
                    lease_seconds = NULL,
                    status_reason = ?,
                    version = version + 1,
                    updated_at = ?,
                    completed_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status = 'claimed'
                  AND claim_token = ?
                  AND generation = ?
                  AND version = ?
                """,
                (
                    target_status,
                    clean_reason,
                    now,
                    now,
                    task_id,
                    room,
                    claim_token,
                    current_gen,
                    int(row["version"]),
                ),
            )
        else:
            is_creator = bool(actor_id) and actor_id == row["created_by"]
            if not is_creator and (sender is None or not sender.member_id or not clean_reason):
                return {
                    "ok": False,
                    "forbidden": True,
                    "error": (
                        "Only the creator may end an open or paused task without a reason. "
                        "Other members must provide a reason that will be posted to the room."
                    ),
                }
            if generation is not None and int(row["generation"]) != int(generation):
                return {
                    "ok": False,
                    "stale_claim": True,
                    "current_generation": int(row["generation"]),
                    "error": (
                        f"Stale generation {generation} for task '{task_id}' "
                        f"(current generation is {row['generation']})."
                    ),
                }
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    owner_member_id = NULL,
                    owner_name = NULL,
                    claim_token = NULL,
                    lease_until = NULL,
                    lease_seconds = NULL,
                    status_reason = ?,
                    assigned_to = NULL,
                    assigned_name = NULL,
                    assigned_term = NULL,
                    version = version + 1,
                    updated_at = ?,
                    completed_at = ?
                WHERE id = ?
                  AND room = ?
                  AND status = ?
                  AND version = ?
                """,
                (
                    target_status,
                    clean_reason,
                    now,
                    now,
                    task_id,
                    room,
                    row["status"],
                    int(row["version"]),
                ),
            )

        if cur.rowcount != 1:
            return {
                "ok": False,
                "conflict": True,
                "error": f"Task '{task_id}' was modified concurrently.",
            }

        all_rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in all_rows}
        updated = next(r for r in all_rows if r["id"] == task_id)

        affected_dependents = [
            str(other["id"])
            for other in all_rows
            if other["id"] != task_id
            and other["status"] not in TERMINAL_STATUSES
            and task_id in _parse_json_list(other["deps_json"])
        ]

    task_dict = _row_to_task(updated, status_by_id=status_by_id, now=now)
    msg_obj: dict[str, Any] | None = None
    if sender is not None:
        body_lines = [f"[task {target_status}] {task_id}: {task_dict['title']}"]
        if clean_reason:
            body_lines.append(clean_reason)
        if affected_dependents:
            body_lines.append(f"Stopped dependency for: {', '.join(affected_dependents)}")
        msg_res = hub.send_message(
            room,
            sender,
            to="all",
            body="\n".join(body_lines),
            kind="task",
            expect_reply=False,
            workspace=workspace,
        )
        msg_obj = msg_res.get("message") if msg_res.get("ok") else None

    return {
        "ok": True,
        "task": task_dict,
        "affected_dependent_ids": affected_dependents,
        "message": msg_obj,
    }


def complete_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    sender: MemberIdentity,
    generation: int | None = None,
    summary: str = "",
    files: list[str] | None = None,
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Mark a claimed task ``done`` (fenced by ``claim_token`` & ``generation``) and notify the room."""
    if _is_leader_task_id(task_id):
        return _reserved_leader_error(task_id)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    clean_summary = summary.strip() if summary else ""
    file_list = _dedupe_strings(files)

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, task_id),
        ).fetchone()
        err = _validate_claim_row(
            row,
            room=room,
            task_id=task_id,
            claim_token=claim_token,
            owner_member_id=sender.member_id,
            generation=generation,
        )
        if err is not None:
            return err

        assert row is not None
        current_gen = int(row["generation"])
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'done',
                claim_token = NULL,
                lease_until = NULL,
                lease_seconds = NULL,
                result_summary = ?,
                result_files_json = ?,
                version = version + 1,
                updated_at = ?,
                completed_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND generation = ?
              AND version = ?
            """,
            (
                clean_summary,
                json.dumps(file_list, ensure_ascii=False),
                now,
                now,
                task_id,
                room,
                claim_token,
                current_gen,
                int(row["version"]),
            ),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }

        all_rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in all_rows}
        updated = next(r for r in all_rows if r["id"] == task_id)

        unblocked_ids: list[str] = []
        for other in all_rows:
            if other["id"] == task_id or other["status"] != "open":
                continue
            other_deps = _parse_json_list(other["deps_json"])
            if task_id in other_deps and all(status_by_id.get(d) == "done" for d in other_deps):
                unblocked_ids.append(str(other["id"]))

    task_dict = _row_to_task(updated, status_by_id=status_by_id, now=now)

    body_lines = [f"[task done] {task_id}: {task_dict['title']}"]
    if clean_summary:
        body_lines.append(clean_summary)
    if unblocked_ids:
        body_lines.append(f"Unblocked: {', '.join(unblocked_ids)}")

    msg_res = hub.send_message(
        room,
        sender,
        to="all",
        body="\n".join(body_lines),
        kind="task",
        files=file_list,
        expect_reply=False,
        workspace=workspace,
    )

    return {
        "ok": True,
        "generation": int(updated["generation"]),
        "task": task_dict,
        "unblocked_task_ids": unblocked_ids,
        "message": msg_res.get("message") if msg_res.get("ok") else None,
    }
