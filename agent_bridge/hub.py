"""SQLite WAL-backed shared hub for N-agent peer-to-peer collaboration."""

from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import (
    CLIENT_ALIASES,
    DEFAULT_LAUNCH_COOLDOWN_SECONDS,
    DEFAULT_MAX_TURNS,
    DEFAULT_STALL_LOOKBACK_SECONDS,
    DEFAULT_STALL_SECONDS,
    DEFAULT_THREAD_RATE_LIMIT,
    DEFAULT_THREAD_RATE_WINDOW_SECONDS,
    MAX_ALLOWED_TURNS,
    ONLINE_TTL_SECONDS,
    get_db_path,
    get_env_float,
    get_env_int,
    normalize_client,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rooms (
    room TEXT PRIMARY KEY,
    workspace TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    member_id TEXT PRIMARY KEY,
    room TEXT NOT NULL,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    workspace TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    pid INTEGER,
    last_seen REAL NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_members_room ON members(room, last_seen);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    from_member_id TEXT NOT NULL,
    from_client TEXT NOT NULL,
    from_name TEXT NOT NULL,
    to_target TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    files_json TEXT NOT NULL DEFAULT '[]',
    expect_reply INTEGER NOT NULL DEFAULT 1,
    turn INTEGER NOT NULL DEFAULT 1,
    max_turns INTEGER NOT NULL DEFAULT 6,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_room_id ON messages(room, id);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(room, thread_id, id);

CREATE TABLE IF NOT EXISTS message_reads (
    message_id INTEGER NOT NULL,
    reader_key TEXT NOT NULL,
    read_at REAL NOT NULL,
    PRIMARY KEY (message_id, reader_key)
);

CREATE TABLE IF NOT EXISTS hook_deliveries (
    message_id INTEGER NOT NULL,
    session_key TEXT NOT NULL,
    event TEXT NOT NULL,
    delivered_at REAL NOT NULL,
    PRIMARY KEY (message_id, session_key)
);

CREATE TABLE IF NOT EXISTS hook_stop_counts (
    session_key TEXT NOT NULL,
    turn_token TEXT NOT NULL,
    count INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_key, turn_token)
);

CREATE TABLE IF NOT EXISTS hook_hints (
    message_id INTEGER NOT NULL,
    session_key TEXT NOT NULL,
    hinted_at REAL NOT NULL,
    PRIMARY KEY (message_id, session_key)
);

CREATE TABLE IF NOT EXISTS launch_log (
    room TEXT NOT NULL,
    target_client TEXT NOT NULL,
    launched_at REAL NOT NULL,
    launcher TEXT NOT NULL,
    command_preview TEXT NOT NULL,
    PRIMARY KEY (room, target_client)
);

CREATE TABLE IF NOT EXISTS wait_rearm_state (
    room TEXT NOT NULL,
    session_key TEXT NOT NULL,
    last_prompted_msg_id INTEGER,
    paused INTEGER NOT NULL DEFAULT 0,
    pause_reason TEXT NOT NULL DEFAULT '',
    enrolled INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (room, session_key)
);
"""


def _normalize_target(to: str | None) -> str:
    if not to or not to.strip():
        return "all"
    raw = to.strip()
    if raw.lower() in ("all", "*", "everyone", "room"):
        return "all"
    # Preserve custom member names if they aren't a known client alias
    lowered = raw.lower()
    normalized = normalize_client(lowered)
    if normalized != lowered:
        return normalized
    return raw


def _format_minutes(seconds: float) -> str:
    minutes = seconds / 60.0
    return f"{minutes:g} min" if minutes >= 1 else f"{seconds:g} s"


def _is_reserved_target(name: str) -> bool:
    """Names that ``send_message`` already reads as 'everyone' or as a whole client."""
    lowered = name.strip().lower()
    return lowered in ("all", "*", "everyone", "room") or lowered in CLIENT_ALIASES


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    try:
        files = json.loads(row["files_json"]) if row["files_json"] else []
    except json.JSONDecodeError:
        files = []
    return {
        "id": row["id"],
        "room": row["room"],
        "thread_id": row["thread_id"],
        "from_member_id": row["from_member_id"],
        "from_client": row["from_client"],
        "from_name": row["from_name"],
        "to": row["to_target"],
        "kind": row["kind"],
        "body": row["body"],
        "files": files,
        "expect_reply": bool(row["expect_reply"]),
        "turn": row["turn"],
        "max_turns": row["max_turns"],
        "created_at": row["created_at"],
    }


def _is_hook_member(member_id: str) -> bool:
    return ":hook:" in member_id


def _is_wait_member(member_id: str) -> bool:
    return member_id.endswith(":wait") or ":wait:" in member_id


def normalize_session_ref(client: str, session: str | None) -> tuple[str | None, str | None]:
    """Normalize a raw session ID or ``<client>:<session_id>`` key into ``(session_key, session_id)``."""
    if not session:
        return None, None
    raw = session.strip()
    if not raw:
        return None, None
    norm_client = normalize_client(client)
    prefix = f"{norm_client}:"
    if raw.startswith(prefix):
        session_id = raw[len(prefix) :].strip()
    else:
        session_id = raw
    if not session_id:
        return None, None
    return f"{norm_client}:{session_id}", session_id


def waiter_member_id(client: str, session: str | None = None) -> str:
    """Return the member_id used by a CLI ``wait`` listener (per-session when ``session`` is set)."""
    norm_client = normalize_client(client)
    _, session_id = normalize_session_ref(norm_client, session)
    if session_id:
        return f"{norm_client}:wait:{session_id}"
    return f"{norm_client}:wait"


def is_pid_alive(pid: int | None) -> bool:
    """Return True if a local OS process with ``pid`` currently exists."""
    if pid is None or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class MemberIdentity:
    member_id: str
    client: str
    name: str


def normalize_skills(skills: list[str]) -> list[str]:
    """Keep distinct nonblank labels in the order the member supplied."""
    return list(dict.fromkeys(label.strip() for label in skills if label.strip()))


class BridgeHub:
    """Thread- and multi-process-safe SQLite WAL message hub."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(members)").fetchall()}
            # Columns added after the first release; older hub.db files get them in place.
            if "skills_json" not in cols:
                conn.execute("ALTER TABLE members ADD COLUMN skills_json TEXT NOT NULL DEFAULT '[]'")
            if "handle" not in cols:
                conn.execute("ALTER TABLE members ADD COLUMN handle TEXT")
            if "session_key" not in cols:
                conn.execute("ALTER TABLE members ADD COLUMN session_key TEXT")

    def _assign_handle(
        self,
        conn: sqlite3.Connection,
        room: str,
        member_id: str,
        client: str,
        name: str,
        now: float,
    ) -> str | None:
        """Pick a handle unique among the room's online members (hook/wait rows get none).

        A custom ``name`` (one that is not just the client name) is used as is when free;
        otherwise ``<client>#N`` with the smallest free N. An existing handle is kept while
        no other online member holds it, so a peer's address stays stable across re-joins.
        """
        if _is_hook_member(member_id) or _is_wait_member(member_id):
            return None
        cutoff = now - ONLINE_TTL_SECONDS
        taken = {
            r["handle"]
            for r in conn.execute(
                """
                SELECT handle FROM members
                WHERE room = ? AND member_id != ? AND handle IS NOT NULL
                  AND status != 'offline' AND last_seen >= ?
                """,
                (room, member_id, cutoff),
            ).fetchall()
        }
        row = conn.execute(
            "SELECT handle, room FROM members WHERE member_id = ?", (member_id,)
        ).fetchone()
        if row and row["handle"] and row["room"] == room and row["handle"] not in taken:
            if name == client or row["handle"] == name:
                return row["handle"]
        if name and name != client and name not in taken and not _is_reserved_target(name):
            return name
        n = 1
        while f"{client}#{n}" in taken:
            n += 1
        return f"{client}#{n}"

    def bind_session(self, member_id: str, session_key: str | None) -> None:
        """Record which host session (hook ``session_key``) an MCP/CLI member belongs to."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE members SET session_key = ? WHERE member_id = ?",
                (session_key or None, member_id),
            )

    def auto_bind_session(self, room: str, client: str, session_key: str) -> str | None:
        """Bind ``session_key`` to the room's MCP member of ``client`` when that is unambiguous.

        Only binds when exactly one online, still-unbound MCP member of the client exists and
        this is the only online hook session of the client in the room. Returns the bound
        member_id, or None when the pairing could be wrong (then direct messages to that
        member are simply not hook-delivered, per the safe default).
        """
        norm_client = normalize_client(client)
        cutoff = time.time() - ONLINE_TTL_SECONDS
        with self._connect() as conn:
            already = conn.execute(
                """
                SELECT member_id FROM members
                WHERE room = ? AND session_key = ?
                  AND member_id NOT LIKE '%:wait' AND member_id NOT LIKE '%:wait:%'
                """,
                (room, session_key),
            ).fetchone()
            if already:
                return already["member_id"]
            rows = conn.execute(
                """
                SELECT member_id, session_key FROM members
                WHERE room = ? AND client = ? AND status != 'offline' AND last_seen >= ?
                """,
                (room, norm_client, cutoff),
            ).fetchall()
            mcp = [r for r in rows if ":mcp:" in r["member_id"]]
            hooks = [r for r in rows if _is_hook_member(r["member_id"])]
            if len(mcp) != 1 or mcp[0]["session_key"] or len(hooks) != 1:
                return None
            if hooks[0]["member_id"] != f"{norm_client}:hook:{session_key.split(':', 1)[-1]}":
                return None
            conn.execute(
                "UPDATE members SET session_key = ? WHERE member_id = ?",
                (session_key, mcp[0]["member_id"]),
            )
            return mcp[0]["member_id"]

    def _session_member_ids(self, conn: sqlite3.Connection, session_key: str) -> list[str]:
        rows = conn.execute(
            "SELECT member_id FROM members WHERE session_key = ?", (session_key,)
        ).fetchall()
        return [r["member_id"] for r in rows]

    def resolve_member(self, room: str, target: str) -> str | None:
        """Map a handle or member_id in ``room`` to its member_id (None if it is neither)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT member_id FROM members WHERE room = ? AND (member_id = ? OR handle = ?)
                ORDER BY (member_id = ?) DESC, last_seen DESC LIMIT 1
                """,
                (room, target, target, target),
            ).fetchone()
        return row["member_id"] if row else None

    def _ensure_room(self, conn: sqlite3.Connection, room: str, workspace: str, now: float) -> None:
        conn.execute(
            """
            INSERT INTO rooms (room, workspace, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(room) DO UPDATE SET
                workspace = CASE WHEN excluded.workspace != '' THEN excluded.workspace ELSE rooms.workspace END,
                updated_at = excluded.updated_at
            """,
            (room, workspace, now, now),
        )

    def join_room(
        self,
        room: str,
        identity: MemberIdentity,
        workspace: str = "",
        status: str = "active",
        pid: int | None = None,
        session_key: str | None = None,
        skills: list[str] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        skills_json = json.dumps(normalize_skills(skills)) if skills is not None else None
        pid_val = pid if pid is not None else os.getpid()
        norm_client = normalize_client(identity.client)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_room(conn, room, workspace, now)
            handle = self._assign_handle(conn, room, identity.member_id, norm_client, identity.name, now)
            conn.execute(
                """
                INSERT INTO members (member_id, room, client, name, workspace, status, pid, last_seen, created_at, handle, session_key, skills_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, '[]'))
                ON CONFLICT(member_id) DO UPDATE SET
                    room = excluded.room,
                    client = excluded.client,
                    name = excluded.name,
                    workspace = CASE WHEN excluded.workspace != '' THEN excluded.workspace ELSE members.workspace END,
                    status = excluded.status,
                    pid = excluded.pid,
                    last_seen = excluded.last_seen,
                    handle = excluded.handle,
                    session_key = COALESCE(excluded.session_key, members.session_key),
                    skills_json = CASE WHEN ? IS NULL AND members.room = excluded.room
                        THEN members.skills_json ELSE excluded.skills_json END
                """,
                (
                    identity.member_id,
                    room,
                    norm_client,
                    identity.name,
                    workspace,
                    status,
                    pid_val,
                    now,
                    now,
                    handle,
                    session_key or None,
                    skills_json,
                    skills_json,
                ),
            )
            profile = conn.execute("SELECT skills_json FROM members WHERE member_id = ?", (identity.member_id,)).fetchone()
        return {
            "skills": json.loads(profile["skills_json"]),
            "member_id": identity.member_id,
            "room": room,
            "client": norm_client,
            "name": identity.name,
            "handle": handle,
            "workspace": workspace,
            "status": status,
            "last_seen": now,
        }

    def set_status(self, member_id: str, status: str) -> None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "UPDATE members SET status = ?, last_seen = ? WHERE member_id = ?",
                (status, now, member_id),
            )

    def list_members(
        self,
        room: str,
        *,
        include_offline: bool = False,
        online_ttl: float = ONLINE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        """List room members.

        A host agent shows up twice in the hub: once as its MCP server process
        (``<client>:mcp:<id>``) and once per hook session (``<client>:hook:<session>``).
        Hook entries are folded into the most recently seen MCP/CLI entry with the same
        client and name, so each agent is listed once and hook activity keeps it online.
        """
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM members WHERE room = ? ORDER BY last_seen DESC",
                (room,),
            ).fetchall()

        entries: list[dict[str, Any]] = []
        primary_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            if _is_hook_member(row["member_id"]):
                continue
            entry = {"row": row, "last_seen": float(row["last_seen"]), "hook_sessions": []}
            entries.append(entry)
            primary_by_key.setdefault((row["client"], row["name"]), entry)
        for row in rows:
            if not _is_hook_member(row["member_id"]):
                continue
            primary = primary_by_key.get((row["client"], row["name"]))
            if primary is None:
                entries.append({"row": row, "last_seen": float(row["last_seen"]), "hook_sessions": []})
                continue
            primary["hook_sessions"].append(row["member_id"])
            primary["last_seen"] = max(primary["last_seen"], float(row["last_seen"]))

        entries.sort(key=lambda e: e["last_seen"], reverse=True)
        result: list[dict[str, Any]] = []
        for entry in entries:
            row = entry["row"]
            age = max(0.0, now - entry["last_seen"])
            online = (row["status"] != "offline") and (age <= online_ttl)
            if not include_offline and not online:
                continue
            item: dict[str, Any] = {
                "member_id": row["member_id"],
                "room": row["room"],
                "client": row["client"],
                "name": row["name"],
                "handle": row["handle"],
                "workspace": row["workspace"],
                "status": row["status"] if online else "offline",
                "skills": json.loads(row["skills_json"]),
                "online": online,
                "last_seen_ago_seconds": round(age, 1),
            }
            if entry["hook_sessions"]:
                item["hook_sessions"] = entry["hook_sessions"]
            result.append(item)
        return result

    def find_target_rooms(
        self,
        target: str,
        *,
        exclude_room: str | None = None,
        online_ttl: float = ONLINE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        """Return other rooms where ``target`` (client, name or member_id) is currently online."""
        norm = _normalize_target(target)
        if norm == "all":
            return []
        cutoff = time.time() - online_ttl
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT room, workspace, MAX(last_seen) AS last_seen FROM members
                WHERE status != 'offline' AND last_seen >= ?
                  AND (client = ? OR name = ? OR member_id = ? OR handle = ?)
                GROUP BY room ORDER BY last_seen DESC
                """,
                (cutoff, norm, norm, norm, norm),
            ).fetchall()
        now = time.time()
        return [
            {
                "room": r["room"],
                "workspace": r["workspace"],
                "last_seen_ago_seconds": round(max(0.0, now - float(r["last_seen"])), 1),
            }
            for r in rows
            if r["room"] != exclude_room
        ]

    def get_unread_elsewhere(
        self,
        *,
        client: str,
        session_key: str,
        exclude_room: str,
        max_age_seconds: float = 7 * 24 * 3600,
        mark_hinted: bool = True,
    ) -> list[dict[str, Any]]:
        """Summarize unread messages addressed directly to ``client`` in other rooms.

        Only counts and room IDs are returned (never bodies), so content does not leak
        between projects. Each message is hinted at most once per hook session.
        """
        norm_client = normalize_client(client)
        read_keys = self._reader_keys(client=norm_client, session_key=session_key)
        placeholders = ",".join("?" for _ in read_keys)
        cutoff = time.time() - max_age_seconds
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT m.id, m.room, r.workspace FROM messages m
                LEFT JOIN rooms r ON r.room = m.room
                WHERE m.room != ? AND m.to_target = ? AND m.from_client != ? AND m.created_at >= ?
                  AND NOT EXISTS (SELECT 1 FROM message_reads x WHERE x.message_id = m.id AND x.reader_key IN ({placeholders}))
                  AND NOT EXISTS (SELECT 1 FROM hook_hints h WHERE h.message_id = m.id AND h.session_key = ?)
                ORDER BY m.id ASC
                """,
                (exclude_room, norm_client, norm_client, cutoff, *read_keys, session_key),
            ).fetchall()
            if mark_hinted:
                for row in rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO hook_hints (message_id, session_key, hinted_at) VALUES (?, ?, ?)",
                        (row["id"], session_key, now),
                    )
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            g = grouped.setdefault(
                row["room"],
                {"room": row["room"], "workspace": row["workspace"] or "", "count": 0, "message_ids": []},
            )
            g["count"] += 1
            g["message_ids"].append(row["id"])
        return list(grouped.values())

    def is_target_online(
        self,
        room: str,
        target: str,
        *,
        exclude_member_id: str | None = None,
        online_ttl: float = ONLINE_TTL_SECONDS,
    ) -> bool:
        norm = _normalize_target(target)
        members = self.list_members(room, include_offline=False, online_ttl=online_ttl)
        for m in members:
            if exclude_member_id and m["member_id"] == exclude_member_id:
                continue
            if norm == "all":
                return True
            if norm in (m["client"], m["name"], m["member_id"], m.get("handle")):
                return True
        return False

    def list_online_peers(
        self,
        room: str,
        *,
        exclude_client: str,
        online_ttl: float = ONLINE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        """Return online members in ``room`` belonging to other clients."""
        norm_self = normalize_client(exclude_client)
        members = self.list_members(room, include_offline=False, online_ttl=online_ttl)
        return [m for m in members if m["client"] != norm_self]

    def get_active_waiter(
        self,
        room: str,
        client: str,
        session_key: str | None = None,
        *,
        fallback_client_waiter: bool = False,
        stale_seconds: float = 30.0,
    ) -> dict[str, Any] | None:
        """Return active CLI wait listener metadata if one is alive.

        When ``session_key`` is given (either a raw session ID or ``<client>:<session_id>``),
        checks that session's dedicated ``<client>:wait:<session_id>`` listener; set
        ``fallback_client_waiter=True`` to also accept a legacy client-wide ``<client>:wait``.
        When ``session_key`` is omitted, checks only ``<client>:wait``.
        """
        norm_client = normalize_client(client)
        _, session_id = normalize_session_ref(norm_client, session_key)
        candidates: list[str] = (
            [f"{norm_client}:wait:{session_id}"] if session_id else [f"{norm_client}:wait"]
        )
        if session_id and fallback_client_waiter:
            candidates.append(f"{norm_client}:wait")
        cutoff = time.time() - max(1.0, float(stale_seconds))
        with self._connect() as conn:
            for member_id in candidates:
                row = conn.execute(
                    """
                    SELECT member_id, room, client, name, pid, status, last_seen
                    FROM members
                    WHERE member_id = ? AND room = ? AND status = 'waiting' AND last_seen >= ?
                    """,
                    (member_id, room, cutoff),
                ).fetchone()
                if not row:
                    continue
                pid = row["pid"]
                if pid is not None and not is_pid_alive(int(pid)):
                    continue
                return {
                    "member_id": row["member_id"],
                    "room": row["room"],
                    "client": row["client"],
                    "name": row["name"],
                    "pid": pid,
                    "last_seen": float(row["last_seen"]),
                }
        return None

    def pause_wait_rearm(
        self,
        room: str,
        session_key: str,
        *,
        client: str | None = None,
        reason: str = "user",
    ) -> None:
        """Record an explicit pause so Stop hooks do not prompt this session to re-arm ``wait``."""
        norm_skey = (
            normalize_session_ref(client, session_key)[0] if client else session_key.strip() or None
        )
        if not norm_skey:
            return
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO wait_rearm_state
                    (room, session_key, last_prompted_msg_id, paused, pause_reason, enrolled, updated_at)
                VALUES (?, ?, NULL, 1, ?, 0, ?)
                ON CONFLICT(room, session_key) DO UPDATE SET
                    paused = 1,
                    pause_reason = excluded.pause_reason,
                    updated_at = excluded.updated_at
                """,
                (room, norm_skey, reason, now),
            )

    def resume_wait_rearm(
        self,
        room: str,
        session_key: str,
        *,
        client: str | None = None,
        enroll: bool = True,
    ) -> None:
        """Clear any explicit pause and optionally mark this session as enrolled in wait monitoring."""
        norm_skey = (
            normalize_session_ref(client, session_key)[0] if client else session_key.strip() or None
        )
        if not norm_skey:
            return
        now = time.time()
        enroll_int = 1 if enroll else 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO wait_rearm_state
                    (room, session_key, last_prompted_msg_id, paused, pause_reason, enrolled, updated_at)
                VALUES (?, ?, NULL, 0, '', ?, ?)
                ON CONFLICT(room, session_key) DO UPDATE SET
                    paused = 0,
                    pause_reason = '',
                    enrolled = CASE WHEN excluded.enrolled = 1 THEN 1 ELSE wait_rearm_state.enrolled END,
                    updated_at = excluded.updated_at
                """,
                (room, norm_skey, enroll_int, now),
            )

    def claim_rearm_prompt(
        self,
        room: str,
        client: str,
        session_key: str,
        *,
        require_enrolled: bool = False,
    ) -> list[dict[str, Any]]:
        """Return online peers once if this session should be reminded to re-arm ``wait``.

        Returns online peers (and records the prompt against the room's latest message id) only
        when all conditions hold:
        1. At least one peer from another client is online in ``room``.
        2. No active wait listener is running for ``(room, client, session_key)``.
        3. The session is not explicitly paused (e.g. via ``pause_wait_rearm`` / ``--stop``).
        4. If ``require_enrolled`` is True, the session has previously opted into monitoring.
        5. The room's latest message has not reached its ``max_turns`` cap with ``expect_reply=0``.
        6. Either this session has never been prompted yet, or a new message has arrived in ``room``
           since the last prompt.
        """
        norm_client = normalize_client(client)
        norm_skey, _ = normalize_session_ref(norm_client, session_key)
        if not norm_skey:
            return []

        peers = self.list_online_peers(room, exclude_client=norm_client)
        if not peers:
            return []
        if self.get_active_waiter(room, norm_client, session_key=norm_skey) is not None:
            return []

        now = time.time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                """
                SELECT last_prompted_msg_id, paused, enrolled
                FROM wait_rearm_state
                WHERE room = ? AND session_key = ?
                """,
                (room, norm_skey),
            ).fetchone()
            if state and state["paused"]:
                return []
            if require_enrolled and (not state or not state["enrolled"]):
                return []

            latest = conn.execute(
                "SELECT id, turn, max_turns, expect_reply FROM messages WHERE room = ? ORDER BY id DESC LIMIT 1",
                (room,),
            ).fetchone()
            latest_id = int(latest["id"]) if latest else 0
            if latest and int(latest["turn"]) >= int(latest["max_turns"]) and not bool(latest["expect_reply"]):
                return []

            last_prompted = state["last_prompted_msg_id"] if state else None
            if last_prompted is not None and latest_id <= int(last_prompted):
                return []

            enrolled_val = int(state["enrolled"]) if state else 0
            conn.execute(
                """
                INSERT INTO wait_rearm_state
                    (room, session_key, last_prompted_msg_id, paused, pause_reason, enrolled, updated_at)
                VALUES (?, ?, ?, 0, '', ?, ?)
                ON CONFLICT(room, session_key) DO UPDATE SET
                    last_prompted_msg_id = excluded.last_prompted_msg_id,
                    updated_at = excluded.updated_at
                """,
                (room, norm_skey, latest_id, enrolled_val, now),
            )
        return peers

    def claim_wait_hint_once(self, room: str, *, session_key: str) -> bool:
        """Record a one-time auto-wait hint marker per ``(session_key, room)``."""
        marker_key = f"{session_key}:auto-wait:{room}"
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO hook_hints (message_id, session_key, hinted_at) VALUES (0, ?, ?)",
                (marker_key, now),
            )
            return cur.rowcount > 0

    def get_awaiting_replies(
        self,
        room: str,
        *,
        sender_client: str,
        older_than_seconds: float = DEFAULT_STALL_SECONDS,
        lookback_seconds: float = DEFAULT_STALL_LOOKBACK_SECONDS,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Return ``sender_client``'s reply-expected messages that nobody has answered yet.

        A message counts as answered once any other client posts in the same thread after it.
        Each entry says whether the recipient has already seen the message (read via MCP/CLI,
        or injected by one of its hooks). "Seen but no reply" for a while usually means the
        peer is stuck, e.g. on a permission prompt the user has not noticed.
        """
        norm_sender = normalize_client(sender_client)
        now = time.time()
        newest = now - max(0.0, float(older_than_seconds))
        oldest = now - max(float(older_than_seconds), float(lookback_seconds))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.* FROM messages m
                WHERE m.room = ? AND m.from_client = ? AND m.expect_reply = 1
                  AND m.created_at <= ? AND m.created_at >= ?
                  AND NOT EXISTS (
                    SELECT 1 FROM messages r
                    WHERE r.room = m.room AND r.thread_id = m.thread_id
                      AND r.id > m.id AND r.from_client != m.from_client
                  )
                ORDER BY m.id ASC LIMIT ?
                """,
                (room, norm_sender, newest, oldest, max(1, min(int(limit), 50))),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                seen = conn.execute(
                    """
                    SELECT MIN(t) AS seen_at FROM (
                      SELECT read_at AS t FROM message_reads
                      WHERE message_id = ? AND reader_key != ? AND reader_key NOT LIKE ?
                        AND reader_key NOT LIKE ?
                      UNION ALL
                      SELECT delivered_at AS t FROM hook_deliveries
                      WHERE message_id = ? AND session_key NOT LIKE ?
                    )
                    """,
                    (
                        row["id"],
                        f"client:{norm_sender}",
                        f"member:{norm_sender}:%",
                        f"session:{norm_sender}:%",
                        row["id"],
                        f"{norm_sender}:%",
                    ),
                ).fetchone()
                seen_at = seen["seen_at"] if seen else None
                out.append(
                    {
                        "id": row["id"],
                        "thread_id": row["thread_id"],
                        "to": row["to_target"],
                        "kind": row["kind"],
                        "body_preview": str(row["body"])[:80],
                        "waiting_seconds": round(now - float(row["created_at"]), 1),
                        "seen": seen_at is not None,
                        "seen_seconds_ago": None if seen_at is None else round(now - float(seen_at), 1),
                        "state": "seen_no_reply" if seen_at is not None else "unseen",
                    }
                )
        for item in out:
            if item["to"] in ("all", "*"):
                item["target_online"] = bool(self.list_online_peers(room, exclude_client=norm_sender))
            else:
                item["target_online"] = self.is_target_online(room, item["to"])
        return out

    def claim_stall_notice_once(self, message_id: int, *, session_key: str, state: str = "") -> bool:
        """Record that a stall notice for ``message_id`` in ``state`` was shown to ``session_key``.

        Keyed by state so an "unseen" notice does not swallow the later, more urgent
        "seen_no_reply" one (peer picked it up, then got stuck).
        """
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO hook_hints (message_id, session_key, hinted_at) VALUES (?, ?, ?)",
                (int(message_id), f"{session_key}:stall:{state}", time.time()),
            )
            return cur.rowcount > 0

    def send_message(
        self,
        room: str,
        sender: MemberIdentity,
        to: str,
        body: str,
        *,
        kind: str = "consult",
        files: list[str] | None = None,
        thread_id: str | None = None,
        expect_reply: bool = True,
        max_turns: int = DEFAULT_MAX_TURNS,
        workspace: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        norm_to = _normalize_target(to)
        norm_client = normalize_client(sender.client)
        clamped_max = max(1, min(int(max_turns), MAX_ALLOWED_TURNS))
        file_list = [str(f).strip() for f in (files or []) if str(f).strip()]
        tid = thread_id.strip() if thread_id and thread_id.strip() else f"t-{uuid.uuid4().hex[:8]}"

        if norm_to != "all":
            # A handle (e.g. "claude-code#2") is stored as the member_id it points to, so the
            # message keeps its recipient even if handles are later reassigned.
            resolved = self.resolve_member(room, norm_to)
            if resolved:
                norm_to = resolved

        with self._connect() as conn:
            self._ensure_room(conn, room, workspace, now)
            row = conn.execute(
                "SELECT MAX(turn) AS max_turn, MIN(max_turns) AS thread_cap FROM messages WHERE room = ? AND thread_id = ?",
                (room, tid),
            ).fetchone()
            prev_turn = row["max_turn"] if row and row["max_turn"] is not None else 0
            thread_cap = row["thread_cap"] if row and row["thread_cap"] is not None else clamped_max
            next_turn = int(prev_turn) + 1
            effective_cap = int(thread_cap)

            if next_turn > effective_cap:
                return {
                    "ok": False,
                    "turn_limit_reached": True,
                    "thread_id": tid,
                    "turn": prev_turn,
                    "max_turns": effective_cap,
                    "error": (
                        f"Thread {tid} reached max_turns ({effective_cap}). "
                        "Stop automated back-and-forth and summarize for the user."
                    ),
                }

            effective_expect_reply = bool(expect_reply)
            turn_limit_warning = False
            if next_turn == effective_cap and effective_expect_reply:
                effective_expect_reply = False
                turn_limit_warning = True

            thread_rate = None
            if prev_turn == 0 and effective_expect_reply:
                thread_rate = self._thread_rate_excess(conn, room, sender.member_id, now)
                if thread_rate is not None:
                    opened, limit, window = thread_rate
                    body = (
                        f"[agent-bridge notice] The sender opened {opened} new reply-expected threads "
                        f"in this room within {_format_minutes(window)} (soft limit {limit}). "
                        "If this is a loop that keeps starting new threads, do not keep it going: "
                        "stop and summarize for the user.\n" + body
                    )

            cur = conn.execute(
                """
                INSERT INTO messages (
                    room, thread_id, from_member_id, from_client, from_name,
                    to_target, kind, body, files_json, expect_reply,
                    turn, max_turns, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    room,
                    tid,
                    sender.member_id,
                    norm_client,
                    sender.name,
                    norm_to,
                    kind.strip() or "consult",
                    body,
                    json.dumps(file_list, ensure_ascii=False),
                    1 if effective_expect_reply else 0,
                    next_turn,
                    effective_cap,
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
            msg_row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()

        msg = _row_to_message(msg_row)
        out: dict[str, Any] = {"ok": True, "message": msg}
        if turn_limit_warning:
            out["turn_limit_warning"] = (
                f"Reached final turn ({next_turn}/{effective_cap}); "
                "expect_reply was forced to false to prevent ping-pong loops."
            )
        if thread_rate is not None:
            opened, limit, window = thread_rate
            out["thread_rate_warning"] = (
                f"You opened {opened} new reply-expected threads in room '{room}' within "
                f"{_format_minutes(window)} (soft limit {limit}); the message was sent with a notice "
                "to the recipient. New threads sidestep max_turns: reply in the existing thread "
                "(thread_id=...) instead, or stop and summarize for the user."
            )
        return out

    def _thread_rate_excess(
        self, conn: sqlite3.Connection, room: str, member_id: str, now: float
    ) -> tuple[int, int, float] | None:
        """(opened, limit, window) when this new thread puts ``member_id`` over the soft cap."""
        limit = get_env_int("AGENT_BRIDGE_THREAD_RATE_LIMIT", DEFAULT_THREAD_RATE_LIMIT)
        window = get_env_float(
            "AGENT_BRIDGE_THREAD_RATE_WINDOW_SECONDS", DEFAULT_THREAD_RATE_WINDOW_SECONDS
        )
        if limit <= 0 or window <= 0:
            return None
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM messages
            WHERE room = ? AND from_member_id = ? AND turn = 1 AND expect_reply = 1
              AND created_at >= ?
            """,
            (room, member_id, now - window),
        ).fetchone()
        opened = int(row["n"]) + 1
        if opened <= limit:
            return None
        return opened, limit, window

    def _matches_recipient(
        self,
        row: sqlite3.Row,
        *,
        client: str,
        name: str | None = None,
        member_id: str | None = None,
        own_member_ids: tuple[str, ...] = (),
    ) -> bool:
        """Whether ``row`` is for this reader.

        ``member_id`` plus ``own_member_ids`` are the reader's own member rows (for a hook:
        the hook row and any MCP/CLI member bound to the same host session). A message sent
        straight to one of them is delivered even from the same client, so two sessions of
        one app can talk. Broadcasts and client-addressed messages from the reader's own
        client are skipped, as before, so a session never gets its own app's echo.
        """
        norm_client = normalize_client(client)
        own = {m for m in (member_id, *own_member_ids) if m}
        if row["from_member_id"] in own:
            return False
        target = row["to_target"]
        if target in own:
            return True
        if row["from_client"] == norm_client:
            return False
        if target in ("all", "*") or target == norm_client:
            return True
        if name and target == name:
            return True
        return False

    @staticmethod
    def _scan_matching(
        conn: sqlite3.Connection,
        sql: str,
        params: list[Any],
        *,
        start_id: int,
        want: int,
        accept: Any,
        batch: int = 200,
    ) -> list[sqlite3.Row]:
        """Page through ``sql`` by id until ``want`` rows pass ``accept``.

        Recipient matching happens in Python, so a single ``LIMIT`` page could be filled by
        unread mail for other members and hide this reader's own messages behind it.
        """
        out: list[sqlite3.Row] = []
        cursor = start_id
        paged = f"{sql} AND m.id > ? ORDER BY m.id ASC LIMIT ?"
        while len(out) < want:
            rows = conn.execute(paged, [*params, cursor, batch]).fetchall()
            for row in rows:
                if accept(row):
                    out.append(row)
                    if len(out) >= want:
                        break
            if len(rows) < batch:
                break
            cursor = rows[-1]["id"]
        return out

    @staticmethod
    def _is_direct(row: sqlite3.Row, client: str) -> bool:
        """A message addressed to one member (not to everyone or to a whole client)."""
        return row["to_target"] not in ("all", "*", normalize_client(client))

    def _reader_keys(
        self,
        *,
        client: str,
        member_id: str | None = None,
        session_key: str | None = None,
    ) -> list[str]:
        keys = [f"client:{normalize_client(client)}"]
        if member_id:
            keys.append(f"member:{member_id}")
        if session_key:
            keys.append(f"session:{session_key}")
        return keys

    def get_inbox(
        self,
        room: str,
        *,
        client: str,
        name: str | None = None,
        member_id: str | None = None,
        session_key: str | None = None,
        thread_id: str | None = None,
        unread_only: bool = True,
        limit: int = 20,
        mark_read: bool = True,
        after_id: int = 0,
    ) -> list[dict[str, Any]]:
        norm_client = normalize_client(client)
        norm_skey, session_id = normalize_session_ref(norm_client, session_key)
        now = time.time()

        with self._connect() as conn:
            own_ids_list: list[str] = []
            if norm_skey:
                if session_id:
                    own_ids_list.append(f"{norm_client}:hook:{session_id}")
                own_ids_list.extend(self._session_member_ids(conn, norm_skey))
            own_member_ids = tuple(dict.fromkeys(m for m in own_ids_list if m and m != member_id))

            keys = self._reader_keys(client=norm_client, member_id=member_id, session_key=norm_skey)
            for own_id in own_member_ids:
                k = f"member:{own_id}"
                if k not in keys:
                    keys.append(k)
            placeholders = ",".join("?" for _ in keys)

            sql = "SELECT m.* FROM messages m WHERE m.room = ?"
            params: list[Any] = [room]
            if thread_id:
                sql += " AND m.thread_id = ?"
                params.append(thread_id)
            if unread_only:
                sql += (
                    f" AND NOT EXISTS ("
                    f"   SELECT 1 FROM message_reads r"
                    f"   WHERE r.message_id = m.id AND r.reader_key IN ({placeholders})"
                    f" )"
                )
                params.extend(keys)
            matched = self._scan_matching(
                conn,
                sql,
                params,
                start_id=int(after_id),
                want=max(1, min(int(limit), 200)),
                accept=lambda row: self._matches_recipient(
                    row,
                    client=norm_client,
                    name=name,
                    member_id=member_id,
                    own_member_ids=own_member_ids,
                ),
            )

            if mark_read and matched:
                bound = norm_skey
                if not bound and member_id:
                    b = conn.execute(
                        "SELECT session_key FROM members WHERE member_id = ?", (member_id,)
                    ).fetchone()
                    bound = b["session_key"] if b else None
                own_set = {m for m in (member_id, *own_member_ids) if m}
                for row in matched:
                    if self._is_direct(row, norm_client) and (member_id or bound):
                        # A direct message is read only by its own session: writing the
                        # shared client:<client> key would hide it from that client's
                        # other sessions too.
                        row_keys = []
                        if member_id:
                            row_keys.append(f"member:{member_id}")
                        if row["to_target"] in own_set:
                            k = f"member:{row['to_target']}"
                            if k not in row_keys:
                                row_keys.append(k)
                        if bound:
                            row_keys.append(f"session:{bound}")
                    else:
                        row_keys = keys
                    for key in row_keys:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO message_reads (message_id, reader_key, read_at)
                            VALUES (?, ?, ?)
                            """,
                            (row["id"], key, now),
                        )

        return [_row_to_message(r) for r in matched]

    def get_hook_pending(
        self,
        room: str,
        *,
        client: str,
        session_key: str,
        event: str,
        require_expect_reply: bool = False,
        mark_delivered: bool = True,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Fetch messages that are unread by this client AND not yet hook-delivered to this session."""
        norm_client = normalize_client(client)
        now = time.time()
        session_id = session_key.split(":", 1)[-1]
        hook_member = f"{norm_client}:hook:{session_id}"

        with self._connect() as conn:
            own_ids = tuple(dict.fromkeys([hook_member, *self._session_member_ids(conn, session_key)]))
            read_keys = self._reader_keys(client=norm_client, session_key=session_key)
            read_keys += [f"member:{m}" for m in own_ids]
            placeholders = ",".join("?" for _ in read_keys)
            own_ph = ",".join("?" for _ in own_ids)
            sql = (
                "SELECT m.* FROM messages m WHERE m.room = ? "
                f"AND (m.from_client != ? OR m.to_target IN ({own_ph})) "
                f"AND NOT EXISTS (SELECT 1 FROM message_reads r WHERE r.message_id = m.id AND r.reader_key IN ({placeholders})) "
                "AND NOT EXISTS (SELECT 1 FROM hook_deliveries d WHERE d.message_id = m.id AND d.session_key = ?)"
            )
            params: list[Any] = [room, norm_client, *own_ids, *read_keys, session_key]
            if require_expect_reply:
                sql += " AND m.expect_reply = 1 AND m.turn < m.max_turns"
            # Messages sent directly to a member that is NOT bound to this session never
            # match here, so an unpaired session cannot pick up another session's mail.
            matched = self._scan_matching(
                conn,
                sql,
                params,
                start_id=0,
                want=max(1, min(int(limit), 50)),
                accept=lambda row: self._matches_recipient(
                    row, client=norm_client, own_member_ids=own_ids
                ),
            )

            if mark_delivered and matched:
                for row in matched:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO hook_deliveries (message_id, session_key, event, delivered_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (row["id"], session_key, event, now),
                    )

        return [_row_to_message(r) for r in matched]

    def increment_stop_count(self, session_key: str, turn_token: str) -> int:
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count FROM hook_stop_counts WHERE session_key = ? AND turn_token = ?",
                (session_key, turn_token),
            ).fetchone()
            new_count = (int(row["count"]) + 1) if row else 1
            conn.execute(
                """
                INSERT INTO hook_stop_counts (session_key, turn_token, count, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_key, turn_token) DO UPDATE SET
                    count = excluded.count,
                    updated_at = excluded.updated_at
                """,
                (session_key, turn_token, new_count, now),
            )
            return new_count

    def wait_for_messages(
        self,
        room: str,
        *,
        identity: MemberIdentity,
        session_key: str | None = None,
        thread_id: str | None = None,
        timeout_seconds: float | None = 60.0,
        poll_interval: float = 0.3,
        mark_read: bool = True,
        after_id: int = 0,
    ) -> list[dict[str, Any]]:
        deadline: float | None = (
            None
            if timeout_seconds is None
            else time.monotonic() + max(0.0, float(timeout_seconds))
        )
        interval = max(0.05, float(poll_interval))
        self.set_status(identity.member_id, "waiting")
        last_hb = time.monotonic()
        try:
            while True:
                msgs = self.get_inbox(
                    room,
                    client=identity.client,
                    name=identity.name,
                    member_id=identity.member_id,
                    session_key=session_key,
                    thread_id=thread_id,
                    unread_only=True,
                    mark_read=mark_read,
                    after_id=after_id,
                )
                if msgs:
                    return msgs
                now_mono = time.monotonic()
                if deadline is not None and now_mono >= deadline:
                    return []
                if now_mono - last_hb >= 5.0:
                    self.set_status(identity.member_id, "waiting")
                    last_hb = now_mono
                sleep_for = (
                    interval
                    if deadline is None
                    else min(interval, max(0.05, deadline - now_mono))
                )
                time.sleep(sleep_for)
        finally:
            self.set_status(identity.member_id, "active")

    def get_history(
        self,
        room: str,
        *,
        thread_id: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if thread_id:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM messages WHERE room = ? AND thread_id = ?
                        ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (room, thread_id, max(1, min(int(limit), 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM messages WHERE room = ?
                        ORDER BY id DESC LIMIT ?
                    ) sub ORDER BY id ASC
                    """,
                    (room, max(1, min(int(limit), 200))),
                ).fetchall()
        return [_row_to_message(r) for r in rows]

    def list_rooms(self, limit: int = 20, online_ttl: float = ONLINE_TTL_SECONDS) -> list[dict[str, Any]]:
        now = time.time()
        cutoff = now - online_ttl
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    r.room,
                    r.workspace,
                    r.updated_at,
                    (SELECT COUNT(*) FROM messages m WHERE m.room = r.room) AS message_count,
                    (SELECT COUNT(*) FROM members mb WHERE mb.room = r.room AND mb.status != 'offline' AND mb.last_seen >= ?) AS online_members
                FROM rooms r
                ORDER BY r.updated_at DESC
                LIMIT ?
                """,
                (cutoff, max(1, min(int(limit), 100))),
            ).fetchall()
        return [
            {
                "room": row["room"],
                "workspace": row["workspace"],
                "message_count": row["message_count"],
                "online_members": row["online_members"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def check_and_record_launch(
        self,
        room: str,
        target_client: str,
        launcher: str,
        command_preview: str,
        *,
        cooldown_seconds: float = DEFAULT_LAUNCH_COOLDOWN_SECONDS,
    ) -> tuple[bool, float]:
        """Return (allowed, seconds_remaining_if_blocked)."""
        now = time.time()
        norm_target = normalize_client(target_client)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT launched_at FROM launch_log WHERE room = ? AND target_client = ?",
                (room, norm_target),
            ).fetchone()
            if row:
                elapsed = now - float(row["launched_at"])
                if elapsed < cooldown_seconds:
                    return False, round(cooldown_seconds - elapsed, 1)
            conn.execute(
                """
                INSERT INTO launch_log (room, target_client, launched_at, launcher, command_preview)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(room, target_client) DO UPDATE SET
                    launched_at = excluded.launched_at,
                    launcher = excluded.launcher,
                    command_preview = excluded.command_preview
                """,
                (room, norm_target, now, launcher, command_preview),
            )
        return True, 0.0
