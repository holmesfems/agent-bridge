"""Term-fenced leader directives (Issue #4 Phase 3-B).

A leader (Phase 3-A: whoever holds the room's ``leader:<room>`` task; its ``generation`` is
the term) can change other members' work through directives. A follower that has not yet
heard of a newer term cannot be trusted to reject an old leader's order, so the hub does
the check instead: every directive runs ``leader.check_leader_in_tx`` inside the same
``BEGIN IMMEDIATE`` transaction that changes the task. If the caller is not the current
leader, quotes a stale term, or the leader lease has lapsed, nothing changes.

Directives:
- ``assign``: reserve an ``open`` task for one member. Only that member can claim it
  (``bridge_claim`` refuses everyone else, and the oldest-ready pick skips it). The
  reservation is cleared when the task is claimed, revoked or ended. No claim_token is
  minted here, so no token ever travels through a message.
- ``revoke``: take back a ``claimed`` or waiting task and return it to ``open``. The old
  owner's claim_token stops working at once; the next claim gets ``generation + 1``.
- ``cancel``: end an ``open``, ``claimed`` or waiting task as ``canceled``.
- ``cfp`` / ``award``: run ``bids.open_cfp`` / ``bids.award_bid`` with the same leader
  check inside their transaction. A leader may award a CFP that an earlier leader (or any
  member) opened, so CFPs are not orphaned by a change of leader.

What is fenced is the *issuing* of a directive. Its effects stay valid after the leader
changes: a task assigned in term 3 stays assigned in term 4 until someone changes it.
Directives never extend the leader lease (only ``bridge_lead`` does), so being active
does not count as being alive.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Callable

from . import bids, leader, tasks
from .hub import BridgeHub, MemberIdentity

DIRECTIVE_ACTIONS: tuple[str, ...] = ("assign", "revoke", "cancel", "cfp", "award")
REVOCABLE_STATUSES: tuple[str, ...] = ("claimed", *tasks.WAITING_STATUSES)
CANCELABLE_STATUSES: tuple[str, ...] = ("open", "claimed", *tasks.WAITING_STATUSES)


def _leader_guard(
    room: str, member_id: str, term: int
) -> Callable[[sqlite3.Connection, float], dict[str, Any] | None]:
    """Return a guard for ``bids`` that refuses unless ``member_id`` leads ``room`` in ``term``."""

    def guard(conn: sqlite3.Connection, now: float) -> dict[str, Any] | None:
        check = leader.check_leader_in_tx(conn, room, member_id=member_id, term=term, now=now)
        return None if check.get("ok") else check

    return guard


def _announce(
    hub: BridgeHub,
    room: str,
    sender: MemberIdentity,
    *,
    term: int,
    action: str,
    text: str,
    reason: str,
    workspace: str,
) -> dict[str, Any] | None:
    """Post the directive to the room, tagged with its term (a record, not the safety check)."""
    lines = [f"[directive term {term}] {action}: {text}"]
    if reason:
        lines.append(reason)
    res = hub.send_message(
        room,
        sender,
        to="all",
        body="\n".join(lines),
        kind="directive",
        expect_reply=False,
        workspace=workspace,
    )
    return res.get("message") if res.get("ok") else None


def issue(
    hub: BridgeHub,
    room: str,
    *,
    sender: MemberIdentity,
    action: str,
    term: int,
    task_id: str | None = None,
    member: str | None = None,
    reason: str = "",
    cfp_id: str | None = None,
    bid_id: str | None = None,
    criteria: str = "",
    desired_skills: list[str] | None = None,
    reply_by_seconds: float = bids.DEFAULT_REPLY_BY_SECONDS,
    lease_seconds: float | None = None,
    on_no_bids: str = "open",
    workspace: str = "",
    _now: float | None = None,
) -> dict[str, Any]:
    """Issue one leader directive; the hub checks leader, term and lease in the same transaction."""
    act = (action or "").strip().lower()
    if act not in DIRECTIVE_ACTIONS:
        return {
            "ok": False,
            "error": f"Invalid action '{action}'. Must be one of: {', '.join(DIRECTIVE_ACTIONS)}.",
        }
    try:
        term_int = int(term)
    except (TypeError, ValueError):
        return {"ok": False, "error": "term must be an integer (see bridge_leader)."}
    clean_reason = reason.strip() if reason else ""
    now = time.time() if _now is None else float(_now)
    guard = _leader_guard(room, sender.member_id, term_int)

    if act == "cfp":
        if not task_id:
            return {"ok": False, "error": "task_id is required for 'cfp'."}
        res = bids.open_cfp(
            hub, room, task_id=task_id, manager=sender, criteria=criteria,
            desired_skills=desired_skills, reply_by_seconds=reply_by_seconds,
            lease_seconds=lease_seconds if lease_seconds is not None else tasks.DEFAULT_LEASE_SECONDS,
            on_no_bids=on_no_bids, workspace=workspace, guard=guard, _now=now,
        )
        return _tag(res, act, term_int)
    if act == "award":
        if not cfp_id or not bid_id:
            return {"ok": False, "error": "cfp_id and bid_id are required for 'award'."}
        res = bids.award_bid(
            hub, room, cfp_id=cfp_id, bid_id=bid_id, manager=sender,
            lease_seconds=lease_seconds, reason=clean_reason, workspace=workspace,
            guard=guard, manager_override=True, _now=now,
        )
        return _tag(res, act, term_int)

    if not task_id or not task_id.strip():
        return {"ok": False, "error": f"task_id is required for '{act}'."}
    tid = task_id.strip()
    if tid.startswith(leader.LEADER_TASK_PREFIX):
        return {
            "ok": False,
            "forbidden": True,
            "error": "The leader task cannot be the target of a directive (use bridge_lead / step down).",
        }

    target_id = target_name = None
    if act == "assign":
        if not member or not member.strip():
            return {"ok": False, "error": "member is required for 'assign' (handle or member_id)."}
        target_id, target_name = _resolve_target(hub, room, member.strip())
        if target_id is None:
            return {
                "ok": False,
                "not_found": True,
                "error": f"Member '{member}' is not in room '{room}'.",
            }
    elif not clean_reason:
        return {"ok": False, "error": f"A reason is required for '{act}'; it is announced to the room."}

    leader.ensure_leader_schema(hub)
    tasks.ensure_tasks_schema(hub)
    with tasks._immediate_tx(hub) as conn:
        check = leader.check_leader_in_tx(conn, room, member_id=sender.member_id, term=term_int, now=now)
        if not check.get("ok"):
            return {**check, "action": act, "term": term_int}
        tasks._reclaim_expired_in_tx(conn, room, now)
        row = conn.execute("SELECT * FROM tasks WHERE room = ? AND id = ?", (room, tid)).fetchone()
        if row is None:
            return {"ok": False, "not_found": True, "error": f"Task '{tid}' not found in room '{room}'."}
        status = str(row["status"])

        if act == "assign":
            if status != "open":
                return _conflict(tid, status, "only an 'open' task can be assigned (revoke it first)")
            cur = conn.execute(
                """
                UPDATE tasks
                SET assigned_to = ?, assigned_name = ?, assigned_term = ?,
                    version = version + 1, updated_at = ?
                WHERE id = ? AND room = ? AND status = 'open' AND version = ?
                """,
                (target_id, target_name, term_int, now, tid, room, int(row["version"])),
            )
        elif act == "revoke":
            if status not in REVOCABLE_STATUSES:
                return _conflict(tid, status, f"only {', '.join(REVOCABLE_STATUSES)} tasks can be revoked")
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'open', owner_member_id = NULL, owner_name = NULL,
                    claim_token = NULL, lease_until = NULL, lease_seconds = NULL,
                    approval_id = NULL, status_reason = ?,
                    assigned_to = NULL, assigned_name = NULL, assigned_term = NULL,
                    version = version + 1, updated_at = ?
                WHERE id = ? AND room = ? AND status = ? AND version = ?
                """,
                (clean_reason, now, tid, room, status, int(row["version"])),
            )
        else:  # cancel
            if status not in CANCELABLE_STATUSES:
                return _conflict(tid, status, f"only {', '.join(CANCELABLE_STATUSES)} tasks can be canceled")
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'canceled', owner_member_id = NULL, owner_name = NULL,
                    claim_token = NULL, lease_until = NULL, lease_seconds = NULL,
                    status_reason = ?,
                    assigned_to = NULL, assigned_name = NULL, assigned_term = NULL,
                    version = version + 1, updated_at = ?, completed_at = ?
                WHERE id = ? AND room = ? AND status = ? AND version = ?
                """,
                (clean_reason, now, now, tid, room, status, int(row["version"])),
            )
        if cur.rowcount != 1:
            return {"ok": False, "conflict": True, "error": f"Task '{tid}' was modified concurrently."}

        all_rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? ORDER BY created_at ASC, id ASC", (room,)
        ).fetchall()
        status_by_id = {str(r["id"]): str(r["status"]) for r in all_rows}
        updated = next(r for r in all_rows if r["id"] == tid)

    task_dict = tasks._row_to_task(updated, status_by_id=status_by_id, now=now)
    if act == "assign":
        text = f"{tid} ({task_dict['title']}) -> {target_name or target_id}"
    else:
        prev_owner = row["owner_name"] or row["owner_member_id"]
        text = f"{tid} ({task_dict['title']})" + (f", was held by {prev_owner}" if prev_owner else "")
    message = _announce(
        hub, room, sender, term=term_int, action=act, text=text,
        reason=clean_reason, workspace=workspace,
    )
    return {"ok": True, "action": act, "term": term_int, "task": task_dict, "message": message}


def _resolve_target(hub: BridgeHub, room: str, member: str) -> tuple[str | None, str | None]:
    """Map a handle, member_id or unique client name to ``(member_id, display name)``."""
    members = hub.list_members(room, include_offline=True)
    resolved = hub.resolve_member(room, member) or member
    for m in members:
        if m.get("member_id") == resolved:
            return str(m["member_id"]), str(m.get("handle") or m.get("name") or m["member_id"])
    by_client = [m for m in members if m.get("client") == member and m.get("online")]
    if len(by_client) == 1:
        m = by_client[0]
        return str(m["member_id"]), str(m.get("handle") or m.get("name") or m["member_id"])
    return None, None


def _conflict(task_id: str, status: str, why: str) -> dict[str, Any]:
    return {
        "ok": False,
        "conflict": True,
        "status": status,
        "error": f"Task '{task_id}' is '{status}': {why}.",
    }


def _tag(res: dict[str, Any], action: str, term: int) -> dict[str, Any]:
    return {**res, "action": action, "term": term}
