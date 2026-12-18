import Foundation

/// Built-in sample data for `--mock` and `--render-snapshots`: three VMs, a morning's worth
/// of agent activity, the agents on a typical developer Mac.
enum MockFixtures {
    static let windowsID = "5d4c3b2a-1f0e-4d9c-8b7a-6f5e4d3c2b1a"
    static let ubuntuID = "a1f3c2d4-7b8e-4c5d-9e0f-1a2b3c4d5e6f"
    static let macID = "c9e8d7f6-5a4b-4c3d-8e2f-0a1b2c3d4e5f"

    static let claudeSession = "a1b2c3d4"
    static let codexSession = "c0dexa11"
    static let cursorSession = "cur50r01"
    static let geminiSession = "9e3171c1"
    static let userSession = "app00001"
    static let cliSession = "c11e0001"

    static let insideToken = "pmcp_MOCK-not-a-real-token-MOCK-not-a-real-token"
    static let hostToken = "pmcph_MOCK-not-a-real-token-MOCK-not-a-real-token"

    static let daemonInfo = DaemonInfo(
        pid: 4242,
        port: 7865,
        startedAt: APIDates.string(from: Date().addingTimeInterval(-3 * 3600)),
        version: "1.1.0",
        controlToken: "pmcpc_mock",
        hostToken: hostToken,
        mcpURLs: ["http://127.0.0.1:7865/mcp", "http://10.211.55.2:7865/mcp"]
    )

    struct VMRecord {
        var entry: VmEntry
        /// Per-VM pause as stored; the API reports `paused || agents_paused`.
        var rawPaused: Bool
        var token: String?
        var password: String?
    }

    static func vms() -> [VMRecord] {
        [
            VMRecord(
                entry: VmEntry(
                    uuid: windowsID, name: "Windows 11", state: "running", os: "win-11", osFamily: "windows",
                    ip: "10.211.55.3", tools: "installed",
                    agent: VmAgent(agentControl: true, paused: false, adminExec: true, insideAgent: false,
                                   insideSelfManage: false, autoCheckpoint: true, signinUser: "alex", hasPassword: true),
                    lastActivity: nil
                ),
                rawPaused: false, token: nil, password: "••••"
            ),
            VMRecord(
                entry: VmEntry(
                    uuid: ubuntuID, name: "Ubuntu 24.04", state: "running", os: "ubuntu", osFamily: "linux",
                    ip: "10.211.55.5", tools: "installed",
                    agent: VmAgent(agentControl: true, paused: false, adminExec: true, insideAgent: true,
                                   insideSelfManage: true, autoCheckpoint: false, signinUser: nil, hasPassword: false),
                    lastActivity: nil
                ),
                rawPaused: false, token: insideToken, password: nil
            ),
            VMRecord(
                entry: VmEntry(
                    uuid: macID, name: "macOS Sequoia", state: "stopped", os: "macosx", osFamily: "macos",
                    ip: nil, tools: "installed",
                    agent: VmAgent(agentControl: false, paused: false, adminExec: false, insideAgent: false,
                                   insideSelfManage: false, autoCheckpoint: false, signinUser: nil, hasPassword: false),
                    lastActivity: nil
                ),
                rawPaused: false, token: nil, password: nil
            ),
        ]
    }

    static func event(
        _ secondsAgo: TimeInterval, now: Date, source: String, client: String?, session: String,
        vm: String?, vmName: String?, action: String, summary: String, ok: Bool = true,
        error: String? = nil, durationMs: Int? = nil
    ) -> ActivityEvent {
        ActivityEvent(
            ts: APIDates.string(from: now.addingTimeInterval(-secondsAgo)),
            session: session, pid: source == "user" ? 4242 : 51_000 + abs(session.hashValue % 900),
            source: source, client: client, vm: vm, vmName: vmName, action: action, summary: summary,
            ok: ok, error: error, durationMs: durationMs
        )
    }

