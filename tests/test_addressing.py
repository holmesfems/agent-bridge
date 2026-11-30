"""Issue #2: address one session when several sessions of the same app share a room."""

import sqlite3
from pathlib import Path

from agent_bridge.hub import BridgeHub, MemberIdentity

ROOM = "room"


def _two_claudes(hub: BridgeHub):
    a = MemberIdentity("claude-code:mcp:aaaa", "claude-code", "claude-code")
    b = MemberIdentity("claude-code:mcp:bbbb", "claude-code", "claude-code")
    ja = hub.join_room(ROOM, a)
    jb = hub.join_room(ROOM, b)
    return a, b, ja["handle"], jb["handle"]


def test_handles_are_unique_stable_and_respect_custom_names(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a, b, ha, hb = _two_claudes(hub)
    assert (ha, hb) == ("claude-code#1", "claude-code#2")
    # Re-joining keeps the same handle.
    assert hub.join_room(ROOM, a)["handle"] == "claude-code#1"

    rev = hub.join_room(ROOM, MemberIdentity("codex:mcp:1", "codex", "reviewer"))
    clash = hub.join_room(ROOM, MemberIdentity("codex:mcp:2", "codex", "reviewer"))
    assert rev["handle"] == "reviewer"
    assert clash["handle"] == "codex#1"

    # Hook rows are folded into their MCP entry and never take a handle.
    hook = hub.join_room(ROOM, MemberIdentity("claude-code:hook:s1", "claude-code", "claude-code"))
    assert hook["handle"] is None
    handles = {m["member_id"]: m["handle"] for m in hub.list_members(ROOM)}
    assert handles[a.member_id] == "claude-code#1"


def test_direct_message_reaches_only_that_session_and_is_read_only_there(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a, b, ha, hb = _two_claudes(hub)
    codex = MemberIdentity("codex:cli", "codex", "codex")

    sent = hub.send_message(ROOM, codex, to=hb, body="for B only")["message"]
    assert sent["to"] == b.member_id  # handle stored as the member_id it points to

    inbox_a = hub.get_inbox(ROOM, client="claude-code", member_id=a.member_id)
    assert inbox_a == []
    inbox_b = hub.get_inbox(ROOM, client="claude-code", member_id=b.member_id)
    assert [m["id"] for m in inbox_b] == [sent["id"]]

    # A client-wide message read by A stays unread for B only if it was direct; a
    # broadcast keeps the old shared read state.
    to_b = hub.send_message(ROOM, codex, to=b.member_id, body="again")["message"]
    hub.get_inbox(ROOM, client="claude-code", member_id=a.member_id)
    assert [m["id"] for m in hub.get_inbox(ROOM, client="claude-code", member_id=b.member_id)] == [to_b["id"]]


def test_same_client_sessions_can_talk_directly_but_not_echo(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a, b, ha, hb = _two_claudes(hub)

    direct = hub.send_message(ROOM, a, to=hb, body="hi B, from A")["message"]
    broadcast = hub.send_message(ROOM, a, to="all", body="to everyone")["message"]

    got_b = [m["id"] for m in hub.get_inbox(ROOM, client="claude-code", member_id=b.member_id)]
    assert got_b == [direct["id"]]  # the same-app broadcast is not echoed to B
    assert broadcast["id"] not in got_b
    assert hub.get_inbox(ROOM, client="claude-code", member_id=a.member_id) == []


def test_hook_delivers_direct_mail_only_to_the_bound_session(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a = MemberIdentity("claude-code:mcp:aaaa", "claude-code", "claude-code")
    hub.join_room(ROOM, a)
    hub.join_room(ROOM, MemberIdentity("claude-code:hook:s1", "claude-code", "claude-code"))
    # Exactly one MCP member and one hook session: safe to pair automatically.
    assert hub.auto_bind_session(ROOM, "claude-code", "claude-code:s1") == a.member_id

    # A second hook session appears; it is not paired with anything.
    hub.join_room(ROOM, MemberIdentity("claude-code:hook:s2", "claude-code", "claude-code"))
    assert hub.auto_bind_session(ROOM, "claude-code", "claude-code:s2") is None

    other = MemberIdentity("claude-code:mcp:bbbb", "claude-code", "claude-code")
    hub.join_room(ROOM, other)
    msg = hub.send_message(ROOM, other, to=a.member_id, body="for A's session")["message"]

    s1 = hub.get_hook_pending(ROOM, client="claude-code", session_key="claude-code:s1", event="UserPromptSubmit")
    s2 = hub.get_hook_pending(ROOM, client="claude-code", session_key="claude-code:s2", event="UserPromptSubmit")
    assert [m["id"] for m in s1] == [msg["id"]]
    assert s2 == []

    # Once the bound MCP member has read it, the hook does not inject it again.
    msg2 = hub.send_message(ROOM, other, to=a.member_id, body="second")["message"]
    hub.get_inbox(ROOM, client="claude-code", member_id=a.member_id)
    again = hub.get_hook_pending(ROOM, client="claude-code", session_key="claude-code:s1", event="Stop")
    assert msg2["id"] not in [m["id"] for m in again]


def test_explicit_session_binding_and_ambiguous_auto_bind(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a, b, _, _ = _two_claudes(hub)
    hub.join_room(ROOM, MemberIdentity("claude-code:hook:s1", "claude-code", "claude-code"))
    # Two MCP members: the hook cannot tell which one is its own.
    assert hub.auto_bind_session(ROOM, "claude-code", "claude-code:s1") is None

    hub.join_room(ROOM, b, session_key="claude-code:s1")
    codex = MemberIdentity("codex:cli", "codex", "codex")
    msg = hub.send_message(ROOM, codex, to="claude-code#2", body="to B")["message"]
    pending = hub.get_hook_pending(ROOM, client="claude-code", session_key="claude-code:s1", event="UserPromptSubmit")
    assert [m["id"] for m in pending] == [msg["id"]]


def test_reserved_names_do_not_become_handles(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    for i, name in enumerate(["all", "everyone", "codex", "gemini"]):
        joined = hub.join_room(ROOM, MemberIdentity(f"claude-code:mcp:{i}", "claude-code", name))
        assert joined["handle"] == f"claude-code#{i + 1}"


def test_own_mail_is_found_behind_a_full_page_of_other_mail(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    a, _, _, _ = _two_claudes(hub)
    hub.join_room(ROOM, MemberIdentity("claude-code:hook:s1", "claude-code", "claude-code"), session_key=None)
    hub.bind_session(a.member_id, "claude-code:s1")
    codex = MemberIdentity("codex:cli", "codex", "codex")
    for i in range(250):
        hub.send_message(ROOM, codex, to="antigravity", body=f"not for claude {i}")
    mine = hub.send_message(ROOM, codex, to=a.member_id, body="mine")["message"]

    hook = hub.get_hook_pending(ROOM, client="claude-code", session_key="claude-code:s1", event="Stop", mark_delivered=False)
    assert [m["id"] for m in hook] == [mine["id"]]
    assert [m["id"] for m in hub.get_inbox(ROOM, client="claude-code", member_id=a.member_id)] == [mine["id"]]


def test_old_database_gets_new_member_columns(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE TABLE members (member_id TEXT PRIMARY KEY, room TEXT NOT NULL, client TEXT NOT NULL,
               name TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
               pid INTEGER, last_seen REAL NOT NULL, created_at REAL NOT NULL)"""
        )
    hub = BridgeHub(db)
    assert hub.join_room(ROOM, MemberIdentity("codex:cli", "codex", "codex"))["handle"] == "codex#1"
