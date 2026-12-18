# MCP tools reference

This file is generated from ``parallels_mcp.server`` registration. Do not edit by hand. Refresh it with:

```bash
python scripts/check_docs_tools.py --write
```

VMBridge exposes these tools over MCP (stdio on the Mac, HTTP with a VM token inside a guest). Resolver-filled parameters ``consent`` and ``approval`` are omitted here; clients fill them via MCP elicitation.

## `agent_notes`

**Agent notes**

Notes about a VM kept on the Mac, so they survive snapshot reverts ("a message from the future"). Read them
when you start; `add` leaves one for later (e.g. what you changed, what to try next). delete removes one note
by its id (or its timestamp, for older notes). clear=true deletes every note for this VM.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `add` | no | null |  |
| `clear` | no | false |  |
| `delete` | no | null |  |
| `limit` | no | 20 |  |
| `vm` | no | null |  |

## `agent_status`

**What can the agent do in this VM?**

Everything an agent needs to know before working in a VM: whether it is running, whether the screen and
absolute mouse are available, whether commands work and as whom, admin access, typing methods, the stored
sign-in password, your permissions, and recent agent notes (which survive snapshot reverts).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `snapshot_create`

**Take a snapshot**

Save the VM's current state (works while it runs) so you can roll back with snapshot_revert. Do this before
risky changes.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `confirm` | no | true |  |
| `description` | no | null |  |
| `name` | yes | (none) |  |
| `vm` | no | null |  |

## `snapshot_delete`

**Delete a snapshot**

Permanently delete a snapshot to free disk space (needs 'manage all VMs'). Call with confirm=true.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `confirm` | yes | (none) |  |
| `delete_children` | no | false |  |
| `snapshot` | yes | (none) |  |
| `vm` | no | null |  |

## `snapshot_list`

**List snapshots**

Snapshots of a VM (id, name, date, which one is current).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `snapshot_revert`

**Revert to a snapshot**

Roll the VM back to a snapshot (name or id; newest when omitted). Everything since is lost; call with
confirm=true. A note is added to agent_notes so the next agent knows the rollback happened. When this VM asks
before destructive actions, the person has to allow this revert. When it snapshots before agent changes, that
checkpoint is taken after approval and the revert does not run if the snapshot fails. The revert restarts the
guest session: call vm_wait_ready before vm_run or vm_exec. Settings changed after the snapshot (isolation,
clipboard sharing) go back to the snapshot's; apply them again if you still need them.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `confirm` | yes | (none) |  |
| `snapshot` | no | null |  |
| `vm` | no | null |  |

## `vm_act`

**Do several actions**

Run several GUI actions in one call and return one screenshot at the end, e.g. click a field, type, press
Tab, type, press Return. Stops at the first failing step and reports which one. Each step is an object with
`action` (click, double_click, right_click, move, drag, scroll, type, key, wait, click_text) and its fields
(x/y, to_x/to_y, text, keys, direction/amount, seconds, button, modifiers, submit).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `actions` | yes | (none) |  |
| `screenshot` | no | true |  |
| `vm` | no | null |  |

## `vm_changelog`

**Release notes**

What changed in this server, from CHANGELOG.md.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `latest_only` | no | false |  |

## `vm_click`

**Click**

Click at (x, y) in screenshot coordinates. count=2 double-clicks, 3 triple-clicks. modifiers e.g.
["shift"], ["ctrl"], ["super"] (Windows key / macOS Command). Returns a screenshot after the screen settles.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `button` | no | "left" |  |
| `count` | no | 1 |  |
| `modifiers` | no | null |  |
| `screenshot` | no | true |  |
| `vm` | no | null |  |
| `x` | yes | (none) |  |
| `y` | yes | (none) |  |

## `vm_click_text`

**Click text**

