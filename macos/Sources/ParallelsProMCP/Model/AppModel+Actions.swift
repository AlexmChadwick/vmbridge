import AppKit
import Foundation

// Everything the user can change. Switches update the UI immediately and roll back,
// with an inline error, if the daemon refuses.
extension AppModel {
    // MARK: - Policy

    func updatePolicy(_ patch: PolicyPatch) {
        guard let api, let original = policy else { return }
        // A binding echoing its current value (SwiftUI does this) must not write to the daemon.
        guard patch.applied(to: original) != original else { return }
        mutationRevision += 1
        updatePolicyLocally { $0 = patch.applied(to: $0) }
        if let showMenuBar = patch.showMenuBar { setCachedShowMenuBar(showMenuBar) }
        Task {
            do {
                let updated = try await api.updatePolicy(patch)
                updatePolicyLocally { $0 = updated }
                if cachedShowMenuBar != updated.showMenuBar { setCachedShowMenuBar(updated.showMenuBar) }
                errors[.policy] = nil
            } catch {
                updatePolicyLocally { $0 = patch.reverted($0, to: original) }
                if patch.showMenuBar != nil { setCachedShowMenuBar(original.showMenuBar) }
                errors[.policy] = error.displayMessage
            }
            mutationRevision += 1
        }
    }

    func setAgentsPaused(_ paused: Bool) { updatePolicy(PolicyPatch(agentsPaused: paused)) }
    func setManageAllVMs(_ on: Bool) { updatePolicy(PolicyPatch(manageAllVMs: on)) }
    func setNotifyOnAgentStart(_ on: Bool) { updatePolicy(PolicyPatch(notifyOnAgentStart: on)) }

    /// The menu-bar extra's switch. Works offline too: the choice is remembered and sent
    /// to the daemon when it's reachable.
    func setShowMenuBar(_ show: Bool) {
        if isConnected, policy != nil {
            updatePolicy(PolicyPatch(showMenuBar: show))
        } else {
            setCachedShowMenuBar(show)
        }
    }

    /// Screenshot size steppers: shown at once, sent after a short pause so a burst of
    /// clicks makes one request.
    func setScreenshotSize(width: Int? = nil, height: Int? = nil) {
        guard let current = policy else { return }
        let newWidth = width.map { min(max($0, 320), 7680) } ?? current.screenshotMaxWidth
        let newHeight = height.map { min(max($0, 240), 4320) } ?? current.screenshotMaxHeight
        guard newWidth != current.screenshotMaxWidth || newHeight != current.screenshotMaxHeight else { return }
        mutationRevision += 1
        updatePolicyLocally {
            $0.screenshotMaxWidth = newWidth
            $0.screenshotMaxHeight = newHeight
        }
        screenshotSizeCommit?.cancel()
        screenshotSizeCommit = Task {
            try? await Task.sleep(for: .milliseconds(700))
            guard !Task.isCancelled, let api else { return }
            do {
                let updated = try await api.updatePolicy(PolicyPatch(screenshotMaxWidth: newWidth, screenshotMaxHeight: newHeight))
                updatePolicyLocally { $0 = updated }
                errors[.policy] = nil
            } catch {
                if error.isCancellation { return }
                errors[.policy] = error.displayMessage
                await refreshStatusIgnoringRevision()
            }
            mutationRevision += 1
        }
    }

    /// Re-reads status even if local changes are pending (used after a failed change).
    func refreshStatusIgnoringRevision() async {
        guard let api, let fresh = try? await api.status() else { return }
        apply(fresh)
    }

    // MARK: - Per-VM agent settings

    func updateAgent(_ uuid: String, _ patch: VmAgentPatch) {
        guard let api, let original = vm(uuid)?.agent else { return }
        guard patch.applied(to: original) != original else { return }
        mutationRevision += 1
        updateVM(uuid) { $0.agent = patch.applied(to: $0.agent) }
        Task {
            do {
                let updated = try await api.updateAgent(vm: uuid, patch)
                updateVM(uuid) { $0.agent = updated }
                errors[.vmAgent(uuid)] = nil
                if patch.insideAgent == true || (updated.insideAgent && patch.insideAgent == nil && inside[VMKey.normalize(uuid)] == nil) {
                    await loadInside(uuid)
                } else if patch.insideAgent == false {
                    setInside(nil, for: uuid)
                }
            } catch {
                updateVM(uuid) { $0.agent = patch.reverted($0.agent, to: original) }
                errors[.vmAgent(uuid)] = error.displayMessage
            }
            mutationRevision += 1
        }
    }

