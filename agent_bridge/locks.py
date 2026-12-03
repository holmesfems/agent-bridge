"""Cooperative file locks (Issue #4 Phase 2b): all-or-nothing, lease-bound, never waiting.

- ``lock_paths`` takes every requested path or none of them, and never blocks. Since no one
  ever waits while holding a lock, a wait-for cycle (deadlock) cannot form, and a lock that
  is never released still ends with its lease.
- Each path keeps a generation number that grows on every acquisition, so a write that
  carries an old generation can be recognised as stale by whoever checks it.
- Lock-delay (Chubby): a normal ``unlock`` frees the paths at once, but paths whose lease
  ran out (holder crashed or went quiet) stay unclaimable for a while, to give the lost
  holder's late writes time to drain before someone else starts.

These locks stop *agent-bridge members* from stepping on each other. They do not make a
file write safe: the PreToolUse check runs just before the write, and the writer can
still be paused between that check and the write while its lease ends (Kleppmann's
"check then write" race). Treat them as locks for efficiency, not correctness.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any

from .config import get_env_float
from .hub import BridgeHub, MemberIdentity
from .tasks import _immediate_tx

DEFAULT_LOCK_LEASE_SECONDS = 600.0
MAX_LOCK_LEASE_SECONDS = 1800.0
MIN_LOCK_LEASE_SECONDS = 0.05
DEFAULT_LOCK_DELAY_SECONDS = 60.0
MAX_LOCK_DELAY_SECONDS = 300.0
MAX_PATHS_PER_LOCK = 200

LOCKS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_locks (
    room TEXT NOT NULL,
    path_key TEXT NOT NULL,
    path TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0,
    lock_token TEXT,
    owner_member_id TEXT,
    owner_name TEXT,
    lease_until REAL,
    lease_seconds REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (room, path_key)
);
CREATE INDEX IF NOT EXISTS idx_file_locks_token ON file_locks(lock_token);
"""


def ensure_locks_schema(hub: BridgeHub) -> None:
    with hub._connect() as conn:
        conn.executescript(LOCKS_SCHEMA_SQL)


def lock_delay_seconds() -> float:
    raw = get_env_float("AGENT_BRIDGE_LOCK_DELAY_SECONDS", DEFAULT_LOCK_DELAY_SECONDS)
    return max(0.0, min(raw, MAX_LOCK_DELAY_SECONDS))


def _clamp_lease(lease_seconds: float | int) -> float:
    return max(MIN_LOCK_LEASE_SECONDS, min(float(lease_seconds), MAX_LOCK_LEASE_SECONDS))


def normalize_path(path: str, workspace: str) -> tuple[str, str]:
    """Return ``(path_key, display)`` for ``path``, resolved against ``workspace``.

    The key is absolute, case-folded where the OS is case-insensitive, and uses '/' so that
    'src\\a.py', './src/a.py' and the absolute spelling all name the same lock. The display
    form is relative to the workspace when the file is inside it.
    """
    raw = (path or "").strip()
    if not raw:
        raise ValueError("Empty path.")
    base = Path(workspace or os.getcwd())
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    absolute = os.path.normpath(os.path.abspath(str(candidate)))
    key = os.path.normcase(absolute).replace("\\", "/")
    try:
        display = os.path.relpath(absolute, os.path.abspath(str(base)))
    except ValueError:  # another drive on Windows
        display = absolute
    if display.startswith(".."):
        display = absolute
    return key, display.replace("\\", "/")


def _row_state(row: Any, now: float, delay: float) -> tuple[str, float | None]:
    """('free' | 'held' | 'delayed', until) for a lock row."""
    if row is None or row["lock_token"] is None:
        return "free", None
    lease_until = float(row["lease_until"])
    if lease_until > now:
        return "held", lease_until
    if lease_until + delay > now:
        return "delayed", lease_until + delay
    return "free", None


