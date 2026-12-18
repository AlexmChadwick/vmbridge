# Operator guide

How VMBridge is put together, what it relies on in Parallels Desktop, where it keeps state, and how to
fix things when they go wrong.

**User support articles:** [support/README.md](support/README.md) (install, MCP clients, isolation, errors, uninstall).

**MCP tool reference (generated):** [MCP_TOOLS.md](MCP_TOOLS.md) (`python scripts/check_docs_tools.py --write` refreshes it).

## Architecture

```text
 Agent on the Mac ──stdio──► vmbridge (MCP server) ─┐
                                                              ├─► config.json, activity.jsonl, notes/, jobs/
 Agent inside a VM ─HTTP + VM token─► daemon :7865 /mcp ─────┤         (~/Library/Application Support/VMBridge)
 Native app ─HTTP + control token─► daemon :7865 /api ───────┘
                                              │
            ┌─────────────────────────────────┼──────────────────────────────┐
            ▼                                 ▼                              ▼
   SDK worker process                    prlctl / prlsrvctl            osascript
   (ParallelsVirtualizationSDK:         (exec, files, power,          (Vision OCR)
    display capture, mouse, keyboard)     snapshots, settings)
```

* **Screen and input** use the Parallels Virtualization SDK bundled in `Parallels Desktop.app`, loaded with
  ctypes in a child process (`python -m parallels_mcp.native.worker`). A segfault there costs one respawn; a
  wedged call is killed after its timeout. A click, drag or key batch that fails or is cancelled partway sends a
  best-effort release, so no button or modifier stays held in the guest. The SDK worker handles one request at
  a time, so screen and input calls for a VM are serialized: one client cannot wait for a change that the same
  client is causing in another call. Positions in tool calls and results
  (clicks, OCR boxes, a `region`) are in the grid of the last full screenshot the agent was shown, whatever
  size it asked for. `region` is a 1:1 crop of that grid (scaled down only when the crop is larger than the
  requested maximum). There is no zoom-in factor.
* **Foreground calls stay under 50 seconds.** A desktop client drops a tool call around a minute and restarts
  the server. Timeouts longer than 50s are clamped, and the result says so. A wait that is not finished returns
  `met: false` and, when time remains, `still_waiting`. `vm_run` with `timeout_s` above 50s starts a background
  job instead of blocking. The activity log writes a `started` row when the call begins, so a dropped call is
  still visible. Guest commands and `vm_write_file` use umask 022.
* **Manage all VMs** stays off until the user turns it on. The server can ask with MCP elicitation. Claude
  Desktop often does not advertise elicitation, so the call is refused and the error names
  `vmbridge agent manage-all on`. There is no approval prompt inside the VMBridge app for that switch.
* **Commands, files, clipboard, windows, launching apps, and file-name search** use `prlctl exec` (Parallels Tools in the guest). On Linux, `vm_windows` needs `wmctrl` (`sudo apt install wmctrl`) and a logged-in desktop session. `vm_clipboard` needs `wl-clipboard` or `xclip` and that same session. `vmbridge doctor --vm` reports each of these.
* **Policy** is one JSON file (`config.json`) shared by every process (atomic writes under a lock). If it
  exists but cannot be read, every agent is treated as paused and nothing rewrites it (see SECURITY.md). The
  activity log is append-only JSON lines; it records the requests the permission switches refuse, too.
* **The daemon** (`vmbridge daemon run`, or a LaunchAgent via `daemon install`) listens on 127.0.0.1
  and on the Mac's address on each Parallels network (Shared, Host-Only). `/mcp` takes the host token on
  127.0.0.1 only; a VM's token works on 127.0.0.1 and from that VM's own addresses, as Parallels Tools reports
  them (`prlctl list -a -f -o uuid,ip`, cached for 30 s and looked up again when a request comes from an address
  it does not know). From any other address it gets 403 (a clone of a VM carries its token but has an address of
  its own), and so does a VM whose addresses cannot be looked up. `/api` only answers on 127.0.0.1; `/health`
  answers without a token. The MCP URLs given to a VM (`agent token`, the app, `connect --inside`) list only the
  Parallels networks it is on (all of them when its addresses are unknown or not on a Parallels network), at the
  port the running daemon is on (it may have been started with `daemon run --port`), else the configured one;
  the Mac's network addresses are cached for 30 s.
