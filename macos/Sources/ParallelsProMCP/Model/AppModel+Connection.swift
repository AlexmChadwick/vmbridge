import AppKit
import Foundation

// Finding, starting and keeping the connection to the daemon.
extension AppModel {
    /// How long to wait for a freshly started daemon to answer.
    static let startupTimeout: TimeInterval = 30

    func refreshCLILocation() {
        guard mode == .live else { return }
        let location = DaemonDiscovery.locateCLI(
            override: cliPathOverride,
            paths: paths,
            bundled: DaemonDiscovery.bundledCLI()
        )
        if location != cliLocation { setCLILocation(location) }
        let hint = DaemonDiscovery.repositoryHint(paths: paths)
        if hint != repositoryHint { setRepositoryHint(hint) }
    }

    /// Connects to a running daemon, or (when `autoStart`) starts one.
    func establishConnection(autoStart: Bool) async {
        guard mode == .live, !isEstablishing, !isTerminating else { return }
        isEstablishing = true
        defer { isEstablishing = false }

        if await adoptRunningDaemon() { return }

        refreshCLILocation()
        guard cliLocation != nil else {
            if connection != .noCLI { connection = .noCLI }
            return
        }
        if supervisor.isChildRunning {
            // Our child is up but not answering yet (or any more); keep waiting for it.
            if connection != .starting && connection != .connected { connection = .starting }
            return
        }
        if autoStart {
            await launchDaemon()
        } else if case .notRunning = connection {
            // Already showing the banner; keep its message.
        } else if connection != .starting {
            connection = .notRunning(nil)
        }
    }

    /// Uses the daemon described by daemon.json if its process is alive and answers.
    @discardableResult
    func adoptRunningDaemon() async -> Bool {
        guard let info = DaemonDiscovery.readDaemonInfo(paths), DaemonDiscovery.isProcessAlive(info.pid) else {
            return false
        }
        let client = HTTPControlClient(port: info.port, token: info.controlToken)
        do {
            let fresh = try await client.status()
            adopt(client, info: info, status: fresh)
            return true
        } catch {
            if !error.isCancellation { errors[.daemon] = error.displayMessage }
            return false
        }
    }

    private func adopt(_ client: any ControlAPI, info: DaemonInfo?, status fresh: StatusResponse) {
        setAPI(client)
        setDaemonInfo(info)
        consecutiveFailures = 0
        connection = .connected
        errors[.daemon] = nil
        apply(fresh)
        let vmSummary = fresh.vms.map { "\($0.name) (\($0.state))" }.joined(separator: ", ")
        AppLog.connection.notice("Connected to daemon \(fresh.version ?? "?", privacy: .public) pid \(info?.pid ?? 0) on 127.0.0.1:\(info?.port ?? 0); Parallels \(fresh.parallels?.version ?? "?", privacy: .public); \(fresh.vms.count) VMs: \(vmSummary, privacy: .public)")
        guard mode == .live else { return }
        Task {
            await refreshActivity()
            if !agentsLoaded { await loadAgents() }
        }
    }

    /// For `--snapshot-source live`: connect to the running daemon (read-only) without
    /// ever starting one.
    func adoptRunningDaemonForSnapshots() async -> Bool {
        await adoptRunningDaemon()
    }

    func adoptMock(_ mock: MockControlAPI) {
        setAPI(mock)
        setDaemonInfo(MockFixtures.daemonInfo)
        connection = .connected
    }

    /// "Start daemon" in the banner.
    func startDaemon() {
        guard mode == .live else { return }
        Task { await launchDaemon() }
    }

