import AppKit
import Foundation
import Testing
@testable import ParallelsProMCP

@Suite("Mock daemon")
struct MockAPITests {
    @Test("Three VMs, history, agents — like the real thing")
    func fixtures() async throws {
        let mock = MockControlAPI(simulatesActivity: false)
        let status = try await mock.status()
        #expect(status.vms.map(\.name) == ["Windows 11", "Ubuntu 24.04", "macOS Sequoia"])
        #expect(status.vms.map(\.state) == ["running", "running", "stopped"])
        #expect(status.vms[1].agent.insideAgent)
        let events = try await mock.activity(limit: 500, vm: nil, after: nil)
        #expect(events.count >= 12)
        #expect(events.contains { !$0.ok })
        #expect(events.contains { $0.source == "user" })
        #expect(events.contains { $0.isInsideVM })
        let agents = try await mock.agents()
        #expect(agents.contains { $0.configured } && agents.contains { !$0.detected })
    }

    @Test("Pausing all agents shows on every VM; per-VM pause survives resuming")
    func pause() async throws {
        let mock = MockControlAPI(simulatesActivity: false)
        _ = try await mock.updateAgent(vm: MockFixtures.ubuntuID, VmAgentPatch(paused: true))
        _ = try await mock.updatePolicy(PolicyPatch(agentsPaused: true))
        var status = try await mock.status()
        #expect(status.vms.allSatisfy { $0.agent.paused })
        _ = try await mock.updatePolicy(PolicyPatch(agentsPaused: false))
        status = try await mock.status()
        #expect(status.vms.map(\.agent.paused) == [false, true, false])
    }

    @Test("Power goes through a transitional state; refuses what doesn't fit")
    func power() async throws {
        let mock = MockControlAPI(simulatesActivity: false)
        _ = try await mock.power(vm: MockFixtures.macID, action: .start)
        #expect(try await mock.status().vms[2].state == "starting")
        // The mock settles start after 2.5s. Poll instead of sleeping past that, so a
        // slow CI host cannot flake between "still starting" and "running".
        var started = try await mock.status().vms[2]
        let deadline = ContinuousClock.now + .seconds(5)
        while started.state != "running" && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(100))
            started = try await mock.status().vms[2]
        }
        #expect(started.state == "running" && started.ip != nil)
        await #expect(throws: ControlAPIError.self) { try await mock.power(vm: MockFixtures.macID, action: .resume) }
        await #expect(throws: ControlAPIError.self) { try await mock.power(vm: "no-such-vm", action: .start) }
    }

    @Test("Snapshots, inside token, password, screen")
    func operations() async throws {
        let mock = MockControlAPI(simulatesActivity: false)
        _ = try await mock.createSnapshot(vm: MockFixtures.macID, name: "First", description: nil)
        var list = try await mock.snapshots(vm: MockFixtures.macID)
        #expect(list.map(\.name) == ["First"] && list[0].current)
        _ = try await mock.deleteSnapshot(vm: MockFixtures.macID, id: list[0].id)
        list = try await mock.snapshots(vm: MockFixtures.macID)
        #expect(list.isEmpty)

        let before = try await mock.inside(vm: MockFixtures.ubuntuID)
        let rotated = try await mock.rotateInsideToken(vm: MockFixtures.ubuntuID)
        #expect(before.token != nil && rotated.token != nil && before.token != rotated.token)
        #expect(!(try await mock.inside(vm: MockFixtures.windowsID)).enabled)
        _ = try await mock.updateAgent(vm: MockFixtures.windowsID, VmAgentPatch(insideAgent: true))
        #expect(try await mock.inside(vm: MockFixtures.windowsID).token != nil)

        let set = try await mock.setPassword(vm: MockFixtures.ubuntuID, user: "alex", password: "pw")
        #expect(set.hasPassword)
        let removed = try await mock.removePassword(vm: MockFixtures.ubuntuID)
        #expect(!removed.hasPassword && removed.user == nil)

        let jpeg = try await mock.screen(vm: MockFixtures.windowsID, maxWidth: 960, format: .jpeg)
        let image = try #require(NSImage(data: jpeg))
        #expect(image.size.width > 0)
        await #expect(throws: ControlAPIError.conflict("“macOS Sequoia” isn’t running.")) {
            try await mock.screen(vm: MockFixtures.macID, maxWidth: 960, format: .jpeg)
        }
    }

    @Test("Activity honours vm, after and limit")
    func activityFilters() async throws {
        let mock = MockControlAPI(simulatesActivity: false)
        let all = try await mock.activity(limit: nil, vm: nil, after: nil)
        let ubuntu = try await mock.activity(limit: nil, vm: MockFixtures.ubuntuID, after: nil)
        #expect(!ubuntu.isEmpty && ubuntu.allSatisfy { $0.vm == MockFixtures.ubuntuID })
        let tail = try await mock.activity(limit: 2, vm: nil, after: nil)
        #expect(tail.map(\.ts) == all.suffix(2).map(\.ts))
        let after = try await mock.activity(limit: nil, vm: nil, after: all[all.count - 3].ts)
        #expect(after.count == 2)
    }
}

