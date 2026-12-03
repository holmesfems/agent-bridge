"""Temporary room leader election (Issue #4 Phase 3-A) backed by the SQLite WAL task board.

A room has at most one reserved leader task (``id = 'leader:<room>'``) stored in the
``tasks`` table:
- Whoever holds an active lease on that reserved task is the temporary room leader.
- No voting is needed: SQLite ``BEGIN IMMEDIATE`` serializes claims, and the task's
  monotonic ``generation`` serves as the leader's ``term`` (Raft / Chubby style).
- Normal step-down (``release_leader``) frees leadership immediately.
- Lease expiry (holder crashed or stalled) enforces a Chubby-style ``lock-delay``
  (default 60 s, configurable via ``AGENT_BRIDGE_LEADER_LOCK_DELAY_SECONDS``, max 300 s)
  before a new leader can be elected. The expired former leader can still step down to
  end the lock-delay early.
- ``check_leader_in_tx`` verifies the active leader, ``term``, and lease expiry inside
  a caller's existing ``BEGIN IMMEDIATE`` transaction so Phase 3-B directives cannot be
  fooled by stale leaders even when peers have not heard of a new term yet.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

from . import tasks
from .config import get_env_float
from .hub import BridgeHub, MemberIdentity

LEADER_TASK_PREFIX = "leader:"
LEADER_TASK_TITLE = "[reserved] Temporary room leader"
LEADER_TASK_BODY = "Reserved task for temporary room leader election (term = generation)."

DEFAULT_LEADER_LEASE_SECONDS = tasks.DEFAULT_LEASE_SECONDS
MAX_LEADER_LEASE_SECONDS = tasks.MAX_LEASE_SECONDS
MIN_LEADER_LEASE_SECONDS = tasks.MIN_LEASE_SECONDS
DEFAULT_LEADER_LOCK_DELAY_SECONDS = 60.0
MAX_LEADER_LOCK_DELAY_SECONDS = 300.0


def leader_task_id(room: str) -> str:
    """Return the deterministic reserved task ID for ``room``'s temporary leader."""
    return f"{LEADER_TASK_PREFIX}{room}"


def is_leader_task_id(task_id: str | None) -> bool:
    """Return True if ``task_id`` is a reserved room leader task."""
    return bool(task_id) and str(task_id).startswith(LEADER_TASK_PREFIX)


def leader_lock_delay_seconds() -> float:
    """Return the Chubby-style lock-delay duration after an abnormal leader lease expiry."""
    raw = get_env_float("AGENT_BRIDGE_LEADER_LOCK_DELAY_SECONDS", DEFAULT_LEADER_LOCK_DELAY_SECONDS)
    return max(0.0, min(raw, MAX_LEADER_LOCK_DELAY_SECONDS))


def _clamp_lease(lease_seconds: float | int) -> float:
    return max(MIN_LEADER_LEASE_SECONDS, min(float(lease_seconds), MAX_LEADER_LEASE_SECONDS))


def ensure_leader_schema(hub: BridgeHub) -> None:
    """Ensure the underlying ``tasks`` table exists (call before opening ``_immediate_tx``)."""
    tasks.ensure_tasks_schema(hub)


def _tasks_table_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
    ).fetchone()
    return row is not None


def _leader_row_state(
    row: sqlite3.Row | None,
    now: float,
    delay: float,
) -> tuple[str, float | None]:
    """Return ``('active' | 'delayed' | 'free', until)`` for a leader task row."""
    if row is None or row["status"] != "claimed" or row["lease_until"] is None:
        return "free", None
    lease_until = float(row["lease_until"])
    if lease_until > now:
        return "active", lease_until
    if delay > 0 and lease_until + delay > now:
        return "delayed", lease_until + delay
    return "free", None


