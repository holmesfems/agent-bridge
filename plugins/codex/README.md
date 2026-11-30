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