/// A daemon that refuses every change, for rollback behaviour.
actor RefusingAPI: ControlAPI {
    let base = MockControlAPI(simulatesActivity: false)
    func status() async throws -> StatusResponse { try await base.status() }
    func updatePolicy(_ patch: PolicyPatch) async throws -> Policy { throw ControlAPIError.server(status: 500, message: "policy is read-only") }
    func updateAgent(vm: String, _ patch: VmAgentPatch) async throws -> VmAgent { throw ControlAPIError.server(status: 400, message: "nope") }
    func power(vm: String, action: PowerAction) async throws -> ActionResult { throw ControlAPIError.actionFailed("VM is locked") }
    func screen(vm: String, maxWidth: Int, format: ScreenFormat) async throws -> Data { throw ControlAPIError.conflict("Screen capture failed") }
    func snapshots(vm: String) async throws -> [VMSnapshot] { [] }
    func createSnapshot(vm: String, name: String, description: String?) async throws -> ActionResult { throw ControlAPIError.actionFailed("disk full") }
    func revertSnapshot(vm: String, id: String) async throws -> ActionResult { throw ControlAPIError.actionFailed("x") }
    func deleteSnapshot(vm: String, id: String) async throws -> ActionResult { throw ControlAPIError.actionFailed("x") }
    func inside(vm: String) async throws -> InsideInfo { try await base.inside(vm: vm) }
    func rotateInsideToken(vm: String) async throws -> InsideInfo { throw ControlAPIError.actionFailed("x") }
    func setUpInside(vm: String, agent: String) async throws -> SetupResult { SetupResult(ok: false, message: "not installed", log: "log") }
    func password(vm: String) async throws -> PasswordInfo { PasswordInfo(user: nil, hasPassword: false) }
    func setPassword(vm: String, user: String, password: String) async throws -> PasswordInfo { throw ControlAPIError.server(status: 500, message: "Keychain locked") }
    func removePassword(vm: String) async throws -> PasswordInfo { throw ControlAPIError.server(status: 500, message: "Keychain locked") }
    func activity(limit: Int?, vm: String?, after: String?) async throws -> [ActivityEvent] { try await base.activity(limit: limit, vm: vm, after: after) }
    func agents() async throws -> [AgentInfo] { try await base.agents() }
    func connectAgent(id: String) async throws -> ActionResult { throw ControlAPIError.server(status: 500, message: "read-only config") }
    func disconnectAgent(id: String) async throws -> ActionResult { throw ControlAPIError.server(status: 500, message: "read-only config") }
    func doctor(vm: String?) async throws -> DoctorReport { DoctorReport(allOK: true, hostChecks: [], guestChecks: []) }
}

