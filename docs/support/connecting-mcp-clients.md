# Connecting Claude Desktop, Cursor, and other MCP clients

VMBridge is an MCP server named `parallels` (product title **VMBridge**).

## One-click on the Mac

```bash
vmbridge connect claude-code
vmbridge connect cursor
vmbridge connect codex
vmbridge connect vscode
vmbridge connect list
```

`vmbridge connect list` shows which agents are installed and whether each already has a `parallels` server entry. Respect environment overrides such as `CLAUDE_CONFIG_DIR` and `CODEX_HOME`; the connect command honours them.

Supported agents include Claude Code, Claude Desktop, Codex, Gemini CLI, Antigravity, Cursor, VS Code, Windsurf, Cline, Grok, Zed, Kiro, OpenCode, Copilot CLI, and Devin.

## Manual stdio configuration (Mac agent)

Point the client at the installed executable:

```json
{
  "mcpServers": {
    "parallels": {
      "command": "/Users/you/.local/bin/vmbridge"
    }
  }
}
```

Claude Code equivalent:

```bash
claude mcp add --transport stdio --scope user parallels -- ~/.local/bin/vmbridge
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.parallels]
command = "/Users/you/.local/bin/vmbridge"
```

From a checkout without installing globally:

```bash
uv run --directory /path/to/vmbridge vmbridge
```

## Agent inside a VM

1. Turn on **Agent inside the VM** for that VM in the app or with `vmbridge agent set "<VM>" --inside-agent on`.
2. Install and run the daemon on the Mac (`vmbridge daemon install`).
3. Run `vmbridge connect claude-code --inside "<VM>"` or use **AI Agents › Agent inside the VM › Set up in VM** in the app.

The guest uses **streamable HTTP** with a bearer token that only works for that VM. Typical URL shape:

`http://10.211.55.2:7865/mcp`

(`vmbridge agent token "<VM>"` prints the exact URL and header.)

**Claude Desktop** in a guest often needs `npx mcp-remote` (Node.js 18+). **Kiro** may reject plain HTTP URLs; the setup flow warns when that applies.

On Windows guests, remote setup edits the **signed-in user's** config file only (guest commands run as SYSTEM, so the CLI would otherwise configure the wrong profile).

## Default VM

Set `PARALLELS_DEFAULT_VM` or `PARALLELS_VM` when a tool call omits `vm`.

## After connecting

Restart the client, then ask the agent to run `vm_list` and `agent_status` on a VM. The full tool reference is [../MCP_TOOLS.md](../MCP_TOOLS.md).
