#!/usr/bin/env bash
# Remove VMBridge: daemon LaunchAgent, CLI, native app. Keeps your
# settings and activity log unless --purge is given. Agent configs that point at
# the server are left alone; remove them with `vmbridge connect <agent> --remove` first.
set -euo pipefail

APP_DIR="${PMCP_APP_DIR:-$HOME/Applications}"
# shellcheck source=state-dir.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/state-dir.sh"
if [[ -n "${VMBRIDGE_HOME:-}" ]]; then
  STATE="$VMBRIDGE_HOME"
elif [[ -n "${PARALLELS_MCP_HOME:-}" ]]; then
  STATE="$PARALLELS_MCP_HOME"
else
  NEW_STATE="$HOME/Library/Application Support/VMBridge"
  OLD_STATE="$HOME/Library/Application Support/Parallels Pro MCP"
  STATE="$(claim_state_dir "$NEW_STATE" "$OLD_STATE")"
fi
PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1

if command -v vmbridge >/dev/null 2>&1; then
  vmbridge daemon uninstall >/dev/null 2>&1 || true
  vmbridge daemon stop >/dev/null 2>&1 || true
elif command -v parallels-pro-mcp >/dev/null 2>&1; then
  parallels-pro-mcp daemon uninstall >/dev/null 2>&1 || true
  parallels-pro-mcp daemon stop >/dev/null 2>&1 || true
fi
UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/com.vmbridge.daemon" >/dev/null 2>&1 || true
launchctl bootout "gui/${UID_NUM}/io.github.parallels-pro-mcp.daemon" >/dev/null 2>&1 || true
rm -f "$HOME/Library/LaunchAgents/com.vmbridge.daemon.plist" \
      "$HOME/Library/LaunchAgents/io.github.parallels-pro-mcp.daemon.plist"
uv tool uninstall vmbridge >/dev/null 2>&1 || true
uv tool uninstall guest-vm-agents >/dev/null 2>&1 || true
uv tool uninstall parallels-pro-mcp-server >/dev/null 2>&1 || true
rm -rf "$APP_DIR/VMBridge.app" "$APP_DIR/Parallels Pro MCP.app"
if [[ $PURGE -eq 1 ]]; then
  rm -rf "$STATE"
  if [[ "$STATE" != "$HOME/Library/Application Support/Parallels Pro MCP" ]]; then
    rm -rf "$HOME/Library/Application Support/Parallels Pro MCP"
  fi
  if [[ "$STATE" != "$HOME/Library/Application Support/VMBridge" ]]; then
    rm -rf "$HOME/Library/Application Support/VMBridge"
  fi
  echo "Removed the app, CLI, daemon and state."
else
  echo "Removed the app, CLI and daemon. Settings and activity log kept in $STATE (use --purge to remove)."
fi