    // MARK: - Power

    func power(_ action: PowerAction, vm uuid: String) {
        guard let api, !busy.contains(.power(uuid)) else { return }
        setBusy(.power(uuid), true)
        errors[.power(uuid)] = nil
        fastPollUntil = Date().addingTimeInterval(20)
        restartStatusLoop()
        Task {
            defer { setBusy(.power(uuid), false) }
            do {
                _ = try await api.power(vm: uuid, action: action)
            } catch {
                errors[.power(uuid)] = error.displayMessage
            }
            fastPollUntil = Date().addingTimeInterval(15)
            restartStatusLoop()
        }
    }

    // MARK: - Live screen

    /// Fetches one frame of the VM's screen.
    func refreshScreen(_ uuid: String) async {
        guard let api else { return }
        do {
            let data = try await api.screen(vm: uuid, maxWidth: Self.screenMaxWidth, format: .jpeg)
            guard let image = NSImage(data: data), image.isValid else {
                setScreen(nil, problem: .failed("The daemon sent an image this app couldn’t read."), for: uuid)
                return
            }
            setScreen(ScreenFrame(image: image, receivedAt: Date()), problem: nil, for: uuid)
        } catch {
            if error.isCancellation { return }
            if case .conflict(let message)? = error as? ControlAPIError {
                // 409 means "not running" — or, while it runs, that the capture failed.
                let running = vm(uuid)?.powerState.isRunning ?? false
                setScreen(nil, problem: running ? .failed(message ?? "Couldn’t capture the screen.") : .notRunning, for: uuid)
            } else {
                setScreen(nil, problem: .failed(error.displayMessage), for: uuid)
            }
        }
    }

    func screenFrame(for uuid: String) -> ScreenFrame? { screens[VMKey.normalize(uuid)] }
    func screenProblem(for uuid: String) -> ScreenProblem? { screenProblems[VMKey.normalize(uuid)] }

    // MARK: - Snapshots

    func snapshotsState(for uuid: String) -> SnapshotsState { snapshots[VMKey.normalize(uuid)] ?? SnapshotsState() }

    func loadSnapshots(_ uuid: String) async {
        guard let api else { return }
        setBusy(.snapshotsLoad(uuid), true)
        defer { setBusy(.snapshotsLoad(uuid), false) }
        do {
            let items = try await api.snapshots(vm: uuid)
            let sorted = items.sorted { ($0.parsedDate ?? .distantPast) > ($1.parsedDate ?? .distantPast) }
            setSnapshots(SnapshotsState(items: sorted, loaded: true), for: uuid)
            errors[.snapshots(uuid)] = nil
        } catch {
            if error.isCancellation { return }
            var state = snapshotsState(for: uuid)
            state.loaded = true
            setSnapshots(state, for: uuid)
            errors[.snapshots(uuid)] = error.displayMessage
        }
    }

    /// Returns true on success (the sheet closes).
    func takeSnapshot(_ uuid: String, name: String, description: String?) async -> Bool {
        await snapshotOperation(uuid) { api in
            try await api.createSnapshot(vm: uuid, name: name, description: description)
        }
    }

    func revertSnapshot(_ uuid: String, id: String) {
        Task {
            _ = await snapshotOperation(uuid) { api in try await api.revertSnapshot(vm: uuid, id: id) }
            restartStatusLoop()
        }
    }

    func deleteSnapshot(_ uuid: String, id: String) {
        Task { _ = await snapshotOperation(uuid) { api in try await api.deleteSnapshot(vm: uuid, id: id) } }
    }

    private func snapshotOperation(_ uuid: String, _ operation: (any ControlAPI) async throws -> ActionResult) async -> Bool {
        guard let api, !busy.contains(.snapshotOperation(uuid)) else { return false }
        setBusy(.snapshotOperation(uuid), true)
        defer { setBusy(.snapshotOperation(uuid), false) }
        errors[.snapshots(uuid)] = nil
        do {
            _ = try await operation(api)
            await loadSnapshots(uuid)
            return true
        } catch {
            // Reload first: a successful reload clears the scope's error, and this one must stay.
            await loadSnapshots(uuid)
            errors[.snapshots(uuid)] = error.displayMessage
            return false
        }
    }

    // MARK: - Agent inside the VM

    func insideInfo(for uuid: String) -> InsideInfo? { inside[VMKey.normalize(uuid)] }

