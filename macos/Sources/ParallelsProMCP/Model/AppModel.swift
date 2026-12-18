import AppKit
import Observation
import SwiftUI

enum SidebarItem: Hashable, Sendable {
    case overview
    case activity
    case vm(String)
    case agents
    case settings
}

enum ConnectionState: Equatable {
    /// Looking for a running daemon (first moments after launch).
    case checking
    /// The app launched `daemon run` (or installed the LaunchAgent) and is waiting for it.
    case starting
    case connected
    /// The CLI exists but no daemon answers; `problem` says why the last attempt failed.
    case notRunning(DaemonProblem?)
    /// The command-line tool isn't installed: show onboarding.
    case noCLI
}

struct DaemonProblem: Equatable {
    var message: String
    var detail: String?
}

/// Where an error is shown inline.
enum ErrorScope: Hashable {
    case policy, activity, agents, background, daemon, cli
    case vmAgent(String), power(String), snapshots(String), inside(String), password(String)
    case agent(String)
}

/// What is in flight, so buttons can show progress and avoid double submits.
enum BusyKey: Hashable {
    case background, daemonStart, refreshing, agentsLoad
    case power(String), snapshotsLoad(String), snapshotOperation(String)
    case insideLoad(String), insideSetup(String), insideRotate(String)
    case password(String), agent(String)
}

struct SnapshotsState: Equatable {
    var items: [VMSnapshot] = []
    var loaded = false
}

struct ScreenFrame {
    var image: NSImage
    var receivedAt: Date
}

enum ScreenProblem: Equatable {
    case notRunning
    case failed(String)
}

/// App-wide state: the connection to the daemon, the data it serves, and what the UI shows.
@MainActor
@Observable
final class AppModel {
    enum Mode: Equatable {
        /// Talks to the real daemon.
        case live
        /// `--mock`: built-in sample data with simulated agent activity, no daemon.
        case mock
        /// `--render-snapshots`: sample data, frozen, no polling.
        case snapshot
    }

    let mode: Mode
    let paths: StatePaths
    let supervisor: DaemonSupervisor
    let notifications = NotificationService()
    @ObservationIgnored let defaults: UserDefaults
    @ObservationIgnored private(set) var api: (any ControlAPI)?

    // MARK: Connection

    var connection: ConnectionState = .checking {
        didSet {
            if connection != oldValue, mode != .snapshot {
                AppLog.connection.notice("Connection: \(self.connection.logDescription, privacy: .public)")
            }
        }
    }
    private(set) var daemonInfo: DaemonInfo?
    private(set) var cliLocation: CLILocation?
    private(set) var repositoryHint: URL?

    // MARK: Data from the daemon

    private(set) var status: StatusResponse?
    private(set) var feed = ActivityFeed()
    private(set) var agents: [AgentInfo] = []
    private(set) var agentsLoaded = false
    /// The daemon's message after Add/Remove, per agent id.
    var agentMessages: [String: String] = [:]
    private(set) var snapshots: [String: SnapshotsState] = [:]
    private(set) var inside: [String: InsideInfo] = [:]
    private(set) var vmHistory: [String: [ActivityEvent]] = [:]
    private(set) var screens: [String: ScreenFrame] = [:]
    private(set) var screenProblems: [String: ScreenProblem] = [:]

    // MARK: UI state

    var selection: SidebarItem? = .overview
    /// Normalized VM key the Activity screen is filtered to, nil for all.
    var activityVMFilter: String?
    var activitySelection: ActivityEvent.ID?
    /// Bumped by Agents › Run Diagnostics… to open the sheet on the Settings page.
    var diagnosticsRequest = 0
    var errors: [ErrorScope: String] = [:]
    private(set) var busy: Set<BusyKey> = []
    /// Normalized keys of VMs an agent acted on in the last `recentWindow` seconds.
    private(set) var recentAgentVMs: Set<String> = []
    private(set) var agentsActive = false
    /// Re-read once a minute, for "today" counts and relative times.
    private(set) var clock = Date()

    // MARK: Windows

    var mainWindowVisible = false { didSet { if mainWindowVisible != oldValue { windowVisibilityChanged() } } }
    var mainWindowKey = false
    var settingsWindowVisible = false { didSet { if settingsWindowVisible != oldValue { windowVisibilityChanged() } } }

