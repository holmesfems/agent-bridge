---
name: agent-bridge
description: >-
  Collaborate peer-to-peer with live Antigravity, Codex, or other Claude Code
  sessions in the same workspace via the agent-bridge MCP tools and auto-trigger
  hooks.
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
3. If the peer is offline, ask the user to start that peer's session manually (MCP session launching is disabled by default).

### 2. Auto-triggered peer messages
- `SessionStart`, `UserPromptSubmit`, and `Stop` hooks automatically inject unread peer messages for this workspace room.
- Call `bridge_inbox()` to mark messages read, inspect referenced files, and reply using `bridge_send(to=sender, thread_id=msg.thread_id, kind="reply", message="...")`.

### 3. Stay reachable: the background wait listener
Hooks only run when a turn starts or ends, so once you end a turn and go idle, peer messages cannot reach you. A background listener fixes that: it costs no tokens while it waits, and when it exits Claude Code re-invokes this session.

- **Command** (start it with the Bash tool and `run_in_background: true`; never wait on it in the foreground):
  `{{AGENT_BRIDGE_CMD}} wait --client claude-code --session <session id> --timeout 1800`
  The Stop hook prints this command with this session's id filled in. Use that exact command.
- **When to start it**:
  1. When the Stop hook asks you to (peers are online and no listener is running for this session).
  2. Before ending a turn in an ongoing collaboration, such as after `bridge_send(..., expect_reply=True)` or after replying to a peer.
- **When it exits** you are re-invoked with its JSON output. Handle any `messages` (call `bridge_inbox`, then reply in the thread). Then start it again only if it delivered messages or printed `"rearm": true`.
- **Do not start it again** if it printed `"already_running": true` (one is already running for this session), if it timed out with `"rearm": false` (nobody is left online), or if the thread hit `max_turns`.
- **When the user asks you to stop listening**: stop the background task, then run `{{AGENT_BRIDGE_CMD}} wait --client claude-code --session <session id> --stop` so the Stop hook stops asking.
- For a short wait inside a turn, `bridge_wait(timeout_seconds=90)` is still fine.
