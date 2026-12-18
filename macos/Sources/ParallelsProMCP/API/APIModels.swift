import Foundation

// Types of the daemon's local control API (docs/CONTROL_API.md).
// Every type decodes leniently: unknown keys are ignored, missing keys fall back to
// the documented defaults, and one malformed array element never sinks the response.

// MARK: - Policy

struct Policy: Equatable, Sendable {
    var manageAllVMs = false
    var agentsPaused = false
    var defaultAgentControl = true
    var showMenuBar = true
    var notifyOnAgentStart = true
    var screenshotMaxWidth = 1280
    var screenshotMaxHeight = 800
    var daemonPort = 7865
}

extension Policy: Codable {
    enum CodingKeys: String, CodingKey {
        case manageAllVMs = "manage_all_vms"
        case agentsPaused = "agents_paused"
        case defaultAgentControl = "default_agent_control"
        case showMenuBar = "show_menu_bar"
        case notifyOnAgentStart = "notify_on_agent_start"
        case screenshotMaxWidth = "screenshot_max_width"
        case screenshotMaxHeight = "screenshot_max_height"
        case daemonPort = "daemon_port"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let d = Policy()
        manageAllVMs = c.lenientBool(.manageAllVMs, default: d.manageAllVMs)
        agentsPaused = c.lenientBool(.agentsPaused, default: d.agentsPaused)
        defaultAgentControl = c.lenientBool(.defaultAgentControl, default: d.defaultAgentControl)
        showMenuBar = c.lenientBool(.showMenuBar, default: d.showMenuBar)
        notifyOnAgentStart = c.lenientBool(.notifyOnAgentStart, default: d.notifyOnAgentStart)
        screenshotMaxWidth = c.lenientInt(.screenshotMaxWidth) ?? d.screenshotMaxWidth
        screenshotMaxHeight = c.lenientInt(.screenshotMaxHeight) ?? d.screenshotMaxHeight
        daemonPort = c.lenientInt(.daemonPort) ?? d.daemonPort
    }
}

/// Body of `POST /api/policy`: any subset of `Policy`. Nil fields are not sent.
struct PolicyPatch: Encodable, Equatable, Sendable {
    var manageAllVMs: Bool?
    var agentsPaused: Bool?
    var defaultAgentControl: Bool?
    var showMenuBar: Bool?
    var notifyOnAgentStart: Bool?
    var screenshotMaxWidth: Int?
    var screenshotMaxHeight: Int?
    var daemonPort: Int?

    typealias CodingKeys = Policy.CodingKeys

    func encode(to encoder: any Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encodeIfPresent(manageAllVMs, forKey: .manageAllVMs)
        try c.encodeIfPresent(agentsPaused, forKey: .agentsPaused)
        try c.encodeIfPresent(defaultAgentControl, forKey: .defaultAgentControl)
        try c.encodeIfPresent(showMenuBar, forKey: .showMenuBar)
        try c.encodeIfPresent(notifyOnAgentStart, forKey: .notifyOnAgentStart)
        try c.encodeIfPresent(screenshotMaxWidth, forKey: .screenshotMaxWidth)
        try c.encodeIfPresent(screenshotMaxHeight, forKey: .screenshotMaxHeight)
        try c.encodeIfPresent(daemonPort, forKey: .daemonPort)
    }

    func applied(to policy: Policy) -> Policy {
        var p = policy
        if let manageAllVMs { p.manageAllVMs = manageAllVMs }
        if let agentsPaused { p.agentsPaused = agentsPaused }
        if let defaultAgentControl { p.defaultAgentControl = defaultAgentControl }
        if let showMenuBar { p.showMenuBar = showMenuBar }
        if let notifyOnAgentStart { p.notifyOnAgentStart = notifyOnAgentStart }
        if let screenshotMaxWidth { p.screenshotMaxWidth = screenshotMaxWidth }
        if let screenshotMaxHeight { p.screenshotMaxHeight = screenshotMaxHeight }
        if let daemonPort { p.daemonPort = daemonPort }
        return p
    }

