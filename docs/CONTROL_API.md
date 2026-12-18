# Local control API (daemon ↔ native app)

The daemon (`vmbridge daemon run`) serves two things on one port
(default **7865**; `PARALLELS_MCP_PORT` overrides `daemon_port` in the policy file, `config.json`):

| Path    | Who                                   | Interfaces                                   | Auth                                  |
|---------|---------------------------------------|----------------------------------------------|---------------------------------------|
| `/mcp`  | AI agents (MCP streamable HTTP)       | `127.0.0.1` and the Mac's address on the Parallels Shared and Host-Only networks (normally `10.211.55.2` on Shared) | `Authorization: Bearer <token>`: a per-VM token (agent inside that VM; accepted on `127.0.0.1` and from that VM's own addresses only, from any other address it gets 403) or the host token (accepted on `127.0.0.1` only); anything else gets 401 |
| `/api`  | The native app (and scripts)          | **`127.0.0.1` only** (refused elsewhere with 403) | `Authorization: Bearer <control_token>` |

`GET /health` on any of those addresses answers `{"ok": true, "version": "<version>"}` without a token.

The daemon writes `~/Library/Application Support/VMBridge/daemon.json`
(`VMBRIDGE_HOME` or `PARALLELS_MCP_HOME` overrides this). On first launch an
older Application Support folder is moved there.
If that move fails, the older folder is still used.
The file is mode 0600 while the daemon runs and is removed when it exits cleanly. The tokens are new at every start:

```json
{
  "pid": 12345,
  "port": 7865,
  "started_at": "2026-10-11T21:40:00Z",
  "version": "1.1.0",
  "control_token": "pmcpc_<token>",
  "host_token": "pmcph_<token>",
  "mcp_urls": ["http://127.0.0.1:7865/mcp", "http://10.211.55.2:7865/mcp"],
  "bound": ["127.0.0.1", "10.211.55.2"]
}
```

A client is "connected" when that file exists, `pid` is alive, and
`GET /api/status` answers. Otherwise start the daemon with
`<cli> daemon run` (foreground child) or `<cli> daemon install` (LaunchAgent).
The CLI path is recorded by the installer in `install.json` in the same folder:
`{"cli": "/Users/me/.local/bin/parallels-pro-mcp", "repo": "/path/to/checkout", "version": "1.1.0"}`.

The API acts as the user: the changes it makes are logged with `source` `user` and `client` `app`, the agent
switches do not apply to it, and passwords are never returned.

All bodies are JSON (`Content-Type: application/json`) unless noted. `{uuid}` in a path is a VM's UUID; an
unambiguous VM name works too. Errors are `{"error": "message"}`: 400 for a bad body or value, 401/403 for
auth, 404 for an unknown VM, 409 when the request needs the user first (a VM name that matches several VMs,
an unreadable policy file), 500 otherwise. The agent endpoints (`connect`, `disconnect`, `inside/setup`)
answer a failed attempt with 500 and their usual `{ok: false, message}` body; an error raised on the way (for
example a config file that cannot be read or parsed) comes back as the plain `{"error": message}` instead.
Times are ISO-8601 UTC strings.

## Types

```text
Policy = {
  manage_all_vms: bool,          // "Let agents on this Mac manage all VMs" (default false)
  agents_paused: bool,           // global "Pause all agents" kill switch
  default_agent_control: bool,   // default for VMs never configured (true)
  show_menu_bar: bool,           // native app: show the menu-bar extra (true)
  notify_on_agent_start: bool,   // native app: notify when an agent starts on a VM (true)
  screenshot_max_width: int,     // 1280 (200-4096)
  screenshot_max_height: int,    // 800 (200-4096)
  daemon_port: int,              // 7865 (1024-65535; used at the next daemon start)
  auto_checkpoint_keep: int,     // 3: how many automatic checkpoints to keep (read-only here)
  version: int                   // 1 (read-only)
}

VmAgent = {
  agent_control: bool,           // "Allow agent control of this VM"
  paused: bool,                  // per-VM "take back control" (true also when agents_paused)
  admin_exec: bool,              // allow root/SYSTEM/administrator commands
  inside_agent: bool,            // "Agent Inside the VM" (issues a token)
  inside_self_manage: bool,      // inside agent may snapshot/revert/restart its own VM
  auto_checkpoint: bool,         // snapshot before an agent's first change in a session
  confirm_destructive: bool,     // ask before a force stop or snapshot revert (off by default)
  manage_all_vms: bool,          // the global switch, repeated here (read-only)
  signin_user: string|null,      // guest account whose password is stored for sign-in
  has_password: bool
}

VmEntry = {
  uuid: string, name: string,
  state: "running"|"stopped"|"suspended"|"paused"|"starting"|"stopping"|<other>,
  os: string|null,               // Parallels OS id, e.g. "ubuntu", "win-11", "macosx"
  os_family: "windows"|"macos"|"linux"|"other",
  ip: string|null,
  tools: "installed"|"not_installed"|"outdated"|"unknown",
  vm_type: string|null,          // Parallels' own type field
  agent: VmAgent,
  last_activity: Event|null
}

Event = {                         // one line of activity.jsonl
  ts: string, session: string, pid: int,
  source: "mac"|"inside:<uuid>"|"user",       // "user": the CLI or the app
  client: string|null,           // e.g. "claude-code", "codex"; "app" for the native app
  vm: string|null, vm_name: string|null,
  action: string,                // tool name, e.g. "vm_click"; also "policy", "permission", "password",
                                 // "app" and "auto_checkpoint"
  summary: string,               // human text: never typed text or passwords, but it can hold the
                                 // start of a command line
  ok: bool, error?: string, duration_ms?: int
                                 // a request the permission switches refused is logged too: ok false and
                                 // error says why. If it was turned down before it began, summary is
                                 // "refused", vm is null and vm_name is the VM as the agent named it (if it did)
}
```

