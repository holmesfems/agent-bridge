from pathlib import Path

from agent_bridge.hub import BridgeHub, MemberIdentity


def test_two_bound_sessions_keep_direct_mail_and_read_state_separate(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "room"
    first = MemberIdentity("claude-code:mcp:first", "claude-code", "claude-code")
    second = MemberIdentity("claude-code:mcp:second", "claude-code", "claude-code")
    first_key = "claude-code:first-host"
    second_key = "claude-code:second-host"
    first_handle = hub.join_room(room, first, session_key=first_key)["handle"]
    second_handle = hub.join_room(room, second, session_key=second_key)["handle"]

    first_to_second = hub.send_message(room, first, to=second_handle, body="for second")["message"]
    second_to_first = hub.send_message(room, second, to=first_handle, body="for first")["message"]
    hub.send_message(room, first, to=first_handle, body="self-addressed")
    hub.send_message(room, first, to="all", body="same-client broadcast")

    def hook_pending(session_key: str) -> list[dict]:
        return hub.get_hook_pending(
            room, client="claude-code", session_key=session_key, event="UserPromptSubmit",
            mark_delivered=False,
        )

    assert hook_pending(first_key) == [second_to_first]
    assert hook_pending(second_key) == [first_to_second]
    assert hub.get_inbox(room, client=first.client, member_id=first.member_id) == [second_to_first]
    assert hook_pending(first_key) == []
    assert hook_pending(second_key) == [first_to_second]
    assert hub.get_inbox(room, client=second.client, member_id=second.member_id) == [first_to_second]
    assert hook_pending(second_key) == []
