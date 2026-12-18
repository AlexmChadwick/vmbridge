import SwiftUI

struct OverviewView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Form {
            Section {
                OverviewStats()
            }

            Section {
                Toggle(isOn: Binding(get: { model.policy?.manageAllVMs ?? false }, set: { model.setManageAllVMs($0) })) {
                    Text("Let agents on this Mac manage all VMs")
                    Text("Adds creating, cloning, deleting and reconfiguring VMs, and deleting snapshots. What agents may do inside each VM is set on that VM’s page.")
                }
                Toggle(isOn: Binding(get: { model.agentsPaused }, set: { model.setAgentsPaused($0) })) {
                    Text("Pause all agents")
                    Text(model.agentsPaused
                         ? "Agents can’t act on any VM until you turn this off."
                         : "Stops every agent on every VM at once. Use it to take back control.")
                }
                .tint(.red)
                ScopedError(scope: .policy)
            } header: {
                Text("AI Agents")
            }
            .disabled(!model.isConnected)

            DaemonStatusSection()
            ParallelsStatusSection()
            GettingStartedSection()
        }
        .formStyle(.grouped)
        .contentMargins(.horizontal, 20, for: .scrollContent)
    }
}

/// VMs / running / actions today / active now.
struct OverviewStats: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        HStack(spacing: 0) {
            StatTile(
                value: "\(model.vms.count)",
                title: model.vms.count == 1 ? "Virtual machine" : "Virtual machines",
                detail: runningText
            )
            Divider().padding(.vertical, 4)
            StatTile(
                value: model.agentActionsTodayMayBeIncomplete ? "\(model.agentActionsToday)+" : "\(model.agentActionsToday)",
                title: "Agent actions today",
                detail: failedTodayText
            )
            Divider().padding(.vertical, 4)
            StatTile(
                value: activeValue,
                title: "Working now",
                detail: activeDetail,
                highlight: model.agentsActive && !model.agentsPaused
            )
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 4)
    }

    private var runningText: String {
        let running = model.vms.filter { $0.powerState.isRunning }.count
        return running == 0 ? "None running" : "\(running) running"
    }

    private var failedTodayText: String {
        let start = Calendar.current.startOfDay(for: model.clock)
        let failed = model.feed.events.filter { $0.isAgent && !$0.ok && ($0.date ?? .distantPast) >= start }.count
        return failed == 0 ? "No failures" : "\(failed) failed"
    }

    private var activeValue: String {
        if model.agentsPaused { return "Paused" }
        let names = model.activeVMNames()
        if !names.isEmpty { return "\(names.count) VM\(names.count == 1 ? "" : "s")" }
        return model.agentsActive ? "Active" : "Idle"
    }

    private var activeDetail: String {
        if model.agentsPaused { return "All agents paused" }
        let names = model.activeVMNames()
        if !names.isEmpty { return names.joined(separator: ", ") }
        return model.agentsActive ? "In the last few seconds" : "No agent activity right now"
    }
}

struct StatTile: View {
    let value: String
    let title: String
    let detail: String
    var highlight = false

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title)
                .font(.callout)
                .foregroundStyle(.secondary)
            Text(value)
                .font(.system(size: 26, weight: .semibold, design: .rounded))
                .foregroundStyle(highlight ? AnyShapeStyle(.tint) : AnyShapeStyle(.primary))
                .contentTransition(.numericText())
                .lineLimit(1)
                .minimumScaleFactor(0.6)
            Text(detail)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.tail)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 12)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(title), \(value), \(detail)")
    }
}