    /// Runs `<cli> daemon run` as a child and waits for it to answer.
    func launchDaemon() async {
        guard mode == .live, !busy.contains(.daemonStart), !isTerminating else { return }
        setBusy(.daemonStart, true)
        defer { setBusy(.daemonStart, false) }

        if await adoptRunningDaemon() { return }
        refreshCLILocation()
        guard let cli = cliLocation else {
            connection = .noCLI
            return
        }

        connection = .starting
        if !supervisor.isChildRunning {
            AppLog.daemon.notice("Starting \(cli.url.path, privacy: .public) daemon run")
            do {
                try supervisor.launch(cli: cli.url)
            } catch {
                connection = .notRunning(DaemonProblem(
                    message: "Couldn’t start the daemon.",
                    detail: "\(cli.url.path): \(error.localizedDescription)"
                ))
                return
            }
        }

        let deadline = Date().addingTimeInterval(Self.startupTimeout)
        while Date() < deadline {
            try? await Task.sleep(for: .milliseconds(500))
            if isTerminating { return }
            if await adoptRunningDaemon() { return }
            if !supervisor.isChildRunning {
                let exit = supervisor.lastExit
                let how = exit.map { $0.wasSignal ? "was stopped by signal \($0.status)" : "exited with status \($0.status)" } ?? "exited"
                connection = .notRunning(DaemonProblem(
                    message: "The daemon \(how) right after starting.",
                    detail: supervisor.logTail()
                ))
                return
            }
        }
        connection = .notRunning(DaemonProblem(
            message: "The daemon didn’t answer within \(Int(Self.startupTimeout)) seconds. The app will keep checking.",
            detail: supervisor.logTail()
        ))
    }

    /// A status poll failed. Pick up a restarted daemon, or report the connection as lost.
    func statusFailed(_ error: any Error) async {
        guard mode == .live else {
            errors[.daemon] = error.displayMessage
            return
        }
        consecutiveFailures += 1
        // The daemon may have restarted on a new port or with a new token.
        if let info = DaemonDiscovery.readDaemonInfo(paths), info != daemonInfo, DaemonDiscovery.isProcessAlive(info.pid) {
            if await adoptRunningDaemon() { return }
        }
        var refused = false
        if case .unauthorized? = error as? ControlAPIError { refused = true }
        // One slow or dropped request isn't a lost daemon; two in a row, or a refused token, is.
        if consecutiveFailures >= 2 || refused {
            setAPI(nil)
            connection = .notRunning(DaemonProblem(message: "Lost the connection to the daemon.", detail: error.displayMessage))
        } else {
            errors[.daemon] = error.displayMessage
        }
    }

    /// The `daemon run` child died without being asked to.
    func daemonChildExitedUnexpectedly(_ exit: DaemonSupervisor.Exit) {
        guard mode == .live, !isTerminating else { return }
        AppLog.daemon.error("The daemon the app started exited (status \(exit.status), signal \(exit.wasSignal), after \(Int(exit.ranFor)) s)")
        // While starting, launchDaemon notices the exit and reports it with the log tail.
        if connection == .starting { return }
        let how = exit.wasSignal ? "was stopped by signal \(exit.status)" : "quit unexpectedly (status \(exit.status))"
        if daemonInfo == nil || connection == .connected {
            setAPI(nil)
        }
        connection = .notRunning(DaemonProblem(message: "The daemon \(how).", detail: supervisor.logTail()))
        // One automatic restart per minute for a daemon that had been running fine.
        if exit.ranFor > 20, Date().timeIntervalSince(lastAutoRestart) > 60 {
            lastAutoRestart = Date()
            Task { await launchDaemon() }
        }
    }

    // MARK: - Keep running in the background