Click the visible text `text` (a button label, menu item, link, and similar), found by OCR. With several matches,
`occurrence` N clicks the Nth one in the order vm_find_text lists them: exact matches first, then whole words,
then partial words, each in reading order. Fails without clicking if the text is not on screen.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `button` | no | "left" |  |
| `count` | no | 1 |  |
| `exact` | no | false |  |
| `occurrence` | no | 1 |  |
| `screenshot` | no | true |  |
| `text` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_clipboard`

**Guest clipboard**

Read the guest clipboard, or set it when `text` is given. Careful: with Parallels clipboard sharing on, the
Mac's clipboard follows the guest's, so setting it also replaces what the user copied on the Mac (vm_status
shows shared_clipboard). Linux uses wl-clipboard, xclip or xsel, or GTK when none is installed, and needs a
logged-in desktop session; otherwise the error says which and how to install the package. Windows guests: commands run as SYSTEM, whose clipboard is not the signed-in user's.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `text` | no | null |  |
| `vm` | no | null |  |

## `vm_clone`

**Clone VM**

Clone a VM (linked clones take seconds and share the base disk). Handy as a throwaway sandbox.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `dst` | no | null |  |
| `linked` | no | true |  |
| `name` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_configure`

**Change VM settings**

Change VM settings. Name, network, clipboard sharing, isolation (cut the VM off from the Mac's folders,
clipboard and devices) and startup view apply while it runs; CPUs and memory need it shut down. While a VM is
isolated, VMBridge refuses guest commands (vm_run, vm_exec and the file tools) until isolate=false, including
before a restart. Only screen tools work. To run untrusted code with commands, take a snapshot, set shared_clipboard=off and
remove shared folders instead, then revert. A snapshot revert puts isolation back to the snapshot's setting.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `autostart` | no | null |  |
| `cpus` | no | null |  |
| `description` | no | null |  |
| `isolate` | no | null |  |
| `memory_mb` | no | null |  |
| `name` | no | null |  |
| `network` | no | null |  |
| `shared_clipboard` | no | null |  |
| `startup_view` | no | null |  |
| `vm` | no | null |  |

## `vm_copy_from_guest`

**Copy from the VM to the Mac**

Copy a guest file or folder to a path on the Mac (cp -R semantics). Agents inside a VM: use vm_send_to_mac.
A copy that is still going after about 45s returns copy_id; pass that copy_id alone to poll. The copy stops if the
server restarts. A missing guest path says so, instead of a raw tar error. A background copy is not cut off at
the 600s default.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `copy_id` | no | null |  |
| `guest_path` | no | null |  |
| `host_path` | no | null |  |
| `timeout_s` | no | 600.0 |  |
| `vm` | no | null |  |

## `vm_copy_to_guest`

**Copy from the Mac into the VM**

Copy a file or folder from the Mac into the VM (cp -R semantics: guest_path becomes the copy). Only for
agents on the Mac. A copy that is still going after about 45s returns copy_id; pass that copy_id alone to poll
(the id is enough; vm is optional). The copy stops if the server restarts. Mac-to-guest bytes go through
prlctl's standard input, about a few MB/s, so a multi-gigabyte file is polled and is not cut off at 10 minutes.
A shared folder is faster when one is already set up. The file is written under a temporary name and renamed
into place, so a failed copy does not leave a partial at guest_path.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `copy_id` | no | null |  |
| `guest_path` | no | null |  |
| `host_path` | no | null |  |
| `timeout_s` | no | 600.0 |  |
| `vm` | no | null |  |

## `vm_create`

**Create a VM**

Use when the task needs a fresh, isolated machine and no suitable VM exists. Create a new VM from a catalog system (see vm_systems: downloads the image, checking the vendor's published
SHA-256 where there is one; Apple publishes none for macOS restore images) or from an ISO / macOS .ipsw on the
Mac (image_path), then boot its installer. Needs 'manage all VMs'. Downloads can take a while; progress is
reported. For Ubuntu, generate_password=true installs unattended and saves the password; then call
vm_finish_install every couple of minutes until it reports finished=true.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `cpus` | no | null |  |
| `disk_gb` | no | null |  |
| `generate_password` | no | false |  |
| `headless` | no | false |  |
| `image_path` | no | null |  |
| `memory_mb` | no | null |  |
| `name` | yes | (none) |  |
| `start` | no | true |  |
| `system` | no | null |  |
| `user` | no | "agent" |  |

