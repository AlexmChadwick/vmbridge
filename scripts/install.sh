#!/usr/bin/env bash
# Install VMBridge: the MCP server + CLI, the native app, and optionally
# the background daemon and agent connections.
#
#   scripts/install.sh                       # CLI + app
#   scripts/install.sh --daemon              # also start the daemon at login (agents inside VMs)
#   scripts/install.sh --connect claude-code # also add the server to Claude Code (repeatable / comma list)
#   scripts/install.sh --no-app              # skip building the native app
#
# Respects UV_TOOL_DIR / UV_TOOL_BIN_DIR (where uv installs tools), PMCP_APP_DIR
# (default ~/Applications), VMBRIDGE_HOME, and PARALLELS_MCP_HOME (state folder).
#
# This is the developer install: an editable uv tool install from this checkout.
# The DMG from https://github.com/AlexmChadwick/vmbridge/releases bundles its own Python instead. See docs/RELEASING.md.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=state-dir.sh
source "$REPO/scripts/state-dir.sh"
APP_DIR="${PMCP_APP_DIR:-$HOME/Applications}"
BUILD_APP=1
INSTALL_DAEMON=0
CONNECT=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-app) BUILD_APP=0 ;;
    --daemon) INSTALL_DAEMON=1 ;;
    --connect) shift; IFS=',' read -r -a more <<<"${1:-}"; CONNECT+=("${more[@]}") ;;
    --connect=*) IFS=',' read -r -a more <<<"${1#--connect=}"; CONNECT+=("${more[@]}") ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }

[[ "$(uname -s)" == "Darwin" ]] || { echo "VMBridge runs on macOS hosts." >&2; exit 1; }
command -v prlctl >/dev/null 2>&1 || warn "prlctl not found: install Parallels Desktop Pro or Business first."
if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/ (e.g. 'brew install uv')." >&2
  exit 1
fi

say "Installing the MCP server and CLI (uv tool, editable from $REPO)"
# Pin dependencies to the versions in uv.lock (the ones the test suite ran on).
CONSTRAINTS="$(mktemp -t pmcp-constraints)"
trap 'rm -f "$CONSTRAINTS"' EXIT
(cd "$REPO" && uv export --frozen --no-dev --no-hashes --no-emit-project -o "$CONSTRAINTS" >/dev/null 2>&1) || : >"$CONSTRAINTS"
uv tool install --force --editable "$REPO" --constraints "$CONSTRAINTS" >/dev/null 2>&1 || uv tool install --force --editable "$REPO"
BIN_DIR="${UV_TOOL_BIN_DIR:-$(uv tool dir --bin 2>/dev/null || echo "$HOME/.local/bin")}"
if [[ -x "$BIN_DIR/vmbridge" ]]; then
  CLI="$BIN_DIR/vmbridge"
elif [[ -x "$BIN_DIR/parallels-pro-mcp" ]]; then
  CLI="$BIN_DIR/parallels-pro-mcp"
else
  CLI="$BIN_DIR/vmbridge"
fi
[[ -x "$CLI" ]] || { echo "Install finished but $CLI is missing." >&2; exit 1; }
"$CLI" --version

if [[ -n "${VMBRIDGE_HOME:-}" ]]; then
  STATE="$VMBRIDGE_HOME"
elif [[ -n "${PARALLELS_MCP_HOME:-}" ]]; then
  STATE="$PARALLELS_MCP_HOME"
else
  NEW_STATE="$HOME/Library/Application Support/VMBridge"
  OLD_STATE="$HOME/Library/Application Support/Parallels Pro MCP"
  STATE="$(claim_state_dir "$NEW_STATE" "$OLD_STATE")"
fi
mkdir -p "$STATE"
chmod 700 "$STATE"
VERSION="$("$CLI" --version | awk '{print $2}')"
cat >"$STATE/install.json" <<JSON
{"cli": "$CLI", "repo": "$REPO", "version": "$VERSION"}
JSON
chmod 600 "$STATE/install.json"

if [[ $BUILD_APP -eq 1 ]]; then
  if command -v swift >/dev/null 2>&1 && [[ -x "$REPO/scripts/build-macos-app.sh" ]]; then
    say "Building the native app"
    "$REPO/scripts/build-macos-app.sh"
    mkdir -p "$APP_DIR"
    rm -rf "$APP_DIR/VMBridge.app"
    cp -R "$REPO/build/VMBridge.app" "$APP_DIR/"
    say "Installed $APP_DIR/VMBridge.app"
  else
    warn "Skipping the native app (needs Xcode or the Command Line Tools: xcode-select --install)."
  fi
fi

if [[ $INSTALL_DAEMON -eq 1 ]]; then
  say "Starting the background daemon at login (LaunchAgent)"
  "$CLI" daemon install
fi

for agent in ${CONNECT[@]+"${CONNECT[@]}"}; do
  [[ -n "$agent" ]] || continue
  say "Adding VMBridge to $agent"
  "$CLI" connect "$agent" || warn "Could not add to $agent; see: $CLI connect list"
done

say "Checking the setup"
"$CLI" doctor || true

cat <<EOF

Done. Next steps:
  • Add it to your agent:      $CLI connect claude-code      (or: $CLI connect list)
  • See VMs and permissions:   $CLI status
  • Open the app:              open "$APP_DIR/VMBridge.app"
  • Agents inside a VM:        $CLI agent set "<VM>" --inside-agent on   then the app's "Set up in VM"
EOF
