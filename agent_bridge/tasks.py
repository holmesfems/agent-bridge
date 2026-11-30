"""Decentralized shared task board (Issue #4 Phase 1) backed by the SQLite WAL hub.

Provides atomic task claiming with lease expiration, fencing tokens (claim_token),
same-room DAG dependencies (existing tasks only, immutable after creation), and
room broadcast on task completion.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from .hub import BridgeHub, MemberIdentity

DEFAULT_LEASE_SECONDS = 600.0
MAX_LEASE_SECONDS = 1800.0
MIN_LEASE_SECONDS = 0.05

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
    """Create the tasks table and index if they do not already exist."""
    with hub._connect() as conn:
        conn.executescript(TASKS_SCHEMA_SQL)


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
    """Return expired claimed tasks in ``room`` to open state within an active transaction."""
    cur = conn.execute(
        """
        UPDATE tasks
        SET status = 'open',
            owner_member_id = NULL,
            owner_name = NULL,
            claim_token = NULL,
            lease_until = NULL,
            version = version + 1,
            updated_at = ?
        WHERE room = ?
          AND status = 'claimed'
          AND lease_until IS NOT NULL
          AND lease_until <= ?
        """,
        (now, room, now),
    )
    return int(cur.rowcount)


def _row_to_task(
    row: sqlite3.Row,
    *,
    done_ids: set[str],
    now: float,
) -> dict[str, Any]:
    """Serialize a task row without exposing the private ``claim_token``."""
    deps = _parse_json_list(row["deps_json"])
    unmet_deps = [d for d in deps if d not in done_ids]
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
        "ready": status == "open" and len(unmet_deps) == 0,
        "status": status,
        "owner_member_id": row["owner_member_id"],
        "owner_name": row["owner_name"],
        "lease_until": lease_until,
        "lease_remaining_seconds": lease_remaining,
        "version": int(row["version"]),
        "created_by": row["created_by"],
        "result_summary": row["result_summary"],
        "result_files": _parse_json_list(row["result_files_json"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
    }


def _done_ids_in_room(conn: sqlite3.Connection, room: str) -> set[str]:
    rows = conn.execute(
        "SELECT id FROM tasks WHERE room = ? AND status = 'done'",
        (room,),
    ).fetchall()
    return {str(r["id"]) for r in rows}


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
                f"SELECT id FROM tasks WHERE room = ? AND id IN ({placeholders})",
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
                version, created_by, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, 'open', 1, ?, ?, ?)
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
        done_ids = _done_ids_in_room(conn, room)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "task": _row_to_task(row, done_ids=done_ids, now=now),
    }


def list_tasks(
    hub: BridgeHub,
    room: str,
    *,
    status: str | None = None,
    ready_only: bool = False,
    _now: float | None = None,
) -> list[dict[str, Any]]:
    """List tasks in ``room`` after reclaiming any lease-expired claims."""
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    status_filter = status.strip().lower() if status and status.strip() else None

    with _immediate_tx(hub) as conn:
        _reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()

    done_ids = {str(r["id"]) for r in rows if r["status"] == "done"}
    tasks = [_row_to_task(r, done_ids=done_ids, now=now) for r in rows]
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
    """Atomically claim a ready open task in ``room`` and return a fencing ``claim_token``."""
    owner_id = owner_member_id.strip() if owner_member_id else ""
    if not owner_id:
        return {"ok": False, "error": "owner_member_id is required."}

    lease = _clamp_lease(lease_seconds)
    ensure_tasks_schema(hub)
    now = time.time() if _now is None else float(_now)
    target_id = task_id.strip() if task_id and task_id.strip() else None

    with _immediate_tx(hub) as conn:
        reclaimed = _reclaim_expired_in_tx(conn, room, now)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()
        done_ids = {str(r["id"]) for r in rows if r["status"] == "done"}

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
            unmet = [d for d in _parse_json_list(chosen["deps_json"]) if d not in done_ids]
            if unmet:
                return {
                    "ok": False,
                    "blocked": True,
                    "unmet_deps": unmet,
                    "error": f"Task '{target_id}' is blocked by unmet dependencies: {', '.join(unmet)}.",
                }
        else:
            for r in rows:
                if r["status"] != "open":
                    continue
                unmet = [d for d in _parse_json_list(r["deps_json"]) if d not in done_ids]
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

    return {
        "ok": True,
        "claim_token": claim_token,
        "lease_until": lease_until,
        "reclaimed_count": reclaimed,
        "task": _row_to_task(updated, done_ids=done_ids, now=now),
    }


def _validate_claim_row(
    row: sqlite3.Row | None,
    *,
    room: str,
    task_id: str,
    claim_token: str,
    owner_member_id: str | None = None,
) -> dict[str, Any] | None:
    """Return an error dict if the task row does not match an active claim token."""
    if row is None:
        return {
            "ok": False,
            "not_found": True,
            "error": f"Task '{task_id}' not found in room '{room}'.",
        }
    if row["status"] != "claimed":
        return {
            "ok": False,
            "stale_claim": True,
            "status": row["status"],
            "error": (
                f"Task '{task_id}' is not actively claimed (status={row['status']}); "
                "lease may have expired or task was already released/completed."
            ),
        }
    if not claim_token or row["claim_token"] != claim_token:
        return {
            "ok": False,
            "stale_claim": True,
            "error": f"Invalid or expired claim_token for task '{task_id}'.",
        }
    if owner_member_id and row["owner_member_id"] != owner_member_id:
        return {
            "ok": False,
            "stale_claim": True,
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
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    _now: float | None = None,
) -> dict[str, Any]:
    """Extend the lease for an actively claimed task using its fencing ``claim_token``."""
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
        )
        if err is not None:
            return err

        assert row is not None
        lease_until = now + lease
        cur = conn.execute(
            """
            UPDATE tasks
            SET lease_until = ?,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND version = ?
            """,
            (lease_until, now, task_id, room, claim_token, int(row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }
        done_ids = _done_ids_in_room(conn, room)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "claim_token": claim_token,
        "lease_until": lease_until,
        "task": _row_to_task(updated, done_ids=done_ids, now=now),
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
                updated_at = ?
            WHERE room = ?
              AND status = 'claimed'
              AND owner_member_id = ?
              AND lease_until > ?
            """,
            (new_until, new_until, now, room, owner_id, now),
        )
        return int(cur.rowcount)