@MainActor
@Suite("App model", .serialized)
struct AppModelTests {
    private func model(api: any ControlAPI) async -> AppModel {
        let model = AppModel(mode: .snapshot)
        model.setAPI(api)
        model.connection = .connected
        await model.refreshStatus()
        await model.refreshActivity()
        return model
    }

    private func settle() async {
        for _ in 0..<40 { await Task.yield() }
        try? await Task.sleep(for: .milliseconds(300))
    }

    @Test("A refused switch rolls back and shows why")
    func rollback() async {
        let model = await model(api: RefusingAPI())
        let uuid = MockFixtures.windowsID
        #expect(model.vm(uuid)?.agent.agentControl == true)
        model.updateAgent(uuid, VmAgentPatch(agentControl: false))
        #expect(model.vm(uuid)?.agent.agentControl == false) // optimistic
        await settle()
        #expect(model.vm(uuid)?.agent.agentControl == true)
        #expect(model.errors[.vmAgent(uuid)] == "nope")

        model.setAgentsPaused(true)
        #expect(model.agentsPaused)
        await settle()
        #expect(!model.agentsPaused)
        #expect(model.errors[.policy] == "policy is read-only")
    }

    @Test("Successful switches stick; status polls can't undo them mid-flight")
    func optimistic() async {
        let model = await model(api: MockControlAPI(simulatesActivity: false))
        model.updateAgent(MockFixtures.ubuntuID, VmAgentPatch(insideSelfManage: false))
        await model.refreshStatus() // raced the change
        await settle()
        #expect(model.vm(MockFixtures.ubuntuID)?.agent.insideSelfManage == false)
        await model.refreshStatus()
        #expect(model.vm(MockFixtures.ubuntuID)?.agent.insideSelfManage == false)
        #expect(model.errors.isEmpty)
    }

    @Test("Errors from actions land in their own scope")
    func actionErrors() async {
        let model = await model(api: RefusingAPI())
        model.power(.stop, vm: MockFixtures.windowsID)
        await settle()
        #expect(model.errors[.power(MockFixtures.windowsID)] == "VM is locked")
        #expect(await model.setPassword(MockFixtures.windowsID, user: "a", password: "b") == "Keychain locked")
        #expect(await model.takeSnapshot(MockFixtures.windowsID, name: "x", description: nil) == false)
        #expect(model.errors[.snapshots(MockFixtures.windowsID)] == "disk full")
        let setup = await model.setUpInside(MockFixtures.ubuntuID, agent: "codex")
        #expect(!setup.ok && setup.log == "log")
        // A capture failure while the VM runs is not "not running".
        await model.refreshScreen(MockFixtures.windowsID)
        #expect(model.screenProblem(for: MockFixtures.windowsID) == .failed("Screen capture failed"))
    }

    @Test("Menu headline and icon follow activity and pause")
    func menuBar() async {
        let model = await model(api: MockControlAPI(simulatesActivity: false))
        model.recomputeRecency()
        #expect(model.agentsActive) // the fixture's last event is seconds old
        #expect(model.menuHeadline == "Agents active on Windows 11")
        #expect(model.agentIsActive(on: model.vm(MockFixtures.windowsID)!))
        model.updatePolicyLocally { $0.agentsPaused = true }
        for index in model.vms.indices { model.updateVM(model.vms[index].uuid) { $0.agent.paused = true } }
        model.recomputeRecency()
        #expect(model.menuHeadline == "Agents paused")
        #expect(model.menuBarSymbol == "pause.circle")
        #expect(!model.agentsActive)
        #expect(model.recentAgentVMs.isEmpty)
    }
}

