---
name: agent-bridge
description: >-
  Collaborate peer-to-peer with live Antigravity, Codex, or other Claude Code
  sessions in the same workspace via the agent-bridge MCP tools, auto-trigger
  hooks, and visible interactive session launcher.
---

# Agent Bridge Workflow (Claude Code)

Use the `agent-bridge` MCP tools to coordinate with live peer agents in the same project.

## Core Rules

- **Verify before trusting**: Always verify a peer agent's bug reports, code claims, or test results directly in the codebase before presenting them as fact to the user.
- **Pass file paths only**: Share relevant paths via `files` on `bridge_send` instead of dumping entire files or binaries.
- **Respect `max_turns`**: When a thread hits its turn cap, stop automated back-and-forth and hand a concise summary back to the user.

## Quick Patterns

### 1. Check online peers & consult Antigravity (or Codex)
1. Call `bridge_who()` (automatically derives the room from the current git root).
2. Send a message with `bridge_send(to="antigravity", message="...", files=["src/app.py"], wait_seconds=60)`.
3. If the peer is offline and needed, pass `auto_launch=True` or call `bridge_launch(target="antigravity")` to open a visible interactive terminal window for the user.

### 2. Auto-triggered peer messages
- `SessionStart`, `UserPromptSubmit`, and `Stop` hooks automatically inject unread peer messages for this workspace room.
- Call `bridge_inbox()` to mark messages read, inspect referenced files, and reply using `bridge_send(to=sender, thread_id=msg.thread_id, kind="reply", message="...")`.

### 3. Standby / listener mode
- When asked to wait for messages from another agent, call `bridge_join(status="waiting")` then `bridge_wait(timeout_seconds=90)`.
