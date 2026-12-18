# Security model

## What is protected, and from whom

* **Agents on this Mac** (stdio, or HTTP with the host token) run as you. The permission switches stop them
  from acting where you have not allowed it and record what they do: but they are a consent and accident
  boundary, not a sandbox: an agent that can also run arbitrary shell commands on your Mac could edit the
  policy file. Keep your agent's own permission prompts for shell access.
* **Agents inside a VM** get a real boundary. Their token is valid only for their own VM, and only from that
  VM's own network addresses (see Network exposure below); the server refuses other VMs, host file paths
  (`vm_copy_to_guest`, `vm_copy_from_guest`, saving screenshots on the Mac), VM
  management (including deleting snapshots), the control API (loopback only) and, unless you opt in,
  snapshots, reverts and restarts (shutting down, suspending and pausing stay refused even then). They can
  hand you files only through `vm_send_to_mac`, which writes into `~/Downloads/From VMs/<VM>/` and never
  overwrites.
* **The native app's API** answers only on 127.0.0.1 and only with the control token in `daemon.json` (mode
  0600, regenerated at each daemon start). It acts as you, like the CLI's `run`, `screenshot` and `agent`
  commands: the agent switches do not apply to it (only `vmbridge tool` is held to them), and it never
  returns passwords.
* **Per-VM control wins over the global switch.** *Let agents on this Mac manage all VMs* never overrides a VM
  whose agent control is off: agents may not clone, delete or reconfigure that VM either. The in-client approval
  prompt (MCP elicitation) stands in for the global switch only: every per-VM rule is checked again after an
  approval, nobody is asked about a VM whose agent control is off or which is paused, and a pause is never lifted.
* **The policy file fails closed.** If `config.json` exists but cannot be read or parsed, every agent is treated
  as paused until it is fixed or removed, and nothing (CLI, app, daemon) writes defaults over it: that would
  silently erase pauses and inside-agent tokens. Removing the file restores the defaults.

## Secrets

* Guest sign-in passwords are stored in `signin-passwords.json` (mode 0600) in the state folder. The login
  Keychain is not opened: `security find-generic-password` prompts when this process is not on the item's
  access list, and that dialog cannot be turned off. The password is read back only to be typed into the VM,
  and is never returned in tool results, logged, or shown in the app. A failed save leaves the previous
  password in place. A password that existed only in the Keychain is not imported.
* `vm_sign_in` types the password only when both hold: the guest itself reports a greeter or lock screen (from
  Parallels Tools: `loginctl` LockedHint on Linux, the console owner and screen-lock state on macOS, LogonUI on
  Windows), and OCR finds a password prompt on screen. Without Parallels Tools the agent must look at a
  screenshot and pass `confirmed_login_screen=true`, and the on-screen prompt is still required. A guest that
  reports “signed in and unlocked” gets nothing typed.
* Inside-agent tokens (`pmcp_<token>`, 256-bit) live in `config.json` (0600) and are written into the guest's agent
  config. On Linux and macOS guests that file is set to mode 0600 afterwards, whether this server wrote it or
  the agent's own CLI added the entry (`connect` prefers the CLI where it is installed in the guest). On
  Windows guests the CLI is never run, since it would run as SYSTEM and configure SYSTEM's profile: the user's
  config file is edited instead (there is no chmod on Windows: the file keeps the access its profile folder
  gives it). A config that cannot be read (unreadable, not UTF-8, over 16 MB) is never overwritten: setup stops
  with an error and leaves the user's file as it was. A token only works from its own VM's network addresses
  (see Network exposure). Rotate a token with `parallels-pro-mcp agent token <vm> --rotate` or the app. Tokens
  are compared as equal-length digests, and every stored inside-agent token is checked.
* The activity log stores summaries (“type 42 characters”), never the text passed to `vm_type`, file contents
  or the stored sign-in password. It does keep what is needed to follow an agent: the start of each command
  line (up to 160 characters; `vm_run`, `vm_exec`), file paths, key names and the label given to
  `vm_click_text` or `vm_find_text` (first 40 characters), so keep secrets off command lines. Read-only
  listings (`vm_list`, `vm_status`, `snapshot_list`, and similar) are not logged, but a request the permission switches
  refuse is: it appears as a failed action of that tool, with the reason. Error messages that quote a command
  line show long or multi-line arguments (scripts, file chunks, typed text) by size only, e.g.
  `prlctl exec <uuid> <1532 chars>`.

## Guest commands

`prlctl exec` evaluates its arguments with `bash -c` on Linux and macOS guests. `vm_exec` quotes every
argument, so the guest receives exactly the argv the agent sent; `vm_run` deliberately takes a shell line.

* **Identity.** On Linux and macOS guests commands run as the user signed in to the guest desktop (found with
  `loginctl` / the console owner). If that lookup fails, the command fails: it never silently runs as root.
  `admin=true` runs as root without a prompt; so does anything that switches accounts (`vm_exec` with `user`),
  so both need **Allow administrator commands**. Turn that off per VM to forbid them.