## Endpoints

| Method & path | Body / query | Response |
|---|---|---|
| `GET /api/status` | none | `{version, daemon:{pid, port, started_at, mcp_urls}, parallels:{version, edition?, sdk:bool, sdk_error:string\|null, error?}, policy: Policy, vms: [VmEntry]}` (policy excludes per-VM entries) |
| `POST /api/policy` | any subset of `manage_all_vms`, `agents_paused`, `default_agent_control`, `show_menu_bar`, `notify_on_agent_start`, `screenshot_max_width`, `screenshot_max_height`, `daemon_port` (400 for other fields or out-of-range values) | `Policy` |
| `POST /api/vms/{uuid}/agent` | any subset of `agent_control`, `paused`, `admin_exec`, `inside_agent`, `inside_self_manage`, `auto_checkpoint`, `confirm_destructive` (turning `inside_agent` on issues the token) | `VmAgent` |
| `POST /api/vms/{uuid}/power` | `{"action": "start"\|"stop"\|"suspend"\|"resume"\|"restart"\|"pause"\|"kill"}` | `{ok, message}` |
| `GET /api/vms/{uuid}/screen` | `?max_width=960&format=jpeg\|png` (`max_width` is clamped to 160 to 3840; `format` defaults to `jpeg`) | image bytes (`image/jpeg` or `image/png`, `Cache-Control: no-store`); `409 {"error"}` if the VM is not running or the capture fails |
| `GET /api/vms/{uuid}/snapshots` | none | `[{id, name, date, state, current, parent_id}]` |
| `POST /api/vms/{uuid}/snapshots` | `{name, description?}` | `{ok, message, snapshot_id}` |
| `POST /api/vms/{uuid}/snapshots/{id}/revert` | none | `{ok, message}` (also leaves an agent note about the revert) |
| `DELETE /api/vms/{uuid}/snapshots/{id}` | none | `{ok, message}` |
| `GET /api/vms/{uuid}/inside` | none | `{enabled, token\|null, urls:[<url-list>], snippets:{"claude-code": cmd, "codex": text, "gemini": text, "cursor": text, "vscode": text, "json": text}}` (`snippets` is `{}` while the feature is off or no Parallels address is known). `urls` are the daemon's MCP URLs on the Parallels networks this VM is on (Shared and/or Host-Only; all of them when its addresses are unknown or not on a Parallels network), at the port the running daemon is on rather than the configured one; `snippets` use the first |
| `POST /api/vms/{uuid}/inside/rotate` | none | same as GET; 400 while "Agent inside the VM" is off |
| `POST /api/vms/{uuid}/inside/setup` | `{"agent": <agent id>}` | `{ok, message, log}`: writes that agent's MCP config inside the guest (500 and `ok: false` if that fails, e.g. while "Agent inside the VM" is off). On Windows guests it never runs the agent's CLI (it would run as SYSTEM and configure SYSTEM's profile) and edits the user's config file instead; on Linux and macOS it uses the CLI where installed and sets the config file to mode 600 after the CLI or its own edit. A config it could not read (unreadable, not UTF-8, over 16 MB; a missing file is fine) is never overwritten: the call fails with `{"error": "<message>"}`. `message` carries the agent's notes and warnings (for example that Kiro may reject a plain-HTTP URL) |
| `GET /api/vms/{uuid}/password` | none | `{user\|null, has_password}` |
| `POST /api/vms/{uuid}/password` | `{user, password}` | `{user, has_password: true}` (stored in a private file, never returned) |
| `DELETE /api/vms/{uuid}/password` | none | `{user: null, has_password: false}` |
| `GET /api/activity` | `?limit=200&vm=<uuid>&after=<ts>` (`limit` up to 2000) | `{events: [Event]}` oldest first; `after` is inclusive (events can share a millisecond), so de-duplicate |
| `GET /api/agents` | none | `[{id, name, detected, configured, supports_inside, notes, cli, config_path}]` (agents on this Mac; `cli` is the agent's command or `null`, `config_path` the file `connect` edits, wherever the agent keeps it: its own location overrides such as `CLAUDE_CONFIG_DIR` or `CODEX_HOME` are honoured) |
| `POST /api/agents/{id}/connect` | `{}` | `{ok, message, detail}`: adds this server to that agent on the Mac |
| `POST /api/agents/{id}/disconnect` | `{}` | `{ok, message, detail}` |
| `GET /api/doctor` | `?vm=<uuid>` | `{all_ok, host_checks:[{name,status,detail}], guest_checks:[<check>]}` with `status` `PASS`, `WARN` or `FAIL` |

Agent ids (`{id}` above, and `agent` in `inside/setup`): `claude-code`, `claude-desktop`, `codex`, `gemini`,
`antigravity`, `cursor`, `vscode`, `windsurf`, `cline`, `grok`, `devin`, `opencode`, `kiro`, `zed`, `copilot`.
All of them can be set up inside a VM (`supports_inside`).

The app should poll `GET /api/status` every ~3 s while a window is visible
(every ~15 s otherwise) and `GET /api/activity?after=<last ts>` every ~2 s for
the live feed, menu-bar activity indicator and notifications.