    static func history(now: Date) -> [ActivityEvent] {
        let inside = "inside:\(ubuntuID)"
        return [
            event(2460, now: now, source: "user", client: nil, session: userSession, vm: ubuntuID, vmName: "Ubuntu 24.04",
                  action: "vm_start", summary: "Started “Ubuntu 24.04”", durationMs: 4200),
            event(2280, now: now, source: "cli", client: nil, session: cliSession, vm: windowsID, vmName: "Windows 11",
                  action: "snapshot_list", summary: "Listed 3 snapshots", durationMs: 380),
            event(1500, now: now, source: inside, client: "codex", session: codexSession, vm: ubuntuID, vmName: "Ubuntu 24.04",
                  action: "vm_exec", summary: "Ran apt list --upgradable (exit 0)", durationMs: 2100),
            event(1440, now: now, source: inside, client: "codex", session: codexSession, vm: ubuntuID, vmName: "Ubuntu 24.04",
                  action: "vm_read_file", summary: "Read /etc/nginx/nginx.conf (2.1 KB)", durationMs: 140),
            event(1380, now: now, source: inside, client: "codex", session: codexSession, vm: ubuntuID, vmName: "Ubuntu 24.04",
                  action: "vm_write_file", summary: "Wrote /etc/nginx/sites-available/app (840 B)", durationMs: 95),
            event(1320, now: now, source: inside, client: "codex", session: codexSession, vm: ubuntuID, vmName: "Ubuntu 24.04",
                  action: "vm_exec", summary: "Ran sudo systemctl reload nginx (exit 0)", durationMs: 860),
            event(600, now: now, source: "mac", client: "cursor", session: cursorSession, vm: macID, vmName: "macOS Sequoia",
                  action: "vm_start", summary: "Tried to start “macOS Sequoia”", ok: false,
                  error: "Agent control is turned off for 'macOS Sequoia'. Ask the user to allow it in VMBridge › VM › AI Agents, or to run: vmbridge agent set \(macID) --control on",
                  durationMs: 12),
            event(300, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "snapshot_create", summary: "Took snapshot “Before Claude Code session” (automatic)", durationMs: 5400),
            event(240, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_screenshot", summary: "Took a screenshot (1280×800)", durationMs: 310),
            event(200, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_click", summary: "Clicked at (640, 412)", durationMs: 85),
            event(180, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_type_text", summary: "Typed 24 characters", durationMs: 420),
            event(150, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_exec", summary: "Ran npm test in C:\\src\\app (exit 1)", ok: false,
                  error: "Command exited with status 1: 2 of 48 tests failed (src/api.test.ts).", durationMs: 18_300),
            event(60, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_send_keys", summary: "Pressed Ctrl+S", durationMs: 60),
            event(4, now: now, source: "mac", client: "claude-code", session: claudeSession, vm: windowsID, vmName: "Windows 11",
                  action: "vm_screenshot", summary: "Took a screenshot (1280×800)", durationMs: 290),
        ]
    }

    /// What the simulated Claude Code session on Windows keeps doing in `--mock`.
    static let liveCycle: [(action: String, summary: String, durationMs: Int)] = [
        ("vm_screenshot", "Took a screenshot (1280×800)", 300),
        ("vm_click", "Clicked “Run tests” at (212, 96)", 80),
        ("vm_wait", "Waited for the window to settle", 1200),
        ("vm_screenshot", "Took a screenshot (1280×800)", 290),
        ("vm_type_text", "Typed 31 characters", 450),
        ("vm_send_keys", "Pressed Enter", 50),
        ("vm_exec", "Ran git status --short (exit 0)", 640),
        ("vm_ocr", "Read the text on screen (42 lines)", 900),
    ]

    static func snapshots(now: Date) -> [String: [VMSnapshot]] {
        func date(_ secondsAgo: TimeInterval) -> String {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
            return formatter.string(from: now.addingTimeInterval(-secondsAgo))
        }
        return [
            windowsID: [
                VMSnapshot(id: "6b1f2e3d-0000-4000-8000-00000000000a", name: "Clean install", date: date(30 * 86_400), current: false, parentID: nil),
                VMSnapshot(id: "6b1f2e3d-0000-4000-8000-00000000000b", name: "Visual Studio 2022 installed", date: date(12 * 86_400), current: false, parentID: "6b1f2e3d-0000-4000-8000-00000000000a"),
                VMSnapshot(id: "6b1f2e3d-0000-4000-8000-00000000000c", name: "Before Claude Code session", date: date(300), current: true, parentID: "6b1f2e3d-0000-4000-8000-00000000000b"),
            ],
            ubuntuID: [
                VMSnapshot(id: "7c2a3b4c-0000-4000-8000-00000000000a", name: "Fresh 24.04", date: date(60 * 86_400), current: false, parentID: nil),
                VMSnapshot(id: "7c2a3b4c-0000-4000-8000-00000000000b", name: "nginx configured", date: date(2 * 86_400), current: true, parentID: "7c2a3b4c-0000-4000-8000-00000000000a"),
            ],
            macID: [],
        ]
    }

    static let agents: [AgentInfo] = [
        AgentInfo(id: "claude-code", name: "Claude Code", detected: true, configured: true, supportsInside: true, notes: "~/.claude.json"),
        AgentInfo(id: "claude-desktop", name: "Claude Desktop", detected: true, configured: false, supportsInside: false, notes: nil),
        AgentInfo(id: "codex", name: "Codex", detected: true, configured: true, supportsInside: true, notes: "~/.codex/config.toml"),
        AgentInfo(id: "gemini", name: "Gemini CLI", detected: true, configured: false, supportsInside: true, notes: nil),
        AgentInfo(id: "cursor", name: "Cursor", detected: true, configured: false, supportsInside: true, notes: nil),
        AgentInfo(id: "vscode", name: "VS Code", detected: false, configured: false, supportsInside: true, notes: nil),
        AgentInfo(id: "windsurf", name: "Windsurf", detected: false, configured: false, supportsInside: false, notes: nil),
        AgentInfo(id: "cline", name: "Cline", detected: false, configured: false, supportsInside: false, notes: "VS Code extension"),
        AgentInfo(id: "antigravity", name: "Antigravity", detected: true, configured: false, supportsInside: false, notes: nil),
    ]

    static func insideInfo(token: String) -> InsideInfo {
        let url = "http://10.211.55.2:7865/mcp"
        return InsideInfo(
            enabled: true,
            token: token,
            urls: [url],
            snippets: [
                "claude-code": "claude mcp add --transport http vmbridge \(url) --header \"Authorization: Bearer \(token)\"",
                "codex": "[mcp_servers.vmbridge]\nurl = \"\(url)\"\nhttp_headers = { Authorization = \"Bearer \(token)\" }",
                "gemini": "{\n  \"mcpServers\": {\n    \"vmbridge\": {\n      \"httpUrl\": \"\(url)\",\n      \"headers\": { \"Authorization\": \"Bearer \(token)\" }\n    }\n  }\n}",
                "json": "{\n  \"mcpServers\": {\n    \"vmbridge\": {\n      \"type\": \"http\",\n      \"url\": \"\(url)\",\n      \"headers\": { \"Authorization\": \"Bearer \(token)\" }\n    }\n  }\n}",
            ]
        )
    }

    static func doctor(vmName: String?) -> DoctorReport {
        var guest: [DoctorCheck] = []
        if let vmName {
            guest = [
                DoctorCheck(name: "Parallels Tools", status: "ok", detail: "Installed and responding in “\(vmName)”"),
                DoctorCheck(name: "Run commands", status: "ok", detail: "prlctl exec answered in 140 ms"),
                DoctorCheck(name: "Screen capture", status: "ok", detail: "1280×800, 41 KB JPEG"),
                DoctorCheck(name: "Shared network", status: "ok", detail: "Guest reaches 10.211.55.2:7865"),
            ]
        }
        return DoctorReport(
            allOK: false,
            hostChecks: [
                DoctorCheck(name: "Parallels Desktop", status: "ok", detail: "26.1.1 (57300), Pro Edition"),
                DoctorCheck(name: "prlctl", status: "ok", detail: "/usr/local/bin/prlctl"),
                DoctorCheck(name: "Virtualization SDK", status: "ok", detail: "prlsdkapi loaded"),
                DoctorCheck(name: "Daemon", status: "ok", detail: "Listening on 127.0.0.1:7865 and 10.211.55.2:7865"),
                DoctorCheck(name: "Sign-in passwords", status: "ok", detail: "1 sign-in password stored"),
                DoctorCheck(name: "Bridged VMs", status: "warn", detail: "VMs on Bridged networking can’t reach 10.211.55.2. Use Shared networking for an agent inside the VM."),
            ],
            guestChecks: guest
        )
    }
}