## `vm_cursor`

**Where is the pointer?**

The pointer position in screenshot coordinates, after this server has moved or clicked it.
The guest does not report the pointer on its own, so this is unknown until vm_mouse, vm_click or vm_drag
has run. x and y match the grid of the last full screenshot.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_delete`

**Delete VM**

Delete a stopped or suspended VM. Call with confirm=true.
By default the VM is unregistered in Parallels and its bundle folder is moved into the macOS Trash
(``~/.Trash``). That is the same Trash as in Finder: it is not erased immediately. To bring the VM back,
open Trash, drag the ``.pvm`` bundle out (for example onto ``~/Parallels``), then double-click it to register
it again in Parallels. Use ``permanently=true`` only when the bundle and disks should be removed for good
(``prlctl delete``); that cannot be undone from Trash.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `confirm` | no | false |  |
| `permanently` | no | false |  |
| `vm` | no | null |  |

## `vm_doctor`

**Diagnostics**

Check the Mac (Parallels CLI and version, Pro edition, VMs, whether the SDK loads) and optionally a guest
(OS, runtimes, build tools).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_drag`

**Drag**

Press at (from_x, from_y), move to (to_x, to_y), optionally through `via` points [[x, y], <point>], and release.
For moving windows, selecting text, sliders, drag-and-drop. Screenshot coordinates.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `button` | no | "left" |  |
| `duration_ms` | no | 450 |  |
| `from_x` | yes | (none) |  |
| `from_y` | yes | (none) |  |
| `modifiers` | no | null |  |
| `screenshot` | no | true |  |
| `to_x` | yes | (none) |  |
| `to_y` | yes | (none) |  |
| `via` | no | null |  |
| `vm` | no | null |  |

## `vm_exec`

**Execute a program (argv)**

Run one program with an exact argument vector (no shell interpretation of the arguments), e.g.
["git", "status"]. As the signed-in user by default; admin=true runs as root / SYSTEM. `user` runs it as another
guest account; switching accounts goes through root, so it needs administrator commands to be allowed.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `command` | yes | (none) |  |
| `timeout_s` | no | 50.0 |  |
| `user` | no | null |  |
| `vm` | no | null |  |

## `vm_find_files`

**Find files by name**

Search the guest for files whose name matches (home folder, or root). Not a full-text search.
exact=false wraps the name as a contains-match unless you already included * or ?. At most `limit`
paths (200 max), six folders deep. name is a file name, not a path. Needs Parallels Tools; on Windows
it needs administrator commands, and then it searches SYSTEM's profile unless you pass root.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `exact` | no | false |  |
| `limit` | no | 40 |  |
| `name` | yes | (none) |  |
| `root` | no | null |  |
| `vm` | no | null |  |

## `vm_find_text`

**Find text on screen**

Find where `text` appears on the VM screen (OCR). Returns matches best-first with boxes and click centers
in screenshot coordinates. Case-insensitive; falls back to fuzzy matching. Use vm_click_text to click one.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `exact` | no | false |  |
| `text` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_finish_install`

**Finish Unattended Install**

Verify an unattended Ubuntu installation has completed, eject and detach the installer
and seed discs, and delete the host seed file. Call this after the VM has finished installing
and rebooted.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_install_tools`

**Install Parallels Tools**

Install or update Parallels Tools (needed for commands, files, clipboard and sign-in checks). Tries a silent
install; if the guest has no Tools yet, it mounts the installer disc and tells you how to run it via the GUI.
When the guest already has the same Tools version as this Mac, the call returns without installing unless
force=true. The install itself is limited to 50s.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `force` | no | false | Install again even when Parallels Tools is already up to date. |
| `vm` | no | null |  |

## `vm_job_list`

**List background jobs**

