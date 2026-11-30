from pathlib import Path

from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.watch import watch_messages


def test_watch_filters_and_pages_without_marking_read(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    author = MemberIdentity("claude:1", "claude-code", "reviewer")
    reader = MemberIdentity("codex:1", "codex", "codex")
    hub.join_room("room", author)
    hub.join_room("room", reader)
    first = hub.send_message("room", author, to="codex", body="start", kind="note")["message"]
    thread_id = first["thread_id"]
    hub.send_message("room", reader, to="all", body="other sender", kind="note", thread_id=thread_id)
    hub.send_message("room", author, to="all", body="other kind", kind="reply", thread_id=thread_id)
    hub.send_message("elsewhere", author, to="all", body="other room", kind="note")
    hub.send_message("room", author, to="all", body="other thread", kind="note")
    last = hub.send_message("room", author, to="antigravity", body="next", kind="note", thread_id=thread_id)["message"]

    filters = dict(thread_id=thread_id, kinds=["note"], limit=1, timeout_seconds=0)
    page = watch_messages(hub, "room", sender=author.member_id, after_id=0, **filters)
    assert page == {"messages": [first], "next_after_id": first["id"], "timed_out": False}
    page = watch_messages(hub, "room", sender=author.client, after_id=page["next_after_id"], **filters)
    assert page == {"messages": [last], "next_after_id": last["id"], "timed_out": False}

    inbox = hub.get_inbox(
        "room", client=reader.client, member_id=reader.member_id, thread_id=thread_id,
        unread_only=True, mark_read=False,
    )
    assert first["id"] in [message["id"] for message in inbox]


def test_watch_from_now_returns_resumable_cursor(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    author = MemberIdentity("claude:1", "claude-code", "reviewer")
    first = hub.send_message("room", author, to="all", body="previous")["message"]
    hub.send_message("elsewhere", author, to="all", body="other room")

    result = watch_messages(hub, "room", timeout_seconds=0)
    assert result == {"messages": [], "next_after_id": first["id"], "timed_out": True}

    last = hub.send_message("room", author, to="all", body="new")["message"]
    result = watch_messages(
        hub, "room", sender=author.name, after_id=result["next_after_id"], timeout_seconds=0,
    )
    assert result == {"messages": [last], "next_after_id": last["id"], "timed_out": False}


def test_watch_polls_until_new_message(tmp_path, monkeypatch) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    author = MemberIdentity("claude:1", "claude-code", "reviewer")
    prior = hub.send_message("room", author, to="all", body="previous")["message"]
    sent = []

    def send_during_wait(_seconds: float) -> None:
        assert not sent, "watch must return the new message on its next poll"
        sent.append(hub.send_message("room", author, to="codex", body="new")["message"])

    monkeypatch.setattr("agent_bridge.watch.time.sleep", send_during_wait)
    result = watch_messages(hub, "room", timeout_seconds=2)
    assert result == {"messages": sent, "next_after_id": prior["id"] + 1, "timed_out": False}