def lock_paths(
    hub: BridgeHub,
    room: str,
    owner: MemberIdentity,
    paths: list[str],
    *,
    workspace: str = "",
    lease_seconds: float = DEFAULT_LOCK_LEASE_SECONDS,
    _now: float | None = None,
) -> dict[str, Any]:
    """Take all of ``paths`` under one new lock token, or none of them. Never waits."""
    if not paths:
        return {"ok": False, "error": "Give at least one path."}
    if len(paths) > MAX_PATHS_PER_LOCK:
        return {"ok": False, "error": f"At most {MAX_PATHS_PER_LOCK} paths per lock."}
    wanted: dict[str, str] = {}
    try:
        for p in paths:
            key, display = normalize_path(str(p), workspace)
            wanted.setdefault(key, display)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    ensure_locks_schema(hub)
    now = time.time() if _now is None else float(_now)
    delay = lock_delay_seconds()
    lease = _clamp_lease(lease_seconds)
    token = f"lk-{uuid.uuid4().hex[:16]}"

    with _immediate_tx(hub) as conn:
        placeholders = ",".join("?" for _ in wanted)
        rows = {
            r["path_key"]: r
            for r in conn.execute(
                f"SELECT * FROM file_locks WHERE room = ? AND path_key IN ({placeholders})",
                (room, *wanted),
            ).fetchall()
        }
        conflicts = []
        for key, display in wanted.items():
            state, until = _row_state(rows.get(key), now, delay)
            if state == "free":
                continue
            row = rows[key]
            conflicts.append(
                {
                    "path": display,
                    "state": state,
                    "owner_member_id": row["owner_member_id"],
                    "owner_name": row["owner_name"],
                    "until": until,
                    "retry_in_seconds": round(until - now, 1) if until else None,
                    "yours": row["owner_member_id"] == owner.member_id,
                }
            )
        if conflicts:
            return {
                "ok": False,
                "conflict": True,
                "conflicts": conflicts,
                "error": (
                    "Some paths are locked or in lock-delay, so nothing was locked "
                    "(all-or-nothing; this call never waits). Retry later or work on other files."
                ),
            }

        granted = []
        for key, display in wanted.items():
            gen = int(rows[key]["generation"]) + 1 if key in rows else 1
            conn.execute(
                """
                INSERT INTO file_locks (
                    room, path_key, path, generation, lock_token, owner_member_id,
                    owner_name, lease_until, lease_seconds, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room, path_key) DO UPDATE SET
                    path = excluded.path,
                    generation = excluded.generation,
                    lock_token = excluded.lock_token,
                    owner_member_id = excluded.owner_member_id,
                    owner_name = excluded.owner_name,
                    lease_until = excluded.lease_until,
                    lease_seconds = excluded.lease_seconds,
                    updated_at = excluded.updated_at
                """,
                (room, key, display, gen, token, owner.member_id, owner.name, now + lease, lease, now),
            )
            granted.append({"path": display, "generation": gen})

    return {
        "ok": True,
        "lock_token": token,
        "lease_until": now + lease,
        "lease_seconds": lease,
        "paths": granted,
        "note": (
            "Advisory lock for peers using agent-bridge. Unlock when done; it also ends with "
            "its lease. It does not make the write itself safe."
        ),
    }


def _held_rows(conn: Any, room: str, token: str) -> list[Any]:
    return conn.execute(
        "SELECT * FROM file_locks WHERE room = ? AND lock_token = ?", (room, token)
    ).fetchall()


def _check_holder(rows: list[Any], token: str, owner_member_id: str, now: float) -> dict[str, Any] | None:
    if not token or not rows:
        return {"ok": False, "stale_lock": True, "error": "Unknown or released lock_token."}
    if any(r["owner_member_id"] != owner_member_id for r in rows):
        return {"ok": False, "stale_lock": True, "error": "This lock belongs to another member."}
    if any(float(r["lease_until"]) <= now for r in rows):
        return {
            "ok": False,
            "stale_lock": True,
            "expired": True,
            "error": "The lock's lease has ended; lock the files again if you still need them.",
        }
    return None