    /// `policy` with the fields this patch touches put back to their values in `original`.
    func reverted(_ policy: Policy, to original: Policy) -> Policy {
        var p = policy
        if manageAllVMs != nil { p.manageAllVMs = original.manageAllVMs }
        if agentsPaused != nil { p.agentsPaused = original.agentsPaused }
        if defaultAgentControl != nil { p.defaultAgentControl = original.defaultAgentControl }
        if showMenuBar != nil { p.showMenuBar = original.showMenuBar }
        if notifyOnAgentStart != nil { p.notifyOnAgentStart = original.notifyOnAgentStart }
        if screenshotMaxWidth != nil { p.screenshotMaxWidth = original.screenshotMaxWidth }
        if screenshotMaxHeight != nil { p.screenshotMaxHeight = original.screenshotMaxHeight }
        if daemonPort != nil { p.daemonPort = original.daemonPort }
        return p
    }
}

// MARK: - Per-VM agent settings

struct VmAgent: Equatable, Sendable {
    var agentControl = true
    var paused = false
    var adminExec = true
    var insideAgent = false
    var insideSelfManage = false
    var autoCheckpoint = false
    var confirmDestructive = false
    var signinUser: String?
    var hasPassword = false
}

extension VmAgent: Codable {
    enum CodingKeys: String, CodingKey {
        case agentControl = "agent_control"
        case paused
        case adminExec = "admin_exec"
        case insideAgent = "inside_agent"
        case insideSelfManage = "inside_self_manage"
        case autoCheckpoint = "auto_checkpoint"
        case confirmDestructive = "confirm_destructive"
        case signinUser = "signin_user"
        case hasPassword = "has_password"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let d = VmAgent()
        agentControl = c.lenientBool(.agentControl, default: d.agentControl)
        paused = c.lenientBool(.paused, default: d.paused)
        adminExec = c.lenientBool(.adminExec, default: d.adminExec)
        insideAgent = c.lenientBool(.insideAgent, default: d.insideAgent)
        insideSelfManage = c.lenientBool(.insideSelfManage, default: d.insideSelfManage)
        autoCheckpoint = c.lenientBool(.autoCheckpoint, default: d.autoCheckpoint)
        confirmDestructive = c.lenientBool(.confirmDestructive, default: d.confirmDestructive)
        signinUser = c.lenientText(.signinUser)
        hasPassword = c.lenientBool(.hasPassword, default: d.hasPassword)
    }
}

/// Body of `POST /api/vms/{uuid}/agent`: any subset of `VmAgent` except
/// `has_password` and `signin_user`. Nil fields are not sent.
struct VmAgentPatch: Encodable, Equatable, Sendable {
    var agentControl: Bool?
    var paused: Bool?
    var adminExec: Bool?
    var insideAgent: Bool?
    var insideSelfManage: Bool?
    var autoCheckpoint: Bool?
    var confirmDestructive: Bool?

    enum CodingKeys: String, CodingKey {
        case agentControl = "agent_control"
        case paused
        case adminExec = "admin_exec"
        case insideAgent = "inside_agent"
        case insideSelfManage = "inside_self_manage"
        case autoCheckpoint = "auto_checkpoint"
        case confirmDestructive = "confirm_destructive"
    }

    func encode(to encoder: any Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encodeIfPresent(agentControl, forKey: .agentControl)
        try c.encodeIfPresent(paused, forKey: .paused)
        try c.encodeIfPresent(adminExec, forKey: .adminExec)
        try c.encodeIfPresent(insideAgent, forKey: .insideAgent)
        try c.encodeIfPresent(insideSelfManage, forKey: .insideSelfManage)
        try c.encodeIfPresent(autoCheckpoint, forKey: .autoCheckpoint)
        try c.encodeIfPresent(confirmDestructive, forKey: .confirmDestructive)
    }

    func applied(to agent: VmAgent) -> VmAgent {
        var a = agent
        if let agentControl { a.agentControl = agentControl }
        if let paused { a.paused = paused }
        if let adminExec { a.adminExec = adminExec }
        if let insideAgent { a.insideAgent = insideAgent }
        if let insideSelfManage { a.insideSelfManage = insideSelfManage }
        if let autoCheckpoint { a.autoCheckpoint = autoCheckpoint }
        if let confirmDestructive { a.confirmDestructive = confirmDestructive }
        return a
    }