    /// Installs (`daemon install`) or removes (`daemon uninstall`) the LaunchAgent.
    func setKeepRunningInBackground(_ enabled: Bool) {
        guard !busy.contains(.background) else { return }
        errors[.background] = nil
        if mode != .live {
            setBusy(.background, true)
            Task {
                try? await Task.sleep(for: .milliseconds(700))
                setKeepRunning(enabled)
                setBusy(.background, false)
            }
            return
        }
        refreshCLILocation()
        guard let cli = cliLocation else {
            errors[.background] = "The command-line tool isn’t installed, so the daemon can’t be set up to start at login."
            return
        }
        setBusy(.background, true)
        Task {
            defer { setBusy(.background, false) }
            if enabled {
                // Hand the port over: stop the app's own daemon before the LaunchAgent starts one.
                let hadChild = supervisor.isChildRunning
                if hadChild {
                    await supervisor.stopChild()
                    setAPI(nil)
                    connection = .starting
                }
                let result = await ProcessRunner.run(cli.url, arguments: ["daemon", "install"], timeout: 90)
                if result.succeeded {
                    setKeepRunning(true)
                    await waitForDaemonAfterInstall()
                } else {
                    errors[.background] = Self.describeFailure("daemon install", result, tool: cli.url.lastPathComponent)
                    if hadChild { await launchDaemon() } else { await establishConnection(autoStart: false) }
                }
            } else {
                let result = await ProcessRunner.run(cli.url, arguments: ["daemon", "uninstall"], timeout: 90)
                if result.succeeded {
                    setKeepRunning(false)
                    // The LaunchAgent's daemon is gone; the app needs one while it's open.
                    try? await Task.sleep(for: .milliseconds(500))
                    setAPI(nil)
                    await launchDaemon()
                } else {
                    errors[.background] = Self.describeFailure("daemon uninstall", result, tool: cli.url.lastPathComponent)
                }
            }
        }
    }

    private func waitForDaemonAfterInstall() async {
        let deadline = Date().addingTimeInterval(Self.startupTimeout)
        while Date() < deadline {
            if await adoptRunningDaemon() { return }
            try? await Task.sleep(for: .milliseconds(500))
        }
        // The LaunchAgent didn't bring a daemon up; run one ourselves so the app works.
        await launchDaemon()
    }

    static func describeFailure(_ command: String, _ result: ProcessResult, tool: String = "vmbridge") -> String {
        var message = result.timedOut
            ? "“\(tool) \(command)” didn’t finish in time."
            : "“\(tool) \(command)” failed (status \(result.status))."
        if !result.output.isEmpty {
            let lines = result.output.split(separator: "\n").suffix(6).joined(separator: "\n")
            message += "\n" + lines
        }
        return message
    }

    // MARK: - Choosing the CLI

    func chooseCLI(_ url: URL) {
        guard DaemonDiscovery.isExecutable(url) else {
            errors[.cli] = "“\(url.lastPathComponent)” isn’t an executable file."
            return
        }
        errors[.cli] = nil
        setCLIOverride(url.path)
        refreshCLILocation()
        if !isConnected { Task { await establishConnection(autoStart: true) } }
    }

    func resetCLIChoice() {
        errors[.cli] = nil
        setCLIOverride(nil)
        refreshCLILocation()
        if !isConnected { Task { await establishConnection(autoStart: true) } }
    }

    /// Onboarding's "Check Again".
    func recheckInstallation() {
        refreshCLILocation()
        Task { await establishConnection(autoStart: true) }
    }

    /// True when the user's chosen CLI path no longer points at an executable.
    var cliOverrideIsBroken: Bool {
        guard let cliPathOverride else { return false }
        return !DaemonDiscovery.isExecutable(URL(fileURLWithPath: (cliPathOverride as NSString).expandingTildeInPath))
    }

    // MARK: - Quitting

    /// Whether quitting has to wait for the app's own daemon to stop first.
    var needsToStopDaemonOnQuit: Bool {
        mode == .live && supervisor.isChildRunning && !keepRunningInBackground
    }

    /// Stops the app's child daemon (unless it should keep running) before the app quits.
    /// Synchronous on purpose; see `DaemonSupervisor.stopChildBlocking`.
    func prepareForTermination() {
        isTerminating = true
        statusLoop?.cancel()
        if needsToStopDaemonOnQuit {
            AppLog.daemon.notice("Quitting: stopping the daemon the app started (pid \(self.supervisor.childPID ?? 0))")
            supervisor.stopChildBlocking(timeout: 3)
            AppLog.daemon.notice("Quitting: the daemon has stopped")
        } else if mode == .live, supervisor.isChildRunning {
            AppLog.daemon.notice("Quitting: leaving the daemon running in the background")
        }
    }
}