    // MARK: Persisted preferences

    private(set) var keepRunningInBackground: Bool
    private(set) var cliPathOverride: String?
    /// Last known `policy.show_menu_bar`, so the menu-bar extra matches before the daemon answers.
    private(set) var cachedShowMenuBar: Bool

    // MARK: Internals

    /// Set by the main window so menus and notifications can bring it back.
    @ObservationIgnored var openMainWindow: (() -> Void)?
    @ObservationIgnored var statusLoop: Task<Void, Never>?
    @ObservationIgnored private var backgroundLoops: [Task<Void, Never>] = []
    /// Bumped by every local change; a status poll that raced one is discarded.
    @ObservationIgnored var mutationRevision = 0
    @ObservationIgnored var consecutiveFailures = 0
    @ObservationIgnored var fastPollUntil = Date.distantPast
    @ObservationIgnored var lastAutoRestart = Date.distantPast
    @ObservationIgnored var isEstablishing = false
    @ObservationIgnored var isTerminating = false
    @ObservationIgnored var screenshotSizeCommit: Task<Void, Never>?
    @ObservationIgnored private var started = false

    static let recentWindow: TimeInterval = 10
    static let historyLimit = 500
    static let screenMaxWidth = 960

    init(mode: Mode, environment: [String: String] = ProcessInfo.processInfo.environment) {
        self.mode = mode
        let defaults: UserDefaults
        switch mode {
        case .live: defaults = .standard
        case .mock, .snapshot: defaults = UserDefaults(suiteName: "com.vmbridge.app.mock") ?? .standard
        }
        self.defaults = defaults
        paths = StatePaths.standard(environment: environment)
        supervisor = DaemonSupervisor(logURL: paths.appDaemonLog)
        keepRunningInBackground = defaults.bool(forKey: Keys.keepRunning)
        cliPathOverride = defaults.string(forKey: Keys.cliOverride)
        cachedShowMenuBar = defaults.object(forKey: Keys.showMenuBar) as? Bool ?? true

        supervisor.onUnexpectedExit = { [weak self] exit in
            self?.daemonChildExitedUnexpectedly(exit)
        }
        notifications.onOpenVM = { [weak self] vm in
            guard let self else { return }
            if let vm, let match = self.vms.first(where: { $0.key == VMKey.normalize(vm) }) {
                self.selection = .vm(match.uuid)
            }
            self.showMainWindow()
        }
    }

    enum Keys {
        static let keepRunning = "keepRunningInBackground"
        static let cliOverride = "cliPathOverride"
        static let showMenuBar = "lastKnownShowMenuBar"
    }

    // MARK: - Derived state

    var policy: Policy? { status?.policy }
    var vms: [VmEntry] { status?.vms ?? [] }
    var isConnected: Bool { connection == .connected && api != nil }
    var isMock: Bool { mode == .mock || (mode == .snapshot && !liveSnapshot) }
    /// `--render-snapshots … --snapshot-source live`: snapshot mode reading the real daemon.
    @ObservationIgnored var liveSnapshot = false
    var hasData: Bool { status != nil }

    func vm(_ uuid: String) -> VmEntry? {
        let key = VMKey.normalize(uuid)
        return vms.first { $0.key == key }
    }

    func isBusy(_ key: BusyKey) -> Bool { busy.contains(key) }

    var showMenuBar: Bool { status?.policy.showMenuBar ?? cachedShowMenuBar }
    var agentsPaused: Bool { status?.policy.agentsPaused ?? false }

    var mcpURLs: [String] {
        let fromStatus = status?.daemon?.mcpUrls ?? []
        return fromStatus.isEmpty ? (daemonInfo?.mcpURLs ?? []) : fromStatus
    }

    var hostToken: String? { daemonInfo?.hostToken }
    var daemonVersion: String? { status?.version ?? daemonInfo?.version }
    var daemonPort: Int? { status?.daemon?.port ?? daemonInfo?.port }
    var anyWindowVisible: Bool { mainWindowVisible || settingsWindowVisible }

    var statusInterval: TimeInterval {
        if Date() < fastPollUntil { return 1 }
        return anyWindowVisible ? 3 : 15
    }

    func agentIsActive(on vm: VmEntry) -> Bool { recentAgentVMs.contains(vm.key) }