Background jobs started with vm_run, newest last within this page.
limit defaults to 50 (at most 100). offset skips that many of the newest jobs. The call stays under 40s:
jobs the guest does not answer for come back as state unknown instead of blocking the list. total is every
record on the Mac; more is true when another page exists. partial means some states were not checked.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `limit` | no | 50 |  |
| `offset` | no | 0 |  |
| `vm` | no | null |  |

## `vm_job_prune`

**Prune old background jobs**

Remove background-job records. Pass job_id or job_ids to remove those records.
A job that is still running is kept. If the guest does not answer, the Mac record is still removed.
Without ids, records older than older_than_hours are removed the same way. The guest folder is left in place.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `job_id` | no | null |  |
| `job_ids` | no | null |  |
| `older_than_hours` | no | 24 |  |
| `vm` | no | null |  |

## `vm_job_status`

**Background job status**

State (running / exited), exit code and output of a background job from vm_run(background=true). Without
`offset` it returns the latest output, starting at a line boundary. `max_bytes` may be as small as 1
(and at most 1000000). Pass the returned next_offset to read on from there. `reason` explains a job whose
guest folder is gone.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `job_id` | yes | (none) |  |
| `max_bytes` | no | 32768 |  |
| `offset` | no | null |  |

## `vm_job_stop`

**Stop a background job**

Stop a background job (SIGTERM to its process group; force=true sends SIGKILL / taskkill /F).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `force` | no | false |  |
| `job_id` | yes | (none) |  |

## `vm_key`

**Press keys**

Press keys or shortcuts in order: e.g. "Return", "Escape", "Tab", "ctrl+c", "ctrl+shift+t", "alt+F4",
"super" (Windows key / macOS Command), "super+space", "Page_Down", "F5". A list presses each in turn.
`repeat` repeats the whole sequence; `hold_seconds` holds a single chord down (e.g. to keep a key pressed).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `hold_seconds` | no | null |  |
| `keys` | yes | (none) |  |
| `repeat` | no | 1 |  |
| `screenshot` | no | true |  |
| `vm` | no | null |  |

## `vm_list`

**List VMs**

List Parallels VMs with power state, OS, IP, Parallels Tools state and what agents may do on each.

_No parameters._

## `vm_list_dir`

**List a folder in the VM**

List a guest directory: name, type (file/dir/link), size and modification time.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `limit` | no | 500 |  |
| `path` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_log`

**Recent agent actions**

Recent actions agents took on this VM. Summaries only: typed text and passwords are not stored.
The same log the app's Activity screen and `vmbridge log` show (`parallels-pro-mcp log` is the same command). An agent inside a VM only sees
its own VM.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `limit` | no | 40 |  |
| `vm` | no | null |  |

## `vm_mouse`

**Mouse move / press / release**

Low-level mouse: move the pointer (hover), or press/release a button (for custom drags or long presses).
Coordinates in screenshot space; down/up without x and y act where the pointer last went (pass x and y if the
pointer has not been moved or clicked yet). Prefer vm_click and vm_drag for normal use.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `action` | yes | (none) |  |
| `button` | no | "left" |  |
| `screenshot` | no | false |  |
| `vm` | no | null |  |
| `x` | no | null |  |
| `y` | no | null |  |

## `vm_open`

**Open an app or URL**

Launch an application or open a URL in the guest (open -a / xdg-open / Start-Process).
kind=auto treats a value with a scheme (https://<url>) as a URL and anything else as an app name. The app
name is not a shell command. Linux app names are an executable on PATH or a gtk-launch .desktop id.
Needs Parallels Tools; on Windows it needs administrator commands.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `kind` | no | "auto" |  |
| `target` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_optimize_windows`

**Optimize Windows for automation**

Windows guests: add Defender exclusions (avoids EPERM/EBUSY file locks in builds) and set the PowerShell
execution policy to Bypass.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `exclusion_paths` | no | null |  |
| `exclusion_processes` | no | null |  |
| `vm` | no | null |  |

## `vm_pause`

**Pause VM**