@Suite("Presentation")
struct PresentationTests {
    @Test("Power states and the buttons they allow")
    func powerStates() {
        #expect(PowerState("running").allows(.stop) && !PowerState("running").allows(.start))
        #expect(PowerState("stopped").allows(.start) && !PowerState("stopped").allows(.suspend))
        #expect(PowerState("suspended").allows(.resume) && !PowerState("suspended").allows(.start))
        #expect(PowerState("paused").allows(.resume))
        #expect(PowerState("Starting").isTransitioning && !PowerState("starting").allows(.stop))
        #expect(PowerState("starting").label == "Starting…")
        #expect(PowerState("stopped").label == "Shut down")
        #expect(PowerState("weird").label == "Weird")
    }

    @Test("Names for OS ids, clients and sources")
    func names() {
        #expect(OSNames.name(for: "win-11") == "Windows 11")
        #expect(OSNames.name(for: "macosx") == "macOS")
        #expect(OSNames.prettify("rocky-linux_9") == "Rocky Linux 9")
        #expect(AgentNames.displayName(for: "claude-code") == "Claude Code")
        #expect(AgentNames.displayName(for: "mcp") == "MCP client")
        #expect(AgentNames.displayName(for: "codex", agents: [AgentInfo(id: "codex", name: "Codex CLI", detected: true, configured: true, supportsInside: true)]) == "Codex CLI")
        #expect(AgentNames.displayName(for: "in-guest-test") == "In Guest Test")
        #expect(MCPEndpointLabel.label(for: "http://127.0.0.1:7865/mcp") == "On this Mac")
        #expect(MCPEndpointLabel.label(for: "http://10.211.55.2:7865/mcp") == "From VMs · Shared network")
        #expect(MCPEndpointLabel.label(for: "http://10.37.129.2:7865/mcp") == "From VMs · Host-only network")
        #expect(DoctorStatus("PASS") == .ok && DoctorStatus("Fail") == .failed && DoctorStatus("warn") == .warning)
        #expect(ParallelsStatusSection.versionName("Desktop 27.0.1-58670") == "27.0.1-58670")
        #expect(ParallelsStatusSection.editionName("pro") == "Pro Edition")
    }

    @Test("Notification wording")
    func notifications() {
        let mac = ActivityEvent(ts: "2026-10-11T20:00:00.000Z", session: "s", pid: 1, source: "mac", client: "claude-code",
                                vm: "u", vmName: "Ubuntu", action: "vm_screenshot", summary: "Took a screenshot", ok: true)
        #expect(NotificationService.title(for: mac, vmName: "Ubuntu", agents: []) == "Claude Code is using “Ubuntu”")
        var anonymous = mac
        anonymous.client = nil
        #expect(NotificationService.title(for: anonymous, vmName: "Ubuntu", agents: []) == "An agent is using “Ubuntu”")
        var inside = mac
        inside.source = "inside:u"
        inside.client = "codex"
        #expect(NotificationService.title(for: inside, vmName: "Ubuntu", agents: []) == "The agent inside “Ubuntu” started working")
        #expect(NotificationService.body(for: inside, agents: []) == "Codex: Took a screenshot")
        #expect(NotificationService.body(for: mac, agents: []) == "Took a screenshot")
    }

    @Test("Masked tokens keep their prefix and last characters")
    func secretMask() {
        #expect(SecretField.mask("pmcp_MOCK-not-a-real-token-MOCK-not-a-real-token") == "pmcp_••••••••••••oken")
        #expect(SecretField.mask("abcdef").hasSuffix("cdef"))
    }
}

