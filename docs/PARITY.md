# Agent VM Features and Parity

Dedicated agent VM applications give an AI agent a whole computer via a built-in MCP server.
VMBridge brings those agent features to Parallels Desktop as an independent agent layer on
top of Parallels' own SDK and CLI.

Legend: [x] equivalent . [+] goes further . [~] different approach . [-] out of scope or not supported on Parallels

## Agent access

| Target Capability | Here | |
|---|---|---|
| Built-in MCP server; one click "Add to Claude Code / Codex / Grok / Antigravity / Cursor / VS Code / Windsurf / Cline / Others, and more" | `vmbridge connect <agent>` or the app's **Agents** screen (Claude Code, Claude Desktop, Codex, Gemini CLI, Antigravity, Cursor, VS Code, Windsurf, Cline, Grok, Zed, Kiro, OpenCode, Copilot CLI, Devin). `parallels-pro-mcp` is the same command. | [x] |
| Agent on This Mac | stdio MCP server launched by the agent | [x] |
| Agent Inside the VM | daemon serves MCP over HTTP on the Parallels network; per-VM token scoped to that VM and accepted only from that VM's own network addresses (a clone cannot reuse it); `connect <agent> --inside <vm>` writes the guest-side config for you | [x] [+] (setup inside the guest is automatic) |
| Inside agent can snapshot, revert and restart its own VM (opt-in) | `--inside-self-manage on` | [x] |
| "Message from the future to the past" after a revert | `agent_notes` stored on the Mac; reverts add a note automatically | [x] |
| Call any MCP tool from the CLI | `vmbridge tool <name> '<json>'` | [x] |
| CLI help/guides fed to agents | server `instructions`, per-tool descriptions, `agent_status` hints | [~] |

## Screen and input

| Target Capability | Here | |
|---|---|---|
| Agent sees the VM display and reads the text on it | `vm_screenshot` (scaled image + exact coordinate map, zoom by `region`), `vm_read_screen` (macOS Vision OCR with positions) | [x] |
| Clicks, drags, scrolls, typing, shortcuts through the VM's own keyboard and mouse; no host Accessibility/Screen Recording prompts | Parallels Virtualization SDK (virtual mouse and keyboard), isolated in a worker process | [x] |
| Click with text targets ("Save") | `vm_click_text`, `vm_find_text`, `vm_act` (batch with a `click_text` step) | [x] |
| One call per action instead of move + click + screenshot | `vm_click`, `vm_click_text`, `vm_type`, `vm_key`, `vm_scroll`, `vm_drag` and `vm_act` return a screenshot after the screen settles (`vm_mouse` only when asked) | [x] |
| Settle detection and black-frame guard | settle detection (min wait + N identical frames) and a transient-black-frame guard (also before OCR; an OCR click looks again once the screen settles if the text is not there yet) | [+] |
| Typing strings and shortcut chords | `vm_type` types whole strings; `vm_key` presses chord sequences with repeat | [x] |
| Typing layout and methods in status | `agent_status` -> `typing` (`guest_layout` when the guest reports one, `methods`; keystrokes assume US key positions, `paste` via the guest clipboard for other text) | [~] (typing itself is not layout-aware) |
| Agent scroll follows the VM's natural-scrolling setting | wheel notches sent as the guest's own wheel events | [x] |
| Accessibility tree | not implemented; OCR text targets instead | [-] |

## Commands and files