* **Errors** the server anticipates (`RuntimeError`, `OSError`, `ValueError`, `TimeoutError`, a failed agent
  config change) are re-raised as `ToolError`, so the agent reads the real explanation on MCP SDK 2.3 and later
  too (which otherwise show only `Error executing tool <name>`); anything else is a bug and is left to the SDK.
  A request the permission switches refuse is written to the activity log, once, whichever tool it was.
* **Background jobs** (`vm_run(background=true)`) run detached in the guest, with state and output in a per-job
  folder there; the Mac keeps only a registry. A pid is trusted only while it is still the job: on Linux and
  macOS its command line must name the job's folder, on Windows its creation time must match the one start
  recorded in `started` next to the pid, so a pid reused after a reboot is never signalled. `vm_job_stop`
  signals the job's whole process group (`kill -s SIG -- -PGID`, the spelling dash accepts). On Windows it asks
  the process tree to close (`taskkill /T`), waits about 3 s and then forces it (`/F`); `force=true` kills at
  once. The Windows path has not been run on a real Windows guest.

## Parallels behaviour this depends on (verified on Parallels Desktop 27.0.1)

These were measured, not taken from documentation; several contradict `prlctl --help`.

| Finding | Consequence |
|---|---|
| `prlctl exec` runs Linux/macOS guest commands as `bash -c "<argv joined by spaces>"` as **root**, with `HOME=/`, cwd `/` and `.` in `PATH`. | Arguments are shell-quoted into one string (otherwise `"a b"` splits and `$(cmd)` runs). User-level commands drop to the signed-in account with `runuser` and a desktop environment (`XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`, `WAYLAND_DISPLAY`) on Linux, and with `launchctl asuser` plus `sudo -u` on macOS (not yet tried on a real macOS guest). |
| `--current-user` means *the Mac user's* credentials, not the guest's signed-in user, and fails unless the guest account mirrors the Mac account. | Not used. The guest's signed-in user is found with `loginctl` (Linux) or `/dev/console` (macOS). |
| Back-to-back `prlctl exec` calls fail ~5 to 10% of the time with `PrlJob_GetResult/GetRetCode: Invalid argument`: always **before** the command runs (checked with non-idempotent appends). | Retried up to 3 times with backoff. |
| `prlctl exec` can block forever while the guest reboots. | Every call has a timeout. |
| `prlctl installtools` refuses guests without Tools (“does not support silent installation”). | `vm_install_tools` attaches the right `prl-tools-*.iso` and explains the installer steps (Linux: `install --install-unattended-with-deps`). |
| `prlctl set --help` documents `--network-condition[-profile]`, but only `--network-conditioner[-profile]` is accepted. | The working spelling is used. |
| `prlctl snapshot-list -j` prints nothing (not `{}`) for a VM without snapshots. | Treated as an empty list. |
| `PrlDevDisplay_GetScreenSize` segfaults on a codec display connection. | Screen size is read from the header of a quality-1 JPEG capture (~40 ms). |
| A capture region/scale of 0 means full screen / native size (this is how prlctl calls it). | Used for full-frame and scaled captures in one call. |
| Absolute mouse positioning (`PrlDevMouse_SetPosEx`) works on a Linux guest even **without** Parallels Tools. | OS installers can be driven by agents. |
| Wheel deltas: positive `z` scrolls up. | `vm_scroll` maps directions accordingly. |
| On GNOME, the first ~0.3 s after an action often shows the old frame; mapping/unmapping a dialog can leave a pure-black region for a while. | Replies wait ≥0.35 s, then for 3 identical frames, then for large black regions to fill in. Every OCR capture waits out black regions too, and `vm_click_text`, `vm_find_text` and a `click_text` step look once more after the screen settles when the text is not found. |
| GNOME's lock-screen curtain ignores synthetic Return/Shift but a click lifts it; `loginctl` (LockedHint property) reports the lock. | `vm_sign_in` clicks, confirms a password field by OCR, types, and verifies `LockedHint=no`. |
| Parallels SmartMount shares the Mac's mounted volumes (e.g. a mounted DMG) into Linux guests under `/media/psf`. | Worth knowing for isolation; `vm_configure(isolate=true)` cuts that off. |
| An isolated VM refuses `prlctl exec` with "Unable to open new session <detail> is not isolated from the host OS". | Guest commands and file tools fail while isolated; the error says so and points to `vm_configure(isolate=false)`. |
| After `snapshot_revert` undoes isolation, Parallels can keep refusing exec for minutes although `config.pvs` says `<IsolatedVm>0`. Setting `--isolate-vm off` again clears it within seconds. | Guest exec re-reads the setting, does that once (at most once a minute per VM; logged), waits for Tools within the call's remaining time (at most 15 s), and runs the command once more; a failed set is reported; otherwise the error says to call `vm_wait_ready`. |
| On a fresh Ubuntu, `unattended-upgrades` holds the apt/dpkg lock for a few minutes after the first boot or sign-in. | `vm_run` and `vm_exec` add a note saying to wait and retry when the output shows the lock. |