* **Windows guests.** Parallels runs every Windows guest command as SYSTEM. `vm_run`, `vm_exec`, background
  jobs, the file tools and `vm_clipboard` are therefore treated as administrator actions on Windows and are
  refused when **Allow administrator commands** is off. So is `vm_type` with `method="paste"` (also what
  `method="auto"` does for text with no US key, and what `vm_act` type steps do then): it goes through the guest
  clipboard, so it needs the clipboard permission, which on Windows means that switch.
* **Copies from the guest.** Archives the guest produces are extracted on the Mac with filters: a path that
  would land outside the destination aborts the copy, links that point outside it and special files (devices,
  FIFOs) are skipped and reported in the result (the first five by name), and setuid/setgid bits and
  group/other write permission are dropped. A single file keeps its mode after those bits are cleared, including
  when the process umask is 0, so a guest mode 0600 file is not created world-readable. Extracted directories
  keep owner access and drop group and other write, so a guest mode 0700 directory stays 0700 and a mode
  0755 directory stays 0755.
* **Copies to the guest.** The archive does not include a symbolic link whose target is outside the source
  tree, or whose stored target would land outside the archive root when extracted, and it refuses a member
  name that is absolute or contains `..`. After the scan records each member's device and inode, the copy
  opens a root directory fd and resolves every component with `openat` and `O_NOFOLLOW`, never by path
  string. `fstat` of that fd must match the scan. A parent directory swapped for a symlink, or a file whose
  inode changed, is left out and named in the result. FIFOs, sockets and device nodes are left out without
  being opened for reading, so a FIFO cannot block the copy. A file swapped for an escaping symlink after
  the scan is left out too. The path the user named is resolved first, so copying one file through a symlink
  copies that file's bytes under the guest name.
* **Clipboard.** With Parallels clipboard sharing on, setting the guest clipboard also replaces the Mac clipboard,
  through `vm_clipboard` and through `vm_type` with `method=paste`, which `method="auto"` picks for text
  that has no key on a US keyboard. `vm_status` shows `shared_clipboard`; turn sharing off (`vm_configure`) for
  VMs agents use unattended.
* Commands run inside the VM: what they can reach is decided by the VM's Parallels sharing settings (shared
  folders, clipboard, SmartMount volumes, network). `vm_configure(isolate=true)` cuts the VM off from the Mac,
  but Parallels then refuses guest commands, so `vm_run`, `vm_exec` and the file tools stop working until
  `isolate=false`; only the screen tools work. For an untrusted workload that needs a shell, take a snapshot,
  turn clipboard sharing off and remove shared folders, run it, then revert.
* **Reverts.** `snapshot_revert` puts every setting back to how it was in the snapshot, so isolation or clipboard
  changes made after the snapshot are undone and have to be applied again. A revert also restarts the guest
  session; `vm_wait_ready` waits for Parallels Tools before the next command. When Parallels keeps refusing
  commands after a revert although the VM is no longer isolated, VMBridge re-reads the setting, sets isolation
  off once more (a no-op for the settings, logged in the activity feed), charges that against the call's time
  left and retries. Isolation turned on between the two reads is left alone.

## Network exposure

The daemon binds 127.0.0.1 and the Mac's addresses on Parallels' Shared and Host-Only networks only, so only
local VMs can reach `/mcp`, and only with a valid token. Those sockets are opened in `open_listen_sockets`.
On MCP 2.0.0 the `host=` argument of `streamable_http_app` does **not** bind a socket (it only influences
DNS-rebinding defaults, and this daemon passes its own transport security). That argument is `127.0.0.1` so
a later SDK that starts listening itself does not bind every interface. `PARALLELS_MCP_BIND` overrides the
address list (`loopback`, `parallels`, or IP addresses). `0.0.0.0` / `all` is never the default: it is
accepted only when set explicitly, and the daemon logs a warning. The host token is accepted only on
127.0.0.1; a VM's token only for that VM, and only from that VM's own addresses (the ones Parallels Tools
reports for it, from `prlctl list -f`, cached for 30 s) or on 127.0.0.1 on the Mac. From any other address it
gets 403: a clone of a VM carries the same token inside its guest but has an address of its own, so it cannot
use it (set the clone's agent up again to give it a token of its own). If a VM's addresses cannot be read, its
token is refused too. Requests with a missing or wrong token (including malformed, non-ASCII
ones) get 401; DNS-rebinding protection limits accepted Host headers to those addresses. In the daemon every
MCP request must carry a token: a request that cannot be attributed gets nothing, rather than host rights. The
only path that answers without a token is `GET /health`, which returns just `{ok, version}`.
`daemon stop` signals the recorded PID only after checking that it is still this daemon (not a recycled PID).

## Reporting

Report security issues privately to the maintainer through [github.com/AlexmChadwick/vmbridge](https://github.com/AlexmChadwick/vmbridge) (a private
security advisory), not in a public issue, and not to Parallels or TablePlus.
