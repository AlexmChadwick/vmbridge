import Foundation

/// An in-memory daemon for `--mock` and `--render-snapshots`. It honours the same
/// contract as the real one: policy and per-VM switches persist, power changes go through
/// transitional states, snapshots can be taken, reverted and deleted, and (in `--mock`) a
/// simulated Claude Code session keeps working on the Windows VM.
actor MockControlAPI: ControlAPI {
    private var policy = Policy()
    private var records: [MockFixtures.VMRecord]
    private var events: [ActivityEvent]
    private var snapshotStore: [String: [VMSnapshot]]
    private var agentList = MockFixtures.agents
    private let simulatesActivity: Bool
    private let startedAt = Date()
    private var cycleIndex = 0
    private var nextLiveEvent: Date
    private var announcedSecondSession = false
    private var nextInsideEvent: Date

    init(simulatesActivity: Bool) {
        let now = Date()
        self.simulatesActivity = simulatesActivity
        records = MockFixtures.vms()
        events = MockFixtures.history(now: now)
        snapshotStore = MockFixtures.snapshots(now: now)
        nextLiveEvent = now.addingTimeInterval(3)
        nextInsideEvent = now.addingTimeInterval(25)
    }

    // MARK: ControlAPI

    func status() async throws -> StatusResponse {
        await latency()
        simulate()
        let vms = records.map { record -> VmEntry in
            var entry = record.entry
            entry.agent.paused = record.rawPaused || policy.agentsPaused
            entry.lastActivity = events.last { VMKey.normalize($0.vm ?? "") == entry.key }
            return entry
        }
        return StatusResponse(
            version: "1.1.0",
            daemon: DaemonStatus(pid: 4242, port: policy.daemonPort, startedAt: APIDates.string(from: startedAt.addingTimeInterval(-3 * 3600)),
                                 mcpUrls: MockFixtures.daemonInfo.mcpURLs),
            parallels: ParallelsStatus(version: "26.1.1 (57300)", edition: "Pro", sdk: true, sdkError: nil),
            policy: policy,
            vms: vms
        )
    }

    func updatePolicy(_ patch: PolicyPatch) async throws -> Policy {
        await latency()
        let wasPaused = policy.agentsPaused
        policy = patch.applied(to: policy)
        if policy.agentsPaused != wasPaused {
            record(source: "user", vm: nil, action: policy.agentsPaused ? "agents_pause" : "agents_resume",
                   summary: policy.agentsPaused ? "Paused all agents" : "Resumed all agents")
        }
        return policy
    }

    func updateAgent(vm: String, _ patch: VmAgentPatch) async throws -> VmAgent {
        await latency()
        let index = try recordIndex(vm)
        var record = records[index]
        if let paused = patch.paused { record.rawPaused = paused }
        var withoutPause = patch
        withoutPause.paused = nil
        record.entry.agent = withoutPause.applied(to: record.entry.agent)
        if record.entry.agent.insideAgent, record.token == nil {
            record.token = Self.newToken()
        }
        records[index] = record
        var effective = record.entry.agent
        effective.paused = record.rawPaused || policy.agentsPaused
        return effective
    }

    func power(vm: String, action: PowerAction) async throws -> ActionResult {
        await latency()
        let index = try recordIndex(vm)
        let entry = records[index].entry
        let state = PowerState(entry.state)
        guard state.allows(action) else {
            throw ControlAPIError.conflict("“\(entry.name)” is \(state.label.lowercased()), so it can’t \(action.rawValue).")
        }
        let (transition, final, delay): (String?, String, Double) = switch action {
        case .start: ("starting", "running", 2.5)
        case .stop: ("stopping", "stopped", 2.0)
        case .suspend: ("suspending", "suspended", 1.5)
        case .resume: ("resuming", "running", 1.5)
        case .restart: ("restarting", "running", 3.0)
        case .pause: ("pausing", "paused", 0.8)
        case .kill: (nil, "stopped", 0)
        }
        if let transition { records[index].entry.state = transition }
        let uuid = entry.uuid
        let name = entry.name
        Task { [weak self] in
            if delay > 0 { try? await Task.sleep(for: .seconds(delay)) }
            await self?.finishPower(uuid: uuid, state: final)
        }
        let verb = switch action {
        case .start: "Started"
        case .stop: "Shut down"
        case .suspend: "Suspended"
        case .resume: "Resumed"
        case .restart: "Restarted"
        case .pause: "Paused"
        case .kill: "Forced off"
        }
        record(source: "user", vm: uuid, action: "vm_\(action.rawValue)", summary: "\(verb) “\(name)”", durationMs: Int(delay * 1000))
        return ActionResult(ok: true, message: "\(verb) “\(name)”.")
    }

    private func finishPower(uuid: String, state: String) {
        guard let index = records.firstIndex(where: { $0.entry.key == VMKey.normalize(uuid) }) else { return }
        records[index].entry.state = state
        if state == "running" {
            if records[index].entry.ip == nil {
                records[index].entry.ip = "10.211.55.\(7 + index)"
            }
        } else if state == "stopped" {
            records[index].entry.ip = nil
        }
    }

    func screen(vm: String, maxWidth: Int, format: ScreenFormat) async throws -> Data {
        let index = try recordIndex(vm)
        let entry = records[index].entry
        guard entry.state == "running" else {
            throw ControlAPIError.conflict("“\(entry.name)” isn’t running.")
        }
        guard let data = MockScreenRenderer.jpeg(family: entry.osFamily, vmName: entry.name, width: maxWidth, time: Date()) else {
            throw ControlAPIError.server(status: 500, message: "Couldn’t capture the screen.")
        }
        return data
    }

    func snapshots(vm: String) async throws -> [VMSnapshot] {
        await latency()
        let uuid = records[try recordIndex(vm)].entry.uuid
        return snapshotStore[uuid] ?? []
    }

    func createSnapshot(vm: String, name: String, description: String?) async throws -> ActionResult {
        await latency(1.6)
        let entry = records[try recordIndex(vm)].entry
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd HH:mm:ss"
        var list = snapshotStore[entry.uuid] ?? []
        let parent = list.first { $0.current }?.id
        list = list.map { var s = $0; s.current = false; return s }
        list.append(VMSnapshot(id: UUID().uuidString.lowercased(), name: name, date: formatter.string(from: Date()), current: true, parentID: parent))
        snapshotStore[entry.uuid] = list
        record(source: "user", vm: entry.uuid, action: "snapshot_create", summary: "Took snapshot “\(name)”", durationMs: 1600)
        return ActionResult(ok: true, message: "Took snapshot “\(name)”.")
    }

    func revertSnapshot(vm: String, id: String) async throws -> ActionResult {
        await latency(1.4)
        let entry = records[try recordIndex(vm)].entry
        guard var list = snapshotStore[entry.uuid], let target = list.first(where: { $0.id == id }) else {
            throw ControlAPIError.notFound("That snapshot no longer exists.")
        }
        list = list.map { var s = $0; s.current = (s.id == id); return s }
        snapshotStore[entry.uuid] = list
        record(source: "user", vm: entry.uuid, action: "snapshot_revert", summary: "Reverted to “\(target.name)”", durationMs: 1400)
        return ActionResult(ok: true, message: "Reverted “\(entry.name)” to “\(target.name)”.")
    }

    func deleteSnapshot(vm: String, id: String) async throws -> ActionResult {
        await latency(0.9)
        let entry = records[try recordIndex(vm)].entry
        guard var list = snapshotStore[entry.uuid], let target = list.first(where: { $0.id == id }) else {
            throw ControlAPIError.notFound("That snapshot no longer exists.")
        }
        list.removeAll { $0.id == id }
        list = list.map { var s = $0; if s.parentID == id { s.parentID = target.parentID }; return s }
        if target.current, let parent = target.parentID, let index = list.firstIndex(where: { $0.id == parent }) {
            list[index].current = true
        }
        snapshotStore[entry.uuid] = list
        record(source: "user", vm: entry.uuid, action: "snapshot_delete", summary: "Deleted snapshot “\(target.name)”", durationMs: 900)
        return ActionResult(ok: true, message: "Deleted “\(target.name)”.")
    }

    func inside(vm: String) async throws -> InsideInfo {
        await latency()
        let record = records[try recordIndex(vm)]
        guard record.entry.agent.insideAgent, let token = record.token else {
            return InsideInfo(enabled: false, token: nil, urls: [], snippets: [:])
        }
        return MockFixtures.insideInfo(token: token)
    }

    func rotateInsideToken(vm: String) async throws -> InsideInfo {
        await latency()
        let index = try recordIndex(vm)
        records[index].token = Self.newToken()
        return try await inside(vm: vm)
    }

    func setUpInside(vm: String, agent: String) async throws -> SetupResult {
        await latency(1.2)
        let record = records[try recordIndex(vm)]
        guard record.entry.state == "running" else {
            throw ControlAPIError.conflict("Start “\(record.entry.name)” first. Setup runs inside the VM.")
        }
        guard record.entry.agent.insideAgent else {
            throw ControlAPIError.conflict("Turn on “Agent inside the VM” first.")
        }
        let name = AgentNames.displayName(for: agent, agents: agentList)
        let isWindows = record.entry.osFamily == "windows"
        let home = isWindows ? "C:\\Users\\alex" : "/home/alex"
        let (command, file): (String, String) = switch agent {
        case "claude-code":
            ("claude mcp add --transport http vmbridge http://10.211.55.2:7865/mcp --header \"Authorization: Bearer ••••\"",
             isWindows ? "\(home)\\.claude.json" : "\(home)/.claude.json")
        case "codex":
            ("write [mcp_servers.vmbridge] to config.toml", isWindows ? "\(home)\\.codex\\config.toml" : "\(home)/.codex/config.toml")
        case "gemini":
            ("merge mcpServers.vmbridge into settings.json", isWindows ? "\(home)\\.gemini\\settings.json" : "\(home)/.gemini/settings.json")
        default:
            ("write MCP config for \(agent)", isWindows ? "\(home)\\.config\\\(agent).json" : "\(home)/.config/\(agent).json")
        }
        let log = """
        $ \(command)
        Checked that \(name) is installed in the guest: yes
        Wrote \(file)
        Verified: \(file) contains server “vmbridge”
        """
        return SetupResult(ok: true, message: "\(name) is set up inside “\(record.entry.name)”. Restart \(name) there to load it.", log: log)
    }

    func password(vm: String) async throws -> PasswordInfo {
        await latency()
        let record = records[try recordIndex(vm)]
        return PasswordInfo(user: record.entry.agent.signinUser, hasPassword: record.entry.agent.hasPassword)
    }

    func setPassword(vm: String, user: String, password: String) async throws -> PasswordInfo {
        await latency()
        let index = try recordIndex(vm)
        guard !user.isEmpty, !password.isEmpty else {
            throw ControlAPIError.server(status: 400, message: "Both a user name and a password are needed.")
        }
        records[index].entry.agent.signinUser = user
        records[index].entry.agent.hasPassword = true
        records[index].password = "••••" // never keep the real thing, even in the mock
        return PasswordInfo(user: user, hasPassword: true)
    }

    func removePassword(vm: String) async throws -> PasswordInfo {
        await latency()
        let index = try recordIndex(vm)
        records[index].entry.agent.signinUser = nil
        records[index].entry.agent.hasPassword = false
        records[index].password = nil
        return PasswordInfo(user: nil, hasPassword: false)
    }

    func activity(limit: Int?, vm: String?, after: String?) async throws -> [ActivityEvent] {
        simulate()
        var result = events
        if let vm {
            let key = VMKey.normalize(vm)
            result = result.filter { VMKey.normalize($0.vm ?? "") == key || ($0.vmName?.lowercased() == vm.lowercased()) }
        }
        if let after, let cutoff = APIDates.parse(after) {
            result = result.filter { ($0.date ?? .distantPast) > cutoff }
        }
        if let limit, result.count > limit { result = Array(result.suffix(limit)) }
        return result
    }

    func agents() async throws -> [AgentInfo] {
        await latency()
        return agentList
    }

    func connectAgent(id: String) async throws -> ActionResult {
        await latency(0.6)
        guard let index = agentList.firstIndex(where: { $0.id == id }) else {
            throw ControlAPIError.notFound("Unknown agent “\(id)”.")
        }
        guard agentList[index].detected else {
            throw ControlAPIError.server(status: 400, message: "\(agentList[index].name) isn’t installed on this Mac.")
        }
        agentList[index].configured = true
        return ActionResult(ok: true, message: "Added to \(agentList[index].name). Quit and reopen it to load the server.")
    }

    func disconnectAgent(id: String) async throws -> ActionResult {
        await latency(0.6)
        guard let index = agentList.firstIndex(where: { $0.id == id }) else {
            throw ControlAPIError.notFound("Unknown agent “\(id)”.")
        }
        agentList[index].configured = false
        return ActionResult(ok: true, message: "Removed from \(agentList[index].name).")
    }

    func doctor(vm: String?) async throws -> DoctorReport {
        await latency(0.8)
        let name = try vm.map { records[try recordIndex($0)].entry.name }
        return MockFixtures.doctor(vmName: name)
    }

    // MARK: Simulation

    /// Appends the next simulated agent action when it's due (only in `--mock`).
    private func simulate() {
        guard simulatesActivity else { return }
        let now = Date()
        while nextLiveEvent <= now {
            if canAct(on: MockFixtures.windowsID) {
                let step = MockFixtures.liveCycle[cycleIndex % MockFixtures.liveCycle.count]
                cycleIndex += 1
                record(source: "mac", client: "claude-code", session: MockFixtures.claudeSession, vm: MockFixtures.windowsID,
                       action: step.action, summary: step.summary, durationMs: step.durationMs, at: nextLiveEvent)
            }
            nextLiveEvent = nextLiveEvent.addingTimeInterval(Double.random(in: 2.5...4.5))
        }
        while nextInsideEvent <= now {
            if canAct(on: MockFixtures.ubuntuID), records.contains(where: { $0.entry.key == MockFixtures.ubuntuID && $0.entry.agent.insideAgent }) {
                record(source: "inside:\(MockFixtures.ubuntuID)", client: "codex", session: MockFixtures.codexSession,
                       vm: MockFixtures.ubuntuID, action: "vm_exec", summary: "Ran tail -n 50 /var/log/nginx/error.log (exit 0)",
                       durationMs: 210, at: nextInsideEvent)
            }
            nextInsideEvent = nextInsideEvent.addingTimeInterval(Double.random(in: 18...30))
        }
        // A second agent shows up after a while, so the "agent started" notification can be seen.
        if !announcedSecondSession, now.timeIntervalSince(startedAt) > 45, canAct(on: MockFixtures.ubuntuID) {
            announcedSecondSession = true
            record(source: "mac", client: "gemini", session: MockFixtures.geminiSession, vm: MockFixtures.ubuntuID,
                   action: "vm_screenshot", summary: "Took a screenshot (1280×800)", durationMs: 330, at: now)
        }
    }

    private func canAct(on uuid: String) -> Bool {
        guard !policy.agentsPaused, let record = records.first(where: { $0.entry.key == uuid }) else { return false }
        return record.entry.agent.agentControl && !record.rawPaused && record.entry.state == "running"
    }

    // MARK: Helpers

    private func record(
        source: String, client: String? = nil, session: String = MockFixtures.userSession, vm: String?,
        action: String, summary: String, ok: Bool = true, error: String? = nil, durationMs: Int? = nil, at date: Date = Date()
    ) {
        let name = vm.flatMap { uuid in records.first { $0.entry.key == VMKey.normalize(uuid) }?.entry.name }
        events.append(ActivityEvent(
            ts: APIDates.string(from: date), session: session, pid: source == "user" ? 4242 : 51_377,
            source: source, client: client, vm: vm, vmName: name, action: action, summary: summary,
            ok: ok, error: error, durationMs: durationMs
        ))
        if events.count > 2000 { events.removeFirst(events.count - 2000) }
    }

    private func recordIndex(_ vm: String) throws -> Int {
        let key = VMKey.normalize(vm)
        if let index = records.firstIndex(where: { $0.entry.key == key || $0.entry.name.lowercased() == vm.lowercased() }) {
            return index
        }
        throw ControlAPIError.notFound("No VM “\(vm)”.")
    }

    private func latency(_ seconds: Double = 0.12) async {
        guard simulatesActivity else { return }
        try? await Task.sleep(for: .seconds(seconds))
    }

    private static func newToken() -> String {
        let alphabet = Array("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
        return "pmcp_" + String((0..<43).map { _ in alphabet.randomElement()! })
    }
}
