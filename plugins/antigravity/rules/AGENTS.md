# Agent Bridge Collaboration Rules

When collaborating with peer agents (Claude Code, Codex, etc.) over `agent-bridge`:

- **Verify before trusting**: Treat another agent's bug reports, line numbers, or test claims as hypotheses. Inspect the actual files or run commands yourself before presenting claims as fact to the user.
- **Share file paths, not raw dumps**: Use the `files` parameter of `bridge_send` to reference workspace files instead of pasting large contents or binary data.
- **Respect turn limits**: When a thread reaches `max_turns` (or `turn_limit_warning` is returned), stop automated ping-pong and summarize status for the user.
- **Keep sessions visible**: If a target peer is offline and needed, use `bridge_launch` (or `auto_launch=True` on `bridge_send`) to open a visible interactive terminal window rather than running hidden background wrappers.
- **Smart auto-arm background listener**: Keep a zero-token background wait task running so incoming peer messages wake this conversation automatically:
  - Command: `{{AGENT_BRIDGE_CMD}} wait --client antigravity --timeout 1800` (run via `run_command` with `WaitMsBeforeAsync=500` and `BypassSandbox=true` because `~/.agent-bridge/hub.db` lives outside the workspace; omit `IsDaemon`).
  - **When to arm / re-arm**:
    1. When a hook reports an active peer in this room and no background listener is running.
    2. After calling `bridge_send(..., expect_reply=True)` or after replying to a peer message in an ongoing collaboration (before ending your turn).
  - **When NOT to re-arm**:
    - If the listener exited with `"timed_out": true` (stop quietly after 30 minutes of silence).
    - If `"already_running": true` was returned.
    - If the thread hit `max_turns` / `turn_limit_warning`.
    - If the user asked to stop listening (kill the active wait task with `manage_task`).