Freeze the guest (Parallels pause). This does not pause agents. vm_resume continues. An agent inside
the VM cannot pause it.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_port_forward`

**Port forwarding**

Reach a server in the VM from the Mac: add forwards Mac port host_port to vm_port in this VM (Shared
network). list shows current rules; remove deletes one by name.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `action` | no | "list" |  |
| `host_port` | no | null |  |
| `name` | no | null |  |
| `protocol` | no | "tcp" |  |
| `vm` | no | null |  |
| `vm_port` | no | null |  |

## `vm_read_file`

**Read a file in the VM**

Read a guest file (text comes back as UTF-8; binary as base64). For large files read in chunks with
offset/max_bytes and continue at offset + bytes_read until eof.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `max_bytes` | no | 262144 |  |
| `offset` | no | 0 |  |
| `path` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_read_screen`

**Read text on screen**

Recognize all text on the VM screen (macOS Vision OCR on the Mac) with positions in screenshot coordinates.
Returns lines with their bounding boxes and centers, top-to-bottom. Use the center to click. `region` limits
recognition to [x, y, width, height] in screenshot coordinates. An empty first read is tried once more.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `region` | no | null |  |
| `vm` | no | null |  |

## `vm_restart`

**Restart VM**

Restart the guest OS. When this VM snapshots before agent changes, that snapshot is taken first and the
restart does not run if the snapshot fails.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_resume`

**Resume VM**

Resume a suspended or paused VM.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_run`

**Run a shell command**

Run a shell command line in the VM and return its exit code and combined output (last 8000 characters).
stdout and stderr are merged. stderr is always empty. stdout_truncated is true when that text is not the
whole output, including when the start was cut and only the tail came back. Linux: bash -l, macOS: zsh -l,
Windows: PowerShell (shell=cmd for cmd.exe). Runs as the user signed in to the guest desktop, starting in
their home folder; admin=true runs as root / SYSTEM with no password prompt. sudo=true runs with sudo feeding
the stored password server-side over stdin. Guest files are created with umask 022. The command is started
detached. If it finishes within about 45s (or within timeout_s, when that is shorter) the result comes back
inline and no job record is kept, unless the output was cut, in which case the guest folder stays and the
result includes the job id. If it is still running and timeout_s is longer than 45s, the call returns a job
id and the command keeps going. background=true returns that id immediately. Poll vm_job_status. A job runs
under bash -l (sh without bash) on Linux and macOS and PowerShell on Windows. shell=zsh fails with a clear
error when zsh is not installed. A timeout of 45s or less stops the command if it is still running and says
to pass background=true.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `background` | no | false |  |
| `command` | yes | (none) |  |
| `cwd` | no | null |  |
| `env` | no | null |  |
| `shell` | no | "auto" |  |
| `sudo` | no | false |  |
| `timeout_s` | no | 50.0 |  |
| `vm` | no | null |  |

## `vm_run_ephemeral`

**Run in a throwaway clone**

Use for untrusted code or a clean-room test that must not change any VM. CI-style run: linked-clone a shut-down VM, boot it headless, copy files in ([{"host": <path>, "guest": <path>}]), run
the shell command, copy results out ([{"guest": <path>, "host": <path>}]) and delete the clone. The base VM is untouched.
Needs 'manage all VMs'.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `command` | yes | (none) |  |
| `copy_in` | no | null |  |
| `copy_out` | no | null |  |
| `keep` | no | false |  |
| `timeout_s` | no | 1800.0 |  |
| `vm` | no | null |  |

## `vm_screenshot`

**Screenshot**

Capture the VM's screen and return it as an image.
Click coordinates for the other tools are pixels in this image. `region` [x, y, width, height] (in those same
coordinates) zooms into part of the screen at full detail; coordinates in a zoomed image are NOT valid for
clicks: convert with x = region_x + zx * region_width / zoom_width. `output_path` also saves the image on the Mac.
Captures are limited to 90 a minute per VM. Slow down and use vm_run or vm_act instead of polling the screen.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `format` | no | "png" |  |
| `max_height` | no | null |  |
| `max_width` | no | null |  |
| `output_path` | no | null |  |
| `region` | no | null |  |
| `vm` | no | null |  |

