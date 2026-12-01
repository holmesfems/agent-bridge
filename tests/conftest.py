"""Shared pytest fixtures."""

from __future__ import annotations

import pytest

from agent_bridge import approvals


@pytest.fixture(autouse=True)
def _reset_approval_write_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # create_server() blocks answer writes for the whole process; keep tests independent.
    monkeypatch.setattr(approvals, "_answer_writes_blocked", False)