## State on the Mac

On first launch the app and the daemon move an older Application Support folder to `~/Library/Application Support/VMBridge`. If the move fails, that older folder is still used. `VMBRIDGE_HOME` and `PARALLELS_MCP_HOME` skip the move.

| Path (in `~/Library/Application Support/VMBridge/`) | What |
|---|---|
| `config.json` (0600) | permissions, per-VM settings, inside-agent tokens (`config.lock` beside it is its lock file) |
| `activity.jsonl` (+ `.1.jsonl`) | activity log, rotated at 5 MB |
| `daemon.json` (0600) | running daemon: pid, port, start time, version, control and host tokens, URLs and bound addresses; removed when the daemon exits cleanly |
| `install.json` | where the CLI and the checkout are, and the version (written by `scripts/install.sh`; used by the app and LaunchAgent) |
| `notes/<uuid>.jsonl` | agent notes per VM |
| `jobs/<id>.json` | background job registry (the job's output stays in the guest: `~/.cache/pmcp-jobs/<id>/`, `/var/tmp/pmcp-jobs/<id>/` for admin jobs, `C:\ProgramData\VMBridge\jobs\<id>` on Windows) |
| `daemon.log` | daemon output when run by launchd |

The LaunchAgent is `~/Library/LaunchAgents/com.vmbridge.daemon.plist` (label `com.vmbridge.daemon`).
`vmbridge daemon uninstall` and `scripts/uninstall.sh` also remove the legacy
`io.github.parallels-pro-mcp.daemon.plist` file and unload that label. `daemon stop` also unloads the agent,
so the daemon comes back at the next login unless you run `daemon uninstall`. A daemon the native app starts itself logs to
`~/Library/Logs/VMBridge/daemon-started-by-app.log`.

Sign-in passwords live in `signin-passwords.json` (mode 0600) in the state folder. The login Keychain is not opened. A password that was saved only there before this change has to be saved again. Files from VMs land in
`~/Downloads/From VMs/<VM>/` (`PARALLELS_MCP_OUTBOX`); downloaded OS images in
`~/Downloads/VMBridge Images/` (`VMBRIDGE_IMAGES`, or `PARALLELS_MCP_IMAGES`).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Parallels Virtualization SDK not found` | Parallels Desktop Pro/Business must be installed in /Applications, or set `PARALLELS_SDK_PATH`. Screenshots fall back to `prlctl capture` and keystrokes to `prlctl send-key-event`; mouse input and zooming (`region`) need the SDK. `parallels-pro-mcp doctor` has a `Parallels SDK` check: it loads the SDK in a throwaway worker process and warns when it is missing or will not load. |
| `The VM is not running (or is suspended/paused)` | `vm_start` / `vm_resume`. The SDK cannot see a suspended VM's screen. |
| Commands fail with “Parallels Tools is not installed” | `vm_install_tools`, then restart the guest. |
| `nobody is signed in to the guest desktop` in `note` | Commands still ran (as the regular account); for GUI work sign in (`vm_sign_in` after `password set`). |
| Clicks land in the wrong place | The guest resolution changed since the screenshot; take a new one. With `high-resolution` (Retina) guests, coordinates are still screenshot pixels: the map handles it. Coordinates are pixels of the last full screenshot the agent was given, whatever size it asked for; those of a zoomed (`region`) image are not click coordinates. |
| Typed symbols come out wrong | The guest uses a non-US keyboard layout; use `vm_type(method="paste")`. |
| A screenshot right after a window opened shows the desktop without it | A Parallels display quirk with 3D-accelerated GNOME guests: the first capture after a window appears misses it, through the SDK and `prlctl capture` alike. Screenshots and OCR captures are repeated until two in a row agree, so agents should not see it; if a script of yours captures directly, capture twice. Don't toggle the VM's 3D acceleration while it runs: on Parallels Desktop 27.0.1 the next reboot crashed the VM process. |
| `vm_wait_ready` says still waiting | A foreground call stops at 50s and returns `met`-style text you can poll. Call it again. A stopped, paused, or suspended VM still fails immediately. A cold boot to the login screen takes about a minute, so one call is not the whole boot. |
| Inside-VM agent cannot connect | `parallels-pro-mcp daemon status`; the VM must be on the Shared (or Host-Only) network; check `agent token <vm>`. Bridged VMs cannot reach the daemon. A 403 saying the token belongs to a different VM means the request came from an address that is not this VM's: Parallels Tools has not reported the VM's address yet, the VM is a clone (it carries the original's token: set up its own agent again), or the agent uses the URL of a network the VM is not on (use one that `agent token <vm>` lists). |
| Permission error | That switch is off: see the README's permission table. The error names the exact command to change it. |
| A Windows VM refuses commands, files, the clipboard or `vm_type` with `method="paste"` with “Administrator commands are turned off” | Parallels runs every Windows guest command as SYSTEM, so these need **Allow administrator commands** (`parallels-pro-mcp agent set <vm> --admin on`). Pasting goes through the guest clipboard, which is why it counts. |
| Every agent action is refused as “paused”, but nobody paused anything | `config.json` exists but cannot be read or parsed, so agents are treated as paused. Fix or remove it (removing restores the defaults); until then the CLI, app and daemon refuse to write over it. |
| `Port 7865 is in use on 127.0.0.1` | Another process holds the daemon's port. Set another with `PARALLELS_MCP_PORT` (or `daemon_port` in `config.json`) and restart the daemon; agents inside VMs then need the new URL (`agent token <vm>`). |
| Restoring a VM after `vm_delete` | Default deletion sends the `.pvm` bundle to the macOS Trash. Open Trash, drag the bundle out, and double-click it to register it in Parallels again. `permanently=true` bypasses Trash and removes the disks for good. |
| Anything else | `parallels-pro-mcp doctor --vm <vm>`, `PARALLELS_MCP_DEBUG=1`, and `parallels-pro-mcp log`. |

## License

VMBridge is free and open source under the [MIT License](../LICENSE).

See also: [CONTROL_API.md](CONTROL_API.md) (daemon API used by the app), [SECURITY.md](SECURITY.md),
[PARITY.md](PARITY.md), [prlctl-research.md](prlctl-research.md) (upstream's CLI notes).