def release_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    owner_member_id: str | None = None,
    reason: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Release a claimed task back to ``open`` status after verifying ``claim_token``."""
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
        )
        if err is not None:
            return err

        assert row is not None
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'open',
                owner_member_id = NULL,
                owner_name = NULL,
                claim_token = NULL,
                lease_until = NULL,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
              AND version = ?
            """,
            (now, task_id, room, claim_token, int(row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_claim": True,
                "error": f"Task '{task_id}' claim changed concurrently.",
            }
        done_ids = _done_ids_in_room(conn, room)
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()

    return {
        "ok": True,
        "released": True,
        "reason": reason.strip() if reason else "",
        "task": _row_to_task(updated, done_ids=done_ids, now=now),
    }


def complete_task(
    hub: BridgeHub,
    room: str,
    *,
    task_id: str,
    claim_token: str,
    sender: MemberIdentity,
    summary: str = "",
    files: list[str] | None = None,
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Mark a claimed task ``done`` (fenced by ``claim_token``) and notify the room."""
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
        )
        if err is not None:
            return err

        assert row is not None
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'done',
                claim_token = NULL,
                lease_until = NULL,
                result_summary = ?,
                result_files_json = ?,
                version = version + 1,
                updated_at = ?,
                completed_at = ?
            WHERE id = ?
              AND room = ?
              AND status = 'claimed'
              AND claim_token = ?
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
        done_ids = {str(r["id"]) for r in all_rows if r["status"] == "done"}
        updated = next(r for r in all_rows if r["id"] == task_id)

        unblocked_ids: list[str] = []
        for other in all_rows:
            if other["id"] == task_id or other["status"] != "open":
                continue
            other_deps = _parse_json_list(other["deps_json"])
            if task_id in other_deps and all(d in done_ids for d in other_deps):
                unblocked_ids.append(str(other["id"]))

    task_dict = _row_to_task(updated, done_ids=done_ids, now=now)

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
        "task": task_dict,
        "unblocked_task_ids": unblocked_ids,
        "message": msg_res.get("message") if msg_res.get("ok") else None,
    }
