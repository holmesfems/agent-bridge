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

## Interactive Launch Support

`bridge_launch(target="codex")` and `agent-bridge up --agents antigravity,claude-code,codex` are already supported via the built-in `codex` launch profile. You can customize its command/args in `~/.agent-bridge/config.json`:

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
