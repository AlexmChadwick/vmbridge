# Uninstall

## Remove VMBridge from the Mac

```bash
scripts/uninstall.sh
```

This removes:

- **VMBridge.app** from `~/Applications`
- The `vmbridge`, `parallels-pro-mcp`, `guest-vm-agents`, and `parallels-pro-mcp-server` CLIs (`uv tool uninstall` for each)
- The daemon **LaunchAgent** (`com.vmbridge.daemon`; the older `io.github.parallels-pro-mcp.daemon` label is also removed)

## Keep settings and logs

By default, `scripts/uninstall.sh` **does not** delete:

- `~/Library/Application Support/VMBridge/` (permissions, activity log, notes, job registry, sign-in passwords file)
- MCP entries in Claude Code, Cursor, and other agents

Remove agent configs first if you want a clean client setup:

```bash
vmbridge connect claude-code --remove
vmbridge connect cursor --remove
```

## Purge all state

```bash
scripts/uninstall.sh --purge
```

Also deletes the Application Support folder (`VMBRIDGE_HOME` / `PARALLELS_MCP_HOME` if set). Sign-in passwords in `signin-passwords.json` are removed; legacy Keychain entries are not deleted automatically.

## After uninstall

Parallels Desktop and your VMs are untouched. Only VMBridge's app, CLI, daemon, and (with `--purge`) local state are removed.

Support: **support@vmbridge.app**