    func activeVMNames() -> [String] {
        vms.filter { recentAgentVMs.contains($0.key) }.map(\.name)
    }

    var agentActionsToday: Int {
        feed.agentActionCount(since: Calendar.current.startOfDay(for: clock))
    }

    var agentActionsTodayMayBeIncomplete: Bool {
        feed.countMayBeIncomplete(since: Calendar.current.startOfDay(for: clock))
    }

    /// Up to `limit` recent events for a VM, newest first: the live feed merged with the
    /// per-VM history fetched when its page opened.
    func recentEvents(forVM uuid: String, limit: Int = 20) -> [ActivityEvent] {
        let live = feed.events(forVM: uuid, limit: limit)
        let history = vmHistory[VMKey.normalize(uuid)] ?? []
        var seen = Set<String>()
        var merged: [ActivityEvent] = []
        for event in live + history where seen.insert(event.contentKey).inserted {
            merged.append(event)
        }
        merged.sort { ($0.date ?? .distantPast) > ($1.date ?? .distantPast) }
        return Array(merged.prefix(limit))
    }

    func clientName(_ event: ActivityEvent) -> String? { event.clientName(agents: agents) }

    // MARK: Menu bar

    var menuHeadline: String {
        switch connection {
        case .noCLI: return "Command-line tool not installed"
        case .checking: return "Connecting…"
        case .starting: return "Starting the daemon…"
        case .notRunning: return "Daemon not running"
        case .connected: break
        }
        if agentsPaused { return "Agents paused" }
        let names = activeVMNames()
        switch names.count {
        case 0: return agentsActive ? "Agents active" : "Idle"
        case 1: return "Agents active on \(names[0])"
        case 2: return "Agents active on \(names[0]) and \(names[1])"
        default: return "Agents active on \(names.count) VMs"
        }
    }

    /// Steady, not blinking: every icon change makes AppKit redraw the status item on each
    /// display and Space, which costs ~10% of a core at two frames a second.
    var menuBarSymbol: String {
        if agentsPaused { return "pause.circle" }
        return agentsActive ? "cpu.fill" : "cpu"
    }

    // MARK: - Lifecycle

    /// Starts discovery and polling. Called once the app has finished launching.
    func start() {
        guard !started else { return }
        started = true
        switch mode {
        case .live:
            notifications.install()
            refreshCLILocation()
            Task { await establishConnection(autoStart: true) }
        case .mock:
            notifications.install()
            adoptMock(MockControlAPI(simulatesActivity: true))
            Task { await loadAgents() }
        case .snapshot:
            return
        }
        startLoops()
    }

    private func startLoops() {
        restartStatusLoop()
        backgroundLoops.append(Task { [weak self] in
            while !Task.isCancelled {
                await self?.refreshActivity()
                try? await Task.sleep(for: .seconds(2))
            }
        })
        backgroundLoops.append(Task { [weak self] in
            while !Task.isCancelled {
                self?.tick()
                try? await Task.sleep(for: .seconds(1))
            }
        })
    }

