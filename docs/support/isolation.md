# Isolation behavior

**Isolation** (`vm_configure(isolate=true)`) cuts a VM off from the Mac's shared folders, clipboard sharing, and related host integrations. It is intended for untrusted workloads where you still want screen-level control.

## When Parallels enforces isolation

Parallels applies the isolated state to guest execution after the VM has been **restarted** (or otherwise brought up under the isolated setting). Until then, behavior can differ; always assume isolation is active once the guest has booted with isolation on.

## What VMBridge blocks

While the VM is isolated, **VMBridge refuses guest execution tools**, including:

- `vm_run`, `vm_exec`
- File tools: `vm_read_file`, `vm_write_file`, `vm_list_dir`, copies, and related paths
- Clipboard and most Tools-backed desktop helpers that rely on `prlctl exec`

**Screen tools still work**: `vm_screenshot`, `vm_click`, `vm_type`, `vm_key`, and the rest of the GUI loop.

The server raises an error with this exact text (`parallels_mcp.guest.ISOLATED_MESSAGE`):

```text
The VM is isolated from the Mac (vm_configure isolate=true). VMBridge refuses guest commands while isolation is on, including before a restart, so vm_run, vm_exec and the file tools cannot work. Screen tools (vm_screenshot, vm_click, vm_type, vm_key) still work. To run commands, turn isolation off with vm_configure(isolate=false).
```

Parallels itself may return guest exec failures containing `Unable to open new session` and `is not isolated from the host OS` when isolation state is stale (see [common-errors.md](common-errors.md)).

## Turning isolation off

```bash
vmbridge tool vm_configure '{"isolate": false, "vm": "Your VM"}'
```

(or use the app). Guest commands work again after isolation is off and Parallels Tools accepts exec.

## Safer pattern for untrusted shell work

The `vm_configure` tool documentation recommends: take a snapshot, turn clipboard sharing off, remove shared folders, and revert instead of relying on isolation alone if you need a shell.

## Snapshot revert

Reverting to a snapshot restores **isolation and clipboard settings from that snapshot**. `snapshot_revert` may append notes that isolation is on again and that you must call `vm_configure(isolate=false)` before `vm_run` or `vm_exec`.