def _lookup_member_handle(conn: sqlite3.Connection, room: str, member_id: str | None) -> str | None:
    if not member_id:
        return None
    try:
        row = conn.execute(
            "SELECT handle FROM members WHERE room = ? AND member_id = ?",
            (room, member_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or not row["handle"]:
        return None
    return str(row["handle"])


def _serialize_leader_state(
    conn: sqlite3.Connection,
    room: str,
    row: sqlite3.Row | None,
    *,
    now: float,
    delay: float,
) -> dict[str, Any]:
    """Build a public leader status dict (never exposes ``claim_token``)."""
    current_term = int(row["generation"]) if row is not None else 0
    state, until = _leader_row_state(row, now, delay)
    if state == "active" and row is not None and until is not None:
        member_id = str(row["owner_member_id"])
        name = str(row["owner_name"] or "")
        lease_seconds = float(row["lease_seconds"]) if row["lease_seconds"] is not None else None
        return {
            "room": room,
            "task_id": leader_task_id(room),
            "has_leader": True,
            "status": "active",
            "term": current_term,
            "current_term": current_term,
            "member_id": member_id,
            "name": name,
            "handle": _lookup_member_handle(conn, room, member_id),
            "lease_until": until,
            "lease_seconds": lease_seconds,
            "lease_remaining_seconds": round(max(0.0, until - now), 1),
            "in_lock_delay": False,
            "lock_delay_until": None,
            "lock_delay_remaining_seconds": None,
        }
    if state == "delayed" and row is not None and until is not None:
        prev_id = str(row["owner_member_id"]) if row["owner_member_id"] else None
        prev_name = str(row["owner_name"] or "") if row["owner_name"] else None
        return {
            "room": room,
            "task_id": leader_task_id(room),
            "has_leader": False,
            "status": "lock_delay",
            "term": None,
            "current_term": current_term,
            "member_id": None,
            "name": None,
            "handle": None,
            "lease_until": None,
            "lease_seconds": None,
            "lease_remaining_seconds": None,
            "in_lock_delay": True,
            "lock_delay_until": until,
            "lock_delay_remaining_seconds": round(max(0.0, until - now), 1),
            "previous_member_id": prev_id,
            "previous_name": prev_name,
            "previous_handle": _lookup_member_handle(conn, room, prev_id),
        }
    return {
        "room": room,
        "task_id": leader_task_id(room),
        "has_leader": False,
        "status": "none",
        "term": None,
        "current_term": current_term,
        "member_id": None,
        "name": None,
        "handle": None,
        "lease_until": None,
        "lease_seconds": None,
        "lease_remaining_seconds": None,
        "in_lock_delay": False,
        "lock_delay_until": None,
        "lock_delay_remaining_seconds": None,
    }


def check_leader_in_tx(
    conn: sqlite3.Connection,
    room: str,
    *,
    member_id: str,
    term: int,
    now: float | None = None,
    claim_token: str | None = None,
) -> dict[str, Any]:
    """Verify inside an active ``BEGIN IMMEDIATE`` transaction that ``member_id`` is the
    current active leader of ``room`` for ``term`` with an unexpired lease.

    Designed for Phase 3-B state-changing leader directives so the hub checks leadership
    atomically with the mutation instead of trusting peer-cached terms.
    """
    now_ts = time.time() if now is None else float(now)
    tid = leader_task_id(room)

    if not _tasks_table_exists(conn):
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "no_leader",
            "current_term": 0,
            "current_leader_member_id": None,
            "current_leader_name": None,
            "error": f"Room '{room}' has no active leader.",
        }

    row = conn.execute(
        "SELECT * FROM tasks WHERE room = ? AND id = ?",
        (room, tid),
    ).fetchone()
    if row is None or row["status"] != "claimed":
        cur_term = int(row["generation"]) if row is not None else 0
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "no_leader",
            "current_term": cur_term,
            "current_leader_member_id": None,
            "current_leader_name": None,
            "error": f"Room '{room}' has no active leader (current term: {cur_term}).",
        }

    cur_term = int(row["generation"])
    lease_until = float(row["lease_until"]) if row["lease_until"] is not None else None
    if lease_until is None or lease_until <= now_ts:
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "expired",
            "current_term": cur_term,
            "current_leader_member_id": None,
            "current_leader_name": None,
            "error": (
                f"Leader lease for term {cur_term} in room '{room}' has expired; "
                "re-acquire leadership with bridge_lead before issuing directives."
            ),
        }

    active_owner_id = str(row["owner_member_id"] or "")
    active_owner_name = str(row["owner_name"] or "")

    try:
        requested_term = int(term)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "stale_term",
            "current_term": cur_term,
            "current_leader_member_id": active_owner_id or None,
            "current_leader_name": active_owner_name or None,
            "error": f"Invalid leader term {term!r} (current term is {cur_term}).",
        }

    if requested_term != cur_term:
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "stale_term",
            "current_term": cur_term,
            "current_leader_member_id": active_owner_id or None,
            "current_leader_name": active_owner_name or None,
            "error": (
                f"Stale leader term {requested_term} for room '{room}' "
                f"(current term is {cur_term}, held by '{active_owner_name or active_owner_id}')."
            ),
        }

    clean_member_id = member_id.strip() if member_id else ""
    if not clean_member_id or active_owner_id != clean_member_id:
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "not_leader",
            "current_term": cur_term,
            "current_leader_member_id": active_owner_id or None,
            "current_leader_name": active_owner_name or None,
            "error": (
                f"Member '{clean_member_id}' is not the active leader of room '{room}' "
                f"(current leader is '{active_owner_name or active_owner_id}' at term {cur_term})."
            ),
        }

    if claim_token is not None and row["claim_token"] != claim_token:
        return {
            "ok": False,
            "stale_leader": True,
            "reason": "invalid_token",
            "current_term": cur_term,
            "current_leader_member_id": active_owner_id or None,
            "current_leader_name": active_owner_name or None,
            "error": f"Invalid leader claim_token for room '{room}' (term {cur_term}).",
        }

    return {
        "ok": True,
        "room": room,
        "task_id": tid,
        "leader_member_id": active_owner_id,
        "leader_name": active_owner_name,
        "term": cur_term,
        "lease_until": lease_until,
        "lease_remaining_seconds": round(max(0.0, lease_until - now_ts), 1),
    }