/// Counts every request that would change something on the daemon.
actor CountingAPI: ControlAPI {
    let base = MockControlAPI(simulatesActivity: false)
    private(set) var writes: [String] = []

    func status() async throws -> StatusResponse { try await base.status() }
    func updatePolicy(_ patch: PolicyPatch) async throws -> Policy { writes.append("policy"); return try await base.updatePolicy(patch) }
    func updateAgent(vm: String, _ patch: VmAgentPatch) async throws -> VmAgent { writes.append("agent"); return try await base.updateAgent(vm: vm, patch) }
    func power(vm: String, action: PowerAction) async throws -> ActionResult { writes.append("power"); return try await base.power(vm: vm, action: action) }
    func screen(vm: String, maxWidth: Int, format: ScreenFormat) async throws -> Data { try await base.screen(vm: vm, maxWidth: maxWidth, format: format) }
    func snapshots(vm: String) async throws -> [VMSnapshot] { try await base.snapshots(vm: vm) }
    func createSnapshot(vm: String, name: String, description: String?) async throws -> ActionResult { writes.append("snapshot"); return try await base.createSnapshot(vm: vm, name: name, description: description) }
    func revertSnapshot(vm: String, id: String) async throws -> ActionResult { writes.append("revert"); return try await base.revertSnapshot(vm: vm, id: id) }
    func deleteSnapshot(vm: String, id: String) async throws -> ActionResult { writes.append("delete"); return try await base.deleteSnapshot(vm: vm, id: id) }
    func inside(vm: String) async throws -> InsideInfo { try await base.inside(vm: vm) }
    func rotateInsideToken(vm: String) async throws -> InsideInfo { writes.append("rotate"); return try await base.rotateInsideToken(vm: vm) }
    func setUpInside(vm: String, agent: String) async throws -> SetupResult { writes.append("setup"); return try await base.setUpInside(vm: vm, agent: agent) }
    func password(vm: String) async throws -> PasswordInfo { try await base.password(vm: vm) }
    func setPassword(vm: String, user: String, password: String) async throws -> PasswordInfo { writes.append("password"); return try await base.setPassword(vm: vm, user: user, password: password) }
    func removePassword(vm: String) async throws -> PasswordInfo { writes.append("unpassword"); return try await base.removePassword(vm: vm) }
    func activity(limit: Int?, vm: String?, after: String?) async throws -> [ActivityEvent] { try await base.activity(limit: limit, vm: vm, after: after) }
    func agents() async throws -> [AgentInfo] { try await base.agents() }
    func connectAgent(id: String) async throws -> ActionResult { writes.append("connect"); return try await base.connectAgent(id: id) }
    func disconnectAgent(id: String) async throws -> ActionResult { writes.append("disconnect"); return try await base.disconnectAgent(id: id) }
    func doctor(vm: String?) async throws -> DoctorReport { try await base.doctor(vm: vm) }
}

@MainActor
@Suite("No accidental writes", .serialized)
struct NoAccidentalWriteTests {
    @Test("Echoed values never reach the daemon; real changes do, once")
    func noOps() async throws {
        let api = CountingAPI()
        let model = AppModel(mode: .snapshot)
        model.setAPI(api)
        model.connection = .connected
        await model.refreshStatus()
        let policy = try #require(model.policy)
        let windows = try #require(model.vm(MockFixtures.windowsID))

        // What SwiftUI bindings do when they write back the value they just read.
        model.setShowMenuBar(policy.showMenuBar)
        model.setAgentsPaused(policy.agentsPaused)
        model.setManageAllVMs(policy.manageAllVMs)
        model.setNotifyOnAgentStart(policy.notifyOnAgentStart)
        model.updatePolicy(PolicyPatch())
        model.setScreenshotSize(width: policy.screenshotMaxWidth, height: policy.screenshotMaxHeight)
        model.updateAgent(windows.uuid, VmAgentPatch(agentControl: windows.agent.agentControl, paused: windows.agent.paused))
        model.updateAgent(windows.uuid, VmAgentPatch())
        try await Task.sleep(for: .milliseconds(1000)) // past the screenshot-size debounce
        #expect(await api.writes.isEmpty)

        model.setAgentsPaused(!policy.agentsPaused)
        model.updateAgent(windows.uuid, VmAgentPatch(adminExec: !windows.agent.adminExec))
        try await Task.sleep(for: .milliseconds(300))
        #expect(await api.writes == ["policy", "agent"])
    }
}
