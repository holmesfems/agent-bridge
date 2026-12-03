"""Configuration, path normalization, room derivation, and launcher profiles."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

CLIENT_ALIASES: dict[str, str] = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "gemini": "antigravity",
    "claude": "claude-code",
    "claude-code": "claude-code",
    "claudecode": "claude-code",
    "codex": "codex",
    "openai-codex": "codex",
}

DEFAULT_LAUNCH_PROFILES: dict[str, dict[str, Any]] = {
    "claude-code": {
        "command": "claude",
        "args": ["{prompt}"],
        "description": "Official Claude Code interactive CLI",
    },
    "antigravity": {
        "command": "agy",
        "args": ["{prompt}"],
        "description": "Official Antigravity interactive CLI",
    },
    "codex": {
        "command": "codex",
        "args": ["{prompt}"],
        "description": "Official OpenAI Codex interactive CLI",
    },
}

ONLINE_TTL_SECONDS = 600.0
DEFAULT_MAX_TURNS = 6
MAX_ALLOWED_TURNS = 20
DEFAULT_LAUNCH_COOLDOWN_SECONDS = 30.0
DEFAULT_STOP_HOOK_MAX_CONTINUES = 2
# A reply-expected message unanswered for this long is reported to its sender as stalled.
DEFAULT_STALL_SECONDS = 180.0
# Ignore unanswered messages older than this (stale threads are not worth nagging about).
DEFAULT_STALL_LOOKBACK_SECONDS = 6 * 3600.0
# Soft cap (Issue #4 Phase 2a): one member opening more reply-expected threads than this in
# the window gets a notice, since new threads sidestep max_turns. Notice only, never a refusal.
DEFAULT_THREAD_RATE_LIMIT = 5
DEFAULT_THREAD_RATE_WINDOW_SECONDS = 600.0
# A held task lease is reported to its owner ("jeopardy") once a third of it is left. This
# value is only for leases whose length is not recorded: a third of the default 600 s lease.
DEFAULT_LEASE_JEOPARDY_SECONDS = 200.0


def get_bridge_home(*, create: bool = True) -> Path:
    raw = os.environ.get("AGENT_BRIDGE_HOME", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".agent-bridge"
    if create:
        base.mkdir(parents=True, exist_ok=True)
    return base


def get_db_path() -> Path:
    raw = os.environ.get("AGENT_BRIDGE_DB", "").strip()
    if raw:
        path = Path(raw).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return get_bridge_home(create=True) / "hub.db"


def get_config_path(*, create_home: bool = False) -> Path:
    return get_bridge_home(create=create_home) / "config.json"


def load_user_config() -> dict[str, Any]:
    path = get_config_path(create_home=False)
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def normalize_client(value: str | None) -> str:
    if not value:
        return "unknown"
    cleaned = value.strip().lower()
    if not cleaned:
        return "unknown"
    return CLIENT_ALIASES.get(cleaned, cleaned)


def get_client_name() -> str:
    return normalize_client(os.environ.get("AGENT_BRIDGE_CLIENT"))


def get_default_member_name(client: str | None = None) -> str:
    raw = os.environ.get("AGENT_BRIDGE_NAME", "").strip()
    if raw:
        return raw
    return normalize_client(client or get_client_name())


def find_git_root(path: Path) -> Path:
    cur = path if path.is_dir() else path.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def normalize_workspace(workspace: str | Path | None = None) -> str:
    raw = str(workspace).strip() if workspace is not None else ""
    if not raw:
        raw = os.environ.get("AGENT_BRIDGE_WORKSPACE", "").strip() or os.getcwd()
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        resolved = Path(raw).expanduser()
    root = find_git_root(resolved)
    return str(root)


def canonical_path_key(path_str: str) -> str:
    norm = path_str.replace("\\", "/").rstrip("/")
    if os.name == "nt":
        norm = norm.lower()
    return norm


def sanitize_room_name(room: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", room.strip()).strip("-")
    return cleaned[:80] or "default"


def _room_workspace_root(root: Path) -> Path:
    """Use the main checkout for room IDs shared by linked Git worktrees."""
    git_file = root / ".git"
    if not git_file.is_file():
        return root
    try:
        gitdir_line = git_file.read_text(encoding="utf-8").strip()
        prefix = "gitdir: "
        if not gitdir_line.startswith(prefix):
            return root
        gitdir = root / gitdir_line.removeprefix(prefix)
        commondir = (gitdir / "commondir").read_text(encoding="utf-8").strip()
        if commondir:
            common = (gitdir / commondir).resolve()
            if common.name == ".git" and common.is_dir():
                return common.parent
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return root
    return root


def derive_room_from_workspace(workspace: str | Path | None = None) -> str:
    root = _room_workspace_root(Path(normalize_workspace(workspace)))
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", root.name or "workspace").strip("-").lower()
    if not slug:
        slug = "workspace"
    digest = hashlib.sha1(canonical_path_key(str(root)).encode("utf-8")).hexdigest()[:8]
    return f"{slug[:40]}-{digest}"


def resolve_room(room: str | None = None, workspace: str | None = None) -> tuple[str, str]:
    """Return (room_id, normalized_workspace)."""
    ws = normalize_workspace(workspace)
    if room and room.strip():
        return sanitize_room_name(room), ws
    env_room = os.environ.get("AGENT_BRIDGE_ROOM", "").strip()
    if env_room:
        return sanitize_room_name(env_room), ws
    return derive_room_from_workspace(ws), ws


def get_launch_profiles() -> dict[str, dict[str, Any]]:
    profiles = {k: dict(v) for k, v in DEFAULT_LAUNCH_PROFILES.items()}
    user_cfg = load_user_config()
    custom = user_cfg.get("launch_profiles")
    if isinstance(custom, dict):
        for key, val in custom.items():
            if isinstance(val, dict) and isinstance(val.get("command"), str):
                profiles[normalize_client(key)] = dict(val)
    return profiles


def get_env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def get_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def get_env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def is_launch_enabled() -> bool:
    """Whether MCP session launching (bridge_launch / auto_launch) is opted in."""
    return get_env_bool("AGENT_BRIDGE_ENABLE_LAUNCH", default=False)