    func reverted(_ agent: VmAgent, to original: VmAgent) -> VmAgent {
        var a = agent
        if agentControl != nil { a.agentControl = original.agentControl }
        if paused != nil { a.paused = original.paused }
        if adminExec != nil { a.adminExec = original.adminExec }
        if insideAgent != nil { a.insideAgent = original.insideAgent }
        if insideSelfManage != nil { a.insideSelfManage = original.insideSelfManage }
        if autoCheckpoint != nil { a.autoCheckpoint = original.autoCheckpoint }
        if confirmDestructive != nil { a.confirmDestructive = original.confirmDestructive }
        return a
    }
}

// MARK: - VMs

struct VmEntry: Identifiable, Equatable, Sendable {
    var uuid: String
    var name: String
    /// "running", "stopped", "suspended", "paused", "starting", "stopping", … (open-ended)
    var state: String
    /// Parallels OS id, e.g. "ubuntu", "win-11", "macosx".
    var os: String?
    /// "windows", "macos", "linux" or "other".
    var osFamily: String
    var ip: String?
    /// "installed", "not_installed", "outdated" or "unknown".
    var tools: String
    var agent: VmAgent
    var lastActivity: ActivityEvent?

    var id: String { uuid }
}

extension VmEntry: Decodable {
    enum CodingKeys: String, CodingKey {
        case uuid, name, state, os
        case osFamily = "os_family"
        case ip, tools, agent
        case lastActivity = "last_activity"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard let uuid = c.lenientText(.uuid) else {
            throw DecodingError.keyNotFound(
                CodingKeys.uuid,
                .init(codingPath: c.codingPath, debugDescription: "A VM entry has no uuid")
            )
        }
        self.uuid = uuid
        name = c.lenientText(.name) ?? uuid
        state = c.lenientText(.state)?.lowercased() ?? "unknown"
        os = c.lenientText(.os)
        osFamily = c.lenientText(.osFamily)?.lowercased() ?? "other"
        ip = c.lenientText(.ip).flatMap { $0 == "-" ? nil : $0 }
        tools = c.lenientText(.tools)?.lowercased() ?? "unknown"
        agent = c.lenient(.agent, default: VmAgent())
        lastActivity = c.lenient(.lastActivity)
    }
}

// MARK: - Activity

struct ActivityEvent: Identifiable, Equatable, Sendable {
    var ts: String
    var session: String
    var pid: Int
    /// "mac", "inside:<uuid>", "user" or "cli".
    var source: String
    var client: String?
    var vm: String?
    var vmName: String?
    var action: String
    var summary: String
    var ok: Bool
    var error: String?
    var durationMs: Int?

    /// `ts` parsed once, at decode time.
    var date: Date?
    /// Unique within the app's feed; assigned by `ActivityFeed`.
    var id: String

    init(
        ts: String, session: String, pid: Int, source: String, client: String?,
        vm: String?, vmName: String?, action: String, summary: String, ok: Bool,
        error: String? = nil, durationMs: Int? = nil
    ) {
        self.ts = ts
        self.session = session
        self.pid = pid
        self.source = source
        self.client = client
        self.vm = vm
        self.vmName = vmName
        self.action = action
        self.summary = summary
        self.ok = ok
        self.error = error
        self.durationMs = durationMs
        self.date = APIDates.parse(ts)
        self.id = ""
        self.id = contentKey
    }

    /// Identifies the event by content (events have no id of their own).
    var contentKey: String {
        [ts, session, String(pid), source, vm ?? "", action, summary, ok ? "1" : "0"].joined(separator: "\u{1F}")
    }
}

extension ActivityEvent: Codable {
    enum CodingKeys: String, CodingKey {
        case ts, session, pid, source, client, vm
        case vmName = "vm_name"
        case action, summary, ok, error
        case durationMs = "duration_ms"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.init(
            ts: c.lenientText(.ts) ?? "",
            session: c.lenientText(.session) ?? "",
            pid: c.lenientInt(.pid) ?? 0,
            source: c.lenientText(.source) ?? "mac",
            client: c.lenientText(.client),
            vm: c.lenientText(.vm),
            vmName: c.lenientText(.vmName),
            action: c.lenientText(.action) ?? "unknown",
            summary: c.lenientText(.summary) ?? "",
            ok: c.lenientBool(.ok, default: true),
            error: c.lenientText(.error),
            durationMs: c.lenientInt(.durationMs)
        )
    }