    func loadInside(_ uuid: String) async {
        guard let api else { return }
        setBusy(.insideLoad(uuid), true)
        defer { setBusy(.insideLoad(uuid), false) }
        do {
            setInside(try await api.inside(vm: uuid), for: uuid)
            errors[.inside(uuid)] = nil
        } catch {
            if error.isCancellation { return }
            errors[.inside(uuid)] = error.displayMessage
        }
    }

    func rotateInsideToken(_ uuid: String) {
        guard let api, !busy.contains(.insideRotate(uuid)) else { return }
        setBusy(.insideRotate(uuid), true)
        Task {
            defer { setBusy(.insideRotate(uuid), false) }
            do {
                setInside(try await api.rotateInsideToken(vm: uuid), for: uuid)
                errors[.inside(uuid)] = nil
            } catch {
                errors[.inside(uuid)] = error.displayMessage
            }
        }
    }

    /// Writes an agent's MCP config inside the guest. Returns the daemon's report.
    func setUpInside(_ uuid: String, agent: String) async -> SetupResult {
        guard let api else { return SetupResult(ok: false, message: "Not connected to the daemon.", log: nil) }
        setBusy(.insideSetup(uuid), true)
        defer { setBusy(.insideSetup(uuid), false) }
        do {
            return try await api.setUpInside(vm: uuid, agent: agent)
        } catch {
            return SetupResult(ok: false, message: error.displayMessage, log: nil)
        }
    }

    // MARK: - Sign-in password

    /// Returns nil on success, else the error to show in the sheet.
    func setPassword(_ uuid: String, user: String, password: String) async -> String? {
        guard let api else { return "Not connected to the daemon." }
        setBusy(.password(uuid), true)
        defer { setBusy(.password(uuid), false) }
        do {
            let info = try await api.setPassword(vm: uuid, user: user, password: password)
            updateVM(uuid) {
                $0.agent.signinUser = info.user ?? user
                $0.agent.hasPassword = info.hasPassword
            }
            errors[.password(uuid)] = nil
            return nil
        } catch {
            return error.displayMessage
        }
    }

    func removePassword(_ uuid: String) {
        guard let api, !busy.contains(.password(uuid)) else { return }
        setBusy(.password(uuid), true)
        Task {
            defer { setBusy(.password(uuid), false) }
            do {
                let info = try await api.removePassword(vm: uuid)
                updateVM(uuid) {
                    $0.agent.signinUser = info.user
                    $0.agent.hasPassword = info.hasPassword
                }
                errors[.password(uuid)] = nil
            } catch {
                errors[.password(uuid)] = error.displayMessage
            }
        }
    }

    // MARK: - Agents on this Mac

    func loadAgents() async {
        guard let api, !busy.contains(.agentsLoad) else { return }
        setBusy(.agentsLoad, true)
        defer { setBusy(.agentsLoad, false) }
        do {
            setAgents(try await api.agents())
            errors[.agents] = nil
        } catch {
            if error.isCancellation { return }
            errors[.agents] = error.displayMessage
        }
    }

    func connectAgent(_ id: String, connect: Bool) {
        guard let api, !busy.contains(.agent(id)) else { return }
        setBusy(.agent(id), true)
        errors[.agent(id)] = nil
        agentMessages[id] = nil
        Task {
            defer { setBusy(.agent(id), false) }
            do {
                let result = connect ? try await api.connectAgent(id: id) : try await api.disconnectAgent(id: id)
                let name = agents.first { $0.id == id }?.name ?? AgentNames.displayName(for: id)
                agentMessages[id] = result.message ?? (connect
                    ? "Added. Quit and reopen \(name) to load it."
                    : "Removed from \(name).")
            } catch {
                errors[.agent(id)] = error.displayMessage
            }
            await loadAgents()
        }
    }

    // MARK: - Diagnostics

    func runDoctor(vm uuid: String?) async -> Result<DoctorReport, ControlAPIError> {
        guard let api else { return .failure(.unreachable("The app isn’t connected.")) }
        do {
            return .success(try await api.doctor(vm: uuid))
        } catch let error as ControlAPIError {
            return .failure(error)
        } catch {
            return .failure(.unreachable(error.localizedDescription))
        }
    }

    // MARK: - Per-VM history

    func loadVMHistory(_ uuid: String) async {
        guard let api else { return }
        if let events = try? await api.activity(limit: 20, vm: uuid, after: nil) {
            setVMHistory(events, for: uuid)
        }
    }
}
