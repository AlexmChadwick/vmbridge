# What to build next

Reviewed 15 October 2026 from `main` at `0599167`, as a paying user and as an agent that has to operate a Parallels VM without a person watching.

Value is "how often this blocks a real session." Effort is the size of a mergeable change, not a calendar estimate.

## Already shipped (do not rebuild)

These were on the candidate list. They exist.

| Need | Where it lives |
|---|---|
| Copy files host ↔ guest | `vm_copy_to_guest`, `vm_copy_from_guest`, `vm_send_to_mac`, plus `vm_read_file` / `vm_write_file` / `vm_list_dir` |
| Clipboard | `vm_clipboard`. With Parallels clipboard sharing on, the Mac clipboard follows the guest. Linux needs `wl-clipboard` or `xclip` and a logged-in desktop. Windows clipboard is SYSTEM's, not the signed-in user's. |
| Wait for boot | `vm_wait_ready`, and `vm_start(wait=true)`. This waits until Parallels Tools runs a command. It did not wait for an IP; that is item 1. |
| Wait for text on screen | `vm_wait` with `until_text`, `until_text_gone`, or `until_change` (Vision OCR) |
| Keyboard and mouse | `vm_click`, `vm_click_text`, `vm_type`, `vm_key`, `vm_scroll`, `vm_drag`, `vm_mouse`, `vm_act`, `vm_cursor`. Input goes through the Parallels SDK, so the Mac does not ask for Accessibility. |
| Window list | `vm_windows` returns app, title, focused, and id, and can focus one. Linux needs `wmctrl`. |
| Audit log in the app | Append-only `activity.jsonl`, the Activity screen, `vmbridge log`, and `vm_log`. Typed text and passwords are not stored. |
| Snapshot before an agent session | Per-VM **Snapshot before each agent session** (`auto_checkpoint`, off by default). One snapshot on the session's first mutating call (exec, files, input, clipboard, sign-in). Power and snapshot revert do not take that snapshot. Keeping the last 3 is `auto_checkpoint_keep`. |
| Ask before managing VMs | MCP elicitation the first time an agent needs **Let agents on this Mac manage all VMs**. Force stop and snapshot revert are not covered: the agent passes `confirm=true` itself. |
| Health check | `vm_doctor` and Settings in the app (host CLI, SDK, guest Tools, Linux `wmctrl` / clipboard tools). |

Also out of scope for this list, and why: a guest accessibility tree (Parallels does not expose one), snapshot rename (`prlctl` has none), unattended OS install, USB attach, and screen recording. OCR and `vm_windows` are the stand-ins for the first.

## Ranked

### 1. Wait for a usable IPv4

Agents start a VM, `vm_wait_ready` succeeds, and the next command fails because DHCP has not finished. They then poll `vm_status` in a loop. Link-local `169.254.x.x` looks like an address and is not one they can use.

**Build:** `until_ip=true` on `vm_wait_ready` and `vm_start`. Same deadline as the Tools wait. Return the address. This is in progress on `cursor/feat-wait-for-ip-b9ca`.

### 2. Snapshot immediately before a destructive action

The session snapshot is taken on the first file or command change, then not again. A force stop, restart, or snapshot revert can be an hour later, and those calls do not take a snapshot at all. The per-VM switch already exists and defaults off, so this does not change anyone's VM until they opt in.

**Build:** when the switch is on, take a checkpoint and prune to `auto_checkpoint_keep` immediately before force stop, restart, and snapshot revert. If that snapshot fails, do not perform the destructive action. A failed session checkpoint still must not block ordinary work.

### 3. Ask a person before force stop and snapshot revert

`confirm=true` is the model checking its own box. With agent control on, those two calls need no human. Delete and snapshot-delete already go through the manage-all prompt.

**Build:** a per-VM switch, off by default, **Ask before destructive actions**. When it is on, force stop and snapshot revert elicit an allow/deny in the MCP client. No prompt (client cannot elicit, or the agent is inside the VM) means the call is refused. Graceful shutdown stays as it is.

### 4. Check that Claude Code, Codex, and Cursor actually point at this daemon

The Agents screen writes each client's config, then tells the user to quit and reopen. There is no check that the file on disk is the one that client reads, that it parses, or that the command is the `vmbridge` that is installed. A stale path is a support ticket, not an agent bug.

**Build:** `vmbridge doctor` (and the Settings health check) gains three checks: config file found, JSON/TOML parses, server entry runs this install. Report the path and the one-line fix. Do not rewrite the file from the check.

### 5. Wait for a window, not only for OCR text

`vm_wait(until_text=<text>)` misses a window whose title is not painted yet, or a dock icon. `vm_windows` can list windows but the agent has to poll. OCR is also the slow call.

**Build:** `vm_wait(until_window="Terminal")` using the same listing as `vm_windows`, with the same Linux `wmctrl` and signed-in-desktop errors. Return the window list when it appears.

### 6. Cap screenshot and OCR rate

A tight GUI loop runs Vision and the SDK worker hard enough to heat the Mac and stall Parallels. `vm_wait` already polls about once a second, so the cap has to sit above that or waiting breaks.

**Build:** a per-VM limit of about 40 screen captures a minute inside the server. The error tells the agent to slow down and use `vm_run` or `vm_act`. Do not add a limit the agent can raise.

### 7. Say which boot problem it is

`vm_wait_ready` today ends with "did not answer." That covers Tools not installed, the guest still on the firmware screen, and a VM that is paused. The agent then guesses.

**Build:** on timeout, include the Parallels state (`stopped`, `paused`, `suspended`, `running`) and, when state is running, whether a Tools probe ever connected. Point at `vm_install_tools` only when the VM is running and Tools never answered.

### 8. Non-US typing without paste

Keystrokes are US key positions. `agent_status` says to use paste for other text, and paste needs Tools plus the guest clipboard. A French or German guest then gets the wrong characters whenever paste is unavailable (installer, no Tools).

**Build:** when the guest reports a layout, map `vm_type` through that layout for the characters Parallels' scancodes can produce. Keep `method="paste"` for everything else. Do not guess a layout the guest did not report.
