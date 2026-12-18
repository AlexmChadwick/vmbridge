#!/usr/bin/env bash
# End-to-end check with a real model: Claude Code (headless) uses this MCP server to
# do a GUI task inside a VM. Uses a temporary MCP config, so your Claude Code
# settings are not touched. Needs `claude` signed in (run `claude` then /login once).
#
#   scripts/e2e-claude.sh "Ubuntu"            # VM name; optional 2nd arg: model (default sonnet)
set -euo pipefail

VM="${1:?usage: scripts/e2e-claude.sh <vm-name> [model]}"
MODEL="${2:-sonnet}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$(mktemp -d -t pmcp-e2e)"
CONFIG="$OUT/mcp.json"

cat >"$CONFIG" <<JSON
{"mcpServers": {"parallels": {"type": "stdio", "command": "uv",
  "args": ["run", "--directory", "$REPO", "parallels-pro-mcp"],
  "env": {"PARALLELS_DEFAULT_VM": "$VM"}}}}
JSON

PROMPT="You can control the Parallels VM '$VM' with the parallels MCP tools. Using the GUI like a person would \
(do not launch apps or write the file with vm_run/vm_exec): 1) call agent_status; 2) open the system's plain text \
editor (Text Editor on Ubuntu, Notepad on Windows via Win+R, TextEdit on macOS via Cmd+Space); 3) type exactly: \
Hello from Claude via VMBridge; 4) save it as claude-e2e.txt in the home folder through the Save dialog; \
5) confirm the file's contents with vm_read_file (vm_run is fine only to locate the file); 6) close the editor. \
Reply with PASS or FAIL on the first line, then a short report of what worked and what was awkward."

echo "Running Claude Code ($MODEL) against $VM; transcript in $OUT"
claude -p "$PROMPT" \
  --mcp-config "$CONFIG" --strict-mcp-config \
  --allowedTools "mcp__parallels" --permission-mode dontAsk \
  --max-turns 60 --model "$MODEL" \
  --output-format stream-json --verbose --no-session-persistence >"$OUT/run.jsonl" 2>"$OUT/run.err" || true

python3 - "$OUT/run.jsonl" <<'PY'
import json, sys
tools, result = [], None
for line in open(sys.argv[1], encoding="utf-8"):
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        continue
    if event.get("type") == "assistant":
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use":
                tools.append(block["name"].replace("mcp__parallels__", ""))
    if event.get("type") == "result":
        result = event
print("tool calls:", len(tools), "→", ", ".join(tools))
if not result:
    print("No result — see run.err (is `claude` signed in?)")
    sys.exit(1)
print("turns:", result.get("num_turns"), " cost: $%.2f" % (result.get("total_cost_usd") or 0))
print(result.get("result", ""))
sys.exit(0 if str(result.get("result", "")).strip().upper().startswith("PASS") else 1)
PY