    func encode(to encoder: any Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(ts, forKey: .ts)
        try c.encode(session, forKey: .session)
        try c.encode(pid, forKey: .pid)
        try c.encode(source, forKey: .source)
        try c.encode(client, forKey: .client)
        try c.encode(vm, forKey: .vm)
        try c.encode(vmName, forKey: .vmName)
        try c.encode(action, forKey: .action)
        try c.encode(summary, forKey: .summary)
        try c.encode(ok, forKey: .ok)
        try c.encodeIfPresent(error, forKey: .error)
        try c.encodeIfPresent(durationMs, forKey: .durationMs)
    }
}

struct ActivityResponse: Decodable, Sendable {
    var events: [ActivityEvent]

    enum CodingKeys: String, CodingKey { case events }

    init(events: [ActivityEvent]) {
        self.events = events
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        events = c.lossyArray(.events)
    }
}

// MARK: - Status

struct DaemonStatus: Equatable, Sendable {
    var pid: Int?
    var port: Int?
    var startedAt: String?
    var mcpUrls: [String] = []
}

extension DaemonStatus: Decodable {
    enum CodingKeys: String, CodingKey {
        case pid, port
        case startedAt = "started_at"
        case mcpUrls = "mcp_urls"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        pid = c.lenientInt(.pid)
        port = c.lenientInt(.port)
        startedAt = c.lenientText(.startedAt)
        mcpUrls = c.lenient(.mcpUrls, default: [])
    }
}

struct ParallelsStatus: Equatable, Sendable {
    var version: String?
    var edition: String?
    var sdk = false
    var sdkError: String?
}

extension ParallelsStatus: Decodable {
    enum CodingKeys: String, CodingKey {
        case version, edition, sdk
        case sdkError = "sdk_error"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = c.lenientText(.version)
        edition = c.lenientText(.edition)
        sdk = c.lenientBool(.sdk, default: false)
        sdkError = c.lenientText(.sdkError)
    }
}

/// `GET /api/status`
struct StatusResponse: Equatable, Sendable {
    var version: String?
    var daemon: DaemonStatus?
    var parallels: ParallelsStatus?
    var policy: Policy
    var vms: [VmEntry]
}

extension StatusResponse: Decodable {
    enum CodingKeys: String, CodingKey { case version, daemon, parallels, policy, vms }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = c.lenientText(.version)
        daemon = c.lenient(.daemon)
        parallels = c.lenient(.parallels)
        policy = c.lenient(.policy, default: Policy())
        vms = c.lossyArray(.vms)
    }
}

// MARK: - Snapshots

struct VMSnapshot: Identifiable, Equatable, Sendable {
    var id: String
    var name: String
    var date: String?
    var current: Bool
    var parentID: String?

    var parsedDate: Date? { APIDates.parse(date) }
}

extension VMSnapshot: Decodable {
    enum CodingKeys: String, CodingKey {
        case id, name, date, current
        case parentID = "parent_id"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard let id = c.lenientText(.id) else {
            throw DecodingError.keyNotFound(
                CodingKeys.id, .init(codingPath: c.codingPath, debugDescription: "A snapshot has no id")
            )
        }
        self.id = id
        name = c.lenientText(.name) ?? "Untitled snapshot"
        date = c.lenientText(.date)
        current = c.lenientBool(.current, default: false)
        parentID = c.lenientText(.parentID)
    }
}

// MARK: - Agent inside the VM

/// `GET /api/vms/{uuid}/inside` and `POST …/inside/rotate`
struct InsideInfo: Equatable, Sendable {
    var enabled: Bool
    var token: String?
    var urls: [String]
    /// Keyed by agent: "claude-code", "codex", "gemini", "json", …
    var snippets: [String: String]
}

extension InsideInfo: Decodable {
    enum CodingKeys: String, CodingKey { case enabled, token, urls, snippets }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        enabled = c.lenientBool(.enabled, default: false)
        token = c.lenientText(.token)
        urls = c.lenient(.urls, default: [])
        if let nested = try? c.nestedContainer(keyedBy: AnyCodingKey.self, forKey: .snippets) {
            snippets = nested.textDictionary()
        } else {
            snippets = [:]
        }
    }
}

