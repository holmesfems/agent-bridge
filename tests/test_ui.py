"""Tests for the local real-time chat UI server (Issue #3)."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest

from agent_bridge.hub import BridgeHub, MemberIdentity
from agent_bridge.tasks import claim_task, create_task
from agent_bridge.ui import (
    DEFAULT_UI_PORT,
    BridgeUIServer,
    UI_HTML,
    _list_tasks_readonly,
    create_ui_server,
)


@contextmanager
def _running_ui_server(
    hub: BridgeHub,
    *,
    default_room: str = "demo-room",
    workspace: str = "",
) -> Iterator[BridgeUIServer]:
    server = create_ui_server(
        hub=hub,
        host="127.0.0.1",
        port=0,
        default_room=default_room,
        workspace=workspace or None,
        sse_poll_seconds=0.1,
        sse_heartbeat_seconds=1.0,
        sse_state_interval_seconds=0.2,
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def _request(
    server: BridgeUIServer,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.bound_port, timeout=5.0)
    try:
        req_headers = dict(headers or {})
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _parse_sse_events(raw: str) -> list[dict[str, str]]:
    events: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for line in raw.splitlines():
        if not line:
            if cur:
                events.append(cur)
                cur = {}
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            key, val = line.split(":", 1)
            cur[key.strip()] = val.lstrip(" ")
    if cur:
        events.append(cur)
    return events


def test_ui_server_refuses_non_loopback_bind(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    for bad_host in ("0.0.0.0", "192.168.1.5", "example.com", ""):
        with pytest.raises(ValueError):
            create_ui_server(hub=hub, host=bad_host, port=0, default_room="r1", workspace=str(tmp_path))


def test_index_html_security_and_no_cdn_or_innerhtml(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    with _running_ui_server(hub, default_room="r1", workspace=str(tmp_path)) as server:
        status, headers, raw = _request(server, "GET", "/")
        assert status == 200
        assert "text/html" in headers["content-type"]
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        assert "default-src 'self'" in headers.get("content-security-policy", "")

        html = raw.decode("utf-8")
        assert html == UI_HTML
        assert "innerHTML" not in html
        assert "outerHTML" not in html
        assert "document.write" not in html
        assert "http://" not in html
        assert "https://" not in html
        assert "roomLoadSeq" in html
        assert "AbortController" in html


def test_host_and_origin_security_checks(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    with _running_ui_server(hub, default_room="sec-room", workspace=str(tmp_path)) as server:
        # Bad Host header rejected (DNS rebinding guard)
        st_bad_host, _, _ = _request(
            server,
            "GET",
            "/api/rooms",
            headers={"Host": f"evil.example:{server.bound_port}"},
        )
        assert st_bad_host == 403

        payload = json.dumps({"to": "all", "body": "hello"}).encode("utf-8")
        base_headers = {"Content-Type": "application/json"}

        # Missing Origin rejected
        st_no_origin, _, _ = _request(server, "POST", "/api/rooms/sec-room/messages", body=payload, headers=base_headers)
        assert st_no_origin == 403

        # Cross-origin rejected
        st_evil_origin, _, _ = _request(
            server,
            "POST",
            "/api/rooms/sec-room/messages",
            body=payload,
            headers={**base_headers, "Origin": "https://evil.example"},
        )
        assert st_evil_origin == 403

        # Wrong port rejected
        st_wrong_port, _, _ = _request(
            server,
            "POST",
            "/api/rooms/sec-room/messages",
            body=payload,
            headers={**base_headers, "Origin": f"http://127.0.0.1:{server.bound_port + 1}"},
        )
        assert st_wrong_port == 403

        # Sec-Fetch-Site cross-site rejected even with matching Origin
        st_cross_fetch, _, _ = _request(
            server,
            "POST",
            "/api/rooms/sec-room/messages",
            body=payload,
            headers={
                **base_headers,
                "Origin": server.base_url,
                "Sec-Fetch-Site": "cross-site",
            },
        )
        assert st_cross_fetch == 403

        # Valid same-origin POST succeeds
        st_ok, _, raw_ok = _request(
            server,
            "POST",
            "/api/rooms/sec-room/messages",
            body=payload,
            headers={**base_headers, "Origin": server.base_url},
        )
        assert st_ok == 201
        parsed = json.loads(raw_ok.decode("utf-8"))
        assert parsed["ok"] is True
        assert parsed["message"]["from_client"] == "human"


def test_rooms_state_members_tasks_and_human_send(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room_a = "proj-a"
    room_b = "proj-b"
    ws_a = str(tmp_path / "ws-a")
    ws_b = str(tmp_path / "ws-b")

    claude1 = MemberIdentity("claude-code:mcp:1111", "claude-code", "claude-code")
    claude2 = MemberIdentity("claude-code:mcp:2222", "claude-code", "claude-code")
    agy = MemberIdentity("antigravity:mcp:3333", "antigravity", "antigravity")
    codex_b = MemberIdentity("codex:mcp:4444", "codex", "codex")

    m1 = hub.join_room(room_a, claude1, workspace=ws_a, status="active")
    m2 = hub.join_room(room_a, claude2, workspace=ws_a, status="waiting")
    hub.join_room(room_a, agy, workspace=ws_a, status="offline")
    hub.join_room(room_b, codex_b, workspace=ws_b, status="active")

    t1 = create_task(hub, room_a, title="Build UI")["task"]
    t2 = create_task(hub, room_a, title="Review UI", deps=[t1["id"]])["task"]
    claim_task(hub, room_a, owner_member_id=claude1.member_id, owner_name=m1["handle"], task_id=t1["id"])

    with _running_ui_server(hub, default_room=room_a, workspace=ws_a) as server:
        # Rooms listing includes both rooms
        st_rooms, _, raw_rooms = _request(server, "GET", "/api/rooms")
        assert st_rooms == 200
        rooms_data = json.loads(raw_rooms.decode("utf-8"))
        room_ids = {r["room"] for r in rooms_data["rooms"]}
        assert {room_a, room_b}.issubset(room_ids)

        # Room state exposes members (active/waiting/offline + handles) and tasks (ready/unmet_deps/owner_name)
        st_state, _, raw_state = _request(server, "GET", f"/api/rooms/{room_a}/state")
        assert st_state == 200
        state = json.loads(raw_state.decode("utf-8"))
        by_id = {m["member_id"]: m for m in state["members"]}
        assert by_id[claude1.member_id]["status"] == "active"
        assert by_id[claude1.member_id]["handle"] == m1["handle"]
        assert by_id[claude2.member_id]["status"] == "waiting"
        assert by_id[claude2.member_id]["handle"] == m2["handle"]
        assert by_id[agy.member_id]["status"] == "offline"
        assert by_id[agy.member_id]["online"] is False

        tasks_by_id = {t["id"]: t for t in state["tasks"]}
        assert tasks_by_id[t1["id"]]["status"] == "claimed"
        assert tasks_by_id[t1["id"]]["owner_name"] == m1["handle"]
        assert tasks_by_id[t2["id"]]["ready"] is False
        assert tasks_by_id[t2["id"]]["unmet_deps"] == [t1["id"]]

        # Human sends a direct message to claude2 via its short handle
        post_body = json.dumps(
            {
                "to": m2["handle"],
                "body": "Please check the CSS layout.",
                "kind": "consult",
                "expect_reply": True,
            }
        ).encode("utf-8")
        st_post, _, raw_post = _request(
            server,
            "POST",
            f"/api/rooms/{room_a}/messages",
            body=post_body,
            headers={"Content-Type": "application/json", "Origin": server.base_url},
        )
        assert st_post == 201
        sent = json.loads(raw_post.decode("utf-8"))
        assert sent["ok"] is True
        assert sent["message"]["from_client"] == "human"
        assert sent["message"]["from_member_id"] == "human:ui"
        assert sent["message"]["to"] == claude2.member_id

        # Only claude2 receives the handle-addressed message; claude1 does not
        assert hub.get_inbox(room_a, client="claude-code", name="claude-code", member_id=claude1.member_id) == []
        inbox2 = hub.get_inbox(room_a, client="claude-code", name="claude-code", member_id=claude2.member_id)
        assert len(inbox2) == 1
        assert inbox2[0]["body"] == "Please check the CSS layout."

        # Sending to room_b must NOT overwrite room_b's workspace with room_a's default_workspace
        post_b = json.dumps({"to": "all", "body": "Hi room B", "expect_reply": False}).encode("utf-8")
        st_b, _, _ = _request(
            server,
            "POST",
            f"/api/rooms/{room_b}/messages",
            body=post_b,
            headers={"Content-Type": "application/json", "Origin": server.base_url},
        )
        assert st_b == 201
        rooms_after = {r["room"]: r for r in hub.list_rooms(limit=20)}
        assert rooms_after[room_b]["workspace"] == ws_b


def test_sse_live_stream_and_last_event_id_resume(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "sse-room"
    claude = MemberIdentity("claude-code:mcp:aaa1", "claude-code", "claude-code")
    agy = MemberIdentity("antigravity:mcp:bbb1", "antigravity", "antigravity")
    hub.join_room(room, claude, workspace=str(tmp_path))
    hub.join_room(room, agy, workspace=str(tmp_path))

    m1 = hub.send_message(room, claude, to="all", body="first message")["message"]
    m2 = hub.send_message(room, agy, to="all", body="second message")["message"]

    with _running_ui_server(hub, default_room=room, workspace=str(tmp_path)) as server:
        # 1. Resume using Last-Event-ID: should receive only m2 (not m1)
        st_resume, headers_resume, raw_resume = _request(
            server,
            "GET",
            f"/api/rooms/{room}/events?once=1",
            headers={"Last-Event-ID": str(m1["id"])},
        )
        assert st_resume == 200
        assert "text/event-stream" in headers_resume["content-type"]
        events = _parse_sse_events(raw_resume.decode("utf-8"))
        msg_events = [e for e in events if e.get("event") == "message"]
        assert len(msg_events) == 1
        assert msg_events[0]["id"] == str(m2["id"])
        assert json.loads(msg_events[0]["data"])["body"] == "second message"

        # 2. Live streaming: send m3 after SSE connects and confirm immediate delivery
        def _send_m3() -> None:
            time.sleep(0.15)
            hub.send_message(room, claude, to="antigravity", body="live message three")

        sender_thread = threading.Thread(target=_send_m3, daemon=True)
        sender_thread.start()

        st_live, _, raw_live = _request(
            server,
            "GET",
            f"/api/rooms/{room}/events?after_id={m2['id']}&max_events=1",
        )
        sender_thread.join(timeout=3.0)

        assert st_live == 200
        live_events = _parse_sse_events(raw_live.decode("utf-8"))
        live_msgs = [e for e in live_events if e.get("event") == "message"]
        assert len(live_msgs) == 1
        payload3 = json.loads(live_msgs[0]["data"])
        assert payload3["body"] == "live message three"
        assert live_msgs[0]["id"] == str(payload3["id"])

        # SSE watching must NOT mark messages read for agents
        unread_for_agy = hub.get_inbox(room, client="antigravity", name="antigravity", member_id=agy.member_id)
        assert any(m["body"] == "live message three" for m in unread_for_agy)


def test_default_port_and_port_in_use_error(tmp_path: Path) -> None:
    assert DEFAULT_UI_PORT == 8787
    hub = BridgeHub(tmp_path / "hub.db")

    occupier = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    busy_port = occupier.server_address[1]
    try:
        with pytest.raises(OSError) as exc_info:
            create_ui_server(
                hub=hub,
                host="127.0.0.1",
                port=busy_port,
                default_room="busy-room",
                workspace=str(tmp_path),
            )
        msg = str(exc_info.value)
        assert str(busy_port) in msg
        assert "already in use" in msg
        assert "--port" in msg
    finally:
        occupier.server_close()


def test_ipv6_loopback_bind_and_request(tmp_path: Path) -> None:
    if not socket.has_ipv6:
        pytest.skip("IPv6 not supported in this Python build")
    probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        probe.bind(("::1", 0))
    except OSError:
        pytest.skip("IPv6 loopback ::1 unavailable in this environment")
    finally:
        probe.close()

    hub = BridgeHub(tmp_path / "hub.db")
    server = create_ui_server(
        hub=hub,
        host="::1",
        port=0,
        default_room="v6-room",
        workspace=str(tmp_path),
        sse_poll_seconds=0.1,
    )
    assert server.address_family == socket.AF_INET6
    assert server.base_url.startswith("http://[::1]:")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("::1", server.bound_port, timeout=5.0)
        try:
            conn.request("GET", "/api/rooms")
            resp = conn.getresponse()
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["default_room"] == "v6-room"

            post_body = json.dumps({"to": "all", "body": "Hello IPv6"}).encode("utf-8")
            conn.request(
                "POST",
                "/api/rooms/v6-room/messages",
                body=post_body,
                headers={"Content-Type": "application/json", "Origin": server.base_url},
            )
            resp2 = conn.getresponse()
            assert resp2.status == 201
            sent = json.loads(resp2.read().decode("utf-8"))
            assert sent["ok"] is True
            assert sent["message"]["body"] == "Hello IPv6"
        finally:
            conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def test_readonly_task_listing_does_not_mutate_db(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    room = "ro-room"

    # Before tasks table exists, readonly listing returns [] without creating the table
    assert _list_tasks_readonly(hub, room) == []
    with hub._connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
        ).fetchone()
    assert exists is None

    # Create and claim a task with an already-expired lease
    t0 = 1_000_000.0
    tid = create_task(hub, room, title="Expired job", _now=t0)["task"]["id"]
    claimed = claim_task(
        hub,
        room,
        owner_member_id="claude:mcp:1",
        owner_name="claude#1",
        lease_seconds=10,
        _now=t0,
    )
    assert claimed["ok"] is True
    claimed_version = claimed["task"]["version"]

    # UI view renders the expired task as open/ready, without mutating SQLite
    view = _list_tasks_readonly(hub, room)
    assert len(view) == 1
    assert view[0]["id"] == tid
    assert view[0]["status"] == "open"
    assert view[0]["ready"] is True

    with hub._connect() as conn:
        raw_row = conn.execute("SELECT status, version FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert raw_row["status"] == "claimed"
    assert raw_row["version"] == claimed_version
