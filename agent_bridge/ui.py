"""Local real-time chat UI server for agent-bridge (Issue #3).

Zero extra dependencies: uses Python's standard-library ThreadingHTTPServer,
Server-Sent Events (SSE) backed by ``watch.watch_messages``, and a self-contained
HTML/CSS/JS frontend with strict textContent rendering and localhost-only access.
"""

from __future__ import annotations

import errno
import json
import re
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import leader
from .config import resolve_room
from .hub import BridgeHub, MemberIdentity
from .watch import watch_messages

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8787
MAX_POST_BODY_BYTES = 64 * 1024
ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_HOSTNAME_SET = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_KINDS = frozenset({"consult", "review", "reply", "task", "handoff", "note"})

_ROOM_STATE_RE = re.compile(r"^/api/rooms/([^/]+)/state$")
_ROOM_EVENTS_RE = re.compile(r"^/api/rooms/([^/]+)/events$")
_ROOM_MESSAGES_RE = re.compile(r"^/api/rooms/([^/]+)/messages$")


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in ALLOWED_BIND_HOSTS


def _parse_host_header(raw_host: str | None) -> tuple[str, int | None] | None:
    if not raw_host:
        return None
    raw = raw_host.strip()
    if not raw or "/" in raw or "\\" in raw or "@" in raw or " " in raw:
        return None
    try:
        parsed = urllib.parse.urlsplit(f"http://{raw}")
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return hostname, port


def _is_allowed_host_header(raw_host: str | None, server_port: int) -> bool:
    parsed = _parse_host_header(raw_host)
    if parsed is None:
        return False
    hostname, port = parsed
    if hostname not in ALLOWED_HOSTNAME_SET:
        return False
    if port is not None and port != server_port:
        return False
    return True


def _is_allowed_origin(raw_origin: str | None, server_port: int) -> bool:
    if not raw_origin:
        return False
    raw = raw_origin.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_HOSTNAME_SET:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    effective_port = port if port is not None else 80
    return effective_port == server_port


def _parse_int(raw: str | None, default: int | None = None) -> int | None:
    if raw is None:
        return default
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        return int(cleaned)
    except ValueError:
        return default


def _parse_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if str(x).strip()]


def _list_tasks_readonly(hub: BridgeHub, room: str) -> list[dict[str, Any]]:
    """Read-only task board view for the UI (no BEGIN IMMEDIATE / write lock)."""
    now = time.time()
    with hub._connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            "SELECT * FROM tasks WHERE room = ? AND id NOT LIKE 'leader:%' ORDER BY created_at ASC, id ASC",
            (room,),
        ).fetchall()

    done_ids = {str(r["id"]) for r in rows if r["status"] == "done"}
    tasks: list[dict[str, Any]] = []
    for row in rows:
        deps = _parse_json_str_list(row["deps_json"])
        unmet_deps = [d for d in deps if d not in done_ids]
        status = str(row["status"])
        lease_until = float(row["lease_until"]) if row["lease_until"] is not None else None
        owner_member_id = row["owner_member_id"]
        owner_name = row["owner_name"]
        # Reflect expired leases in the view without taking a write lock; agents reclaim on claim/list.
        if status == "claimed" and lease_until is not None and lease_until <= now:
            status = "open"
            owner_member_id = None
            owner_name = None
            lease_until = None
        lease_remaining = (
            round(max(0.0, lease_until - now), 1)
            if status == "claimed" and lease_until is not None
            else None
        )
        tasks.append(
            {
                "id": row["id"],
                "room": row["room"],
                "title": row["title"],
                "body": row["body"],
                "deps": deps,
                "unmet_deps": unmet_deps,
                "ready": status == "open" and len(unmet_deps) == 0,
                "status": status,
                "owner_member_id": owner_member_id,
                "owner_name": owner_name,
                "lease_until": lease_until,
                "lease_remaining_seconds": lease_remaining,
                "version": int(row["version"]),
                "created_by": row["created_by"],
                "result_summary": row["result_summary"],
                "result_files": _parse_json_str_list(row["result_files_json"]),
                "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]),
                "completed_at": float(row["completed_at"]) if row["completed_at"] is not None else None,
            }
        )
    return tasks


def _room_state_payload(hub: BridgeHub, room: str, *, limit: int = 100) -> dict[str, Any]:
    clamped_limit = max(1, min(int(limit), 200))
    messages = hub.get_history(room, limit=clamped_limit)
    members = hub.list_members(room, include_offline=True)
    tasks = _list_tasks_readonly(hub, room)
    current_leader = leader.get_leader(hub, room)
    next_after_id = messages[-1]["id"] if messages else 0
    return {
        "room": room,
        "messages": messages,
        "members": members,
        "tasks": tasks,
        "leader": current_leader,
        "next_after_id": next_after_id,
    }


def _rooms_payload(hub: BridgeHub, default_room: str | None, default_workspace: str) -> dict[str, Any]:
    rooms = hub.list_rooms(limit=50)
    if default_room and not any(r["room"] == default_room for r in rooms):
        rooms.insert(
            0,
            {
                "room": default_room,
                "workspace": default_workspace,
                "message_count": 0,
                "online_members": 0,
                "updated_at": time.time(),
            },
        )
    return {
        "default_room": default_room or (rooms[0]["room"] if rooms else ""),
        "rooms": rooms,
    }


class BridgeUIServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server with coordinated SSE shutdown."""

    daemon_threads = True
    # On Windows, SO_REUSEADDR allows silently binding over an already-listening port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(
        self,
        server_address: tuple[str, int],
        hub: BridgeHub,
        *,
        default_room: str | None = None,
        default_workspace: str = "",
        sse_poll_seconds: float = 1.0,
        sse_heartbeat_seconds: float = 15.0,
        sse_state_interval_seconds: float = 2.0,
    ) -> None:
        host, _ = server_address
        if not _is_loopback_host(host):
            raise ValueError(
                f"agent-bridge UI only binds to loopback (127.0.0.1); refused host {host!r}."
            )
        if ":" in host.strip():
            self.address_family = socket.AF_INET6
        self.hub = hub
        self.default_room = default_room
        self.default_workspace = default_workspace
        self.sse_poll_seconds = max(0.05, float(sse_poll_seconds))
        self.sse_heartbeat_seconds = max(0.5, float(sse_heartbeat_seconds))
        self.sse_state_interval_seconds = max(0.2, float(sse_state_interval_seconds))
        self.stop_event = threading.Event()
        super().__init__(server_address, BridgeUIRequestHandler)

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            super().server_bind()
        except OSError as exc:
            host, port = self.server_address[:2]
            in_use_codes = {errno.EADDRINUSE, 10048, 10013}
            if exc.errno in in_use_codes or getattr(exc, "winerror", None) in (10048, 10013):
                raise OSError(
                    errno.EADDRINUSE,
                    f"Port {port} is already in use on {host}. Choose another port with --port.",
                ) from exc
            raise

    @property
    def bound_port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        host = str(self.server_address[0])
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.bound_port}"

    def shutdown(self) -> None:
        self.stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stop_event.set()
        super().server_close()


class BridgeUIRequestHandler(BaseHTTPRequestHandler):
    """Serves the local chat HTML, JSON APIs, and SSE live message stream."""

    protocol_version = "HTTP/1.1"
    server: BridgeUIServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout/stderr clean when running locally or under tests.
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(int(HTTPStatus.OK))
        self._send_security_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_host(self) -> bool:
        if not _is_allowed_host_header(self.headers.get("Host"), self.server.bound_port):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden: invalid Host header (loopback only)."},
            )
            return False
        return True

    def _check_post_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not _is_allowed_origin(origin, self.server.bound_port):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden: missing or invalid Origin header."},
            )
            return False
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden: cross-site POST rejected."},
            )
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_host():
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_html(UI_HTML)
            return

        if path == "/api/rooms":
            data = _rooms_payload(
                self.server.hub,
                self.server.default_room,
                self.server.default_workspace,
            )
            self._send_json(HTTPStatus.OK, data)
            return

        m_state = _ROOM_STATE_RE.match(path)
        if m_state:
            room = urllib.parse.unquote(m_state.group(1)).strip()
            if not room:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Room ID is required."})
                return
            limit = _parse_int((query.get("limit") or [None])[0], default=100) or 100
            self._send_json(HTTPStatus.OK, _room_state_payload(self.server.hub, room, limit=limit))
            return

        m_events = _ROOM_EVENTS_RE.match(path)
        if m_events:
            room = urllib.parse.unquote(m_events.group(1)).strip()
            if not room:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Room ID is required."})
                return
            self._handle_sse(room, query)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {path}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_host():
            return
        if not self._check_post_origin():
            return

        parsed = urllib.parse.urlsplit(self.path)
        m_msg = _ROOM_MESSAGES_RE.match(parsed.path)
        if not m_msg:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Not found: {parsed.path}"})
            return

        room = urllib.parse.unquote(m_msg.group(1)).strip()
        if not room:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Room ID is required."})
            return

        length = _parse_int(self.headers.get("Content-Length"), default=-1)
        if length is None or length < 0:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"ok": False, "error": "Content-Length required."})
            return
        if length > MAX_POST_BODY_BYTES:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"ok": False, "error": f"Payload exceeds {MAX_POST_BODY_BYTES} bytes."},
            )
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body."})
            return
        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON object expected."})
            return

        body = str(payload.get("body") or "").strip()
        if not body:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Message body must not be empty."})
            return

        to = str(payload.get("to") or "all").strip() or "all"
        raw_kind = str(payload.get("kind") or "consult").strip().lower()
        kind = raw_kind if raw_kind in ALLOWED_KINDS else "consult"
        thread_id_raw = payload.get("thread_id")
        thread_id = str(thread_id_raw).strip() if isinstance(thread_id_raw, str) and thread_id_raw.strip() else None
        expect_reply = bool(payload.get("expect_reply", True))
        raw_files = payload.get("files")
        files = [str(f).strip() for f in raw_files if str(f).strip()] if isinstance(raw_files, list) else []
        raw_name = payload.get("name")
        display_name = str(raw_name).strip()[:40] if isinstance(raw_name, str) and raw_name.strip() else "human"

        ws = self.server.default_workspace if room == self.server.default_room else ""
        ident = MemberIdentity(member_id="human:ui", client="human", name=display_name)
        self.server.hub.join_room(room, ident, workspace=ws, status="active")
        res = self.server.hub.send_message(
            room,
            ident,
            to=to,
            body=body,
            kind=kind,
            files=files,
            thread_id=thread_id,
            expect_reply=expect_reply,
            workspace=ws,
        )
        if not res.get("ok"):
            self._send_json(HTTPStatus.BAD_REQUEST, res)
            return
        self._send_json(HTTPStatus.CREATED, res)

    def _write_sse(self, chunk: str) -> bool:
        try:
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return False

    def _handle_sse(self, room: str, query: dict[str, list[str]]) -> None:
        last_event_id = _parse_int(self.headers.get("Last-Event-ID"), default=None)
        if last_event_id is not None:
            cursor: int | None = last_event_id
        else:
            cursor = _parse_int((query.get("after_id") or [None])[0], default=None)

        once = (query.get("once") or [""])[0].strip().lower() in ("1", "true", "yes")
        max_events = _parse_int((query.get("max_events") or [None])[0], default=None)

        self.send_response(int(HTTPStatus.OK))
        self._send_security_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        if not self._write_sse("retry: 2000\n\n"):
            return

        sent_events = 0
        last_heartbeat = time.monotonic()
        last_state_push = 0.0
        last_state_digest = ""

        while not self.server.stop_event.is_set():
            result = watch_messages(
                self.server.hub,
                room,
                after_id=cursor,
                timeout_seconds=self.server.sse_poll_seconds,
                limit=50,
            )
            cursor = int(result["next_after_id"])
            msgs = result["messages"]

            for msg in msgs:
                data = json.dumps(msg, ensure_ascii=False)
                frame = f"id: {msg['id']}\nevent: message\ndata: {data}\n\n"
                if not self._write_sse(frame):
                    return
                sent_events += 1
                last_heartbeat = time.monotonic()
                if max_events is not None and sent_events >= max_events:
                    return

            now_mono = time.monotonic()
            if msgs or (now_mono - last_state_push >= self.server.sse_state_interval_seconds):
                state_snap = {
                    "room": room,
                    "members": self.server.hub.list_members(room, include_offline=True),
                    "tasks": _list_tasks_readonly(self.server.hub, room),
                    "leader": leader.get_leader(self.server.hub, room),
                }
                digest = json.dumps(state_snap, ensure_ascii=False, sort_keys=True)
                if digest != last_state_digest:
                    if not self._write_sse(f"event: state\ndata: {digest}\n\n"):
                        return
                    last_state_digest = digest
                    last_heartbeat = now_mono
                last_state_push = now_mono

            if once:
                return

            if now_mono - last_heartbeat >= self.server.sse_heartbeat_seconds:
                if not self._write_sse(f": keepalive {int(time.time())}\n\n"):
                    return
                last_heartbeat = now_mono


def create_ui_server(
    hub: BridgeHub | None = None,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    default_room: str | None = None,
    workspace: str | None = None,
    sse_poll_seconds: float = 1.0,
    sse_heartbeat_seconds: float = 15.0,
    sse_state_interval_seconds: float = 2.0,
) -> BridgeUIServer:
    """Create a loopback-only BridgeUIServer ready for ``serve_forever()``."""
    bridge_hub = hub or BridgeHub()
    resolved_room, resolved_ws = resolve_room(room=default_room, workspace=workspace)
    return BridgeUIServer(
        (host, int(port)),
        bridge_hub,
        default_room=resolved_room,
        default_workspace=resolved_ws,
        sse_poll_seconds=sse_poll_seconds,
        sse_heartbeat_seconds=sse_heartbeat_seconds,
        sse_state_interval_seconds=sse_state_interval_seconds,
    )


def run_ui_server(
    *,
    hub: BridgeHub | None = None,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    room: str | None = None,
    workspace: str | None = None,
    open_browser: bool = False,
) -> int:
    """Run the local chat UI server until interrupted (Ctrl+C)."""
    server = create_ui_server(
        hub=hub,
        host=host,
        port=port,
        default_room=room,
        workspace=workspace,
    )
    url = server.base_url
    print(f"agent-bridge UI listening at {url} (room: {server.default_room}, Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


UI_HTML = r"""<!DOCTYPE html>
<html lang="ja" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-bridge — Local Chat UI</title>
<style>
  :root {
    --bg-app: #111318;
    --bg-sidebar: #181b22;
    --bg-panel: #1e222b;
    --bg-elevated: #252a35;
    --bg-hover: #2a303d;
    --bg-input: #14171e;
    --border: #2c3342;
    --text-primary: #eef1f7;
    --text-secondary: #9aa4b8;
    --text-muted: #6f7a90;
    --accent: #5b8cff;
    --accent-hover: #4779f5;
    --green: #34d399;
    --yellow: #fbbf24;
    --gray: #64748b;
    --red: #f87171;
    --radius: 10px;
    --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", "Yu Gothic UI", sans-serif;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  [data-theme="light"] {
    --bg-app: #f4f6fa;
    --bg-sidebar: #ffffff;
    --bg-panel: #ffffff;
    --bg-elevated: #f0f3f8;
    --bg-hover: #e8edf5;
    --bg-input: #ffffff;
    --border: #dce2ec;
    --text-primary: #151923;
    --text-secondary: #4c566a;
    --text-muted: #7b869c;
    --accent: #3b6ef6;
    --accent-hover: #285ae0;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    height: 100%;
    font-family: var(--font-sans);
    background: var(--bg-app);
    color: var(--text-primary);
    font-size: 14px;
    line-height: 1.5;
  }
  .layout {
    display: grid;
    grid-template-columns: 240px minmax(0, 1fr) 290px;
    height: 100vh;
    overflow: hidden;
  }
  aside, main {
    display: flex;
    flex-direction: column;
    min-height: 0;
  }
  .sidebar-left {
    background: var(--bg-sidebar);
    border-right: 1px solid var(--border);
  }
  .sidebar-right {
    background: var(--bg-sidebar);
    border-left: 1px solid var(--border);
  }
  .brand {
    padding: 14px 16px;
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .brand-title {
    font-weight: 700;
    font-size: 15px;
    letter-spacing: 0.01em;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .brand-badge {
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 8px rgba(52, 211, 153, 0.7);
  }
  .icon-btn {
    background: var(--bg-elevated);
    color: var(--text-secondary);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 4px 8px;
    font-size: 12px;
    cursor: pointer;
  }
  .icon-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
  .section-head {
    padding: 12px 14px 6px;
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .scroll-area {
    flex: 1;
    overflow-y: auto;
    padding: 8px;
  }
  .room-item {
    width: 100%;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 9px 10px;
    margin-bottom: 4px;
    color: var(--text-primary);
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .room-item:hover { background: var(--bg-hover); }
  .room-item.active {
    background: var(--bg-elevated);
    border-color: var(--accent);
  }
  .room-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }
  .room-name {
    font-weight: 600;
    font-size: 13px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .room-meta {
    font-size: 11px;
    color: var(--text-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    background: var(--bg-elevated);
    color: var(--text-secondary);
    border: 1px solid var(--border);
    white-space: nowrap;
  }
  .chat-header {
    padding: 12px 18px;
    border-bottom: 1px solid var(--border);
    background: var(--bg-panel);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .chat-header-left {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .chat-room-title {
    font-weight: 700;
    font-size: 15px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .live-indicator {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11px;
    color: var(--text-secondary);
    padding: 2px 8px;
    border-radius: 999px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
  }
  .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    display: inline-block;
    flex-shrink: 0;
  }
  .dot.active, .dot.live { background: var(--green); }
  .dot.waiting, .dot.reconnecting { background: var(--yellow); }
  .dot.offline, .dot.error { background: var(--gray); }
  .chat-filters {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .search-input {
    background: var(--bg-input);
    color: var(--text-primary);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    width: 180px;
  }
  .timeline {
    flex: 1;
    overflow-y: auto;
    padding: 16px 20px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .empty-state {
    margin: auto;
    text-align: center;
    color: var(--text-muted);
    padding: 32px;
  }
  .msg-card {
    display: flex;
    gap: 12px;
    padding: 11px 14px;
    border-radius: var(--radius);
    background: var(--bg-panel);
    border: 1px solid var(--border);
  }
  .msg-card.kind-task {
    border-left: 3px solid var(--green);
  }
  .msg-card.from-human {
    border-left: 3px solid #a855f7;
  }
  .avatar {
    width: 34px;
    height: 34px;
    border-radius: 9px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 14px;
    color: #fff;
    flex-shrink: 0;
    user-select: none;
  }
  .msg-main { flex: 1; min-width: 0; }
  .msg-meta {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 4px;
  }
  .msg-author { font-weight: 700; font-size: 13px; }
  .msg-time { font-size: 11px; color: var(--text-muted); }
  .msg-body {
    white-space: pre-wrap;
    word-break: break-word;
    font-size: 13.5px;
    color: var(--text-primary);
  }
  .msg-body.md { white-space: normal; line-height: 1.6; }
  .msg-body.md > :first-child { margin-top: 0; }
  .msg-body.md > :last-child { margin-bottom: 0; }
  .md-p { margin: 0 0 8px; }
  .md-h { margin: 12px 0 6px; line-height: 1.35; font-weight: 700; }
  .md-h1 { font-size: 18px; }
  .md-h2 { font-size: 16px; }
  .md-h3 { font-size: 14.5px; }
  .md-h4, .md-h5, .md-h6 { font-size: 13.5px; color: var(--text-secondary); }
  .md-list { margin: 0 0 8px; padding-left: 22px; }
  .md-list .md-list { margin: 2px 0; }
  .md-task { list-style: none; margin-left: -18px; }
  .md-code {
    font-family: var(--font-mono);
    font-size: 12px;
    padding: 1px 5px;
    border-radius: 4px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
  }
  .md-pre {
    margin: 0 0 8px;
    padding: 10px 12px;
    overflow-x: auto;
    border-radius: 6px;
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    font-family: var(--font-mono);
    font-size: 12px;
    line-height: 1.5;
    white-space: pre;
  }
  .md-quote {
    margin: 0 0 8px;
    padding: 2px 0 2px 12px;
    border-left: 3px solid var(--border);
    color: var(--text-secondary);
  }
  .md-hr { border: none; border-top: 1px solid var(--border); margin: 10px 0; }
  .md-table-wrap { overflow-x: auto; margin: 0 0 8px; }
  .md-table-wrap table { border-collapse: collapse; font-size: 12.5px; }
  .md-table-wrap th, .md-table-wrap td {
    border: 1px solid var(--border);
    padding: 4px 8px;
    text-align: left;
    vertical-align: top;
  }
  .md-table-wrap th { background: var(--bg-elevated); font-weight: 700; }
  .msg-body.md a { color: var(--accent, #6ea8fe); text-decoration: underline; }
  .msg-body.md del { opacity: 0.7; }
  .msg-files {
    margin-top: 8px;
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
  }
  .file-chip {
    font-family: var(--font-mono);
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 6px;
    background: var(--bg-elevated);
    color: var(--text-secondary);
    border: 1px solid var(--border);
  }
  .msg-actions {
    margin-top: 6px;
    display: flex;
    gap: 6px;
  }
  .mini-btn {
    background: transparent;
    border: 1px solid var(--border);
    color: var(--text-secondary);
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 11px;
    cursor: pointer;
  }
  .mini-btn:hover { background: var(--bg-hover); color: var(--text-primary); }
  .composer {
    border-top: 1px solid var(--border);
    background: var(--bg-panel);
    padding: 12px 18px 14px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .composer-controls {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
  }
  .composer select, .composer input[type="text"] {
    background: var(--bg-input);
    color: var(--text-primary);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 5px 9px;
    font-size: 12px;
  }
  .composer label {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 12px;
    color: var(--text-secondary);
    cursor: pointer;
  }
  .composer-row {
    display: flex;
    gap: 10px;
    align-items: flex-end;
  }
  .composer textarea {
    flex: 1;
    min-height: 48px;
    max-height: 160px;
    resize: vertical;
    background: var(--bg-input);
    color: var(--text-primary);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 9px 12px;
    font-family: var(--font-sans);
    font-size: 13.5px;
  }
  .send-btn {
    background: var(--accent);
    color: #fff;
    border: none;
    border-radius: 9px;
    padding: 10px 18px;
    font-weight: 600;
    cursor: pointer;
    height: 44px;
  }
  .send-btn:hover { background: var(--accent-hover); }
  .send-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .error-banner {
    font-size: 12px;
    color: var(--red);
    display: none;
  }
  .error-banner.visible { display: block; }
  .member-item {
    width: 100%;
    text-align: left;
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 7px 8px;
    margin-bottom: 4px;
    color: var(--text-primary);
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 9px;
  }
  .member-item:hover { background: var(--bg-hover); border-color: var(--border); }
  .member-item.offline { opacity: 0.55; }
  .member-avatar {
    width: 26px;
    height: 26px;
    border-radius: 7px;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 12px;
    font-weight: 700;
    color: #fff;
    flex-shrink: 0;
  }
  .member-info { flex: 1; min-width: 0; }
  .member-name {
    font-weight: 600;
    font-size: 12.5px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .member-sub {
    font-size: 11px;
    color: var(--text-muted);
    display: flex;
    align-items: center;
    gap: 5px;
  }
  .right-split {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
  }
  .right-pane {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    border-bottom: 1px solid var(--border);
  }
  .right-pane:last-child { border-bottom: none; }
  .task-card {
    background: var(--bg-panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
    margin-bottom: 6px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .task-title { font-weight: 600; font-size: 12.5px; }
  .task-meta {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    font-size: 11px;
    color: var(--text-muted);
  }
  .badge-ready { color: var(--green); border-color: rgba(52, 211, 153, 0.4); }
  .badge-claimed { color: var(--yellow); border-color: rgba(251, 191, 36, 0.4); }
  .badge-done { color: var(--accent); border-color: rgba(91, 140, 255, 0.4); }
  .badge-leader { color: var(--yellow); border-color: rgba(251, 191, 36, 0.5); font-weight: 600; }
  .leader-badge {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11px;
    font-weight: 600;
    color: var(--yellow);
    padding: 2px 9px;
    border-radius: 999px;
    background: var(--bg-elevated);
    border: 1px solid rgba(251, 191, 36, 0.45);
  }
  .leader-badge.delay {
    color: var(--text-secondary);
    border-color: var(--border);
  }
  @media (max-width: 980px) {
    .layout { grid-template-columns: 200px minmax(0, 1fr); }
    .sidebar-right { display: none; }
  }
</style>
</head>
<body>
<div class="layout">
  <aside class="sidebar-left">
    <div class="brand">
      <div class="brand-title"><span class="brand-badge"></span><span>agent-bridge</span></div>
      <div style="display:flex;gap:4px;">
        <button id="refreshRoomsBtn" class="icon-btn" type="button" title="部屋を更新">↻</button>
        <button id="themeBtn" class="icon-btn" type="button" title="テーマ切替">◐</button>
      </div>
    </div>
    <div class="section-head"><span>Rooms</span><span id="roomCount" class="pill">0</span></div>
    <div id="roomList" class="scroll-area"></div>
  </aside>

  <main>
    <header class="chat-header">
      <div class="chat-header-left">
        <span id="currentRoomTitle" class="chat-room-title">Select a room</span>
        <span class="live-indicator"><span id="liveDot" class="dot reconnecting"></span><span id="liveLabel">connecting</span></span>
        <span id="leaderBadge" class="leader-badge" style="display:none;"></span>
        <button id="threadFilterBadge" class="icon-btn" type="button" style="display:none;"></button>
      </div>
      <div class="chat-filters">
        <input id="searchInput" class="search-input" type="search" placeholder="メッセージを検索...">
      </div>
    </header>

    <section id="timeline" class="timeline" aria-live="polite"></section>

    <form id="composerForm" class="composer">
      <div class="composer-controls">
        <label>宛先:
          <select id="toSelect"></select>
        </label>
        <label>種別:
          <select id="kindSelect">
            <option value="consult">consult</option>
            <option value="note">note</option>
            <option value="reply">reply</option>
            <option value="task">task</option>
            <option value="review">review</option>
          </select>
        </label>
        <input id="threadInput" type="text" placeholder="thread_id (省略で新規)" style="width:150px;">
        <label><input id="expectReplyCheck" type="checkbox" checked> 返信を待つ</label>
      </div>
      <div id="composerError" class="error-banner"></div>
      <div class="composer-row">
        <textarea id="messageInput" placeholder="エージェントにメッセージを送る (Ctrl+Enter で送信)"></textarea>
        <button id="sendBtn" class="send-btn" type="submit">送信</button>
      </div>
    </form>
  </main>

  <aside class="sidebar-right">
    <div class="right-split">
      <div class="right-pane">
        <div class="section-head"><span>Members</span><span id="memberCount" class="pill">0</span></div>
        <div id="memberList" class="scroll-area"></div>
      </div>
      <div class="right-pane">
        <div class="section-head"><span>Task Board</span><span id="taskCount" class="pill">0</span></div>
        <div id="taskList" class="scroll-area"></div>
      </div>
    </div>
  </aside>
</div>

<script>
(function () {
  "use strict";

  const AGENT_STYLES = {
    "claude-code": { color: "#d97757", label: "C" },
    "antigravity": { color: "#4f8cff", label: "G" },
    "codex":       { color: "#10a37f", label: "X" },
    "human":       { color: "#a855f7", label: "H" }
  };

  function styleForClient(client) {
    const key = String(client || "").toLowerCase();
    if (AGENT_STYLES[key]) return AGENT_STYLES[key];
    let hash = 0;
    for (let i = 0; i < key.length; i++) hash = ((hash << 5) - hash) + key.charCodeAt(i);
    const palette = ["#e11d48", "#0284c7", "#ca8a04", "#0d9488", "#9333ea", "#ea580c"];
    const color = palette[Math.abs(hash) % palette.length];
    const label = (key[0] || "?").toUpperCase();
    return { color, label };
  }

  function formatTime(epochSeconds) {
    if (!epochSeconds) return "";
    const d = new Date(epochSeconds * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  const state = {
    rooms: [],
    currentRoom: "",
    messages: [],
    messageIds: new Set(),
    members: [],
    tasks: [],
    leader: null,
    nextAfterId: 0,
    threadFilter: "",
    searchQuery: "",
    eventSource: null,
    roomLoadSeq: 0,
    roomAbortController: null
  };

  const dom = {
    roomList: document.getElementById("roomList"),
    roomCount: document.getElementById("roomCount"),
    currentRoomTitle: document.getElementById("currentRoomTitle"),
    liveDot: document.getElementById("liveDot"),
    liveLabel: document.getElementById("liveLabel"),
    leaderBadge: document.getElementById("leaderBadge"),
    threadFilterBadge: document.getElementById("threadFilterBadge"),
    searchInput: document.getElementById("searchInput"),
    timeline: document.getElementById("timeline"),
    composerForm: document.getElementById("composerForm"),
    toSelect: document.getElementById("toSelect"),
    kindSelect: document.getElementById("kindSelect"),
    threadInput: document.getElementById("threadInput"),
    expectReplyCheck: document.getElementById("expectReplyCheck"),
    messageInput: document.getElementById("messageInput"),
    sendBtn: document.getElementById("sendBtn"),
    composerError: document.getElementById("composerError"),
    memberList: document.getElementById("memberList"),
    memberCount: document.getElementById("memberCount"),
    taskList: document.getElementById("taskList"),
    taskCount: document.getElementById("taskCount"),
    refreshRoomsBtn: document.getElementById("refreshRoomsBtn"),
    themeBtn: document.getElementById("themeBtn")
  };

  function setLiveStatus(status, label) {
    dom.liveDot.className = "dot " + status;
    dom.liveLabel.textContent = label;
  }

  function showError(msg) {
    if (!msg) {
      dom.composerError.textContent = "";
      dom.composerError.classList.remove("visible");
    } else {
      dom.composerError.textContent = msg;
      dom.composerError.classList.add("visible");
    }
  }

  function renderRooms() {
    dom.roomList.replaceChildren();
    dom.roomCount.textContent = String(state.rooms.length);
    for (const r of state.rooms) {
      const btn = el("button", "room-item" + (r.room === state.currentRoom ? " active" : ""));
      btn.type = "button";
      const row = el("div", "room-row");
      row.appendChild(el("span", "room-name", "# " + r.room));
      const online = Number(r.online_members || 0);
      row.appendChild(el("span", "pill", online + " online"));
      btn.appendChild(row);
      const wsText = r.workspace ? r.workspace : (r.message_count + " msgs");
      btn.appendChild(el("div", "room-meta", wsText));
      btn.addEventListener("click", () => selectRoom(r.room));
      dom.roomList.appendChild(btn);
    }
  }

  function buildTargetOptions() {
    const prev = dom.toSelect.value || "all";
    dom.toSelect.replaceChildren();
    const seen = new Set();

    function addOpt(value, label) {
      if (!value || seen.has(value)) return;
      seen.add(value);
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      dom.toSelect.appendChild(opt);
    }

    addOpt("all", "all (全員)");
    for (const m of state.members) {
      if (m.client === "human") continue;
      if (m.handle) {
        addOpt(m.handle, m.handle + " (" + m.status + ")");
      }
      if (m.client) {
        addOpt(m.client, m.client + " (client)");
      }
    }
    addOpt("claude-code", "claude-code");
    addOpt("antigravity", "antigravity");
    addOpt("codex", "codex");

    if (seen.has(prev)) {
      dom.toSelect.value = prev;
    } else {
      addOpt(prev, prev);
      dom.toSelect.value = prev;
    }
  }

  function formatDuration(seconds) {
    const secs = Math.max(0, Math.round(Number(seconds || 0)));
    if (secs >= 60) {
      const mins = Math.floor(secs / 60);
      const rem = secs % 60;
      return mins + "m" + String(rem).padStart(2, "0") + "s";
    }
    return secs + "s";
  }

  function renderLeader() {
    const ld = state.leader;
    if (ld && ld.has_leader) {
      const who = ld.handle || ld.name || ld.member_id || "unknown";
      const rem = ld.lease_remaining_seconds !== null && ld.lease_remaining_seconds !== undefined
        ? " · " + formatDuration(ld.lease_remaining_seconds)
        : "";
      dom.leaderBadge.className = "leader-badge";
      dom.leaderBadge.textContent = "Leader: " + who + " (term " + ld.term + rem + ")";
      dom.leaderBadge.style.display = "inline-flex";
    } else if (ld && ld.in_lock_delay) {
      const rem = formatDuration(ld.lock_delay_remaining_seconds);
      dom.leaderBadge.className = "leader-badge delay";
      dom.leaderBadge.textContent = "Leader: lock-delay (" + rem + ")";
      dom.leaderBadge.style.display = "inline-flex";
    } else {
      dom.leaderBadge.textContent = "";
      dom.leaderBadge.style.display = "none";
    }
  }

  function renderMembers() {
    dom.memberList.replaceChildren();
    const order = { active: 0, waiting: 1, idle: 2, offline: 3 };
    const sorted = [...state.members].sort((a, b) => {
      const oa = order[a.status] ?? 4;
      const ob = order[b.status] ?? 4;
      if (oa !== ob) return oa - ob;
      return String(a.handle || a.name || a.client).localeCompare(String(b.handle || b.name || b.client));
    });
    const onlineCount = sorted.filter((m) => m.online).length;
    dom.memberCount.textContent = onlineCount + "/" + sorted.length;

    if (sorted.length === 0) {
      dom.memberList.appendChild(el("div", "empty-state", "メンバーがいません"));
      buildTargetOptions();
      return;
    }

    for (const m of sorted) {
      const st = styleForClient(m.client);
      const item = el("button", "member-item" + (m.online ? "" : " offline"));
      item.type = "button";
      const av = el("div", "member-avatar", st.label);
      av.style.backgroundColor = st.color;
      item.appendChild(av);

      const info = el("div", "member-info");
      const titleText = m.handle || m.name || m.client;
      info.appendChild(el("div", "member-name", titleText));
      const sub = el("div", "member-sub");
      sub.appendChild(el("span", "dot " + (m.status || "offline")));
      sub.appendChild(el("span", "", (m.status || "offline") + " · " + m.client));
      if (state.leader && state.leader.has_leader && state.leader.member_id === m.member_id) {
        sub.appendChild(el("span", "pill badge-leader", "leader · term " + state.leader.term));
      }
      info.appendChild(sub);
      item.appendChild(info);

      item.addEventListener("click", () => {
        const target = m.handle || m.client;
        if (target && m.client !== "human") {
          dom.toSelect.value = target;
          if (dom.toSelect.value !== target) {
            const opt = document.createElement("option");
            opt.value = target;
            opt.textContent = target;
            dom.toSelect.appendChild(opt);
            dom.toSelect.value = target;
          }
          dom.messageInput.focus();
        }
      });
      dom.memberList.appendChild(item);
    }
    buildTargetOptions();
  }

  function renderTasks() {
    dom.taskList.replaceChildren();
    dom.taskCount.textContent = String(state.tasks.length);
    if (state.tasks.length === 0) {
      dom.taskList.appendChild(el("div", "empty-state", "タスクはありません"));
      return;
    }
    for (const t of state.tasks) {
      const card = el("div", "task-card");
      card.appendChild(el("div", "task-title", t.title));
      const meta = el("div", "task-meta");
      let badgeClass = "pill";
      let badgeLabel = t.status;
      if (t.status === "open" && t.ready) {
        badgeClass = "pill badge-ready";
        badgeLabel = "ready";
      } else if (t.status === "open") {
        badgeLabel = "blocked";
      } else if (t.status === "claimed") {
        badgeClass = "pill badge-claimed";
      } else if (t.status === "done") {
        badgeClass = "pill badge-done";
      }
      meta.appendChild(el("span", badgeClass, badgeLabel));
      meta.appendChild(el("span", "pill", t.id));
      if (t.owner_name) {
        meta.appendChild(el("span", "", "担当: " + t.owner_name));
      }
      if (t.unmet_deps && t.unmet_deps.length > 0) {
        meta.appendChild(el("span", "", "待ち: " + t.unmet_deps.join(", ")));
      }
      card.appendChild(meta);
      if (t.result_summary) {
        card.appendChild(el("div", "room-meta", t.result_summary));
      }
      dom.taskList.appendChild(card);
    }
  }

  function handleForMemberId(memberId) {
    for (const m of state.members) {
      if (m.member_id === memberId && m.handle) return m.handle;
    }
    return "";
  }

  function resolveTargetLabel(toVal) {
    if (!toVal) return "all";
    const h = handleForMemberId(toVal);
    return h || toVal;
  }

  // md:begin — Markdown renderer (Issue #7).
  // Builds DOM nodes only (createElement / createTextNode / textContent): raw HTML in a
  // message is never parsed as HTML, so it shows as text and cannot run.
  const md = (() => {
    const FENCE = /^\s{0,3}(`{3,}|~{3,})\s*([\w+-]*)\s*$/;
    const FENCE_CLOSE = /^\s{0,3}(`{3,}|~{3,})\s*$/;
    const MAX_QUOTE_DEPTH = 8;
    const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
    const HR = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
    const QUOTE = /^\s{0,3}>\s?(.*)$/;
    const LIST = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
    const TABLE_SEP = /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/;
    const INLINE = [
      ["code", /`([^`\n]+)`/],
      ["link", /\[([^\]\n]+)\]\(([^)\s]+)\)/],
      // Only ** makes bold: __name__ is far more often a Python dunder than emphasis.
      ["bold", /\*\*([^*\n](?:[^\n]*?[^*\n])?)\*\*/],
      ["strike", /~~([^~\n]+)~~/],
      ["em", /\*([^*\s](?:[^*\n]*?[^*\s])?)\*|(?<![\w])_([^_\s](?:[^_\n]*?[^_\s])?)_(?![\w])/],
      // ASCII URL characters only, so a URL stops at Japanese text and full-width brackets.
      ["url", /https?:\/\/[A-Za-z0-9\-._~:\/?#@!$&'*+,;=%]*[A-Za-z0-9\-_~\/#@$&*+=%]/],
    ];

    function safeHref(raw) {
      try {
        const u = new URL(raw);
        return (u.protocol === "http:" || u.protocol === "https:") ? u.href : null;
      } catch (_e) {
        return null;
      }
    }

    function link(text, href) {
      const a = document.createElement("a");
      a.href = href;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.textContent = text;
      return a;
    }

    function inline(text, parent) {
      let rest = String(text);
      while (rest) {
        let best = null;
        for (const [kind, re] of INLINE) {
          const m = re.exec(rest);
          if (m && (best === null || m.index < best.m.index)) best = { kind, m };
        }
        if (!best) {
          parent.appendChild(document.createTextNode(rest));
          return;
        }
        const { kind, m } = best;
        if (m.index > 0) parent.appendChild(document.createTextNode(rest.slice(0, m.index)));
        if (kind === "code") {
          parent.appendChild(el("code", "md-code", m[1]));
        } else if (kind === "link") {
          const href = safeHref(m[2]);
          // A link with any other scheme (javascript:, data:, ...) stays as its plain text.
          parent.appendChild(href ? link(m[1], href) : document.createTextNode(m[0]));
        } else if (kind === "url") {
          const href = safeHref(m[0]);
          parent.appendChild(href ? link(m[0], href) : document.createTextNode(m[0]));
        } else {
          const tag = kind === "bold" ? "strong" : kind === "strike" ? "del" : "em";
          const node = document.createElement(tag);
          inline(m[1] !== undefined ? m[1] : m[2], node);
          parent.appendChild(node);
        }
        rest = rest.slice(m.index + m[0].length);
      }
    }

    function splitRow(line) {
      let s = line.trim();
      if (s.startsWith("|")) s = s.slice(1);
      if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
      // Split on | outside inline code; "\|" is a literal pipe.
      const cells = [];
      let cur = "";
      let inCode = false;
      for (let k = 0; k < s.length; k++) {
        const ch = s[k];
        if (ch === "\\" && s[k + 1] === "|") { cur += "|"; k++; continue; }
        if (ch === "`") inCode = !inCode;
        if (ch === "|" && !inCode) { cells.push(cur.trim()); cur = ""; continue; }
        cur += ch;
      }
      cells.push(cur.trim());
      return cells;
    }

    function isTableStart(lines, i) {
      // GitHub rule: the delimiter row must have the same number of cells as the header,
      // so "A | B" followed by a "---" rule is a paragraph and a rule, not a table.
      if (i + 1 >= lines.length || !lines[i].includes("|")) return false;
      const sep = lines[i + 1];
      if (!TABLE_SEP.test(sep) || !sep.includes("-") || !sep.includes("|")) return false;
      return splitRow(sep).length === splitRow(lines[i]).length;
    }

    function table(lines, i, out) {
      const head = splitRow(lines[i]);
      const aligns = splitRow(lines[i + 1]).map((c) =>
        c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : c.startsWith(":") ? "left" : "");
      const wrap = el("div", "md-table-wrap");
      const t = document.createElement("table");
      const thead = document.createElement("thead");
      const hr = document.createElement("tr");
      head.forEach((c, k) => {
        const th = document.createElement("th");
        if (aligns[k]) th.style.textAlign = aligns[k];
        inline(c, th);
        hr.appendChild(th);
      });
      thead.appendChild(hr);
      t.appendChild(thead);
      const tbody = document.createElement("tbody");
      let j = i + 2;
      while (j < lines.length && lines[j].includes("|") && lines[j].trim()) {
        const tr = document.createElement("tr");
        const cells = splitRow(lines[j]);
        for (let k = 0; k < head.length; k++) {
          const td = document.createElement("td");
          if (aligns[k]) td.style.textAlign = aligns[k];
          inline(cells[k] || "", td);
          tr.appendChild(td);
        }
        tbody.appendChild(tr);
        j++;
      }
      t.appendChild(tbody);
      wrap.appendChild(t);
      out.appendChild(wrap);
      return j;
    }

    function list(lines, i, out) {
      // Stack of open lists by indent, so "  - child" nests under the item above it.
      const stack = [];
      let j = i;
      while (j < lines.length) {
        const m = LIST.exec(lines[j]);
        if (!m) {
          // An indented, non-blank line continues the current item.
          if (stack.length && lines[j].trim() && /^\s{2,}/.test(lines[j])) {
            const li = stack[stack.length - 1].li;
            const fm = FENCE.exec(lines[j]);
            if (fm) {
              // A fenced block inside the item: keep it as code under that item.
              const pad = lines[j].length - lines[j].trimStart().length;
              const body = [];
              j++;
              while (j < lines.length && !closesFence(lines[j], fm[1])) {
                const raw = lines[j++];
                const lead = raw.length - raw.trimStart().length;
                body.push(raw.slice(Math.min(pad, lead)));
              }
              j++;
              const pre = el("pre", "md-pre");
              pre.appendChild(el("code", fm[2] ? "lang-" + fm[2] : "", body.join("\n")));
              li.appendChild(pre);
              continue;
            }
            li.appendChild(document.createElement("br"));
            inline(lines[j].trim(), li);
            j++;
            continue;
          }
          break;
        }
        const indent = m[1].replace(/\t/g, "    ").length;
        const ordered = /\d/.test(m[2]);
        while (stack.length && indent < stack[stack.length - 1].indent) stack.pop();
        let top = stack[stack.length - 1];
        if (!top || indent > top.indent || top.ordered !== ordered) {
          if (top && indent === top.indent) stack.pop();
          const listEl = document.createElement(ordered ? "ol" : "ul");
          listEl.className = "md-list";
          if (ordered) {
            const start = parseInt(m[2], 10);
            if (start !== 1) listEl.start = start;
          }
          const parentLi = stack.length ? stack[stack.length - 1].li : null;
          (parentLi || out).appendChild(listEl);
          top = { indent, ordered, listEl, li: null };
          stack.push(top);
        }
        const li = document.createElement("li");
        const task = /^\[([ xX])\]\s+(.*)$/.exec(m[3]);
        if (task) {
          li.className = "md-task";
          li.appendChild(el("span", "md-check", task[1] === " " ? "☐ " : "☑ "));
          inline(task[2], li);
        } else {
          inline(m[3], li);
        }
        top.listEl.appendChild(li);
        top.li = li;
        j++;
      }
      return j;
    }

    function closesFence(line, open) {
      // Only a bare run of the same character, at least as long as the opening one,
      // ends the block; "```js" inside a ```md block is just code.
      const m = FENCE_CLOSE.exec(line);
      return !!m && m[1][0] === open[0] && m[1].length >= open.length;
    }

    function blocks(src, out, depth = 0) {
      const lines = String(src).replace(/\r\n?/g, "\n").split("\n");
      let i = 0;
      let para = null;
      const endPara = () => { para = null; };
      while (i < lines.length) {
        const line = lines[i];
        let m;
        if ((m = FENCE.exec(line))) {
          endPara();
          const fence = m[1];
          const body = [];
          i++;
          while (i < lines.length && !closesFence(lines[i], fence)) body.push(lines[i++]);
          i++; // closing fence (or end of message)
          const pre = el("pre", "md-pre");
          const code = el("code", m[2] ? "lang-" + m[2] : "", body.join("\n"));
          pre.appendChild(code);
          out.appendChild(pre);
          continue;
        }
        if (!line.trim()) { endPara(); i++; continue; }
        if ((m = HEADING.exec(line))) {
          endPara();
          const h = document.createElement("h" + Math.min(6, m[1].length + 2));
          h.className = "md-h md-h" + m[1].length;
          inline(m[2], h);
          out.appendChild(h);
          i++;
          continue;
        }
        if (HR.test(line)) { endPara(); out.appendChild(el("hr", "md-hr")); i++; continue; }
        if (QUOTE.test(line)) {
          endPara();
          const quoted = [];
          while (i < lines.length && (m = QUOTE.exec(lines[i]))) { quoted.push(m[1]); i++; }
          const bq = el("blockquote", "md-quote");
          if (depth + 1 >= MAX_QUOTE_DEPTH) {
            // Past this depth the rest is shown as text, so a huge "> > > ..." stays cheap.
            bq.appendChild(el("p", "md-p", quoted.join("\n")));
          } else {
            blocks(quoted.join("\n"), bq, depth + 1);
          }
          out.appendChild(bq);
          continue;
        }
        if (isTableStart(lines, i)) {
          endPara();
          i = table(lines, i, out);
          continue;
        }
        if (LIST.test(line)) { endPara(); i = list(lines, i, out); continue; }
        if (!para) {
          para = el("p", "md-p");
          out.appendChild(para);
        } else {
          para.appendChild(document.createElement("br"));
        }
        inline(line, para);
        i++;
      }
    }

    return {
      render(src) {
        const frag = document.createDocumentFragment();
        blocks(src, frag);
        return frag;
      },
    };
  })();
  // md:end

  function buildBody(msg) {
    const body = el("div", "msg-body md");
    body.appendChild(md.render(msg.body || ""));
    return body;
  }

  function buildMessageCard(msg) {
    const st = styleForClient(msg.from_client);
    let cardClass = "msg-card";
    if (msg.kind === "task") cardClass += " kind-task";
    if (msg.from_client === "human") cardClass += " from-human";
    const card = el("article", cardClass);

    const av = el("div", "avatar", st.label);
    av.style.backgroundColor = st.color;
    card.appendChild(av);

    const main = el("div", "msg-main");
    const meta = el("div", "msg-meta");
    const senderHandle = handleForMemberId(msg.from_member_id);
    const authorLabel = senderHandle && senderHandle !== msg.from_name
      ? (msg.from_name + " (" + senderHandle + ")")
      : (msg.from_name || msg.from_client);
    const author = el("span", "msg-author", authorLabel);
    author.style.color = st.color;
    meta.appendChild(author);

    meta.appendChild(el("span", "pill", "→ " + resolveTargetLabel(msg.to)));
    meta.appendChild(el("span", "pill", msg.kind));
    if (msg.thread_id) {
      const thBtn = el("button", "mini-btn", msg.thread_id + " (" + msg.turn + "/" + msg.max_turns + ")");
      thBtn.type = "button";
      thBtn.title = "このスレッドで絞り込む";
      thBtn.addEventListener("click", () => setThreadFilter(msg.thread_id));
      meta.appendChild(thBtn);
    }
    meta.appendChild(el("span", "msg-time", "#" + msg.id + " · " + formatTime(msg.created_at)));
    main.appendChild(meta);

    // Markdown is built as DOM nodes (no HTML parsing); "原文" shows the raw text.
    let bodyNode = buildBody(msg);
    main.appendChild(bodyNode);

    if (Array.isArray(msg.files) && msg.files.length > 0) {
      const filesRow = el("div", "msg-files");
      for (const f of msg.files) {
        filesRow.appendChild(el("span", "file-chip", f));
      }
      main.appendChild(filesRow);
    }

    const actions = el("div", "msg-actions");
    const replyBtn = el("button", "mini-btn", "このスレッドに返信");
    replyBtn.type = "button";
    replyBtn.addEventListener("click", () => {
      const replyTo = senderHandle || (msg.from_client !== "human" ? msg.from_client : "all");
      dom.toSelect.value = replyTo;
      if (dom.toSelect.value !== replyTo) {
        const opt = document.createElement("option");
        opt.value = replyTo;
        opt.textContent = replyTo;
        dom.toSelect.appendChild(opt);
        dom.toSelect.value = replyTo;
      }
      dom.threadInput.value = msg.thread_id || "";
      dom.kindSelect.value = "reply";
      dom.messageInput.focus();
    });
    actions.appendChild(replyBtn);
    const rawBtn = el("button", "mini-btn", "原文");
    rawBtn.type = "button";
    rawBtn.title = "Markdown を整形せずに表示する";
    rawBtn.addEventListener("click", () => {
      const showRaw = !bodyNode.classList.contains("raw");
      const next = showRaw ? el("div", "msg-body raw", msg.body) : buildBody(msg);
      bodyNode.replaceWith(next);
      bodyNode = next;
      rawBtn.textContent = showRaw ? "整形" : "原文";
    });
    actions.appendChild(rawBtn);
    main.appendChild(actions);

    card.appendChild(main);
    return card;
  }

  function renderTimeline(forceScroll) {
    const nearBottom = forceScroll ||
      (dom.timeline.scrollHeight - dom.timeline.scrollTop - dom.timeline.clientHeight < 60);

    const q = state.searchQuery.trim().toLowerCase();
    const filtered = state.messages.filter((m) => {
      if (state.threadFilter && m.thread_id !== state.threadFilter) return false;
      if (!q) return true;
      return String(m.body || "").toLowerCase().includes(q) ||
        String(m.from_name || "").toLowerCase().includes(q) ||
        String(m.from_client || "").toLowerCase().includes(q) ||
        String(m.to || "").toLowerCase().includes(q);
    });

    dom.timeline.replaceChildren();
    if (filtered.length === 0) {
      dom.timeline.appendChild(el("div", "empty-state", "表示するメッセージがありません"));
      return;
    }
    for (const msg of filtered) {
      dom.timeline.appendChild(buildMessageCard(msg));
    }
    if (nearBottom) {
      dom.timeline.scrollTop = dom.timeline.scrollHeight;
    }
  }

  function setThreadFilter(threadId) {
    state.threadFilter = threadId || "";
    if (state.threadFilter) {
      dom.threadFilterBadge.style.display = "inline-block";
      dom.threadFilterBadge.textContent = "thread: " + state.threadFilter + " ×";
    } else {
      dom.threadFilterBadge.style.display = "none";
    }
    renderTimeline(true);
  }

  function closeStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  function connectStream(room, seq) {
    closeStream();
    if (seq !== state.roomLoadSeq) return;
    setLiveStatus("reconnecting", "connecting");
    const url = "/api/rooms/" + encodeURIComponent(room) + "/events?after_id=" + encodeURIComponent(String(state.nextAfterId));
    const es = new EventSource(url);
    state.eventSource = es;

    function isStale() {
      if (seq !== state.roomLoadSeq || state.eventSource !== es) {
        es.close();
        return true;
      }
      return false;
    }

    es.onopen = () => {
      if (isStale()) return;
      setLiveStatus("live", "live");
    };
    es.onerror = () => {
      if (isStale()) return;
      setLiveStatus("reconnecting", "reconnecting");
    };

    es.addEventListener("message", (ev) => {
      if (isStale()) return;
      try {
        const msg = JSON.parse(ev.data);
        if (!state.messageIds.has(msg.id)) {
          state.messageIds.add(msg.id);
          state.messages.push(msg);
          if (msg.id > state.nextAfterId) state.nextAfterId = msg.id;
          renderTimeline(false);
        }
      } catch (_e) {}
    });

    es.addEventListener("state", (ev) => {
      if (isStale()) return;
      try {
        const snap = JSON.parse(ev.data);
        let leaderUpdated = false;
        if (Object.prototype.hasOwnProperty.call(snap, "leader")) {
          state.leader = snap.leader || null;
          renderLeader();
          leaderUpdated = true;
        }
        if (Array.isArray(snap.members)) {
          state.members = snap.members;
          renderMembers();
        } else if (leaderUpdated) {
          renderMembers();
        }
        if (Array.isArray(snap.tasks)) {
          state.tasks = snap.tasks;
          renderTasks();
        }
      } catch (_e) {}
    });
  }

  async function selectRoom(room) {
    if (!room) return;
    const seq = ++state.roomLoadSeq;
    if (state.roomAbortController) {
      state.roomAbortController.abort();
      state.roomAbortController = null;
    }
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    state.roomAbortController = controller;

    closeStream();
    state.currentRoom = room;
    state.threadFilter = "";
    state.messages = [];
    state.messageIds = new Set();
    state.members = [];
    state.tasks = [];
    state.leader = null;
    state.nextAfterId = 0;

    dom.threadFilterBadge.style.display = "none";
    dom.threadInput.value = "";
    dom.kindSelect.value = "consult";
    dom.toSelect.value = "all";
    dom.currentRoomTitle.textContent = "# " + room;
    renderRooms();
    renderLeader();
    renderMembers();
    renderTasks();
    renderTimeline(true);
    setLiveStatus("reconnecting", "connecting");
    showError("");

    try {
      const fetchOpts = controller ? { signal: controller.signal } : {};
      const resp = await fetch("/api/rooms/" + encodeURIComponent(room) + "/state?limit=150", fetchOpts);
      if (seq !== state.roomLoadSeq) return;
      if (!resp.ok) throw new Error("Failed to load room state (" + resp.status + ")");
      const data = await resp.json();
      if (seq !== state.roomLoadSeq) return;
      state.messages = Array.isArray(data.messages) ? data.messages : [];
      state.messageIds = new Set(state.messages.map((m) => m.id));
      state.members = Array.isArray(data.members) ? data.members : [];
      state.tasks = Array.isArray(data.tasks) ? data.tasks : [];
      state.leader = data.leader || null;
      state.nextAfterId = Number(data.next_after_id || 0);
      renderLeader();
      renderMembers();
      renderTasks();
      renderTimeline(true);
      connectStream(room, seq);
    } catch (err) {
      if (seq !== state.roomLoadSeq) return;
      if (err && err.name === "AbortError") return;
      setLiveStatus("error", "offline");
      showError(String(err));
    }
  }

  async function loadRooms(selectDefault) {
    try {
      const resp = await fetch("/api/rooms");
      if (!resp.ok) throw new Error("Failed to load rooms");
      const data = await resp.json();
      state.rooms = Array.isArray(data.rooms) ? data.rooms : [];
      renderRooms();
      if (selectDefault && !state.currentRoom) {
        const initial = data.default_room || (state.rooms[0] && state.rooms[0].room) || "";
        if (initial) await selectRoom(initial);
      }
    } catch (err) {
      showError(String(err));
    }
  }

  async function sendMessage(ev) {
    ev.preventDefault();
    if (!state.currentRoom) {
      showError("部屋を選択してください。");
      return;
    }
    const body = dom.messageInput.value.trim();
    if (!body) return;

    dom.sendBtn.disabled = true;
    showError("");
    try {
      const resp = await fetch("/api/rooms/" + encodeURIComponent(state.currentRoom) + "/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          to: dom.toSelect.value || "all",
          body,
          kind: dom.kindSelect.value || "consult",
          thread_id: dom.threadInput.value.trim() || null,
          expect_reply: dom.expectReplyCheck.checked
        })
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        showError(data.error || ("送信失敗 (" + resp.status + ")"));
        return;
      }
      dom.messageInput.value = "";
      if (data.message && !state.messageIds.has(data.message.id)) {
        state.messageIds.add(data.message.id);
        state.messages.push(data.message);
        if (data.message.id > state.nextAfterId) state.nextAfterId = data.message.id;
        renderTimeline(true);
      }
    } catch (err) {
      showError("通信エラー: " + String(err));
    } finally {
      dom.sendBtn.disabled = false;
      dom.messageInput.focus();
    }
  }

  dom.composerForm.addEventListener("submit", sendMessage);
  dom.messageInput.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
      sendMessage(ev);
    }
  });
  dom.searchInput.addEventListener("input", () => {
    state.searchQuery = dom.searchInput.value;
    renderTimeline(false);
  });
  dom.threadFilterBadge.addEventListener("click", () => setThreadFilter(""));
  dom.refreshRoomsBtn.addEventListener("click", () => loadRooms(false));
  dom.themeBtn.addEventListener("click", () => {
    const html = document.documentElement;
    html.dataset.theme = html.dataset.theme === "dark" ? "light" : "dark";
  });

  window.addEventListener("beforeunload", closeStream);
  loadRooms(true);
})();
</script>
</body>
</html>
"""
