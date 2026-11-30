"""Cursor-based room monitoring shared by the bridge and chat UI."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from .hub import BridgeHub, _row_to_message


def watch_messages(
    hub: BridgeHub,
    room: str,
    *,
    sender: str | None = None,
    thread_id: str | None = None,
    kinds: Sequence[str] | None = None,
    after_id: int | None = None,
    timeout_seconds: float = 60,
    limit: int = 50,
) -> dict[str, Any]:
    """Wait for matching room messages without updating presence or read receipts."""
    if after_id is None:
        with hub._connect() as conn:
            after_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM messages WHERE room = ?", (room,)
            ).fetchone()[0]

    filters = ["room = ?", "id > ?"]
    params: list[Any] = [room, after_id]
    if sender is not None:
        filters.append("(from_member_id = ? OR from_client = ? OR from_name = ?)")
        params.extend([sender, sender, sender])
    if thread_id is not None:
        filters.append("thread_id = ?")
        params.append(thread_id)
    if kinds:
        placeholders = ", ".join("?" for _ in kinds)
        filters.append(f"kind IN ({placeholders})")
        params.extend(kinds)
    params.append(max(1, min(int(limit), 200)))
    query = f"SELECT * FROM messages WHERE {' AND '.join(filters)} ORDER BY id ASC LIMIT ?"

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        with hub._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        if rows:
            return {
                "messages": [_row_to_message(row) for row in rows],
                "next_after_id": rows[-1]["id"],
                "timed_out": False,
            }
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"messages": [], "next_after_id": after_id, "timed_out": True}
        time.sleep(min(0.1, remaining))