## `vm_scroll`

**Scroll**

Scroll the mouse wheel `amount` notches at (x, y) (default: screen center). Content under the pointer
scrolls; take the returned screenshot before clicking, as things move.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `amount` | no | 3 |  |
| `direction` | yes | (none) |  |
| `modifiers` | no | null |  |
| `screenshot` | no | true |  |
| `vm` | no | null |  |
| `x` | no | null |  |
| `y` | no | null |  |

## `vm_send_keys`

**Send keystrokes (legacy)**

Older combined keys/text tool kept for compatibility: each item is a key or chord ("win+r", "enter") or a
string to type. Prefer vm_key and vm_type.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `delay_ms` | no | 50 |  |
| `keys` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_send_to_mac`

**Send a file to the user's Mac**

Hand a guest file or folder to the user: it is copied to ~/Downloads/From VMs/<VM name>/ on the Mac (never
overwriting). Works for agents inside the VM too.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `guest_path` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_set_headless`

**Headless mode**

Start the VM without a window from now on (enabled=true) or with one (false).

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `enabled` | no | true |  |
| `vm` | no | null |  |

## `vm_set_network_condition`

**Network conditions**

Read the current network profile, or simulate a bad network: edge, dsl, 3g, 100-percent-loss, very-bad-net, wifi; 'off' restores it.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `profile` | no | null |  |
| `vm` | no | null |  |

## `vm_set_resolution`

**Set display resolution**

Ask the guest to switch its display to width x height (needs Parallels Tools with dynamic resolution).
Smaller resolutions make screenshots more legible for agents.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `height` | yes | (none) |  |
| `vm` | no | null |  |
| `width` | yes | (none) |  |

## `vm_set_signin_password`

**Set sign-in password**

Save or generate a guest sign-in password for a VM. Stored securely and never echoes the secret.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `generate` | no | true |  |
| `length` | no | 24 |  |
| `password` | no | null |  |
| `user` | no | "agent" |  |
| `vm` | no | null |  |

## `vm_share_folder`

**Share a Mac folder with the VM**

Make a Mac folder visible in the VM (Linux: /media/psf/<name>, Windows: \\Mac\<name>, macOS: in Finder),
read-only or read-write. Applies while the VM runs.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `description` | no | null |  |
| `host_path` | yes | (none) |  |
| `mode` | no | "rw" |  |
| `name` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_sign_in`

**Sign in to the VM**

Sign in at the guest's login or lock screen with the password the user stored for this VM.
You never see the password. It only types when the guest reports a login/lock screen and a password
prompt is visible; on guests without Parallels Tools, look at a screenshot first and pass
confirmed_login_screen=true. If the user list needs a choice first, click the user, then call this.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `confirmed_login_screen` | no | false |  |
| `screenshot` | no | true |  |
| `submit` | no | true |  |
| `vm` | no | null |  |

## `vm_start`

**Start VM**

Start (or resume) a VM. wait=true also waits until Parallels Tools answers commands.
until_ip=true (implies waiting) also waits for a usable IPv4 address. Link-local 169.254.x.x and IPv6 do not count.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `timeout_s` | no | 180.0 |  |
| `until_ip` | no | false |  |
| `vm` | no | null |  |
| `wait` | no | false |  |

## `vm_status`

**VM status**

Detailed status of one VM: state, OS, Tools version, IPs, CPUs, memory, network, clipboard sharing.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_stop`

**Shut down VM**

Shut the VM down gracefully (like pressing the power button; a Linux or macOS guest with nobody signed in is
shut down from inside its OS, which is faster). force=true pulls the plug (unsaved work in the guest is lost). When this VM asks before destructive actions, a force stop waits for the person to allow it.
When it snapshots before agent changes, that snapshot is taken after approval and the plug is not pulled if
the snapshot fails.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `force` | no | false |  |
| `vm` | no | null |  |

## `vm_suspend`

