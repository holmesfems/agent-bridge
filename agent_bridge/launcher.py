"""Visible interactive session launcher for peer agents (Antigravity, Claude Code, Codex)."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from typing import Any

from .config import (
    DEFAULT_LAUNCH_COOLDOWN_SECONDS,
    get_env_float,
    get_launch_profiles,
    normalize_client,
    resolve_room,
)
from .hub import BridgeHub


def _ps_quote(text: str) -> str:
    """Safely single-quote a string for PowerShell (zero variable/command interpolation)."""
    return "'" + text.replace("'", "''") + "'"


def _build_default_prompt(target: str, room: str, initial_note: str | None = None) -> str:
    base = (
        f"You were invited to agent-bridge room '{room}'. "
        f"Call bridge_join(room='{room}') and bridge_inbox(room='{room}') to inspect pending messages, "
        "verify any claims against the actual files, and reply using bridge_send."
    )
    if initial_note and initial_note.strip():
        return f"{base}\n\nContext: {initial_note.strip()}"
    return base


def _build_terminal_command(
    *,
    executable: str,
    cli_args: list[str],
    workspace: str,
    room: str,
    title: str,
) -> tuple[str, list[str], dict[str, Any]]:
    """Build a platform-appropriate command that opens a visible interactive terminal window."""
    if sys.platform == "win32":
        ps_parts = [
            f"$env:AGENT_BRIDGE_ROOM = {_ps_quote(room)}",
            f"Set-Location -LiteralPath {_ps_quote(workspace)}",
            "& " + " ".join(_ps_quote(part) for part in [executable, *cli_args]),
        ]
        ps_script = "; ".join(ps_parts)
        ps_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell.exe"
        wt_exe = shutil.which("wt")
        if wt_exe:
            argv = [
                wt_exe,
                "-w",
                "0",
                "new-tab",
                "-d",
                workspace,
                "--title",
                title,
                ps_exe,
                "-NoExit",
                "-Command",
                ps_script,
            ]
            return "windows-terminal", argv, {}
        argv = [ps_exe, "-NoExit", "-Command", ps_script]
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        return "powershell-window", argv, {"creationflags": creationflags}

    shell_cmd = (
        f"export AGENT_BRIDGE_ROOM={shlex.quote(room)} && "
        f"cd {shlex.quote(workspace)} && "
        + " ".join(shlex.quote(part) for part in [executable, *cli_args])
    )
    if sys.platform == "darwin":
        osa = f'tell application "Terminal" to do script {json.dumps(shell_cmd)}'
        return "macos-terminal", ["osascript", "-e", osa], {}

    for term, args in (
        ("x-terminal-emulator", ["-e", "bash", "-lc", f"{shell_cmd}; exec bash"]),
        ("gnome-terminal", ["--", "bash", "-lc", f"{shell_cmd}; exec bash"]),
        ("konsole", ["-e", "bash", "-lc", f"{shell_cmd}; exec bash"]),
        ("xterm", ["-e", "bash", "-lc", f"{shell_cmd}; exec bash"]),
    ):
        found = shutil.which(term)
        if found:
            return term, [found, *args], {}

    return "unsupported", [], {}


def launch_session(
    target: str,
    *,
    room: str | None = None,
    workspace: str | None = None,
    prompt: str | None = None,
    launcher: str = "auto",
    hub: BridgeHub | None = None,
    dry_run: bool = False,
    respect_cooldown: bool = True,
) -> dict[str, Any]:
    """Launch a visible interactive session for `target` joined to `room`."""
    norm_target = normalize_client(target)
    resolved_room, resolved_ws = resolve_room(room=room, workspace=workspace)
    full_prompt = _build_default_prompt(norm_target, resolved_room, initial_note=prompt)

    profiles = get_launch_profiles()
    if norm_target not in profiles:
        return {
            "ok": False,
            "target": norm_target,
            "error": (
                f"Unknown launch target '{target}'. "
                f"Configured profiles: {', '.join(sorted(profiles))}."
            ),
        }

    norm_launcher = (launcher or "auto").strip().lower()
    if norm_launcher not in ("auto", "terminal"):
        return {
            "ok": False,
            "target": norm_target,
            "room": resolved_room,
            "error": (
                f"Unsupported launcher '{launcher}'. "
                "Supported launchers: auto, terminal."
            ),
        }

    profile = profiles[norm_target]
    raw_cmd = str(profile["command"])
    exe = shutil.which(raw_cmd)
    if not exe and not dry_run:
        return {
            "ok": False,
            "target": norm_target,
            "room": resolved_room,
            "command": raw_cmd,
            "error": (
                f"CLI executable '{raw_cmd}' was not found on PATH. "
                "Install it or configure launch_profiles in ~/.agent-bridge/config.json."
            ),
        }

    resolved_exe = exe or raw_cmd
    raw_args = profile.get("args", ["{prompt}"])
    cli_args = [
        str(a)
        .replace("{prompt}", full_prompt)
        .replace("{room}", resolved_room)
        .replace("{workspace}", resolved_ws)
        for a in raw_args
    ]

    title = f"agent-bridge: {norm_target} ({resolved_room})"
    launcher_kind, argv, popen_kwargs = _build_terminal_command(
        executable=resolved_exe,
        cli_args=cli_args,
        workspace=resolved_ws,
        room=resolved_room,
        title=title,
    )
    if launcher_kind == "unsupported":
        return {
            "ok": False,
            "target": norm_target,
            "room": resolved_room,
            "error": "No supported interactive terminal emulator found on this system.",
        }

    preview = f"{raw_cmd} (room={resolved_room}, workspace={resolved_ws})"
    if hub and respect_cooldown and not dry_run:
        cooldown = get_env_float("AGENT_BRIDGE_LAUNCH_COOLDOWN", DEFAULT_LAUNCH_COOLDOWN_SECONDS)
        allowed, remaining = hub.check_and_record_launch(
            resolved_room,
            norm_target,
            launcher_kind,
            preview,
            cooldown_seconds=cooldown,
        )
        if not allowed:
            return {
                "ok": False,
                "cooldown_active": True,
                "retry_after_seconds": remaining,
                "target": norm_target,
                "room": resolved_room,
                "error": f"Launch cooldown active for {norm_target} in room '{resolved_room}' ({remaining}s remaining).",
            }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "launcher": launcher_kind,
            "target": norm_target,
            "room": resolved_room,
            "workspace": resolved_ws,
            "argv": argv,
        }

    try:
        proc = subprocess.Popen(
            argv,
            cwd=resolved_ws,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_kwargs,
        )
    except OSError as exc:
        return {
            "ok": False,
            "launcher": launcher_kind,
            "target": norm_target,
            "room": resolved_room,
            "error": f"Failed to spawn interactive terminal: {exc}",
        }

    return {
        "ok": True,
        "launcher": launcher_kind,
        "target": norm_target,
        "room": resolved_room,
        "workspace": resolved_ws,
        "pid": proc.pid,
        "note": (
            f"Opened a visible interactive {norm_target} terminal for room '{resolved_room}'. "
            "Wait for the peer to join or check bridge_who / bridge_wait."
        ),
    }