def get_leader(
    hub: BridgeHub,
    room: str,
    *,
    _now: float | None = None,
) -> dict[str, Any]:
    """Read-only view of the current room leader, term, lease, or lock-delay state.

    Never acquires a write lock or creates tables, so UI polling and ``bridge_who`` stay
    completely side-effect free.
    """
    now = time.time() if _now is None else float(_now)
    delay = leader_lock_delay_seconds()
    tid = leader_task_id(room)
    with hub._connect() as conn:
        if not _tasks_table_exists(conn):
            return _serialize_leader_state(conn, room, None, now=now, delay=delay)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, tid),
        ).fetchone()
        return _serialize_leader_state(conn, room, row, now=now, delay=delay)


def claim_or_renew_leader(
    hub: BridgeHub,
    room: str,
    *,
    owner: MemberIdentity,
    lease_seconds: float = DEFAULT_LEADER_LEASE_SECONDS,
    claim_token: str | None = None,
    workspace: str = "",
    announce: bool = True,
    _now: float | None = None,
) -> dict[str, Any]:
    """Become temporary leader for ``room``, or extend your own active leader lease.

    - If no one holds an active lease (and no lock-delay is in effect), claims the
      reserved ``leader:<room>`` task, increments ``term`` (``generation``), and returns
      a fresh private ``claim_token``.
    - If ``owner`` already holds the active lease, extends ``lease_until`` while keeping
      the same ``term`` and ``claim_token`` (validates ``claim_token`` if provided).
    - If another member holds the active lease, returns ``conflict=True``.
    - If the previous lease expired and is still in ``lock-delay``, returns
      ``conflict=True, in_lock_delay=True`` with ``retry_in_seconds``.
    """
    owner_id = owner.member_id.strip() if owner.member_id else ""
    if not owner_id:
        return {"ok": False, "error": "owner.member_id is required."}

    lease = _clamp_lease(lease_seconds)
    ensure_leader_schema(hub)
    now = time.time() if _now is None else float(_now)
    delay = leader_lock_delay_seconds()
    tid = leader_task_id(room)
    clean_name = owner.name.strip() if owner.name else owner_id

    elected = False
    renewed = False
    returned_token = ""
    returned_term = 0
    lease_until = now + lease
    leader_info: dict[str, Any] = {}

    with tasks._immediate_tx(hub) as conn:
        hub._ensure_room(conn, room, workspace, now)
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, tid),
        ).fetchone()
        state, until = _leader_row_state(row, now, delay)

        if state == "active" and row is not None:
            if row["owner_member_id"] == owner_id:
                existing_token = str(row["claim_token"] or "")
                if claim_token is not None and claim_token != existing_token:
                    return {
                        "ok": False,
                        "stale_leader": True,
                        "reason": "invalid_token",
                        "current_term": int(row["generation"]),
                        "error": f"Invalid leader claim_token for room '{room}'.",
                    }
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET lease_until = ?,
                        lease_seconds = ?,
                        owner_name = ?,
                        version = version + 1,
                        updated_at = ?
                    WHERE id = ?
                      AND room = ?
                      AND status = 'claimed'
                      AND owner_member_id = ?
                      AND version = ?
                    """,
                    (lease_until, lease, clean_name, now, tid, room, owner_id, int(row["version"])),
                )
                if cur.rowcount != 1:
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": f"Leader state for room '{room}' changed concurrently.",
                    }
                updated = conn.execute(
                    "SELECT * FROM tasks WHERE room = ? AND id = ?",
                    (room, tid),
                ).fetchone()
                renewed = True
                returned_token = existing_token
                returned_term = int(updated["generation"])
                leader_info = _serialize_leader_state(conn, room, updated, now=now, delay=delay)
            else:
                current_info = _serialize_leader_state(conn, room, row, now=now, delay=delay)
                return {
                    "ok": False,
                    "conflict": True,
                    "reason": "already_led",
                    "leader": current_info,
                    "error": (
                        f"Room '{room}' is already led by "
                        f"'{current_info['handle'] or current_info['name'] or current_info['member_id']}' "
                        f"(term {current_info['term']}, {current_info['lease_remaining_seconds']}s left)."
                    ),
                }

        elif state == "delayed" and row is not None and until is not None:
            current_info = _serialize_leader_state(conn, room, row, now=now, delay=delay)
            retry_in = round(max(0.0, until - now), 1)
            return {
                "ok": False,
                "conflict": True,
                "in_lock_delay": True,
                "reason": "lock_delay",
                "current_term": int(row["generation"]),
                "lock_delay_until": until,
                "retry_in_seconds": retry_in,
                "leader": current_info,
                "error": (
                    f"Previous leader lease in room '{room}' (term {row['generation']}) expired; "
                    f"in lock-delay for {retry_in}s to let late actions drain before a new leader "
                    "takes over (the expired holder can call bridge_step_down to end lock-delay early)."
                ),
            }

        else:
            new_token = f"ld-{uuid.uuid4().hex[:16]}"
            if row is None:
                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, room, title, body, deps_json, status,
                        owner_member_id, owner_name, claim_token,
                        lease_until, lease_seconds, generation,
                        approval_id, status_reason, version, created_by,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, '[]', 'claimed', ?, ?, ?, ?, ?, 1, NULL, '', 1, ?, ?, ?)
                    """,
                    (
                        tid,
                        room,
                        LEADER_TASK_TITLE,
                        LEADER_TASK_BODY,
                        owner_id,
                        clean_name,
                        new_token,
                        lease_until,
                        lease,
                        owner_id,
                        now,
                        now,
                    ),
                )
            else:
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
                        version = version + 1,
                        updated_at = ?
                    WHERE id = ?
                      AND room = ?
                      AND version = ?
                    """,
                    (
                        owner_id,
                        clean_name,
                        new_token,
                        lease_until,
                        lease,
                        now,
                        tid,
                        room,
                        int(row["version"]),
                    ),
                )
                if cur.rowcount != 1:
                    return {
                        "ok": False,
                        "conflict": True,
                        "error": f"Leader state for room '{room}' changed concurrently.",
                    }
            updated = conn.execute(
                "SELECT * FROM tasks WHERE room = ? AND id = ?",
                (room, tid),
            ).fetchone()
            elected = True
            returned_token = new_token
            returned_term = int(updated["generation"])
            leader_info = _serialize_leader_state(conn, room, updated, now=now, delay=delay)

    msg_obj: dict[str, Any] | None = None
    if elected and announce:
        label = leader_info.get("handle") or clean_name
        lease_disp = int(round(lease)) if lease >= 1 else round(lease, 2)
        msg_res = hub.send_message(
            room,
            owner,
            to="all",
            body=(
                f"[leader elected] {label} is now temporary room leader "
                f"(term {returned_term}, lease {lease_disp}s)."
            ),
            kind="task",
            expect_reply=False,
            workspace=workspace,
        )
        msg_obj = msg_res.get("message") if msg_res.get("ok") else None

    return {
        "ok": True,
        "elected": elected,
        "renewed": renewed,
        "task_id": tid,
        "term": returned_term,
        "claim_token": returned_token,
        "lease_until": lease_until,
        "lease_seconds": lease,
        "leader": leader_info,
        "message": msg_obj,
    }


def release_leader(
    hub: BridgeHub,
    room: str,
    *,
    owner: MemberIdentity,
    claim_token: str | None = None,
    term: int | None = None,
    reason: str = "",
    workspace: str = "",
    announce: bool = True,
    _now: float | None = None,
) -> dict[str, Any]:
    """Step down as temporary leader of ``room``, freeing leadership immediately (no lock-delay).

    If the caller's own lease recently expired and is in ``lock-delay``, stepping down still
    succeeds and ends the lock-delay early so a peer can take over immediately.
    """
    owner_id = owner.member_id.strip() if owner.member_id else ""
    if not owner_id:
        return {"ok": False, "error": "owner.member_id is required."}

    ensure_leader_schema(hub)
    now = time.time() if _now is None else float(_now)
    delay = leader_lock_delay_seconds()
    tid = leader_task_id(room)
    clean_reason = reason.strip() if reason else ""

    ended_lock_delay = False
    released_term = 0
    handle_before: str | None = None

    with tasks._immediate_tx(hub) as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, tid),
        ).fetchone()
        if row is None or row["status"] != "claimed":
            cur_term = int(row["generation"]) if row is not None else 0
            return {
                "ok": False,
                "stale_leader": True,
                "reason": "no_leader",
                "current_term": cur_term,
                "error": f"Room '{room}' has no active leader to release.",
            }

        cur_term = int(row["generation"])
        if row["owner_member_id"] != owner_id:
            return {
                "ok": False,
                "stale_leader": True,
                "reason": "not_leader",
                "current_term": cur_term,
                "error": (
                    f"Only the current leader ('{row['owner_name'] or row['owner_member_id']}') "
                    f"can step down in room '{room}'."
                ),
            }

        if term is not None and int(term) != cur_term:
            return {
                "ok": False,
                "stale_leader": True,
                "reason": "stale_term",
                "current_term": cur_term,
                "error": f"Stale leader term {term} for room '{room}' (current term is {cur_term}).",
            }

        if claim_token is not None and row["claim_token"] != claim_token:
            return {
                "ok": False,
                "stale_leader": True,
                "reason": "invalid_token",
                "current_term": cur_term,
                "error": f"Invalid leader claim_token for room '{room}'.",
            }

        state, _ = _leader_row_state(row, now, delay)
        if state == "free":
            return {
                "ok": False,
                "stale_leader": True,
                "reason": "expired",
                "current_term": cur_term,
                "error": f"Your leader lease for room '{room}' (term {cur_term}) already expired.",
            }
        ended_lock_delay = state == "delayed"
        handle_before = _lookup_member_handle(conn, room, owner_id)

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
              AND owner_member_id = ?
              AND version = ?
            """,
            (clean_reason, now, tid, room, owner_id, int(row["version"])),
        )
        if cur.rowcount != 1:
            return {
                "ok": False,
                "stale_leader": True,
                "error": f"Leader state for room '{room}' changed concurrently.",
            }
        updated = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id = ?",
            (room, tid),
        ).fetchone()
        released_term = cur_term
        leader_info = _serialize_leader_state(conn, room, updated, now=now, delay=delay)

    msg_obj: dict[str, Any] | None = None
    if announce:
        label = handle_before or owner.name or owner_id
        body = f"[leader step-down] {label} stepped down as temporary room leader (term {released_term})."
        if clean_reason:
            body += f"\n{clean_reason}"
        msg_res = hub.send_message(
            room,
            owner,
            to="all",
            body=body,
            kind="task",
            expect_reply=False,
            workspace=workspace,
        )
        msg_obj = msg_res.get("message") if msg_res.get("ok") else None

    return {
        "ok": True,
        "released": True,
        "ended_lock_delay": ended_lock_delay,
        "term": released_term,
        "reason": clean_reason,
        "leader": leader_info,
        "message": msg_obj,
    }
