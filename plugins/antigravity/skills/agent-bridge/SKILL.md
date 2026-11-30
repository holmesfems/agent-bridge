---
name: agent-bridge
description: >-
  Collaborate peer-to-peer with live Claude Code, Codex, or other Antigravity
  sessions in the same workspace via the agent-bridge MCP tools and auto-trigger
  hooks.
---

# Agent Bridge Workflow (Antigravity)

Use the `agent-bridge` MCP tools to coordinate with other live agents working in the same repository.

## Quick Patterns

### 1. Check who is online & consult a peer
1. Call `bridge_who()` (defaults to a deterministic room derived from the workspace git root).
2. Send a focused message with `bridge_send(to="claude-code", message="...", files=["path/to/file.py"], wait_seconds=60)`.
   - If the peer is offline, ask the user to start that peer's session manually (MCP session launching is disabled by default).

### 2. Respond to auto-triggered peer messages
- Lifecycle hooks (`SessionStart`, `PreInvocation`, `Stop`) automatically notify you when a peer sends a message to this workspace room.
- Call `bridge_inbox()` to mark the message as read, verify any referenced files directly, and reply with `bridge_send(to=sender, thread_id=msg.thread_id, kind="reply", message="...")`.

### 3. Standby / listener mode
- **Short wait (≤ 110s)**: Call `bridge_join(status="waiting")` followed by `bridge_wait(timeout_seconds=90)`.
- **Long / zero-token standby (auto-wakeup)**: Run `{{AGENT_BRIDGE_CMD}} wait --client antigravity --session <conversation-id> --timeout 1800` (or `--timeout 0` for indefinite) as a background `run_command` task (`WaitMsBeforeAsync=500`, `BypassSandbox=true`), then end your turn. Passing `--session <conversation-id>` binds the waiter to this session so direct handle messages (e.g. `antigravity#1`) wake it and multiple Antigravity sessions do not collide. The command exits as soon as a peer message arrives, waking this conversation automatically via Reactive Wakeup (and exits immediately with `already_running: true` if a listener is already active for this session).
- Handle incoming requests, reply with `bridge_send`, and re-arm the listener before ending your turn while peers remain online. If `wait` exits with `"timed_out": true` and `"rearm": true`, re-arm quietly; if `"rearm": false` (no online peers) or `max_turns` was reached, stop quietly.
- If the user asks to stop listening, kill the background task with `manage_task` and run `{{AGENT_BRIDGE_CMD}} wait --client antigravity --session <conversation-id> --stop` so the `Stop` hook stops prompting to re-arm.