**Suspend VM**

Suspend the VM to disk, keeping open apps; vm_resume continues.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `vm` | no | null |  |

## `vm_systems`

**Installable systems**

Systems vm_create can download and install (Ubuntu, Fedora, Debian, Kali, macOS). check_latest=true resolves
the current version and download size from each vendor.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `check_latest` | no | false |  |

## `vm_type`

**Type text**

Type text into whatever has keyboard focus in the VM (click a field first). `\n` presses Return, `\t` Tab.
method=keys sends real keystrokes (US layout); paste puts the text on the guest clipboard and presses
Ctrl/Cmd+V (needs Parallels Tools; use it for emoji/accents/non-Latin text); auto picks. submit=true presses
Return afterwards.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `method` | no | "auto" |  |
| `screenshot` | no | true |  |
| `submit` | no | false |  |
| `text` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_type_secret`

**Type secret into focused field**

Type the stored password into the focused guest field without exposing the secret. VMBridge stores one
password per VM (the guest account from vm_set_signin_password or vm_create generate_password), and that
account's password is also its sudo password. kind="signin" is for a login or lock screen; kind="sudo" is
for a sudo or polkit prompt and needs a Linux or macOS guest. Prefer vm_run sudo=true for commands.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `kind` | no | "signin" |  |
| `vm` | no | null |  |

## `vm_unshare_folder`

**Stop sharing a Mac folder**

Remove a shared folder from the VM.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `name` | yes | (none) |  |
| `vm` | no | null |  |

## `vm_wait`

**Wait**

Wait for something on screen, then return a screenshot.
One of: `seconds` (fixed pause), `until_text` (wait for text to appear, via OCR), `until_text_gone` (wait for
a progress label such as "Installing" to disappear), `until_change` (wait for any visible change), or `until_window`
(wait until a window app, title, or class contains that text). `until_window` uses the same listing as
`vm_windows`, including the Linux wmctrl and signed-in-desktop errors, and returns that window list.
Gives up after `timeout_s` and says so.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `screenshot` | no | true |  |
| `seconds` | no | null |  |
| `timeout_s` | no | 30.0 |  |
| `until_change` | no | false |  |
| `until_text` | no | null |  |
| `until_text_gone` | no | null |  |
| `until_window` | no | null | Wait until a window's app, title, or class contains this text. |
| `vm` | no | null |  |

## `vm_wait_ready`

**Wait until the guest answers**

Poll until Parallels Tools in the guest runs commands (after start, restart or resume).
until_ip=true also waits for a usable IPv4 address and returns it as ip_address. Link-local 169.254.x.x and
IPv6 do not count. One deadline covers both waits. A stopped, paused, or suspended VM fails immediately
with that state; this tool does not start it. A timeout names the Parallels state. It mentions
vm_install_tools only when the VM is running and Tools never answered.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `timeout_s` | no | 300.0 |  |
| `until_ip` | no | false |  |
| `vm` | no | null |  |

## `vm_windows`

**List or focus windows**

List the guest's windows (app, title, whether it is focused, id).
Pass focus_app, focus_title, or focus_id (the id from a previous listing) to raise one, then the list is
read again. Needs Parallels Tools. Linux needs wmctrl (`sudo apt install wmctrl`) and a logged-in
desktop session; otherwise the error says which and how to install wmctrl. On macOS, focus_id is a window index and needs
focus_app. On Windows this runs as SYSTEM, so it needs administrator commands to be allowed.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `focus_app` | no | null |  |
| `focus_id` | no | null |  |
| `focus_title` | no | null |  |
| `vm` | no | null |  |

## `vm_write_file`

**Write a file in the VM**

Create or overwrite (or append to) a guest file, creating parent folders. encoding=base64 for binary data.
Files are owned by the signed-in user unless admin=true.

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `admin` | no | false |  |
| `append` | no | false |  |
| `content` | yes | (none) |  |
| `encoding` | no | "text" |  |
| `path` | yes | (none) |  |
| `vm` | no | null |  |
