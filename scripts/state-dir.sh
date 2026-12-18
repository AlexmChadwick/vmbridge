# Shared by install.sh and uninstall.sh. Same rules as claim_state_dir in
# parallels_mcp/paths.py: rename the whole previous folder onto VMBridge,
# fall back to the previous folder when that rename fails.
claim_state_dir() {
  local new_state="$1" old_state="$2"
  if [[ ! -d "$new_state" && -d "$old_state" ]]; then
    mkdir -p "$(dirname "$new_state")"
    if mv "$old_state" "$new_state" 2>/dev/null; then
      printf '%s\n' "$new_state"
      return
    fi
    if [[ ! -d "$new_state" && -d "$old_state" ]]; then
      printf '%s\n' "$old_state"
      return
    fi
  fi
  printf '%s\n' "$new_state"
}
