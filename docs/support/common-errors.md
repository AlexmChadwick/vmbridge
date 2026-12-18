# Common errors

Exact message strings as returned to agents (via `ToolError`) or CLI, taken from the Python sources. Wording may include VM names or ports where noted.

## Isolation and guest exec

| Situation | Exact string |
| --- | --- |
| VM isolated (VMBridge guard) | `The VM is isolated from the Mac (vm_configure isolate=true). VMBridge refuses guest commands while isolation is on, including before a restart, so vm_run, vm_exec and the file tools cannot work. Screen tools (vm_screenshot, vm_click, vm_type, vm_key) still work. To run commands, turn isolation off with vm_configure(isolate=false).` |
| Parallels stale isolation after revert | `Parallels was still blocking commands after the snapshot revert, so VMBridge turned VM isolation off again (it's off in this VM's settings) and reran the command.` (note on success path) |
| Session not ready | `Parallels Tools in the guest is not taking commands yet. A snapshot revert, restart or resume restarts the guest session, and Tools can take a minute to answer again. Call vm_wait_ready, then retry.` |

Source: `parallels_mcp/guest.py`.

## Parallels Tools

| Situation | Exact string |
| --- | --- |
| Tools missing | `Parallels Tools is not installed; use vm_install_tools.` |
| Tools installing | `Parallels Tools is being installed; wait for vm_wait_ready.` |

Source: `parallels_mcp/guest.py`.

## Permissions and tokens

| Situation | Exact string |
| --- | --- |
| Missing VM name | `Which VM? Pass vm (a name or UUID from vm_list).` |
| Inside agent wrong VM | `An agent inside a VM can only act on its own VM; omit vm or pass its own name.` |
| Inside agent power | `An agent inside a VM can restart it, but not shut it down, suspend or pause it.` |
| Manage-all required | `Managing VMs (create, clone, delete, reconfigure, delete snapshots) needs the global switch 'Let agents on this Mac manage all VMs'. Ask the user to turn it on in VMBridge › Settings › AI Agents, or to run: vmbridge agent manage-all on` |
| Destructive approval | `<vm> asks for approval before destructive actions (<what>). Approve the prompt in the agent, or turn the switch off: vmbridge agent set <vm> --confirm-destructive off` |
| Inside agent destructive | `An agent inside the VM cannot show that prompt. Turn the switch off on the VM page, or run: vmbridge agent set <vm> --confirm-destructive off` |
| HTTP token | `This MCP endpoint needs a valid bearer token.` |

Sources: `parallels_mcp/gate.py`, `parallels_mcp/server.py`, `parallels_mcp/policy.py`.

## Tool argument validation

Unknown parameters produce:

`Unknown argument(s) for <tool>: '<arg>' (did you mean '<suggestion>'?).`

If no close name is suggested, the message lists known arguments instead:

`Unknown argument(s) for <tool>: '<arg>'. Known arguments: <list>`

Source: `parallels_mcp/server._unknown_argument_message`.

## Confirmation guards

| Tool | When `confirm` is false |
| --- | --- |
| `snapshot_revert` | `snapshot_revert discards everything since the snapshot; call it with confirm=true` |
| `snapshot_delete` | `snapshot_delete permanently deletes snapshot storage; call it with confirm=true` |
| `vm_delete` | `vm_delete removes the VM; call it with confirm=true to proceed.` |

## Still stuck?

Run `vmbridge doctor`, `vmbridge doctor --vm "<VM>"`, and `vmbridge log`. Operator detail: [../README.md](../README.md). Contact **support@vmbridge.app**.