| Target Capability | Here | |
|---|---|---|
| User and administrator execution without prompts | `vm_run` / `vm_exec` as the signed-in user; `admin=true` -> root / SYSTEM. `vm_exec` with `user` also needs "Allow administrator commands", and on Windows, where Parallels runs everything as SYSTEM, so do all commands, file tools, the clipboard and typing by paste | [x] |
| Shell and direct argv execution | `vm_exec` = exact argv (correctly quoted; Parallels re-splits argv otherwise); `vm_run` = shell line | [x] |
| Detached background execution | `vm_run(background=true)` + `vm_job_status/stop/list` (`nohup` in its own session: `setsid`, or perl's `POSIX::setsid` where `setsid(1)` is missing, as on macOS; hidden PowerShell on Windows). Jobs ignore `shell` and `timeout_s`; `vm_job_stop` signals the job's whole process group and status/stop ignore a recycled pid | [+] |
| Commands on Linux with nobody signed in | runs as the guest's regular account, says so in `note` | [x] |
| Guest file copy and user outbox | `vm_copy_to_guest`, `vm_copy_from_guest` (cp -R semantics; links pointing outside the folder and special files are skipped and reported), `vm_send_to_mac` (-> ~/Downloads/From VMs/<VM>) | [x] |
| Direct file reading, writing, directory listing, clipboard | `vm_read_file`, `vm_write_file`, `vm_list_dir`, `vm_clipboard` | [+] |

## VMs, sign-in, snapshots

| Target Capability | Here | |
|---|---|---|
| VM lifecycle by agents (start, stop, pause, resume, suspend, restart) | `vm_start` (resumes too), `vm_stop` (graceful or force), `vm_suspend`, `vm_pause` (freezes the guest; not the same as pausing agents), `vm_resume`, `vm_restart`, `vm_wait_ready` | [x] |
| Create VMs (guided install: macOS, Ubuntu, Fedora, Debian, Kali, own IPSW/ISO) | `vm_create` + `vm_systems`: Ubuntu 24.04/26.04, Fedora, Debian, Kali, macOS (Apple's restore-image catalog), any ISO/IPSW; unattended Ubuntu autoinstall supported | [x] |
| Throwaway ephemeral VM runs | `vm_run_ephemeral` (clone, copy in, run, copy out, delete) | [x] |
| Snapshots: take, revert (newest by default), delete | `snapshot_create`, `snapshot_revert` (newest by default), `snapshot_delete`, `snapshot_list` | [x] |
| Sign-in at login screen with stored password | `vm_sign_in` + `password set`; refuses to type unless a login/lock screen is confirmed | [x] [+] |
| Live settings: name, disk, shared folders, network | `vm_configure` (name, description, CPUs, memory, network, clipboard, isolation, startup view, autostart), `vm_share_folder`, `vm_unshare_folder` | [~] |
| Port forwarding | `vm_port_forward` (Parallels Shared-network NAT rules; `list` and `remove` only see rules that forward to that VM) | [x] |
| Headless and startup options | `vm_set_headless`, `vm_configure(autostart=<value>)` | [x] |
| Safe deletion to the Trash by default | `vm_delete` -> Trash; `permanently=true` for full purge | [x] |
| VM information and IP addresses | `vm_status`, `vm_list` | [x] |
| Tools installation | `vm_install_tools` (silent when possible, otherwise mounts the right Tools disc and explains the steps) | [x] |
| Network conditions, resolution, optimization, doctor | `vm_set_network_condition`, `vm_set_resolution`, `vm_optimize_windows`, `vm_doctor` | [+] |

## Safety and visibility

| Target Capability | Here | |
|---|---|---|
| Per-VM "Allow agent control of this VM" (on by default) | same, per VM | [x] |
| Global "Let coding agents on this Mac manage all VMs" (off by default) | same; gates create/clone/delete/configure/shared folders/port forwards/snapshot deletion, and never overrides a VM whose agent control is off | [~] |
| Immediate stop when control is turned off | per-VM pause ("take back control") and global **Pause all agents**, checked on every call | [x] |
| Status indicators and visibility | menu-bar indicator, notifications when an agent starts on a VM, live view and activity feed in the app, one-click pause | [~] |
| Append-only audit log | append-only activity log of what agents do on a VM (`log -f`, the app's Activity), requests the switches refuse included: typed text and passwords never logged | [+] |
| One-time permissions approval | permission prompt inside the client (MCP elicitation) the first time an agent needs "manage all VMs" while it is off | [+] |
| Default folder isolation | Parallels' own sharing settings apply; `vm_configure(isolate=true)` cuts the VM off (guest commands stop working while it is isolated; a snapshot revert restores the snapshot's setting) | [~] |

## Completeness overview

Compared with Anthropic's computer-use toolset (`screenshot`, clicks, drag, scroll, type, key, hold, wait, cursor position, zoom), OpenAI's computer actions, and standard virtualization MCP servers (lifecycle, guest exec, files, snapshots, IP). Clipboard get/set, wait-for-text, scroll, drag, zoomed screenshots, and VM start/stop/clone/create are all fully supported.

| Feature | Status | Notes |
|---|---|---|
| Window list and focus | added | `vm_windows`. Linux needs `wmctrl`. macOS uses System Events. Windows lists processes that own a window. |
| Launch an app or URL | added | `vm_open`. The name is quoted; it is not a shell command. |
| File search by name | added | `vm_find_files`. Six folders deep, capped results. Not full-text search. |
| Pointer position | added | `vm_cursor`, in screenshot coordinates. Known only after this server has moved or clicked the pointer (the guest does not report it). |
| Pause the guest | added | `vm_pause`. Distinct from "Pause all agents". An agent inside the VM still cannot pause it. |
| Activity log the agent can read | added | `vm_log`. The app and `vmbridge log` already showed the same file. Summaries only. |
| Clipboard, wait for text, scroll, drag, zoom, double-click, hold-key | supported | `vm_clipboard`, `vm_wait` (`until_text`, `until_text_gone`, `until_change`, `until_window`), `vm_scroll`, `vm_drag`, `vm_screenshot` `region`, `vm_click` `count`, `vm_key` `hold_seconds`. Middle, back, and forward buttons are included. |
| Start, stop, suspend, resume, restart, clone, create, delete, snapshots, sign-in | supported | Full lifecycle, snapshots, and credential management. |
| Network and ports | supported | `vm_status` (addresses, network type), `vm_port_forward`, `agent_status` (`computer_name`). |
| Several VMs | supported | Pass `vm`. An agent inside a VM can only see its own. |
| Accessibility / UI Automation tree | deferred | Parallels does not expose the guest's accessibility tree. OCR (`vm_read_screen`, `vm_click_text`) is the stand-in. |
| Snapshot rename | deferred | `prlctl` has no rename command. |
| USB attach / detach | deferred | Can take the user's keyboard or security key. Not a default agent action. |
| Choose Windows x64 vs Arm for a command | deferred | Parallels Tools runs the command natively; `prlctl exec` has no architecture switch. |
