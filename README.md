# VMBridge for Parallels Desktop

[![CI](https://github.com/AlexmChadwick/vmbridge/actions/workflows/ci.yml/badge.svg)](https://github.com/AlexmChadwick/vmbridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python >=3.10](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/)

**VMBridge gives an AI agent a Parallels Desktop VM as its own computer.** It sees the VM's screen, uses its keyboard
and mouse, runs commands as the signed-in user or as admin, moves files, signs in at the login screen, and
takes and reverts snapshots without touching your Mac's desktop, cursor or permissions. Per-VM switches
decide what agents may do, a native macOS app shows what they are doing and lets you take control back, and
an agent can even run *inside* a VM and drive that VM.

This is an independent agent layer for Parallels Desktop that provides rich agent features on
top of Parallels. See [docs/PARITY.md](docs/PARITY.md) for the feature map.

Works with Claude Code, Claude Desktop, Codex, Gemini CLI, Antigravity, Cursor, VS Code, Windsurf, Cline,
Grok, Zed, Kiro, OpenCode, Copilot CLI and Devin: anything that speaks MCP.

---

## Quick start

[Download the macOS DMG](https://github.com/AlexmChadwick/vmbridge/releases/latest) or build from source.

Requirements: macOS with **Parallels Desktop Pro or Business** (for `prlctl` and the Virtualization SDK),
[`uv`](https://docs.astral.sh/uv/), and, for the native app (macOS 14 or later), Xcode or the Command Line
Tools with Swift 6 (`xcode-select --install`). Guests need **Parallels Tools** for commands, files and
clipboard; the screen, keyboard and mouse work without them (that is how an agent can drive an OS installer).

```bash
git clone https://github.com/AlexmChadwick/vmbridge.git && cd vmbridge
scripts/install.sh --connect claude-code      # CLI + MCP server, native app, and add it to Claude Code
```

The CLI is installed editable from this checkout, so keep the folder where it is. `--daemon` also starts the
background daemon at login (agents inside VMs need it running), `--no-app` skips the native app, and
`scripts/uninstall.sh` removes the app, CLI and daemon again (see [Uninstall](#uninstall)).

Restart your agent, then ask it things like:

> “Start my Ubuntu VM, open Firefox in it and check that example.com loads.”
> “In the Windows VM, install the app from ~/Downloads/setup.exe and tell me if it launches.”
> “Take a snapshot of the test VM, run the full test suite there, then roll back.”

Other agents: `vmbridge connect list` shows what is installed on this Mac;
`vmbridge connect codex` (or `gemini`, `cursor`, `vscode`, etc.) adds the server, in the file where that
agent keeps its config (the agents' own location overrides, such as `CLAUDE_CONFIG_DIR` or `CODEX_HOME`, are
honoured). Manual configuration is at the end of this file.

---

## What agents can do

| Area | Tools |
|---|---|
| **Look** | `vm_screenshot`, `vm_read_screen`, `vm_find_text`, `vm_wait` |
| **Act** | `vm_click`, `vm_click_text`, `vm_mouse`, `vm_cursor`, `vm_type`, `vm_key`, `vm_scroll`, `vm_drag`, `vm_act`, `vm_set_resolution`, `vm_send_keys` (legacy) |
| **Sign in** | `vm_sign_in`, `vm_set_signin_password`, `vm_type_secret` |
| **Run** | `vm_run` (`admin=true`, `sudo=true`, or a background job when the command outlasts the foreground limit), `vm_exec`, `vm_job_status`, `vm_job_stop`, `vm_job_list`, `vm_job_prune` |
| **Files** | `vm_read_file`, `vm_write_file`, `vm_list_dir`, `vm_copy_to_guest`, `vm_copy_from_guest` (poll with `copy_id`), `vm_send_to_mac`, `vm_clipboard`, `vm_windows`, `vm_open`, `vm_find_files` |
| **Power** | `vm_start`, `vm_stop`, `vm_suspend`, `vm_resume`, `vm_pause`, `vm_restart`, `vm_wait_ready` |
| **Undo** | `snapshot_create`, `snapshot_revert`, `snapshot_list`, `snapshot_delete`, `agent_notes` |
| **Manage** | `vm_create`, `vm_finish_install`, `vm_systems`, `vm_clone`, `vm_delete`, `vm_configure`, `vm_share_folder`, `vm_unshare_folder`, `vm_port_forward`, `vm_set_headless`, `vm_set_network_condition`, `vm_install_tools`, `vm_run_ephemeral`, `vm_optimize_windows` |
| **Know** | `vm_list`, `vm_status`, `agent_status`, `vm_log`, `vm_doctor`, `vm_changelog` (also the `parallels://changelog` resource) |

Every parameter and default is in [docs/MCP_TOOLS.md](docs/MCP_TOOLS.md). Support articles are in [docs/support/](docs/support/).

`vm_click`, `vm_click_text`, `vm_type`, `vm_key`, `vm_scroll`, `vm_drag` and `vm_act` return a fresh screenshot
once the screen settles (`vm_mouse` only when asked). Positions are pixels of the last full screenshot the agent
was given, whatever size it asked for (until the guest's resolution changes): clicks map through that grid, and
so does a zoom `region`. `vm_mouse` `down` and `up` without x and y act where the pointer last went (pass x and y
if it has not been moved or clicked yet), and a click, drag or key batch that fails or is cancelled sends a
best-effort release, so no button or modifier stays held in the guest. When the text is not found, `vm_click_text`, `vm_find_text` and a `click_text`
step in `vm_act` look again after the screen settles; every OCR capture first waits out transient black frames.

`vm_read_file` reads large files in chunks: continue at
`offset` + `bytes_read` until `eof`. `vm_copy_from_guest` skips links that point outside the copied folder and
special files, and says so. With Parallels clipboard sharing on, setting the guest clipboard (`vm_clipboard`,
or `vm_type` with `method="paste"`) also replaces your Mac's clipboard.

Every original tool of the upstream project is still there with the same name.

`vm_delete` (with `confirm=true`) moves a stopped or suspended VM's `.pvm` bundle into the macOS Trash (`~/.Trash`), the same place Finder uses. It is not wiped immediately. To restore it, open Trash, drag the bundle back (for example into `~/Parallels`), and double-click it to register the VM in Parallels again. Pass `permanently=true` to erase the VM and its disks with `prlctl delete`; that path does not go through Trash and cannot be undone there.

### How it controls the VM

Screen and input go through the **Parallels Virtualization SDK** that ships inside Parallels Desktop. That is the VM's
own virtual display, keyboard and mouse. Nothing is injected into your Mac's event stream, so there are no
Accessibility or Screen Recording prompts, your cursor never moves, and it works while the VM is headless, at a
login screen or in an OS installer. The SDK runs in a separate worker process, so a native fault costs a
respawn, not your agent session. Commands, files and clipboard go through Parallels Tools in the guest.

---

## Permissions: who may do what

Permission switches:

| Setting | Default | Allows |
|---|---|---|
| **Allow agent control of this VM** (per VM) | on | screen, keyboard and mouse, commands, files, clipboard, sign-in, power, taking and reverting snapshots |
| **Allow administrator commands** (per VM) | on | `admin=true` (root / SYSTEM, no password prompt) and `vm_exec` with `user`. On Windows guests, where Parallels runs every command as SYSTEM, it also covers commands, file tools, the clipboard tool and `vm_type` with `method="paste"` (which goes through the guest clipboard) |
| **Let agents on this Mac manage all VMs** (global) | **off** | creating, cloning, deleting and reconfiguring VMs (settings, shared folders, headless, network conditions), adding and removing port forwards, deleting snapshots, throwaway CI clones. It never overrides a VM whose agent control is off |
| **Take back control** (per VM) / **Pause all agents** (global) | off | when on, every agent action on a VM is refused until you resume |
| **Agent inside the VM** (per VM) | off | issues a token so an agent running in that VM can drive *that VM only* |
| **Inside agent may snapshot, revert and restart** (per VM) | off | lets the inside agent roll its own VM back |
| **Snapshot before each agent session** (per VM) | off | an automatic checkpoint before an agent's first change (keeps the last 3): one per VM per agent session, which is one MCP session in the daemon (`Mcp-Session-Id`) or, for a stdio agent, its process. Concurrent first changes wait for that one snapshot; a failed snapshot is retried once on the next change, then skipped for the session |

When an agent hits a switch that is off, it gets a plain explanation of what to turn on (the other failures the
server expects reach it as readable errors too, on every supported MCP SDK version). For *manage all VMs*,
clients that support MCP elicitation (Claude Code does) ask you right there (*Allow once / Always / Deny*)
instead (set `PARALLELS_MCP_NO_ELICIT` to turn that off). For a call about one existing VM the prompt names it
(`vm_create` asks in general terms). An approval replaces the global switch only: nobody is asked about a VM
whose agent control is off or which is paused, since no answer could allow the call (the refusal names that VM's
own switch or pause, not the global one), and pauses are never lifted that way. The settings live in one file,
`config.json`; if it cannot be read, every agent is treated as paused until you fix or remove it (see
[docs/SECURITY.md](docs/SECURITY.md)).

Change settings in the app, or with the CLI:

```bash
vmbridge agent set "Windows 11" --control off
vmbridge agent manage-all on
vmbridge agent pause --all          # take back control everywhere
vmbridge password set "Windows 11"  # stored for vm_sign_in; the agent never sees it
```

`agent set` takes `--control`, `--admin`, `--inside-agent`, `--inside-self-manage`, `--auto-checkpoint` and
`--paused`, each `on` or `off`.

What agents do on a VM is written to an activity log (`vmbridge log -f`, or the app's Activity view),
and so is every request the switches refuse. Typed text and passwords are never logged; command lines are, so
keep secrets off them.

---

## Agents inside a VM

Turn on **Agent inside the VM** for a VM and the daemon serves MCP over HTTP on the Mac's Parallels network
address (normally `http://10.211.55.2:7865/mcp`). The VM gets a bearer token that only works for itself: its
agent sees its own screen through the hypervisor (no in-guest screen-recording or accessibility prompts),
types, clicks and runs commands, and cannot touch other VMs, read or write your Mac's files (it can hand you
files with `vm_send_to_mac`), or reach the app's control API.

The token is also tied to the VM's own network addresses: the daemon accepts it only from that VM (or on
127.0.0.1, on the Mac) and answers 403 otherwise. A clone of a VM carries the token but has its own address, so
set the clone's agent up again to give it a token of its own. The URLs the app and `agent token` show for a VM
list only the Parallels networks it is on (Shared and/or Host-Only).

```bash
vmbridge daemon install                                  # run the daemon at login
vmbridge agent set "Ubuntu" --inside-agent on
vmbridge connect claude-code --inside "Ubuntu"           # writes the config inside the guest
```

The app does the same with **AI Agents › Agent inside the VM › Set up in VM**. For an agent without a
one-click setup, `vmbridge agent token "Ubuntu"` prints the URL and header. Two caveats: Claude
Desktop reaches the daemon through `npx mcp-remote` (needs Node.js 18+ in the guest), and Kiro may reject a
plain-HTTP URL (the setup's message repeats such warnings). On Linux and macOS guests it uses the agent's own
CLI where that is installed, otherwise it edits the config file, and sets the file to mode 600 after either. On
Windows guests it only edits the user's config file: commands there run as SYSTEM, so the agent's CLI would
configure SYSTEM's profile. It never overwrites a config it could not read: a missing file is fine, an
unreadable or non-UTF-8 one (or one over 16 MB) is an error and the file is left untouched.

---

## The native app

`scripts/install.sh` builds **VMBridge.app** (SwiftUI, macOS 14 or later) into `~/Applications`
(`scripts/build-macos-app.sh` builds it on its own). It shows every VM with a live view of its screen and
*AI Agents* settings, the activity feed, one-click "Add to Claude Code / Codex / Gemini / etc.",
sign-in passwords, snapshots, and a diagnostics sheet. An optional menu-bar item (turn it off in Settings)
shows when agents are working and has each VM's control switches and a **Pause all agents** switch. The app
notifies you when an agent starts working on a VM (Settings turns that off) and sets the largest screenshot
size agents receive (1280×800 by default). It talks to the local daemon (see
[docs/CONTROL_API.md](docs/CONTROL_API.md)) and starts it if needed; a daemon the app started stops when you
quit it unless **Settings › Keep running in the background** is on (that installs the LaunchAgent, like
`vmbridge daemon install`).

---

## The CLI

`vmbridge` with no arguments (or `serve`) is the stdio MCP server. `parallels-pro-mcp` and
`guest-vm-agents` are the same program. Everything else takes `--json`:

```text
status                      Parallels, SDK, permissions and every VM at a glance
agent set|manage-all|pause|resume|token|list
password set|clear|status   sign-in passwords, kept in a private file
log [-f] [--vm VM]          activity log
tool NAME '{json}'          call any MCP tool as an agent on the Mac would, under the same switches (tool list to list them)
screenshot VM [--out F]     save a screenshot
run VM [--admin] [--timeout S] -- CMD   run a shell command in a VM
connect AGENT [--inside VM] [--remove] | connect list
daemon run|install|uninstall|status|stop
doctor [--vm VM]            pre-flight checks (Parallels, VMs, the SDK; on Linux, wmctrl, a clipboard tool, and a desktop session)
changelog                   release notes
notes show|clear VM        agent notes kept on the Mac (they survive a snapshot revert)
jobs list|prune [--vm VM] background job records (`prune` drops finished ones older than a day)
```

`run` and `screenshot` act as you, so the agent switches do not apply to them. Everything after the first `--`
of a `run` is the command, verbatim (a later `--`, as in `git checkout -- file`, belongs to it); an unknown
option before it is a usage error (exit 2). The original spellings `version` and `check` still work.
`vmbridge notes` is the agent-note command; release notes are `changelog`.

---

## Creating VMs and CI runs

`vm_create` (or `vmbridge tool vm_create '{"name": "Fedora", "system": "fedora"}'`) resolves the current
image from the vendor's own index (Ubuntu 24.04/26.04, Fedora, Debian, Kali, macOS via Apple's restore-image
catalog), downloads it with resume into `~/Downloads/VMBridge Images` (verifying the checksum where the
vendor publishes one; Apple's catalog has none), creates the VM and boots the installer, which the agent then
drives with the screen tools. The result's `checksum` is `verified`, `unavailable` (the vendor publishes none,
or it could not be fetched: the message then says the download was not verified) or `not applicable` (your own
`image_path`). Windows 11 is best fetched with Parallels' own *File › New › Get Windows 11 from
Microsoft*; any ISO works via `image_path`. A macOS guest from a restore image needs an Apple silicon Mac.

`vm_run_ephemeral` runs commands in a throwaway copy: linked-clone a shut-down VM, boot it headless, copy inputs in, run a
command, copy results out, delete the clone.

Both need the global *manage all VMs* switch (`vmbridge agent manage-all on`).

---

## Manual client configuration

Claude Code (what `connect claude-code` runs):

```bash
claude mcp add --transport stdio --scope user parallels -- ~/.local/bin/vmbridge
```

JSON clients (Claude Desktop, Cursor, etc.):

```json
{ "mcpServers": { "parallels": { "command": "/Users/you/.local/bin/vmbridge" } } }
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.parallels]
command = "/Users/you/.local/bin/vmbridge"
```

From a checkout without installing: `uv run --directory /path/to/vmbridge vmbridge`.

| Environment variable | Purpose |
|---|---|
| `PARALLELS_DEFAULT_VM` | VM used when a tool call names none (`PARALLELS_VM` works too) |
| `PARALLELS_MCP_DEBUG=1` | verbose logs on stderr |
| `PARALLELS_MCP_PORT` | daemon port (default 7865; overrides `daemon_port` in `config.json`) |
| `VMBRIDGE_HOME` | state folder (default `~/Library/Application Support/VMBridge`; `PARALLELS_MCP_HOME` still works). On first launch an older Application Support folder is moved here. If that move fails, the older folder is still used |
| `PARALLELS_SDK_PATH` | use a specific ParallelsVirtualizationSDK binary |
| `VMBRIDGE_OUTBOX` | where `vm_send_to_mac` puts files (default `~/Downloads/From VMs`; `PARALLELS_MCP_OUTBOX` still works) |
| `VMBRIDGE_IMAGES` | where `vm_create` keeps downloaded images (default `~/Downloads/VMBridge Images`; `PARALLELS_MCP_IMAGES` still works) |
| `VMBRIDGE_NO_ELICIT` | set it to stop clients being asked to approve *manage all VMs* in place (`PARALLELS_MCP_NO_ELICIT` still works) |
| `VMBRIDGE_SITE_URL` | public site origin (default `https://vmbridge.app`; Cloudflare Pages alternative `https://vmbridge.pages.dev`) |

---

## Uninstall

```bash
scripts/uninstall.sh           # removes the app, the CLI and the daemon's LaunchAgent
scripts/uninstall.sh --purge   # also deletes the state folder (see PARALLELS_MCP_HOME above)
```

Without `--purge` your settings and activity log stay in the state folder. Agent configs that point at the
server are left alone: remove them first with `vmbridge connect <agent> --remove`. Sign-in passwords
stay in the state folder (`signin-passwords.json`) and are removed by `--purge`. A password that was
saved only in the Keychain is left there; delete it in Keychain Access if you like.

---

## What was tested, and limits

Verified end to end on this Mac (Parallels Desktop 27.0.1 Pro, macOS 27 host, Apple silicon) against an Ubuntu
24.04 ARM guest: installing the OS by driving its installer through these tools, screen capture and OCR,
absolute mouse (also without Parallels Tools), every US-keyboard character, chords, scrolling, drag, the
Save-dialog flow, sign-in at the lock screen, commands as user and root, files, directory copies both ways,
background jobs, clipboard, snapshots, agent notes, port forwards, VM creation, the daemon and an MCP client
running *inside* the guest with its token. See [docs/README.md](docs/README.md) for the Parallels behaviours
this relies on (several contradict `prlctl --help`).

Not yet verified live: **Windows and macOS guests** (the code paths exist and are unit-tested, but no such VM
with Parallels Tools was available here; that includes starting, polling and stopping background jobs on
Windows, which has not been run on a real Windows guest), Intel Macs, and a full run under a real model in Claude
Code (the CLI on this Mac was signed out; `scripts/e2e-claude.sh` does it once you are signed in).

Known limits: typing uses US key positions (non-US layouts or non-Latin text: `vm_type(method="paste")`), and a
stored sign-in password must be typeable that way too; Parallels runs every Windows guest command as SYSTEM, so
there commands, files and the clipboard count as administrator actions and act on SYSTEM's profile and
clipboard rather than the signed-in user's (use the GUI tools for user-level steps); the macOS app is ad-hoc
signed for local use.

---

## Development

```bash
uv sync
uv run python -m unittest discover -s tests            # no prlctl guard
make test                                              # scripts/run-tests.sh; refuses prlctl and prlsrvctl unless VMB_LIVE_HOST=1
uv run python scripts/integration_test.py --vm "<VM>"  # optional: a sample of the tools on a real VM (--gui, --manage add more)
scripts/build-macos-app.sh                              # native app → build/VMBridge.app and a DMG
```

`make test` runs `scripts/run-tests.sh`. That script is what refuses `prlctl` and `prlsrvctl`. Unless
`VMB_LIVE_HOST` is `1`, `true`, or `yes`, it puts refusing stubs on `PATH` and installs an audit hook that fails a
test if either program is spawned. It also installs `RefusingVmService`, so the suite does not read host VM
inventory. The bare `unittest discover` command above has no prlctl guard: it loads no stubs, no audit hook, and
no `RefusingVmService`. `VMB_LIVE_HOST=1` enables the live host checks (`test_check_host_structure`,
`test_run_doctor_report`) and leaves the real `prlctl` and `prlsrvctl` reachable.

`mcp` is pinned to `>=2.0,<2.4`: the unit suite and the live harness pass on 2.0.x (the locked version) and on
2.3.0. `integration_test.py --server-python /path/to/python` runs the server on another interpreter, for example
a venv with a newer MCP SDK.

## Credits

Built by **Alex Chadwick** ([@AlexmChadwick](https://github.com/AlexmChadwick)) together with **Claude**,
Anthropic's AI model, working in Claude Code: design, implementation, tests and the live verification runs on a
Parallels VM. Based on [parallels-pro-mcp-server](https://github.com/PopBot/parallels-pro-mcp-server) by
Jarod Wong.

## License

VMBridge is free and open source under the [MIT License](LICENSE). Copyright (c) 2026 Chadwick Labs.

Code derived from the upstream project stays under the MIT License, copyright Jarod Wong. See
[LICENSES/MIT-upstream](LICENSES/MIT-upstream), [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES),
and [NOTICE](NOTICE). The macOS app shows the same texts in Settings, under Acknowledgements and Legal.

The product name is **VMBridge**, tagline **for Parallels Desktop**. The command is `vmbridge`.
`parallels-pro-mcp` and `guest-vm-agents` still run it. Parallels is a registered trademark of Parallels International GmbH. VMBridge is not affiliated with or endorsed by Parallels.

The public site is built from [`site/`](site/README.md). The default host is
[https://vmbridge.app](https://vmbridge.app). Cloudflare Pages at
`https://vmbridge.pages.dev` is an alternative. Set `VMBRIDGE_SITE_URL` when you build for the other host.
