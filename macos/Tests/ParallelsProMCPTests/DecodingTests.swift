import Foundation
import Testing
@testable import ParallelsProMCP

/// Decoding against docs/CONTROL_API.md and the shapes the running daemon actually sends.
@Suite("Decoding")
struct DecodingTests {
    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSONDecoder().decode(T.self, from: Data(json.utf8))
    }

    @Test("GET /api/status as the daemon sends it")
    func status() throws {
        let status = try decode(StatusResponse.self, Fixtures.status)
        #expect(status.version == "0.3.0")
        #expect(status.daemon?.pid == 6239)
        #expect(status.daemon?.port == 7865)
        #expect(status.daemon?.mcpUrls.count == 3)
        #expect(status.parallels?.version == "Desktop 27.0.1-58670")
        #expect(status.parallels?.edition == "pro")
        #expect(status.parallels?.sdk == true)
        #expect(status.parallels?.sdkError == nil)
        #expect(status.policy == Policy())
        #expect(status.vms.count == 3)

        let ubuntu = try #require(status.vms.first)
        #expect(ubuntu.uuid == "979cb31a-9bc9-4b4a-8809-5da3dce6ed73")
        #expect(ubuntu.name == "PMCP Test Ubuntu")
        #expect(ubuntu.powerState == .running)
        #expect(ubuntu.os == "ubuntu")
        #expect(ubuntu.osFamily == "linux")
        #expect(ubuntu.osDisplayName == "Ubuntu")
        #expect(ubuntu.ip == "10.211.55.28")
        #expect(ubuntu.tools == "installed")
        #expect(ubuntu.agent.insideAgent)
        #expect(!ubuntu.agent.insideSelfManage)
        #expect(ubuntu.agent.signinUser == nil)
        let last = try #require(ubuntu.lastActivity)
        #expect(last.action == "vm_key")
        #expect(last.client == nil)
        #expect(last.durationMs == 307)
        #expect(last.date != nil)

        let suspended = status.vms[1]
        #expect(suspended.powerState == .suspended)
        #expect(suspended.ip == nil)
        #expect(suspended.tools == "not_installed")
        #expect(suspended.lastActivity == nil)
    }

    @Test("Policy: documented defaults, and leniency")
    func policy() throws {
        let documented = try decode(Policy.self, """
        {"manage_all_vms": true, "agents_paused": true, "default_agent_control": false, "show_menu_bar": false,
         "notify_on_agent_start": false, "screenshot_max_width": 1920, "screenshot_max_height": 1080, "daemon_port": 7866}
        """)
        #expect(documented == Policy(manageAllVMs: true, agentsPaused: true, defaultAgentControl: false, showMenuBar: false,
                                     notifyOnAgentStart: false, screenshotMaxWidth: 1920, screenshotMaxHeight: 1080, daemonPort: 7866))
        // Missing keys fall back to the documented defaults; extra keys are ignored; drift is tolerated.
        let sparse = try decode(Policy.self, #"{"agents_paused": 1, "screenshot_max_width": "1440", "version": 1, "vms": {}}"#)
        #expect(sparse.agentsPaused)
        #expect(sparse.screenshotMaxWidth == 1440)
        #expect(sparse.showMenuBar)
        #expect(sparse.daemonPort == 7865)
    }

    @Test("A malformed VM doesn't sink the status")
    func lossyVMs() throws {
        let status = try decode(StatusResponse.self, """
        {"policy": {}, "vms": [
          {"name": "no uuid"},
          {"uuid": "{ABC}", "name": "Braces", "state": "Starting", "agent": null, "ip": "-"},
          42
        ]}
        """)
        #expect(status.vms.count == 1)
        let vm = try #require(status.vms.first)
        #expect(vm.key == "abc")
        #expect(vm.state == "starting")
        #expect(vm.powerState == .transitioning("starting"))
        #expect(vm.ip == nil)
        #expect(vm.agent == VmAgent())
        #expect(vm.osFamily == "other")
        #expect(vm.tools == "unknown")
    }

    @Test("GET /api/activity")
    func activity() throws {
        let response = try decode(ActivityResponse.self, Fixtures.activity)
        #expect(response.events.count == 3)
        let first = response.events[0]
        #expect(first.source == "mac")
        #expect(first.client == "mcp")
        #expect(first.vmName == "PMCP Test Ubuntu")
        #expect(first.ok)
        #expect(first.isAgent)
        let failed = response.events[1]
        #expect(!failed.ok)
        #expect(failed.error == "Command exited with status 1")
        #expect(failed.isInsideVM)
        #expect(failed.isAgent)
        let user = response.events[2]
        #expect(!user.isAgent)
        #expect(user.clientName(agents: []) == nil) // the app logs your actions with client "app"
        #expect(user.actorName(agents: []) == "You")
        #expect(user.vm == nil)
    }

    @Test("Snapshots, inside, password, agents, doctor, results")
    func smallerPayloads() throws {
        let snapshots = try decode(LossyArray<VMSnapshot>.self, """
        [{"id": "6b1f", "name": "Clean", "date": "2026-10-01 09:15:00", "state": "poweroff", "current": false, "parent_id": null},
         {"id": "7c2a", "name": "Now", "date": "2026-10-11T21:40:00.000Z", "current": true, "parent_id": "6b1f"},
         {"name": "no id"}]
        """).elements
        #expect(snapshots.map(\.id) == ["6b1f", "7c2a"])
        #expect(snapshots[0].parsedDate != nil)
        #expect(snapshots[1].current)
        #expect(snapshots[1].parentID == "6b1f")

        let inside = try decode(InsideInfo.self, """
        {"enabled": true, "token": "pmcp_x", "urls": ["http://10.211.55.2:7865/mcp", "http://10.37.129.2:7865/mcp"],
         "snippets": {"claude-code": "claude mcp add …", "json": "{}", "cursor": "{…}", "weird": {"nested": true}}}
        """)
        #expect(inside.enabled)
        #expect(inside.token == "pmcp_x")
        #expect(inside.urls.count == 2)
        #expect(Set(inside.snippets.keys) == ["claude-code", "json", "cursor"])
        let disabled = try decode(InsideInfo.self, #"{"enabled": false, "token": null, "urls": [], "snippets": {}}"#)
        #expect(disabled.token == nil && !disabled.enabled)

        #expect(try decode(PasswordInfo.self, #"{"user": null, "has_password": false}"#) == PasswordInfo(user: nil, hasPassword: false))
        #expect(try decode(PasswordInfo.self, #"{"user": "alex", "has_password": true}"#) == PasswordInfo(user: "alex", hasPassword: true))

        let agents = try decode(LossyArray<AgentInfo>.self, """
        [{"id": "claude-code", "name": "Claude Code", "detected": true, "configured": false, "supports_inside": true,
          "notes": "Restart running Claude Code sessions (or run /mcp) to load it.", "cli": "/usr/local/bin/claude",
          "config_path": "/Users/me/.claude.json"},
         {"id": "zed", "name": "Zed", "detected": false, "configured": false, "notes": null}]
        """).elements
        #expect(agents.count == 2)
        #expect(agents[0].supportsInside)
        #expect(agents[0].configPath == "/Users/me/.claude.json")
        #expect(agents[1].notes == nil)
        #expect(!agents[1].supportsInside)

        let doctor = try decode(DoctorReport.self, """
        {"all_ok": true, "host_checks": [{"name": "Host OS", "status": "PASS", "detail": "macOS 27.0 (arm64)"},
                                          {"name": "Bridged", "status": "WARN", "detail": null}], "guest_checks": []}
        """)
        #expect(doctor.allOK)
        #expect(doctor.hostChecks.map { DoctorStatus($0.status) } == [.ok, .warning])
        // all_ok missing: derived from the checks.
        let derived = try decode(DoctorReport.self, #"{"host_checks": [{"name": "x", "status": "fail"}]}"#)
        #expect(!derived.allOK)

        #expect(try decode(ActionResult.self, #"{"ok": true, "message": "Started", "snapshot_id": "x"}"#) == ActionResult(ok: true, message: "Started"))
        let setup = try decode(SetupResult.self, #"{"ok": false, "message": "Not installed", "log": ["line 1", "line 2"]}"#)
        #expect(setup == SetupResult(ok: false, message: "Not installed", log: "line 1\nline 2"))
        #expect(try decode(APIErrorBody.self, #"{"error": "VM is stopped"}"#).error == "VM is stopped")
    }

    @Test("daemon.json and install.json")
    func stateFiles() throws {
        let info = try decode(DaemonInfo.self, """
        {"pid": 12345, "port": 7865, "started_at": "2026-10-11T21:40:00.000Z", "version": "1.0.0",
         "control_token": "pmcpc_abc", "host_token": "pmcph_def",
         "mcp_urls": ["http://127.0.0.1:7865/mcp", "http://10.211.55.2:7865/mcp"], "bound": ["127.0.0.1"]}
        """)
        #expect(info.pid == 12345)
        #expect(info.controlToken == "pmcpc_abc")
        #expect(info.hostToken == "pmcph_def")
        #expect(info.mcpURLs.count == 2)
        #expect(throws: (any Error).self) { try decode(DaemonInfo.self, #"{"pid": 1, "port": 7865}"#) }
        #expect(try decode(InstallInfo.self, #"{"cli": "/x/parallels-pro-mcp", "repo": "/src"}"#) == InstallInfo(cli: "/x/parallels-pro-mcp", repo: "/src"))
    }

    @Test("Patches send only the fields they set")
    func patches() throws {
        let policy = try JSONSerialization.jsonObject(with: JSONEncoder().encode(PolicyPatch(agentsPaused: true))) as? [String: Any]
        #expect(policy?.count == 1)
        #expect(policy?["agents_paused"] as? Bool == true)

        let size = try JSONSerialization.jsonObject(with: JSONEncoder().encode(PolicyPatch(screenshotMaxWidth: 1600, screenshotMaxHeight: 900))) as? [String: Any]
        #expect(size?["screenshot_max_width"] as? Int == 1600)
        #expect(size?["screenshot_max_height"] as? Int == 900)

        let agent = try JSONSerialization.jsonObject(with: JSONEncoder().encode(VmAgentPatch(insideSelfManage: false))) as? [String: Any]
        #expect(agent?.keys.sorted() == ["inside_self_manage"])
        #expect(agent?["inside_self_manage"] as? Bool == false)

        // Apply and revert touch only the patched fields.
        var original = VmAgent()
        original.adminExec = false
        let patch = VmAgentPatch(paused: true)
        let applied = patch.applied(to: original)
        #expect(applied.paused && !applied.adminExec)
        var drifted = applied
        drifted.autoCheckpoint = true // changed elsewhere meanwhile
        let reverted = patch.reverted(drifted, to: original)
        #expect(!reverted.paused && reverted.autoCheckpoint)
    }
}

enum Fixtures {
    /// The shape of the running daemon's GET /api/status (tokens never appear in it).
    static let status = """
    {
      "version": "0.3.0",
      "parallels": {"sdk": true, "sdk_error": null, "version": "Desktop 27.0.1-58670", "edition": "pro"},
      "policy": {"version": 1, "manage_all_vms": false, "agents_paused": false, "default_agent_control": true,
                 "show_menu_bar": true, "notify_on_agent_start": true, "daemon_port": 7865,
                 "screenshot_max_width": 1280, "screenshot_max_height": 800, "auto_checkpoint_keep": 3},
      "vms": [
        {"uuid": "979cb31a-9bc9-4b4a-8809-5da3dce6ed73", "name": "PMCP Test Ubuntu", "state": "running", "os": "ubuntu",
         "os_family": "linux", "ip": "10.211.55.28", "tools": "installed", "vm_type": "VM",
         "agent": {"agent_control": true, "paused": false, "admin_exec": true, "inside_agent": true,
                   "inside_self_manage": false, "auto_checkpoint": false, "manage_all_vms": false,
                   "signin_user": null, "has_password": false},
         "last_activity": {"ts": "2026-10-11T23:13:56.571Z", "session": "0448bdaf", "pid": 22001, "source": "mac",
                           "client": null, "vm": "979cb31a-9bc9-4b4a-8809-5da3dce6ed73", "vm_name": "PMCP Test Ubuntu",
                           "action": "vm_key", "summary": "keys ctrl+q", "ok": true, "duration_ms": 307}},
        {"uuid": "b4635293-b176-4688-a762-23997a78d276", "name": "Ubuntu-x86", "state": "suspended", "os": "ubuntu",
         "os_family": "linux", "ip": null, "tools": "not_installed", "vm_type": "VM",
         "agent": {"agent_control": true, "paused": false, "admin_exec": true, "inside_agent": false,
                   "inside_self_manage": false, "auto_checkpoint": false, "manage_all_vms": false,
                   "signin_user": null, "has_password": false},
         "last_activity": null},
        {"uuid": "3370a4ba-0eb9-4495-8653-ed06ec0855fb", "name": "macOS", "state": "stopped", "os": "macosx",
         "os_family": "macos", "ip": null, "tools": "not_installed", "vm_type": "VM",
         "agent": {"agent_control": true, "paused": false, "admin_exec": true, "inside_agent": false,
                   "inside_self_manage": false, "auto_checkpoint": false, "manage_all_vms": false,
                   "signin_user": null, "has_password": false},
         "last_activity": null}
      ],
      "daemon": {"pid": 6239, "port": 7865, "started_at": "2026-10-11T22:18:10Z",
                 "mcp_urls": ["http://127.0.0.1:7865/mcp", "http://10.211.55.2:7865/mcp", "http://10.37.129.2:7865/mcp"]}
    }
    """

    static let activity = """
    {"events": [
      {"ts": "2026-10-11T22:13:56.747Z", "session": "69607bdf", "pid": 3167, "source": "mac", "client": "mcp",
       "vm": "979cb31a-9bc9-4b4a-8809-5da3dce6ed73", "vm_name": "PMCP Test Ubuntu", "action": "vm_screenshot",
       "summary": "screenshot", "ok": true, "duration_ms": 45},
      {"ts": "2026-10-11T22:14:01.002Z", "session": "c0dexa11", "pid": 22001,
       "source": "inside:979cb31a-9bc9-4b4a-8809-5da3dce6ed73", "client": "in-guest-test",
       "vm": "979cb31a-9bc9-4b4a-8809-5da3dce6ed73", "vm_name": "PMCP Test Ubuntu", "action": "vm_exec",
       "summary": "Ran make test", "ok": false, "error": "Command exited with status 1", "duration_ms": 3021},
      {"ts": "2026-10-11T22:15:00.000Z", "session": "app00001", "pid": 6239, "source": "user", "client": "app",
       "vm": null, "vm_name": null, "action": "app", "summary": "Settings: agents_paused=True", "ok": true}
    ]}
    """
}