struct DaemonStatusSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Section {
            LabeledContent("Status") {
                HStack(spacing: 6) {
                    Circle().fill(statusColor).frame(width: 8, height: 8)
                        .accessibilityHidden(true)
                    Text(statusText)
                }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("Daemon status: \(statusText)")
            }
            if let version = model.daemonVersion {
                LabeledContent("Version", value: version)
            }
            if model.mcpURLs.isEmpty {
                LabeledContent("MCP endpoints") { Text("None").foregroundStyle(.secondary) }
            } else {
                ForEach(model.mcpURLs, id: \.self) { url in
                    LabeledContent {
                        CopyableValue(value: url, label: "Copy URL")
                    } label: {
                        Text("MCP endpoint")
                        Text(MCPEndpointLabel.label(for: url))
                    }
                }
            }
        } header: {
            Text("Daemon")
        } footer: {
            Text("Agents connect to these endpoints. The Agents page sets them up for you.")
                .footnoteStyle()
        }
    }

    private var statusText: String {
        DaemonConnectionPresentation.statusLabel(
            connection: model.connection,
            isMock: model.isMock,
            daemonStartedAt: APIDates.parse(model.status?.daemon?.startedAt)
        )
    }

    private var statusColor: Color {
        switch model.connection {
        case .connected: return model.isMock ? .purple : .green
        case .checking, .starting: return .blue
        case .notRunning, .noCLI: return .orange
        }
    }
}

struct ParallelsStatusSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let parallels = model.status?.parallels
        Section("Parallels Desktop") {
            LabeledContent("Version", value: parallels?.version.map(Self.versionName) ?? "Unknown")
            if let edition = parallels?.edition {
                LabeledContent("Edition", value: Self.editionName(edition))
            }
            LabeledContent("Virtualization SDK") {
                if parallels?.sdk == true {
                    Label("Available", systemImage: "checkmark.circle.fill")
                        .foregroundStyle(.green)
                        .accessibilityLabel("Virtualization SDK available")
                } else {
                    VStack(alignment: .trailing, spacing: 2) {
                        Label("Not available", systemImage: "exclamationmark.triangle.fill")
                            .foregroundStyle(.orange)
                            .accessibilityLabel("Virtualization SDK not available")
                        if let error = parallels?.sdkError {
                            Text(error)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .multilineTextAlignment(.trailing)
                                .textSelection(.enabled)
                        }
                    }
                }
            }
        }
    }

    /// "Desktop 27.0.1-58670" → "27.0.1-58670"
    nonisolated static func versionName(_ raw: String) -> String {
        raw.hasPrefix("Desktop ") ? String(raw.dropFirst("Desktop ".count)) : raw
    }

    nonisolated static func editionName(_ raw: String) -> String {
        let name = raw.prefix(1).uppercased() + raw.dropFirst()
        return name.lowercased().hasSuffix("edition") ? name : name + " Edition"
    }
}

struct GettingStartedSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Section("Get Started") {
            GettingStartedRow(
                systemImage: "sparkles",
                title: "Connect your AI agents",
                detail: "Add VMBridge to Claude Code, Codex, Cursor and others in one click.",
                actionTitle: "Open Agents"
            ) {
                model.selection = .agents
            }
            GettingStartedRow(
                systemImage: "shippingbox",
                title: "Let an agent work inside a VM",
                detail: "Turn on “Agent inside the VM” on a VM’s page. The agent there gets a token that only works for that VM.",
                actionTitle: model.vms.isEmpty ? nil : "Choose a VM"
            ) {
                let target = model.vms.first { $0.powerState.isRunning } ?? model.vms.first
                if let target { model.selection = .vm(target.uuid) }
            }
            GettingStartedRow(
                systemImage: "hand.raised",
                title: "Take back control anytime",
                detail: "Pause all agents here, from the menu bar, or with ⇧⌘P. Each VM also has its own switch.",
                actionTitle: nil,
                action: {}
            )
        }
    }
}

struct GettingStartedRow: View {
    let systemImage: String
    let title: String
    let detail: String
    let actionTitle: String?
    let action: () -> Void

    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            Image(systemName: systemImage)
                .font(.title3)
                .foregroundStyle(.tint)
                .frame(width: 28)
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.body.weight(.medium))
                Text(detail)
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 12)
            if let actionTitle {
                Button(actionTitle, action: action)
                    .fixedSize()
                    .layoutPriority(1)
            }
        }
        .padding(.vertical, 2)
    }
}