    /// (Re)starts the status loop so its next poll happens now.
    func restartStatusLoop() {
        guard mode != .snapshot, started else { return }
        statusLoop?.cancel()
        statusLoop = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.statusTick()
                try? await Task.sleep(for: .seconds(self.statusInterval))
            }
        }
    }

    private func windowVisibilityChanged() {
        // Coming back into view: refresh now rather than at the end of a 15 s nap.
        if anyWindowVisible { restartStatusLoop() }
    }

    private func statusTick() async {
        switch mode {
        case .snapshot:
            return
        case .mock:
            await refreshStatus()
        case .live:
            if api != nil {
                await refreshStatus()
            } else if connection != .starting {
                await establishConnection(autoStart: false)
            }
        }
    }

    /// Runs once a second: ages the "agent active" indicators and the "today" clock.
    private func tick() {
        let now = Date()
        recomputeRecency(now: now)
        if now.timeIntervalSince(clock) >= 60 {
            clock = now
        }
    }

    func recomputeRecency(now: Date = Date()) {
        let cutoff = now.addingTimeInterval(-Self.recentWindow)
        var recent = feed.vmsWithAgentActivity(since: cutoff)
        for vm in vms {
            if let last = vm.lastActivity, last.isAgent, let date = last.date, date >= cutoff {
                recent.insert(vm.key)
            }
        }
        // A paused VM (or every VM, when all agents are paused) isn't being worked on,
        // whatever happened in the seconds before the pause.
        let paused = Set(vms.filter { $0.agent.paused }.map(\.key))
        recent.subtract(paused)
        if recent != recentAgentVMs { recentAgentVMs = recent }
        let active = !agentsPaused && (!recent.isEmpty || feed.hasAgentActivity(since: cutoff, excludingVMs: paused))
        if active != agentsActive { agentsActive = active }
    }

    func showMainWindow(selecting item: SidebarItem? = nil) {
        if let item { selection = item }
        NSApp.activate()
        if let openMainWindow {
            openMainWindow()
        } else if let window = NSApp.windows.first(where: { $0.identifier?.rawValue == "main" || $0.title == "VMBridge" }) {
            window.makeKeyAndOrderFront(nil)
        }
    }

    // MARK: - Polling

    func refreshStatus() async {
        guard let api else { return }
        let revision = mutationRevision
        do {
            let fresh = try await api.status()
            consecutiveFailures = 0
            if connection != .connected { connection = .connected }
            if errors[.daemon] != nil { errors[.daemon] = nil }
            // A local change landed while this poll was in flight; its answer may predate it.
            guard revision == mutationRevision else { return }
            apply(fresh)
        } catch {
            if error.isCancellation { return }
            await statusFailed(error)
        }
    }

    func apply(_ fresh: StatusResponse) {
        if status != fresh { status = fresh }
        if cachedShowMenuBar != fresh.policy.showMenuBar {
            cachedShowMenuBar = fresh.policy.showMenuBar
            defaults.set(fresh.policy.showMenuBar, forKey: Keys.showMenuBar)
        }
    }

    func refreshActivity() async {
        guard let api, isConnected else { return }
        let isHistory = !feed.hasLoadedHistory
        do {
            let batch = try await api.activity(
                limit: Self.historyLimit,
                vm: nil,
                after: isHistory ? nil : feed.lastTimestamp
            )
            guard !batch.isEmpty || isHistory else {
                if errors[.activity] != nil { errors[.activity] = nil }
                return
            }
            var updated = feed
            let newSessions = updated.ingest(batch, isHistory: isHistory, requestedLimit: Self.historyLimit)
            if updated != feed { feed = updated }
            if errors[.activity] != nil { errors[.activity] = nil }
            recomputeRecency()
            announce(newSessions)
            reactToNewEvents(isHistory ? [] : batch)
        } catch {
            if error.isCancellation { return }
            errors[.activity] = error.displayMessage
        }
    }

    private func announce(_ newSessions: [ActivityEvent]) {
        guard !newSessions.isEmpty, policy?.notifyOnAgentStart == true else { return }
        for event in newSessions {
            let name = event.vmName ?? event.vm.flatMap { vm($0)?.name } ?? "a VM"
            let agents = self.agents
            Task { await notifications.notifyAgentStarted(event, vmName: name, agents: agents) }
        }
    }

    /// Keeps open pages current when agents change things behind the app's back.
    private func reactToNewEvents(_ events: [ActivityEvent]) {
        var snapshotVMs = Set<String>()
        var powerChanged = false
        for event in events {
            guard let vm = event.vm else { continue }
            let action = event.action.lowercased()
            if action.contains("snapshot") || action.contains("checkpoint") { snapshotVMs.insert(VMKey.normalize(vm)) }
            if action.contains("start") || action.contains("stop") || action.contains("suspend")
                || action.contains("resume") || action.contains("restart") || action.contains("power") {
                powerChanged = true
            }
        }
        for key in snapshotVMs where snapshots[key]?.loaded == true {
            if let uuid = vm(key)?.uuid { Task { await loadSnapshots(uuid) } }
        }
        if powerChanged { restartStatusLoop() }
    }

    /// ⌘R: everything, now.
    func refreshAll() {
        guard !busy.contains(.refreshing) else { return }
        busy.insert(.refreshing)
        Task {
            defer { busy.remove(.refreshing) }
            if mode == .live, api == nil {
                await establishConnection(autoStart: false)
            }
            await refreshStatus()
            await refreshActivity()
            await loadAgents()
            if case .vm(let uuid)? = selection {
                await loadSnapshots(uuid)
                if vm(uuid)?.agent.insideAgent == true { await loadInside(uuid) }
            }
        }
    }

    // MARK: - Busy bookkeeping

    func setBusy(_ key: BusyKey, _ value: Bool) {
        if value { busy.insert(key) } else { busy.remove(key) }
    }

    // MARK: - Snapshot mode

    /// Loads everything the snapshot renderer shows, from the mock, without polling.
    func prepareForSnapshots() async {
        let mock = MockControlAPI(simulatesActivity: false)
        adoptMock(mock)
        await refreshStatus()
        await refreshActivity()
        await loadAgents()
        for vm in vms {
            await loadSnapshots(vm.uuid)
            await loadVMHistory(vm.uuid)
            if vm.agent.insideAgent { await loadInside(vm.uuid) }
            if vm.powerState.isRunning { await refreshScreen(vm.uuid) }
        }
        await notifications.refreshAuthorization()
        recomputeRecency()
    }

    /// Loads the real daemon's data for `--snapshot-source live`. Only GET requests:
    /// nothing here changes a setting, a VM or the daemon.
    func prepareForLiveSnapshots() async -> Bool {
        liveSnapshot = true
        guard await adoptRunningDaemonForSnapshots() else { return false }
        await refreshActivity()
        await loadAgents()
        for vm in vms {
            await loadSnapshots(vm.uuid)
            await loadVMHistory(vm.uuid)
            if vm.agent.insideAgent { await loadInside(vm.uuid) }
            if vm.powerState.isRunning { await refreshScreen(vm.uuid) }
        }
        await notifications.refreshAuthorization()
        recomputeRecency()
        return true
    }

    /// Replaces the model's data for snapshot variations (e.g. "agents paused").
    func setStatusForSnapshots(_ transform: (inout StatusResponse) -> Void) {
        guard var current = status else { return }
        transform(&current)
        status = current
        recomputeRecency()
    }

    func setConnectionForSnapshots(_ state: ConnectionState, keepData: Bool) {
        connection = state
        if !keepData { status = nil }
        recomputeRecency()
    }

    // MARK: - Internals shared with extensions

    func setStatus(_ new: StatusResponse?) { status = new }
    func setFeed(_ new: ActivityFeed) { feed = new }
    func setAgents(_ list: [AgentInfo]) {
        if agents != list { agents = list }
        agentsLoaded = true
    }
    func setSnapshots(_ state: SnapshotsState, for uuid: String) { snapshots[VMKey.normalize(uuid)] = state }
    func setInside(_ info: InsideInfo?, for uuid: String) { inside[VMKey.normalize(uuid)] = info }
    func setVMHistory(_ events: [ActivityEvent], for uuid: String) { vmHistory[VMKey.normalize(uuid)] = events }
    func setScreen(_ frame: ScreenFrame?, problem: ScreenProblem?, for uuid: String) {
        let key = VMKey.normalize(uuid)
        if let frame { screens[key] = frame }
        if screenProblems[key] != problem { screenProblems[key] = problem }
    }
    func setAPI(_ new: (any ControlAPI)?) { api = new }
    func setDaemonInfo(_ info: DaemonInfo?) { daemonInfo = info }
    func setCLILocation(_ location: CLILocation?) { cliLocation = location }
    func setRepositoryHint(_ url: URL?) { repositoryHint = url }
    func setKeepRunning(_ value: Bool) {
        keepRunningInBackground = value
        defaults.set(value, forKey: Keys.keepRunning)
    }
    func setCLIOverride(_ value: String?) {
        cliPathOverride = value
        if let value { defaults.set(value, forKey: Keys.cliOverride) } else { defaults.removeObject(forKey: Keys.cliOverride) }
    }
    func setCachedShowMenuBar(_ value: Bool) {
        cachedShowMenuBar = value
        defaults.set(value, forKey: Keys.showMenuBar)
    }
    func updateVM(_ uuid: String, _ transform: (inout VmEntry) -> Void) {
        guard var current = status, let index = current.vms.firstIndex(where: { $0.key == VMKey.normalize(uuid) }) else { return }
        transform(&current.vms[index])
        status = current
    }
    func updatePolicyLocally(_ transform: (inout Policy) -> Void) {
        guard var current = status else { return }
        transform(&current.policy)
        status = current
    }
}
