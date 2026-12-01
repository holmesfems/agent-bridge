"""Tests for interactive session launcher and PowerShell quoting safety."""

from __future__ import annotations

from pathlib import Path

from agent_bridge.hub import BridgeHub
from agent_bridge.launcher import _ps_quote, launch_session


def test_ps_quote_neutralizes_injection() -> None:
    malicious = "hello'; Remove-Item -Recurse $env:USERPROFILE; `"
    quoted = _ps_quote(malicious)
    assert quoted.startswith("'") and quoted.endswith("'")
    # Internal single quote is doubled; everything else stays safely inside single quotes
    assert "hello''; Remove-Item" in quoted


def test_launch_dry_run_for_all_profiles(tmp_path: Path) -> None:
    hub = BridgeHub(tmp_path / "hub.db")
    for alias, expected in (
        ("claude", "claude-code"),
        ("agy", "antigravity"),
        ("codex", "codex"),
    ):
        res = launch_session(
            alias,
            room="test-room",
            workspace=str(tmp_path),
            prompt="Say hi",
            hub=hub,
            dry_run=True,
        )
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert res["target"] == expected
        assert res["room"] == "test-room"
        assert isinstance(res["argv"], list) and len(res["argv"]) > 0


def test_launch_unknown_target_returns_error(tmp_path: Path) -> None:
    res = launch_session("nonexistent-agent", workspace=str(tmp_path), dry_run=True)
    assert res["ok"] is False
    assert "Unknown launch target" in res["error"]


def test_launch_unsupported_launcher_returns_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:5387")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "dummy-token")
    for launcher in ("antigravity-ui", "ui", "custom"):
        res = launch_session("antigravity", workspace=str(tmp_path), launcher=launcher, dry_run=True)
        assert res["ok"] is False
        assert "Unsupported launcher" in res["error"]