def unlock(
    hub: BridgeHub,
    room: str,
    owner: MemberIdentity,
    lock_token: str,
    *,
    _now: float | None = None,
) -> dict[str, Any]:
    """Release every path of ``lock_token``. Released paths are free at once (no lock-delay)."""
    ensure_locks_schema(hub)
    now = time.time() if _now is None else float(_now)
    with _immediate_tx(hub) as conn:
        rows = _held_rows(conn, room, lock_token)
        err = _check_holder(rows, lock_token, owner.member_id, now)
        if err is not None and not err.get("expired"):
            return err
        # An expired lock can still be released by its holder: that ends its lock-delay early.
        conn.execute(
            """
            UPDATE file_locks
            SET lock_token = NULL, owner_member_id = NULL, owner_name = NULL,
                lease_until = NULL, lease_seconds = NULL, updated_at = ?
            WHERE room = ? AND lock_token = ?
            """,
            (now, room, lock_token),
        )
    return {"ok": True, "released": [r["path"] for r in rows]}


def renew(
    hub: BridgeHub,
    room: str,
    owner: MemberIdentity,
    lock_token: str,
    *,
    lease_seconds: float = DEFAULT_LOCK_LEASE_SECONDS,
    _now: float | None = None,
) -> dict[str, Any]:
    """Extend a lock that has not expired yet."""
    ensure_locks_schema(hub)
    now = time.time() if _now is None else float(_now)
    lease = _clamp_lease(lease_seconds)
    with _immediate_tx(hub) as conn:
        rows = _held_rows(conn, room, lock_token)
        err = _check_holder(rows, lock_token, owner.member_id, now)
        if err is not None:
            return err
        conn.execute(
            """
            UPDATE file_locks SET lease_until = ?, lease_seconds = ?, updated_at = ?
            WHERE room = ? AND lock_token = ?
            """,
            (now + lease, lease, now, room, lock_token),
        )
    return {
        "ok": True,
        "lock_token": lock_token,
        "lease_until": now + lease,
        "paths": [{"path": r["path"], "generation": int(r["generation"])} for r in rows],
    }


def list_locks(hub: BridgeHub, room: str, *, _now: float | None = None) -> list[dict[str, Any]]:
    """Held paths and paths in lock-delay (lock tokens are never shown)."""
    ensure_locks_schema(hub)
    now = time.time() if _now is None else float(_now)
    delay = lock_delay_seconds()
    with hub._connect() as conn:
        rows = conn.execute(
            "SELECT * FROM file_locks WHERE room = ? AND lock_token IS NOT NULL ORDER BY path",
            (room,),
        ).fetchall()
    out = []
    for r in rows:
        state, until = _row_state(r, now, delay)
        if state == "free":
            continue
        out.append(
            {
                "path": r["path"],
                "state": state,
                "owner_member_id": r["owner_member_id"],
                "owner_name": r["owner_name"],
                "generation": int(r["generation"]),
                "until": until,
                "remaining_seconds": round(until - now, 1) if until else None,
            }
        )
    return out


def blocking_lock(
    hub: BridgeHub,
    room: str,
    path: str,
    *,
    workspace: str,
    own_member_ids: list[str],
    client: str | None = None,
    _now: float | None = None,
) -> dict[str, Any] | None:
    """The live lock another member holds on ``path``, or None (for the PreToolUse check).

    ``own_member_ids`` are the writer's own members. When the writer's session is not bound
    to any member (``own_member_ids`` empty), locks held by its own ``client`` are not
    treated as blocking, so an unpaired session is never stopped by its own locks; the cost
    is that two unpaired sessions of the same app do not block each other.
    Lock-delay does not block writes: it only keeps others from taking a new lock.
    """
    now = time.time() if _now is None else float(_now)
    try:
        key, display = normalize_path(path, workspace)
    except ValueError:
        return None
    with hub._connect() as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'file_locks'"
        ).fetchone()
        if not has_table:
            return None
        row = conn.execute(
            "SELECT * FROM file_locks WHERE room = ? AND path_key = ?", (room, key)
        ).fetchone()
    if row is None or row["lock_token"] is None or float(row["lease_until"]) <= now:
        return None
    owner = str(row["owner_member_id"] or "")
    if owner in own_member_ids:
        return None
    if not own_member_ids and client and owner.startswith(f"{client}:"):
        return None
    return {
        "path": display,
        "owner_member_id": owner,
        "owner_name": row["owner_name"],
        "generation": int(row["generation"]),
        "remaining_seconds": round(float(row["lease_until"]) - now, 1),
    }
