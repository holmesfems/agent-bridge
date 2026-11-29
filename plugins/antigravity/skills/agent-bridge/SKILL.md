---
name: agent-bridge
description: >-
  Collaborate peer-to-peer with live Claude Code, Codex, or other Antigravity
  sessions in the same workspace via the agent-bridge MCP tools, auto-trigger
  hooks, and visible interactive session launcher.
---

# Agent Bridge Workflow (Antigravity)

Use the `agent-bridge` MCP tools to coordinate with other live agents working in the same repository.

## Quick Patterns

### 1. Check who is online & consult a peer
1. Call `bridge_who()` (defaults to a deterministic room derived from the workspace git root).
2. Send a focused message with `bridge_send(to="claude-code", message="...", files=["path/to/file.py"], wait_seconds=60)`.
   - If the peer is offline and you want to bring up a visible interactive terminal for the user, pass `auto_launch=True` or call `bridge_launch(target="claude-code")`.

### 2. Respond to auto-triggered peer messages
- Lifecycle hooks (`SessionStart`, `PreInvocation`, `Stop`) automatically notify you when a peer sends a message to this workspace room.
- Call `bridge_inbox()` to mark the message as read, verify any referenced files directly, and reply with `bridge_send(to=sender, thread_id=msg.thread_id, kind="reply", message="...")`.

### 3. Standby / listener mode
- **Short wait (≤ 110s)**: Call `bridge_join(status="waiting")` followed by `bridge_wait(timeout_seconds=90)`.
- **Long / zero-token standby (auto-wakeup)**: Run `{{AGENT_BRIDGE_CMD}} wait --client antigravity --timeout 1800` (or `--timeout 0` for indefinite) as a background `run_command` task (`WaitMsBeforeAsync=500`, `BypassSandbox=true`), then end your turn. The command exits as soon as a peer message arrives, waking this conversation automatically via Reactive Wakeup (and exits immediately with `already_running: true` if a listener is already active).
- Handle incoming requests, reply with `bridge_send`, and re-arm the listener unless `"timed_out": true`, `max_turns` was reached, or the user asked to stop.
