import SwiftUI

/// Everything about one VM: state and power, live screen, agent permissions,
/// sign-in password, snapshots and recent activity.
struct VMDetailView: View {
    @Environment(AppModel.self) private var model
    let uuid: String

    var body: some View {
        if let vm = model.vm(uuid) {
            Form {
                VMHeaderSection(vm: vm)
                Section {
                    ScreenPreview(vm: vm)
                        .listRowInsets(EdgeInsets(top: 10, leading: 10, bottom: 10, trailing: 10))
                } header: {
                    Text("Screen")
                }
                VMAgentSection(vm: vm)
                if vm.agent.insideAgent {
                    InsideAgentSection(vm: vm)
                }
                PasswordSection(vm: vm)
                SnapshotsSection(vm: vm)
                VMActivitySection(vm: vm)
            }
            .formStyle(.grouped)
            .contentMargins(.horizontal, 20, for: .scrollContent)
            .task(id: vm.key) {
                guard model.mode != .snapshot else { return }
                async let snapshots: Void = model.loadSnapshots(vm.uuid)
                async let history: Void = model.loadVMHistory(vm.uuid)
                _ = await (snapshots, history)
                if vm.agent.insideAgent, model.insideInfo(for: vm.uuid) == nil {
                    await model.loadInside(vm.uuid)
                }
            }
        }
    }
}

// MARK: - Header and power

struct VMHeaderSection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry

    var body: some View {
        Section {
            HStack(alignment: .center, spacing: 14) {
                OSTile(vm: vm, size: 48)
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        Text(vm.name)
                            .font(.title2.weight(.semibold))
                            .lineLimit(1)
                            .truncationMode(.tail)
                            .textSelection(.enabled)
                        if model.agentIsActive(on: vm) {
                            Tag(text: "Agent working", color: .accentColor, systemImage: "sparkle")
                                .fixedSize()
                                .layoutPriority(1)
                        }
                    }
                    Text(vm.osDisplayName)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 12)
                StateBadge(state: vm.powerState)
            }
            .padding(.vertical, 4)

            PowerControls(vm: vm)
            ScopedError(scope: .power(vm.uuid))

            LabeledContent("IP address") {
                if let ip = vm.ip {
                    CopyableValue(value: ip, label: "Copy IP address")
                } else {
                    Text(vm.powerState.isRunning ? "Not reported" : "None").foregroundStyle(.secondary)
                }
            }
            LabeledContent("Parallels Tools") {
                let readout = ToolsReadout.describe(vm)
                HStack(spacing: 5) {
                    if readout.warn {
                        Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                    }
                    Text(readout.text)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                .help(readout.help)
                .accessibilityLabel("Parallels Tools, \(readout.text)")
            }
            LabeledContent("UUID") {
                CopyableValue(value: vm.uuid, label: "Copy UUID")
                    .foregroundStyle(.secondary)
            }
        }
    }
}

struct PowerControls: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry
    @State private var confirmForceStop = false

    var body: some View {
        let state = vm.powerState
        let busy = model.isBusy(.power(vm.uuid)) || state.isTransitioning
        HStack(spacing: 8) {
            button("Start", "play.fill", .start, state)
            button("Shut Down", "power", .stop, state)
            button("Suspend", "moon.zzz", .suspend, state)
            button("Resume", "playpause.fill", .resume, state)
            button("Restart", "arrow.counterclockwise", .restart, state)
            Menu {
                Button("Pause") { model.power(.pause, vm: vm.uuid) }
                    .disabled(!state.allows(.pause) || busy || !model.isConnected)
                Divider()
                Button("Force Stop…", role: .destructive) { confirmForceStop = true }
                    .disabled(!state.allows(.kill) || !model.isConnected)
            } label: {
                Image(systemName: "ellipsis.circle")
            }
            .menuStyle(.borderlessButton)
            .menuIndicator(.hidden)
            .fixedSize()
            .help("More power options")
            Spacer(minLength: 0)
            if busy {
                ProgressView().controlSize(.small)
            }
        }
        .padding(.vertical, 2)
        .alert("Force “\(vm.name)” to stop?", isPresented: $confirmForceStop) {
            Button("Force Stop", role: .destructive) { model.power(.kill, vm: vm.uuid) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This is like pulling the plug: unsaved work inside the VM is lost. Use Shut Down when you can.")
        }
    }

    private func button(_ title: String, _ symbol: String, _ action: PowerAction, _ state: PowerState) -> some View {
        Button {
            model.power(action, vm: vm.uuid)
        } label: {
            Label(title, systemImage: symbol)
        }
        .disabled(!state.allows(action) || model.isBusy(.power(vm.uuid)) || state.isTransitioning || !model.isConnected)
        .help(help(for: action, state: state))
    }

    private func help(for action: PowerAction, state: PowerState) -> String {
        if state.allows(action) {
            switch action {
            case .start: return "Start the VM"
            case .stop: return "Shut the VM down gracefully"
            case .suspend: return "Save the VM’s memory to disk and stop it"
            case .resume: return "Continue where the VM left off"
            case .restart: return "Restart the VM gracefully"
            default: return ""
            }
        }
        return "Not available while the VM is \(state.label.lowercased())"
    }
}
