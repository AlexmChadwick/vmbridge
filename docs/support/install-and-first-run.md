# Install and first run

## Requirements

- macOS 14 or later for the menu-bar app (Swift 6; install Xcode or Command Line Tools with `xcode-select --install`).
- **Parallels Desktop Pro or Business** on the Mac (`prlctl` and the Parallels Virtualization SDK).
- [`uv`](https://docs.astral.sh/uv/) for the Python MCP server, or use the packaged CLI after install.
- Guest **Parallels Tools** for commands, files, clipboard, and most sign-in checks. Screen, keyboard, and mouse work without Tools (for example during an OS install).

## Install from the repository

```bash
git clone https://github.com/AlexmChadwick/vmbridge.git
cd vmbridge
scripts/install.sh --connect claude-code
```

`scripts/install.sh`:

- Installs the editable `vmbridge` CLI (also available as `parallels-pro-mcp` and `guest-vm-agents`).
- Builds **VMBridge.app** into `~/Applications` unless you pass `--no-app`.
- Optionally registers the daemon at login with `--daemon` (needed for agents **inside** a VM).

Keep the checkout on disk if you used an editable install.

## First run

1. Open **VMBridge** from `~/Applications` (or rely on the CLI only).
2. Check the per-VM permissions in the app before connecting an agent.
3. Run `vmbridge status` to confirm Parallels, the SDK, and your VMs are visible.
4. Run `vmbridge connect list` to see which MCP clients are already configured.
5. In VMBridge, ensure at least one VM has **Allow agent control of this VM** enabled (on by default in a fresh install).

## Optional daemon

Agents inside a guest reach VMBridge over HTTP on the Mac's Parallels network address (port **7865** by default):

```bash
vmbridge daemon install
vmbridge daemon status
```

## Uninstall

See [uninstall.md](uninstall.md).