/// `POST /api/vms/{uuid}/inside/setup`
struct SetupResult: Equatable, Sendable {
    var ok: Bool
    var message: String?
    var log: String?
}

extension SetupResult: Decodable {
    enum CodingKeys: String, CodingKey { case ok, message, log }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = c.lenientBool(.ok, default: false)
        message = c.lenientText(.message)
        log = c.lenientText(.log)
    }
}

// MARK: - Sign-in password

/// `GET/POST/DELETE /api/vms/{uuid}/password`
struct PasswordInfo: Equatable, Sendable {
    var user: String?
    var hasPassword: Bool
}

extension PasswordInfo: Decodable {
    enum CodingKeys: String, CodingKey {
        case user
        case hasPassword = "has_password"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        user = c.lenientText(.user)
        hasPassword = c.lenientBool(.hasPassword, default: false)
    }
}

// MARK: - Agents on this Mac

/// One entry of `GET /api/agents`.
struct AgentInfo: Identifiable, Equatable, Sendable {
    var id: String
    var name: String
    var detected: Bool
    var configured: Bool
    var supportsInside: Bool
    var notes: String?
    /// Not in the documented contract, but sent by the daemon; shown as a tooltip when present.
    var configPath: String? = nil
}

extension AgentInfo: Decodable {
    enum CodingKeys: String, CodingKey {
        case id, name, detected, configured
        case supportsInside = "supports_inside"
        case notes
        case configPath = "config_path"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard let id = c.lenientText(.id) else {
            throw DecodingError.keyNotFound(
                CodingKeys.id, .init(codingPath: c.codingPath, debugDescription: "An agent has no id")
            )
        }
        self.id = id
        name = c.lenientText(.name) ?? id
        detected = c.lenientBool(.detected, default: false)
        configured = c.lenientBool(.configured, default: false)
        supportsInside = c.lenientBool(.supportsInside, default: false)
        notes = c.lenientText(.notes)
        configPath = c.lenientText(.configPath)
    }
}

// MARK: - Diagnostics

struct DoctorCheck: Identifiable, Equatable, Sendable {
    var name: String
    var status: String
    var detail: String?

    var id: String { name + "\u{1F}" + status + "\u{1F}" + (detail ?? "") }
}

extension DoctorCheck: Decodable {
    enum CodingKeys: String, CodingKey { case name, status, detail }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        name = c.lenientText(.name) ?? "Check"
        status = c.lenientText(.status)?.lowercased() ?? "unknown"
        detail = c.lenientText(.detail)
    }
}

/// `GET /api/doctor`
struct DoctorReport: Equatable, Sendable {
    var allOK: Bool
    var hostChecks: [DoctorCheck]
    var guestChecks: [DoctorCheck]
}

extension DoctorReport: Decodable {
    enum CodingKeys: String, CodingKey {
        case allOK = "all_ok"
        case hostChecks = "host_checks"
        case guestChecks = "guest_checks"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        hostChecks = c.lossyArray(.hostChecks)
        guestChecks = c.lossyArray(.guestChecks)
        let failing = (hostChecks + guestChecks).contains { DoctorStatus($0.status) == .failed }
        allOK = c.lenientBool(.allOK, default: !failing)
    }
}

// MARK: - Generic results

/// `{ok, message}` returned by actions (power, snapshots, agents connect/disconnect).
struct ActionResult: Equatable, Sendable {
    var ok: Bool
    var message: String?
}

extension ActionResult: Decodable {
    enum CodingKeys: String, CodingKey { case ok, message }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = c.lenientBool(.ok, default: true)
        message = c.lenientText(.message)
    }
}

/// `{"error": "message"}` sent with 4xx/5xx statuses.
struct APIErrorBody: Decodable, Sendable {
    var error: String?

    enum CodingKeys: String, CodingKey { case error, message, detail }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        error = c.lenientText(.error) ?? c.lenientText(.message) ?? c.lenientText(.detail)
    }
}

// MARK: - Request enums

enum PowerAction: String, CaseIterable, Sendable {
    case start, stop, suspend, resume, restart, pause, kill
}

enum ScreenFormat: String, Sendable {
    case jpeg, png
}
