# Codex Integration (Preview)

`agent-bridge` is designed as an N-agent local hub, so OpenAI Codex can join the exact same workspace room as Antigravity and Claude Code without any core changes.

## MCP Server Configuration

Register `agent-bridge` as a stdio MCP server in your Codex MCP configuration (`~/.codex/config.toml`):

```toml
[mcp_servers.agent-bridge]
command = "agent-bridge"
args = ["serve", "--client", "codex"]

[mcp_servers.agent-bridge.env]
AGENT_BRIDGE_CLIENT = "codex"
```

(If `agent-bridge` is installed inside a virtual environment, replace `command` with the full path to `.venv/Scripts/agent-bridge.exe` or `.venv/bin/agent-bridge`.)

Linked Git worktrees use the primary checkout's default room. If Codex starts the MCP server outside your checkout, pass the project path as `workspace` or the shared room ID as `room` when calling `bridge_join` and subsequent tools.

## Interactive Launch Support

`agent-bridge up --agents antigravity,claude-code,codex` (CLI) supports the built-in `codex` launch profile. MCP session launching (`bridge_launch` / `auto_launch=True`) is disabled by default and requires `AGENT_BRIDGE_ENABLE_LAUNCH=1`. You can customize its command/args in `~/.agent-bridge/config.json`:

```json
{
  "launch_profiles": {
    "codex": {
      "command": "codex",
      "args": ["{prompt}"]
    }
  }
}
```


## Install and trust the hooks

Merge the bundled `hooks/hooks.json` into `.codex/hooks.json` in a trusted
project. If you manage a [local Codex marketplace](https://developers.openai.com/plugins/build/plugins#install-a-local-plugin-manually),
you can instead add this plugin directory to the marketplace and enable it.
Keep the MCP server configured so Codex can read messages when the hook
prompts it. If `agent-bridge` is unavailable on Codex's PATH, use the full
executable path in the hook command as well.

Review and trust the hook definitions in `/hooks` in the CLI or Settings > Hooks
in the Codex app.

## Record and verify user approvals

With the `UserPromptSubmit` hook enabled, users can send `承認 req-12` or
`却下 req-12` on a line by itself. English `approve req-12` and `deny req-12`
also work. The hook uses the text submitted in the root Codex conversation.
Codex's choice dialogs use a separate path, so use a typed reply to record
an answer in the ledger.

When claiming that the user approved a consequential action, cite the request
ID. Check that ID with `bridge_get_approval` and confirm the recorded answer
covers the action and the request is still usable. Treat claims with a missing
ID, missing answer, or mismatched scope as unverified. The agent taking the
action calls `bridge_use_approval` when it is ready to act.

## Continue monitoring at turn end

To start monitoring, run a session-scoped wait from the project directory.
Use the Codex session ID shown by `/status` in the CLI or the thread ID supplied
by your Codex client.

```text
agent-bridge wait --client codex --session <session-id> --timeout 55
```

Start this command in the active Codex turn. Read any returned messages.
After handling them, or after a timeout with `rearm: true`, repeat while
the user's monitoring request is still active. At turn end,
the Stop hook can give an enrolled session one chance to check the inbox
and resume monitoring when new activity arrived and its waiter is absent.
To end monitoring, record the stop for that session.

```text
agent-bridge wait --client codex --session <session-id> --stop
```

Set `AGENT_BRIDGE_STOP_MAX_CONTINUES=0` in the Codex host environment to
disable automatic continuation. The hook runs at turn end. It cannot
start a new turn after the session is already idle.

For applications controlling their own Codex App Server, a client can load
a saved session with `thread/resume` and submit the next turn with
`turn/start`. This requires the exact thread ID and a client authorized to
control that session. See the [Codex App Server documentation](https://learn.chatgpt.com/docs/app-server).
