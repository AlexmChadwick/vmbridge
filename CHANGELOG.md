# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [1.1.0] - 2026-12-17

VMBridge is now free and open source under the [MIT License](LICENSE). The macOS app, CLI, and MCP server include all features. [Source code and issues](https://github.com/AlexmChadwick/vmbridge).

### Security
- `vm_run` with `shell=cmd` no longer interpolates the working directory or environment values into the cmd command line. Those values are PowerShell literals, and the script is one argument to `cmd.exe /d /v:off /s /c`.
- Copies to a guest omit symbolic links that point outside the source tree, or whose stored target would land outside the archive root, and refuse an archive name that is absolute or contains `..`. A file replaced by an escaping symlink between the scan and the archive add, or after a re-lstat and before the file bytes are read, is left out. Regular files are opened with O_NOFOLLOW so the add does not follow a swapped symlink.
- Copies to a guest also leave out a symbolic link whose target has a `..` after an ordinary name (`up/../x`), and any link that is no longer the inode the scan recorded. A FIFO or other special file named as the source is refused with a clear error, and the VM's isolation is checked before the host tree is read.
- Copies from a guest no longer let a hard link fall back to a member that was left out (where the destination refuses hard links). On Pythons without extraction filters, a guest folder of mode 0000 keeps owner access and the guest's owner is not applied.
- Copies from a guest keep a private file private when the process umask is 0. An extracted directory keeps owner access and drops group and other write, so mode 0700 stays 0700 and mode 0755 stays 0755.
- The state directory uses mode 0700. Secret writes and the macOS daemon log avoid following symlinks.
- Token comparison hashes both values before `compare_digest`, and every stored inside-agent token is compared.
- Daemon and inside-agent tokens are registered for redaction, including URL-encoded, JSON-escaped, and (for secrets of 8 characters or more) standard and URL-safe base64 forms with and without padding. Parallels errors, the activity log and log tracebacks do not repeat them. A failed in-guest agent connect does not echo the bearer token from guest stderr.
- The daemon guard no longer forwards a websocket, or any other non-HTTP scope except lifespan, to the app. `/health` is unchanged.

### Added
- **Guest Password Management**: Added `vm_set_signin_password` to generate and save guest sign-in credentials in private host storage (`signin-passwords.json`, mode 0600) by VM UUID. Never returns the secret; returns only an HMAC fingerprint, user name, and confirmation.
- **Server-Side Secret Typing**: Added `vm_type_secret` to type stored passwords into the focused field server-side, and `sudo=true` in `vm_run` to execute commands via `sudo -S` over stdin without passwords appearing in argv, logs, or command strings.
- **Unattended Ubuntu Installation**: `vm_create` gains `user` (default "agent") and `generate_password: bool` for unattended installs. Builds a cloud-init NoCloud seed ISO containing a SHA-512 crypt hash of the generated password, attaches it as a second CD drive, and saves the credentials for the new VM. The Parallels Tools disc is attached too, and the installed system installs Tools on first boot and reboots once, so the new VM is commandable with no manual step. The disk boots first, and the installer's autoinstall confirmation is accepted at most once per VM, so the installer can never run twice unattended.
- **Finish Unattended Install**: Added `vm_finish_install` tool to verify installation completion, eject discs in the guest, detach installer and seed devices, and delete the host seed file.
- **Guest Disc Ejection Helper**: Added `parallels_mcp/discs.py` to eject discs inside the guest operating system (`eject /dev/sr0`, Windows and macOS equivalents) before disconnecting devices via `prlctl`, preventing Parallels warning modals.
- **Orphan Cleanup**: `vmbridge doctor --clean-orphans` and `vmbridge cleanup-orphans` CLI commands to discover and remove local records for deleted VM UUIDs.
- **Automatic Updates**: Release builds embed Sparkle 2 and check https://vmbridge.app/appcast.xml for signed updates. The app menu has "Check for Updates…" when Sparkle is present.
- **Release Packaging**: DMG build script stages an `/Applications` symlink, supports Developer ID hardened runtime signing (`VMB_SIGN_IDENTITY`), Apple notarization via `xcrun notarytool submit --wait` (`VMB_NOTARY_PROFILE` or API key credentials), ticket stapling via `xcrun stapler staple`, and Sparkle update feed configuration. Documented in `RELEASING.md`.

### Fixed
- **Tools Installation Fallback**: `vm_install_tools` verifies that installation actually started. If `prlctl installtools` is a no-op on a fresh guest, it mounts the Parallels Tools ISO, runs the installer with sudo when guest exec is available, and returns clear next steps (I-1).
- **Clean Record Purge on Delete**: Successful `vm_delete` now purges all associated records: configuration entry, inside-agent token, saved sign-in password, notes, and jobs. `vmbridge password clear/status`, notes, and jobs commands accept orphaned UUIDs (I-3).
- **Doctor and `connect`**: `vmbridge doctor` no longer warns about the Claude Code, Codex or Cursor entry that `vmbridge connect` itself writes when no `vmbridge` is on PATH (`<bundled python3> -B -P -m parallels_mcp`).
- **Agents find the VM tools on their own**: the server instructions say when to reach for a VM (isolated, clean or disposable environments, untrusted code), and `vm_create`, `vm_finish_install` and `vm_run_ephemeral` load up front in Claude Code instead of hiding behind tool search.
- **Unattended Ubuntu Desktop install behind the Activities overview**: when the live session opens in the GNOME Activities overview, `vm_finish_install` presses Escape once and looks again, so it can still find and accept the "Review your choices" page. Before, the install sat on that page until something closed the overview.
- **`vm_restart` when Parallels is slow to confirm**: if `prlctl restart` outlasts its 50 second limit but the VM is running, starting, restarting or stopping, `vm_restart` reports that state and says to call `vm_wait_ready`, instead of failing a restart that is actually happening. A timeout on a stopped VM still fails.
- **`vm_open` with launchers that hand off to a helper**: a Linux app counts as launched when a process named after it with a dash suffix is running (for example `gnome-terminal-server`, including Linux's 15 character name cut). Before, `vm_open gnome-terminal` opened a terminal and still reported that it could not launch it.
- **`vm_run` after `snapshot_revert`**: when a revert undoes isolation, Parallels can keep refusing guest commands with "Unable to open new session" although the VM is no longer isolated. Guest exec re-reads the setting, sets isolation off once more (at most once a minute per VM; the settings do not change), logs that reapply, waits for Parallels Tools within the call's remaining timeout (at most 15 seconds), and runs the command once more. A failed set is reported in the result. Otherwise the error says to call `vm_wait_ready` because a revert restarts the guest session. Only prlctl's own refusal (exit 255 and that stderr, nothing on stdout) triggers this, so a failing user command is never run twice.
- **Isolated VMs**: guest commands on a VM isolated with `vm_configure(isolate=true)` fail with a clear message that Parallels refuses commands while it is isolated and how to turn that off, instead of Parallels' boot advice. `vm_configure`, `snapshot_revert`, the server instructions and the docs say that isolation blocks `vm_run`, `vm_exec` and the file tools, and that a revert puts isolation back to the snapshot's setting.
- **apt lock hint**: when `vm_run` or `vm_exec` output shows apt or dpkg failing to get its lock, the result notes that Ubuntu's automatic updater (`unattended-upgrades`) holds it for a few minutes after the first boot or sign-in, and to wait and retry.
- **`vm_clipboard` read without wl-clipboard**: reading falls back to xclip, xsel, then GTK through XWayland (the same path setting already used). When none of them can read, the error names the package and says how to install it with `vm_run sudo=true` if a sign-in password is stored, or to store one first. VMBridge does not install guest packages on its own.
- **`vm_windows` without wmctrl**: the error keeps naming the package and now adds the same `vm_run sudo=true` install hint.
- **Power actions on a stopped VM**: `vm_suspend`, `vm_pause`, `vm_restart` and `vm_run` with `sudo=true` say the VM is stopped and to call `vm_start` first (or `vm_resume` for a paused or suspended VM), instead of a Parallels error or a vague sudo failure. `vm_run sudo=true` checks this before it loads the stored password.
- **Graceful `vm_stop` with nobody signed in**: when the guest reports that nobody is signed in, a Linux or macOS guest is shut down from inside its OS (a clean `systemctl poweroff` or `shutdown -h now`) instead of the ACPI button, which could sit at the login screen for over a minute. Windows guests, guests with a signed in user and a failed in-guest request keep the ACPI path, and nothing is force killed without `force=true`. If the guest is still shutting down when `vm_stop` returns, the message says to retry in about 15 seconds, and `vm_suspend`, `vm_pause`, `vm_restart`, `vm_clone` and `vm_run_ephemeral` say the VM is still shutting down and when to retry. That also holds while `vm_stop` is still waiting: a `vm_suspend` sent then is refused instead of racing the shutdown (a live run suspended a VM mid shutdown).
- **`vm_restart` right after boot**: the refusal says how many seconds to wait (for example "it started 7s ago. Wait about 15s"), or to wait about 20 seconds after `vm_wait_ready` when the guest does not answer yet.
- **Delete Parameter Validation**: `vm_delete` returns a friendly message when `confirm=true` is omitted rather than a validation error, and its description accurately notes that stopped or suspended VMs can be deleted (D-3, D-4).
- **Greeter Wake and Sign-In Clarity**: `vm_sign_in` wakes the Linux greeter with a Shift press before reading or typing, resets it, retries once if not ready, differentiates cases where no authentication attempt happened from password rejections, and retries transient unknown states after VM boot (I-4).
- **Transient Error Retries**: Transient `prlctl` errors (e.g. guest busy, invalid argument during startup) are retried with bounded backoff and mapped to friendly error descriptions (I-5).
- **Honest Lifecycle State**: `vm_stop` and `vm_start` re-read actual VM state after operations. `vm_stop` polls until stopped within its budget and clearly reports if the guest is still shutting down. `vm_start` waits briefly when a VM is stopping or busy rather than reporting a contradiction (I-6).
- **Job Pruning and Sane Timeouts**: `vm_job_prune` removes the guest job directory when guest execution is available, cleans stale "unknown" jobs, and enforces a sane minimum timeout on `vm_run` to prevent false timeout reports (I-11).
- **Network Condition Query**: Calling `vm_set_network_condition` without a profile now reads and reports current condition instead of writing (I-10).
- **Connection Helper Wording**: Fixed `connect --remove` guidance wording to state "after removing" (I-13).
- **Brand Consistency**: Removed all legacy brand references from documentation, comments, site, CLI help, and tests (I-12).
- **`vm_delete` documentation**: The tool description, README, operator guide, and site explain that the default path moves the `.pvm` bundle into macOS Trash (recoverable by dragging it back and registering in Parallels) and that `permanently=true` erases disks outside Trash.
- **Activity VM filter**: The macOS Activity screen lists only VMs still in Parallels in its VM filter; historical log lines keep their names.
- **GDM sign-in hint**: `agent_status` on a Linux guest with nobody signed in tells the agent to click the user on Ubuntu's GDM login screen before `vm_sign_in`.
- **Isolated guest commands**: When `vm_configure(isolate=true)` is on, guest exec failures that look like a busy or session refusal (including `PrlJob_GetRetCode` on a default non-admin `vm_run`) return `ISOLATED_MESSAGE` instead of a generic temporarily-busy error. Session lookup checks isolation before transient retries.
- **Isolation repair note**: After a snapshot revert, when VMBridge turns isolation off again and reruns a command, the result note says so in plain language.
- **Isolation is enforced before Parallels**: When `config.pvs` says the VM is isolated, guest exec (including `session`, `execute_binary`, file transfer, and `vm_optimize_windows`) refuses with `ISOLATED_MESSAGE` before calling Parallels. Parallels itself only blocks those commands after a restart. `vm_configure(isolate=true)` says VMBridge will refuse guest commands while isolation is on. Post-revert session repair still runs only when isolation reads off, not when it is unknown.
- **Isolation verification fails closed**: If `vms.status()` fails, or `config.pvs` exists but cannot be read, guest exec (`execute`, `session`, `execute_binary`, `run_shell`, `vm_run`, `vm_optimize_windows`, and file transfer) raises `ISOLATION_UNVERIFIED_MESSAGE` before a Tools-missing or Tools-installing message. A readable config with Tools actually missing still says to use `vm_install_tools`. `agent_status` marks `commands.available=false` and adds a hint for both confirmed isolation and could-not-verify cases.
- **Status hints follow isolation**: `agent_status` and the other Tools-missing or Tools-installing hints check isolation first. An isolated VM gets the isolated hint. A failed VM status lookup or an unreadable `config.pvs` gets `ISOLATION_UNVERIFIED_MESSAGE`. The Tools wording is used only after isolation reads off, including when prlctl reports Tools as not installed or installing.
- **Sign-in**: `vm_sign_in` repeats `ISOLATED_MESSAGE` or `ISOLATION_UNVERIFIED_MESSAGE` when the guest state lookup raises one of them, and it checks isolation before saying Parallels Tools is missing or not answering. Nothing is typed in either case.

### Changed
- **macOS release build**: `scripts/build-macos-app.sh` notarizes the signed app from a zip (`ditto -c -k --keepParent`), requires an `Accepted` status from `notarytool`, staples and validates the app before the DMG is built, then notarizes, staples, and validates the DMG.

## [1.0.1] - 2026-10-20

### Added
- `vm_wait_ready` and `vm_start` take `until_ip=true`. After Parallels Tools answers, they keep waiting on the same deadline for a usable IPv4 address and return it. Link-local `169.254.x.x` and IPv6 do not count. The next product gaps are ranked in [docs/ROADMAP-next.md](docs/ROADMAP-next.md).
- A per-VM switch, off by default: **Ask before destructive actions**. When it is on, a force stop or snapshot revert waits for a person to allow it in the agent. No prompt means the action is refused, including for an agent inside the VM. Graceful shutdown is unchanged. `vmbridge agent set <vm> --confirm-destructive on`. Approval is checked before the checkpoint, so a refused action does not take a snapshot.
- When a VM has **Snapshot before agent changes** on, a force stop, restart, or snapshot revert takes a fresh checkpoint first and does not run if that snapshot fails. That snapshot's description is `VMBridge checkpoint before force stop.` (or `restart` / `snapshot revert`). The once-per-session checkpoint is unchanged, and the switch still defaults off.
- `vmbridge doctor` and the Settings health check report whether the Claude Code, Codex, and Cursor configs are found, parse, and point at this install. Each line includes the config path and `vmbridge connect <agent>` when something is wrong. The check does not rewrite those files.
- `vm_wait(until_window=…)` waits until a guest window's app, title, or class contains that text, using the same listing as `vm_windows`. A missing Linux `wmctrl` or a signed-out desktop is the same error as `vm_windows`. The window list is returned when the window appears, and after a timeout.
- Screen captures an agent asks for are limited to 90 a minute per VM. `vm_wait` polls about once a second, so the limit sits above that. The error tells the agent to slow down and use `vm_run` or `vm_act`. The app's preview and settle frames are not counted, and the agent cannot raise the limit.
- Public site in `site/`, built by `site/build_site.py`. The default origin is `https://vmbridge.app`. Set `VMBRIDGE_SITE_URL` for Cloudflare Pages at `https://vmbridge.pages.dev`. Pages include canonical URLs, a sitemap, Open Graph tags, JSON-LD, `llms.txt`, and a factual comparison page.
- Added quickstart and tool guides, a privacy policy, a trademark notice, and an Open Graph image to the website.
- Desktop helpers an agent was missing: `vm_windows` (list and focus), `vm_open` (app or URL), `vm_find_files` (name search), `vm_cursor` (pointer in screenshot coordinates), `vm_pause` (freeze the guest), and `vm_log` (the activity log). See the completeness table in docs/PARITY.md for what was left out, and why.
- macOS release job: Developer ID signing, hardened runtime, notarization, stapling, and a DMG, skipped cleanly when the Apple secrets are absent. The app build embeds a CPython runtime. Sparkle starts only when `Sparkle.framework` is bundled.

### Changed
- The macOS app icon is the site mark: deep green, a gold bar, and a cream V, inside the rounded-rect icon grid.
- The product name is VMBridge, tagline "for Parallels Desktop". The distribution name is `vmbridge` and the command is `vmbridge`. `parallels-pro-mcp` and `guest-vm-agents` still run it. This fork does not publish to upstream's PyPI project.
- The daemon listens on 127.0.0.1 and the Parallels Shared and Host-Only addresses. `PARALLELS_MCP_BIND=0.0.0.0` is an explicit, warned override. The MCP SDK `host` argument does not bind the socket (confirmed on MCP 2.0.0); it is passed as `127.0.0.1` so a future SDK cannot widen it by accident.

### Fixed
- `vm_run(background=true)` starts the job. The guest script is not given an empty argument, which `prlctl exec` rejects. A fast command that prints more than about 8,000 characters returns the last 7,000 bytes with the exit code still attached. `stdout_truncated` is true when that tail is not the whole output, including when only the end was captured. The guest folder is deleted only after that text parses, and it stays when the output was cut. A finished command is not reported as success with no output. stdout and stderr are one stream; `stderr` is empty. The start, including its retries, stays inside the 50 second call. If the guest does not answer, the result is the Tools-installing message or a job id, and the activity log records the end of the call. Job commands are started with `env --default-signal=PIPE` when that `env` has the flag. A finished job on the slow path is read in one guest exec.
- The macOS build compiles the bundled standard library and site-packages before signing, marks that bytecode read-only, and runs Python with `-B`. After the server has been imported once, a strict codesign verify has to pass when `codesign` is available. On-screen text recognition that times out at 10 seconds or more leaves the Vision process running and retries once with the fast recognizer.
- A Mac-to-guest copy retries deleting a partial folder. If the folder is still there, the error names that path and does not say nothing was left. Third-party notices are generated from the staged site-packages, including pip, CPython under the PSF license, and OpenSSL linked inside cryptography. `vm_job_list` on a stopped VM is not partial when every job failed because the VM is not running. `vm_wait_ready` is written to the activity log. A VM without Parallels Tools says to use `vm_install_tools`. The purchaser email in status output is masked. The license bundled in the app names `Contents/Resources/MIT-upstream.txt`, `Contents/Resources/THIRD_PARTY_NOTICES.txt`, and `Contents/Resources/LICENSE`.
- After `vm_install_tools`, a command is still attempted. "Unable to open new session" is reported as "Parallels Tools is being installed; wait for vm_wait_ready" only while that install is in progress. The flag records the boot id and uptime from when the install started. A successful command does not clear it until a reboot is seen (a new boot id, or a lower uptime) or Tools has stayed up for 40 seconds. `vm_wait_ready` keeps waiting through that window, including a wait that starts while the old Tools are still answering. A restart, a finished stop, and a snapshot revert still clear it immediately. `vm_status` can keep saying `installed` during a reinstall. `agent_status` does not offer commands while the flag is set.
- `vm_run` on a paused, suspended, or stopped VM is refused before the signed-in user is looked up, with the same "not running" message as `vm_exec`.
- A Mac-to-guest copy streams the archive from a file instead of holding it in memory. It lands under a temporary name and is renamed into place; a failure deletes that partial. A background copy is not cut off at the 600 second default (it may run for up to 6 hours, or longer when `timeout_s` is set above 600). Polls include the VM, both paths, and `bytes_done`. Mac-to-guest traffic goes through `prlctl` standard input at a few MB/s; a shared folder that already exists is faster. The copy does not create a share.
- An inline `vm_run` retries deleting the guest job folder. The Mac record is removed only after that delete succeeds. If it does not, the record stays, marked so `vm_job_prune` can find it and try the delete again. A handed-off job is left in place. A command that finished but whose output could not be read is not reported as success: it stays a background job with its id. A short command can return its output from the start itself. One stopped because its timeout was under 45 seconds includes the output it had already printed. Guest files created by `vm_run` use umask 022 for both user and admin runs.
- `vm_copy_to_guest` creates files and folders with umask 022, so a 644 source is not stored as mode 600.
- `vm_send_to_mac` does not create `~/Downloads/From VMs` until the guest file is known to exist.
- A copy that dies with a broken pipe is retried once, then reported as "The copy stopped early… Nothing was left at the destination." The final outcome of a handed-off copy is written to the activity log, as are `agent_notes` add and delete.
- `vm_restart` during early boot says the guest is still booting and does not wait out a raw `prlctl` timeout.
- `vm_start` joins "Guest is ready" after the Parallels sentence without a stray `.;`. `snapshot_create` and `snapshot_revert` name the VM. `vm_delete` checks the manage-all switch and that the VM exists before it asks for `confirm=true`. `vm_job_list` sets `partial` only when a state was not checked. `vm_wait` says "Not met yet; call again" when the wait is not finished. Screen tools name the VM's state once.
- The app sidebar list is top-aligned under the title bar at every window height, and the detail column keeps a toolbar background so scrolled rows do not show through it. Parallels Tools on a suspended, paused, or shut-down VM reads "Unknown while …" instead of a false "Not installed" warning. The pause and refresh toolbar buttons have help and accessibility labels. `VMBridge --version` prints the version and exits. Bundled `python/bin` console scripts with a build-machine shebang are removed; the launchers in `Contents/Resources/cli/` are the ones to run.
- Deleting those console scripts also deletes a symlink whose target is gone (`2to3`, `idle3`, `pydoc3`). The build stops before signing if any dangling symlink remains in the bundle. `VMBridge --version` includes the commit when the build stamped one: `VMBridge 1.0.1 (<sha>)`.
- `vm_send_to_mac` creates `~/Downloads/From VMs/<VM>/` only after the guest path has been read.
- A copy that dies with a truncated archive is tried once more, then reported as stopped early, and nothing is left at the destination.
- A failed `vm_stop` is logged with `ok: false` and the message that was returned. `vm_start(wait=true)` logs the whole wait, not only the power-on. `vm_stop` on a VM that is already stopped says so.
- `vm_set_resolution` nudges an all-black display and checks the size again before reporting that the request failed. The error does not say a signed-in desktop is required.
- Copy results no longer say the timeout was clamped to 50 seconds. Invalid base64 says to pass `encoding=text`. `vm_wait_ready` and the copy tools return the VM's display name. `snapshot_delete` says manage-all is off before it asks for `confirm=true`. A missing desktop session mentions `vm_sign_in`. `vm_key` names a hold. macOS image notes use Content-Length and do not claim 18 GB when the size is unknown. A failed `vm_act` step returns a picture of the grid named in the error. `vm_job_list` names why unknown jobs are unknown. An unknown tool argument is not wrapped in a schema URL.
- `vm_job_list` and `vmbridge jobs list` stay under 40 seconds. They probe each VM once, cache the answer, and return `state: unknown` when the guest does not answer, instead of one guest exec per job. The activity log records that the list started.
- `vm_start(wait=true)` and `vm_wait_ready` treat the guest as ready only after it echoes a one-time token and a numeric boot uptime. A Tools state of `installed` is not readiness. Timeouts name the VM, not only its UUID.
- `vm_run` starts the command detached. If it is still running after about 45 seconds and the timeout allows it, the call returns a job id and the command keeps going. A short timeout stops it and says to pass `background=true`. A command that finishes inside the wait returns inline, and the job record is removed.
- `vm_copy_to_guest`, `vm_copy_from_guest`, and `vm_send_to_mac` do the same for a long copy: after about 45 seconds they return `copy_id` to poll. The copy lives in the server process and stops if the server restarts. A missing guest path is `No such file or directory`, not a raw tar dump.
- `agent_status` and `vmbridge doctor` include the version with its commit when that commit is known. `vmbridge --version` prints the commit too.
- `agent_notes(delete=…)` and `vmbridge notes delete` remove one note. `vm_job_prune(job_id=…)` and `vmbridge jobs prune --id` remove specific job records. A job that is still running is kept.
- `vm_resume` on a running VM says it is already running. On a stopped VM it says to use `vm_start`. `vm_set_resolution` rejects 0×0 before blaming the desktop. `vm_find_files` with an empty name says the name is empty. `vm_read_file` of a file under a directory you cannot search says permission denied.
- `vm_run` during a Tools reinstall says Parallels Tools is being installed, including when `prlctl` still reports `installed`. `force` and `until_window` are described on the tool schema.
- Power results include `ip_address` when the VM has a usable IPv4 address. A graceful stop that does not stop is `ok: false` and names the real state after the ACPI wait. A started activity row does not claim `ok: true`. Byte counts say `1 byte`. A text console is not called a sleeping display. `vm_doctor` says `~/.claude.json` is Claude Code, not the Claude desktop app.
- `uptime_seconds` is this boot, from the guest, and stays null when that probe fails. Parallels' lifetime counter stays in `lifetime_uptime_seconds`. `dynamic_resolution` is true while the VM is running and Tools is installed or outdated, including at a login screen. A click coordinate on the far edge of the screenshot grid is rejected.
- The bundled `vmbridge` launcher, and a bundled `python -m parallels_mcp` used to start the MCP server, pass `-P` and set `PYTHONSAFEPATH`. A checkout in the current directory no longer shadows the package inside the app. The same isolation applies to the SDK worker.
- Version 1.0.1 is the package version, the app's short version, and the DMG name (`vmbridge-1.0.1.dmg`).
- Foreground MCP calls stay under 50 seconds. Longer timeouts are clamped and the result says so. A wait that has not finished returns `met: false` (and `still_waiting` when time remains) instead of a sentence the agent has to parse. The activity log records the call when it starts, and `ok` follows the command's `ok` or return code. `vm_write_file` counts bytes, not characters. `confirm=false` on delete and snapshot tools is logged.
- A graceful `vm_stop` waits about 40 seconds, then returns the VM's state and tells you to pass `force=true`. It warns when nobody is signed in.
- Signed-in-user lookup and directory listings retry a transient `prlctl exec` failure, and an exec failure is never reported as "no regular user account". Guest execs on one VM run two at a time. Listings and reads say `Permission denied as <user>; pass admin=true` when the path exists but cannot be read, and a missing path is not called "not a directory".
- `vm_open` refuses when nobody is signed in to the desktop, and a Linux launch has to leave a process or a window before it counts as opened.
- Coordinates outside the screenshot grid are an error that names the grid (`400×300`). Clicks include that grid. A paused VM is refused by screen and input tools the same way a suspended VM is.
- `vm_install_tools` returns "already up to date" when the guest Tools version matches this Mac, unless `force=true`. Command tools fail immediately while Tools is installing. `vm_set_resolution` errors when the reported size does not change. `agent_status` omits paste when nobody is signed in, and it reports the click grid from the last screenshot.
- Background job listings include a state. A missing guest folder says the job data no longer exists. `vm_job_status` honours a `max_bytes` below 1024, and a tail starts on a line boundary. `vm_job_prune` and `agent_notes(clear=true)` (also `vmbridge jobs prune` and `vmbridge notes clear`) delete old job records and agent notes.
- The raw Parallels counter is `lifetime_uptime_seconds`. `uptime_seconds` is this boot, filled from the guest.
- `vm_systems(check_latest=true)` reads image sizes from a HEAD `Content-Length`, with one retry when the connection resets.
- A file read that starts or ends in the middle of a UTF-8 character returns text, not base64. An all-black screenshot adds a hint that the display may be asleep. `vm_optimize_windows` names the VM. Snapshot messages drop stray carriage returns. Revert notes use the snapshot's name. `vm_key` and `vm_click` include a repeat count. `shell=zsh` (or bash) says when that shell is not installed.
- The app and the daemon do not open the login Keychain for sign-in passwords, and they do not read older Keychain items. Sign-in passwords stay in `signin-passwords.json`. The app's password screen, the doctor sample, and `uninstall.sh` say that.
- An unknown MCP tool argument is rejected. The error names the tool and suggests the closest parameter, so `timeout` on `vm_wait_ready` says to use `timeout_s`.
- `vm_wait_ready` fails immediately when Parallels reports the VM as `stopped`, `paused`, or `suspended`, and the error names that state. The wait does not start or resume the VM, and it does not sit until the timeout.
- `vmbridge doctor` says `no VMBridge server` when a Claude Code, Codex, or Cursor config has no server entry. The config key is still `parallels`; `vmbridge` matches as well.
- On first launch, VMBridge migrates the previous Application Support folder when the new folder does not exist. An explicit state directory skips migration.
- `vm_wait_ready` times out with the Parallels state (`stopped`, `paused`, `suspended`, or `running`). When the VM is running, the message says whether Parallels Tools ever answered. It mentions `vm_install_tools` only when the VM is running and Tools never answered. A wait for an IPv4 address names that state too.
- The macOS sidebar stays visible on launch and after a relaunch, at the window’s minimum size and above. `NavigationSplitView` keeps `columnVisibility` at `.all`, with a sidebar width of 210–340 points (ideal 240). Notices wrap instead of squeezing their buttons, and the empty virtual-machine row is not selectable.
- The detail column already followed the toolbar. The sidebar was clipped because the list kept its content height, about 1200 points, and the split view centered that column in the 800-point window. A flexible max height does not replace that ideal size, and padding from `contentLayoutRect` made the column taller. The column is now locked to the window slot (the split view when it still fits in the window, otherwise the content view). The list scrolls inside that height. The daemon footer stays in a bottom safe-area inset. `VMBRIDGE_DEBUG_LAYOUT=1` logs the sidebar safe area, window frame, `contentLayoutRect`, scroll offset, sidebar height, and the slot height to stderr.
- Pull request CI runs Python 3.12 on Ubuntu and macOS. Pushes to `main` still run Python 3.10–3.13 on both. The macOS Swift job runs only for a pull request that changes `macos/` or `scripts/build-macos-app.sh` / `scripts/release-macos.sh`, and a newer push cancels the run it replaces. Pushes to `cursor/*` branches do not start CI.
- The built app is `VMBridge.app` with executable, bundle name, and display name `VMBridge`. The DMG volume name is VMBridge. The bundle id stays `com.vmbridge.app`. The CLI launcher lives in `Contents/Resources/cli/` so it does not collide with the executable on a case-insensitive disk.
- Linux `vm_windows` says `install wmctrl in the guest: sudo apt install wmctrl` when `wmctrl` is missing, and `no logged-in desktop session` when nobody is logged in to the guest desktop. `vm_clipboard` get says `install wl-clipboard or xclip in the guest: sudo apt install wl-clipboard` when neither tool is installed, and the same session sentence when there is no desktop to read. `vmbridge doctor --vm` reports those three prerequisites on a Linux guest. An empty first screen read is tried once more.
- Clearing a VM description (`vm_configure` with an empty description) now sticks. `prlctl` 27 ignores an empty `--description` and still exits 0; a single space is what it stores as blank.
- `vm_optimize_windows` refuses a non-Windows guest before it tries to run PowerShell.
- The macOS app builds with Swift 6.4: Sparkle's controller is main-actor state created without `NSObject.alloc()`.
- `scripts/build-macos-app.sh` accepts a bundle under `/var` → `/private/var`, strips uv's `EXTERNALLY-MANAGED` marker from the copied interpreter, imports the bundled package rather than the checkout, and signs the CLI scripts before the main executable.
- Listing agents on the Mac treats `XDG_CONFIG_HOME` as the config directory for Devin, OpenCode, and Zed, so an agent installed only there is reported as detected.
- Setting up an agent inside a VM updates the config file that already exists (OpenCode's `opencode.jsonc`, Cline's legacy VS Code settings) instead of writing a second file beside it.

---

## [1.0.0] - 2026-10-11

An independent agent layer that brings agent features to Parallels Desktop. See docs/PARITY.md.

### Added
- **Computer use through the Parallels SDK**: screenshots returned inline as images with an exact coordinate map
  (`vm_screenshot`, zoom with `region`), `vm_click`, `vm_click_text`, `vm_mouse`, `vm_drag`, `vm_scroll`,
  `vm_type`, `vm_key`, `vm_act` (batched steps), `vm_wait`, `vm_set_resolution`. Uses the VM's own virtual
  display, keyboard and mouse via ParallelsVirtualizationSDK in an isolated worker process — no host
  Accessibility/Screen Recording, works headless and without Parallels Tools (OS installers). Clicks and a
  zoom `region` are read in the grid of the last full screenshot the agent was given, whatever size it asked
  for (until the guest's resolution changes). `vm_mouse` `down`/`up` without x and y act where the pointer last
  went (they need x and y until the pointer has been moved or clicked). A click, drag or key batch that fails or
  is cancelled sends a best-effort release, so no button or modifier stays held in the guest.
- **On-screen text** with macOS Vision OCR: `vm_read_screen`, `vm_find_text`, text targets in `vm_click_text`/`vm_act`.
  Every OCR capture first waits out transient black frames, and `vm_click_text`, `vm_find_text` and a
  `click_text` step look again after the screen settles when the text is not found.
- **Steady screenshots**: on GNOME guests with 3D acceleration, the first capture after a window opens shows the
  desktop without it (even seconds later, through the SDK and `prlctl capture` alike). Screenshots for the agent
  and OCR captures are repeated until two in a row agree, so the agent never gets that frame.
- **Commands**: `vm_run` (shell line as the signed-in user, `admin=true` for root/SYSTEM, `cwd`, `env`),
  background jobs (`vm_run(background=true)`, `vm_job_status`, `vm_job_stop`, `vm_job_list`); a background job
  ignores `shell` and `timeout_s`, and on macOS guests uses perl's `POSIX::setsid` when `setsid(1)` is missing.
  `vm_job_stop` signals the job's whole process group (`kill -s SIG -- -PGID`, which dash accepts), and status
  and stop ignore a recycled pid (a command-line check). On Windows, start records the job process's creation
  time next to its pid, and a pid is trusted only while a process with that pid still has that creation time,
  so a pid reused after a reboot can no longer make stop kill an unrelated process; stop without `force` asks
  the process tree to close (`taskkill /T`), waits about 3 s, then forces it (`/F`), and `force` kills at once.
  The Windows path has not been run on a real Windows guest.
- **Files and clipboard**: `vm_read_file` (read large files in chunks, continuing at `offset` + `bytes_read`),
  `vm_write_file`, `vm_list_dir`, `vm_send_to_mac`, `vm_clipboard` (with Parallels clipboard sharing on, setting
  the guest clipboard also replaces the Mac's). `vm_copy_from_guest` skips links that point outside the copied
  folder and special files, and says so.
- **Sign-in**: `vm_sign_in` types the Keychain-stored password at the login or lock screen (`password set`).
- **Power and undo**: `vm_resume`, `vm_restart`, `vm_stop(force=…)`, `vm_start(wait=…)`; `snapshot_revert` to the
  newest snapshot by default; `agent_notes` survive reverts.
- **Management**: `vm_create` + `vm_systems` (Ubuntu, Fedora, Debian, Kali, macOS; resumable downloads,
  checksum-verified where the vendor publishes a checksum: the result's `checksum` is `verified`,
  `unavailable` (the vendor publishes none, e.g. macOS restore images, or it could not be fetched; the message
  then says the download was not verified) or `not applicable` for your own `image_path`), `vm_configure`,
  `vm_port_forward` (`remove` only removes a rule that forwards to that VM), `vm_install_tools`,
  `vm_run_ephemeral` (CI-style throwaway clones), `vm_delete` to the Trash by default.
- **Permissions**: per-VM agent control, administrator commands, pause/take back control, global
  "manage all VMs" (which never overrides a VM whose agent control is off), inside-agent and self-manage
  opt-ins, auto-checkpoint snapshots (one per VM per agent session: an MCP session in the daemon, the process
  for stdio; concurrent first changes wait for that snapshot, and a failed one is retried once on the next
  change, then skipped for the session); an in-client approval prompt via MCP elicitation for "manage all VMs"
  (for a call about one existing VM it names that VM, it is never shown for a VM whose agent control is off or
  which is paused, an approval replaces only the global switch so every per-VM rule still applies, and for an
  existing VM "agent control off" is reported before "manage all VMs is off"; `vm_create` keeps the generic
  prompt); `agent_status` explains what works and as whom. The policy file fails closed: if `config.json`
  cannot be read or parsed, every agent is treated as paused and nothing writes over it.
- **Agents inside a VM**: daemon serving MCP over streamable HTTP on the Parallels networks with per-VM tokens.
  A VM's token is accepted only from that VM's own network addresses (as Parallels Tools reports them) or on
  127.0.0.1 on the Mac, and answered with 403 otherwise, so a clone, which carries the token but has its own
  address, cannot use it: set up its agent again to give it a token of its own. The per-VM MCP URLs
  (`GET /api/vms/{uuid}/inside`, `connect --inside`, `parallels-pro-mcp agent token`) list only the Parallels
  networks the VM is on (Shared and/or Host-Only; all of them when its addresses are unknown or not on a
  Parallels network), at the running daemon's port rather than the configured one. The Mac's network addresses
  are cached for 30 s.
- **Local control API** (docs/CONTROL_API.md): the daemon's `/api` on 127.0.0.1, used by the native app; it
  answers 409 for an ambiguous VM name or an unreadable policy file.
- **Activity log** of what agents do on a VM (`parallels-pro-mcp log`), including the requests the permission
  switches refuse; typed text and passwords are never logged.
- **Native macOS app** (SwiftUI, macOS 14 or later) with live VM view, AI Agents settings, activity feed, agent
  connections, passwords, snapshots, diagnostics, and an optional menu-bar item.
- **CLI**: `serve`, `status`, `agent`, `password`, `log`, `tool`, `screenshot`, `run`, `connect`, `daemon`,
  `doctor`. `run VM [--admin] [--timeout S] [--json] -- COMMAND` takes everything after the first `--` as the
  command, verbatim (a later `--`, as in `git checkout -- file`, is part of it); an unknown option before it is a
  usage error (exit 2).
- **Diagnostics**: `vm_doctor` and `parallels-pro-mcp doctor` include a `Parallels SDK` check that loads the SDK
  in a throwaway worker process.
- One-click agent setup for Claude Code, Claude Desktop, Codex, Gemini CLI, Antigravity, Cursor, VS Code,
  Windsurf, Cline, Grok, Zed, Kiro, OpenCode, Copilot CLI and Devin, on the Mac or inside a guest. On the Mac,
  `connect` honours the agents' own location overrides (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, …). Inside a guest
  (the app's "Set up in VM", `POST /api/vms/{uuid}/inside/setup`), setup never runs the agent's CLI on Windows
  (it would run as SYSTEM and configure SYSTEM's profile) and edits the user's config file instead; on Linux
  and macOS, after the agent's CLI succeeds the config file is set to mode 600 too. It never overwrites a config
  it could not read (a missing file is fine; an unreadable or non-UTF-8 one is an error and the file is left
  untouched; configs up to 16 MB are read in chunks), and plan warnings (for example that Kiro may reject a
  plain-HTTP URL) are included in its message.
- `scripts/install.sh`, `scripts/uninstall.sh`, `scripts/build-macos-app.sh`, `scripts/integration_test.py`
  (about 30 of the 56 tools on a real VM; `--server-python PATH` runs the server on another interpreter, e.g. a
  venv with a newer MCP SDK), `scripts/e2e-claude.sh`.

### Changed
- `vm_exec` with an explicit `user` needs "Allow administrator commands" (switching accounts goes through
  root). On Windows guests, where Parallels runs every command as SYSTEM, commands, files and the clipboard
  count as administrator actions too, and so does typing by paste (`vm_type` with `method="paste"`, also when
  `auto` pastes, and `vm_act` type steps), which goes through the guest clipboard.
- Commands in Linux and macOS guests never fall back to root: when nobody is signed in they run as the guest's
  regular account and say so in `note` (0.3.0 fell back to root on Linux), and when no account can be found
  they fail.
- `vm_screenshot` now returns the image itself (still saves to `output_path` when given).
- `snapshot_create` no longer needs `confirm=true` (it is not destructive).
- Debug logging is off by default (`PARALLELS_MCP_DEBUG=1` turns it on), as the README always said.
- Requires `mcp` 2.0 to 2.3 (`mcp>=2.0,<2.4`): the unit suite and the live harness pass on 2.0.x (the locked
  version) and 2.3.0.
- Failures the server anticipates (a switch that is off, a VM that is not running, bad arguments, a timeout)
  are raised as `ToolError`, so agents get the readable message on any MCP SDK version (2.3 and later show only
  `Error executing tool <name>` for anything else).
- `smithery.yaml` runs this fork's installed CLI (`parallels-pro-mcp`) instead of `uvx parallels-pro-mcp-server`,
  which would fetch upstream's package (this fork is not published to PyPI). The unused
  `PARALLELS_ARTIFACT_DIR` / `artifactDir` setting is removed.
- The wheel ships `CHANGELOG.md` inside the package, so `vm_changelog` works without a checkout. The app's
  version comes from `parallels_mcp/__init__.py`, its copyright line names Jarod Wong and Alex Chadwick, and
  `pyproject.toml` lists both as authors.
- The fork lives at https://github.com/AlexmChadwick/vmbridge (README, `pyproject.toml` URLs, the
  download User-Agent). It was built by Alex Chadwick with Claude (Anthropic) in Claude Code.

### Fixed
- **Guest argv injection**: Parallels joins `prlctl exec` arguments with spaces and runs them with `bash -c`, so
  `vm_exec(["echo", "$(…)"])` used to execute the substitution. Arguments are now shell-quoted.
- Linux/macOS commands used `--current-user`, which means the Mac's credentials and failed for most guests;
  they now run as the guest's signed-in user.
- Intermittent `PrlJob_GetResult/GetRetCode: Invalid argument` exec failures are retried (verified pre-execution).
- Key codes: Windows/Command key, Delete, right Ctrl/Alt were wrong; full PRL_KEY table and aliases.
- macOS guests were treated as Windows.
- `PARALLELS_DEFAULT_VM` was documented but never used: `vm` is now optional on every tool that takes it, and the
  default (or an inside agent's own VM) applies when it is left out.
- Copying a directory from the guest nested it one level too deep.
- `snapshot_list` crashed on VMs without snapshots.
- Extracted files kept the Mac's uid/gid when copied as root.
- A graceful `vm_stop` that outlasted Parallels' wait (GNOME answers the power button with a 60 s countdown) was
  reported as a failure although the guest went on to shut down; it now checks the VM's state and says what to do
  if it is still running.
- `vm_wait_ready` gave up while the guest was still booting (the "who is signed in" lookup failed before Parallels
  Tools answered); it now keeps waiting until `timeout_s`.
- After `vm_stop`/`vm_restart` or a snapshot revert, the remembered pointer position, held buttons and screenshot
  grid of that VM are forgotten instead of being applied to the restarted guest.
- Read-only calls that need the files or exec permission (`vm_read_file`, `vm_list_dir`, `vm_copy_from_guest`,
  `vm_send_to_mac`, reading the clipboard, `vm_job_status`, `vm_job_list`, `vm_wait_ready`, `vm_doctor`) no longer
  take the auto-checkpoint snapshot; it is taken before the first change.
- Refusals that happen before a VM is resolved are filed under the VM they were about (an inside agent's under
  its own VM), so they show in the app's per-VM activity.

---

## [0.3.0] - 2026-09-25

### Added
- **`vm_doctor` MCP Tool**: Registered diagnostic health check returning structured `DoctorReport` and `DoctorCheck` objects inspecting the macOS host, VM registrations, and guest operating system environment.
- **`vm_optimize_windows` MCP Tool**: Automated optimization for Windows VMs, configuring Windows Defender real-time scanning exclusions (preventing `EPERM` / `EBUSY` / `STATUS_SHARING_VIOLATION` file locks) and setting PowerShell `ExecutionPolicy Bypass`.
- **`parallels://changelog` MCP Resource**: Exposes the changelog directly to connected LLM agents (Claude Desktop, Cursor, Antigravity) over MCP stdio.
- **CLI `changelog` Subcommand**: Added `parallels-pro-mcp changelog` to view release notes directly from the terminal.
- **Dynamic Guest OS Detection**: Added `VmService.is_windows(vm)` using name heuristics, cached inventory, and `prlctl status --json` OS strings.
- **`PARALLELS_MCP_DEBUG` Stderr Logging**: Detailed command execution and millisecond timing logs (`Executing: ...`, `Finished in 0.320s`) streamed safely to `stderr` without interfering with JSON-RPC stdio.

### Changed
- **Multi-OS Shared Paths**: Enhanced `to_guest_path` to support both Windows UNC paths (`\\Mac\Home\...`) and Linux mount paths (`/media/psf/Home/...`) based on target guest OS.
- **Pre-flight Architecture**: Refactored `doctor.py` from CLI-only stdout prints into modular `check_host()` and `check_guest()` functions returning structured Pydantic models.

### Fixed
- **Windows `prlctl exec` Invalid Argument**: Fixed command failures on Windows VMs caused by Parallels rejecting `--current-user` with `PrlJob_GetRetCode: Invalid argument` (return code 1). Windows commands now run reliably under `NT AUTHORITY\SYSTEM`.
- **Transient Dispatch Retries**: Added automatic retry resilience in `GuestService.execute` for intermittent Parallels communication glitches (`failed to connect to parallels tools`, `the virtual machine is not ready`, `prl_err_disp_connection_lost`, `server is busy`, return code 45/137).
- **Linux Headless Session Fallback**: Added automatic fallback to `--user root` on Linux guests when `--current-user` fails because no interactive graphical desktop session is logged in.

---

## [0.2.0] - 2026-09-24

### Added
- **File Transfer Tools**: Added `vm_copy_to_guest` and `vm_copy_from_guest` using tar-over-prlctl-exec streams.
- **Shared Folder Tools**: Added `vm_share_folder` and `vm_unshare_folder` managing Parallels host-guest folder mounts.
- **Advanced VM Management**: Added `vm_clone`, `vm_delete`, `vm_set_headless`, and `vm_set_network_condition`.
- **Snapshot Deletion**: Added `snapshot_delete` for pruning saved states.
- **Input Simulation**: Added `vm_send_keys` simulating keystrokes via `prlctl send-key-event`.
- **CLI `--version` Flag**: Added `--version` / `-V` CLI flag printing package version.
- **Smithery Registry Support**: Added `smithery.yaml` configuration for automated MCP registry discovery.
- **Automated PyPI Publishing**: Added GitHub Actions workflow using OpenID Connect (OIDC) Trusted Publishing.

---

## [0.1.0] - 2026-08-15

### Added
- Initial release of Parallels Pro MCP Server.
- Read-only VM inspection (`vm_list`, `vm_status`).
- Power lifecycle management (`vm_start`, `vm_stop`, `vm_suspend`, `vm_wait_ready`).
- Command execution (`vm_exec`).
- Screen capture (`vm_screenshot`).
- Snapshot management (`snapshot_list`, `snapshot_create`, `snapshot_revert`).
- Pre-flight diagnostic CLI command (`parallels-pro-mcp doctor`).
