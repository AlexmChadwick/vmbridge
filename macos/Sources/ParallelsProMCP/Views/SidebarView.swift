import SwiftUI

struct SidebarView: View {
    @Environment(AppModel.self) private var model
    /// Window slot for this column. The list's ideal height is the outline,
    /// about 1200pt, and `.frame(maxHeight: .infinity)` does not replace that
    /// ideal size. The split view was centering that tall column in the window.
    @State private var windowContentHeight: CGFloat = 0

    var body: some View {
        @Bindable var model = model
        List(selection: $model.selection) {
            ForEach(SidebarDestination.top) { destination in
                Label(destination.title, systemImage: destination.systemImage)
                    .tag(destination.item)
            }
            Section("Virtual Machines") {
                if model.vms.isEmpty {
                    Text(emptyText)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .selectionDisabled()
                } else {
                    ForEach(model.vms) { vm in
                        VMSidebarRow(
                            vm: vm,
                            agentActive: model.agentIsActive(on: vm),
                            globallyPaused: model.agentsPaused
                        )
                        .tag(SidebarItem.vm(vm.uuid))
                    }
                }
            }
            Section("Setup") {
                ForEach(SidebarDestination.bottom) { destination in
                    Label(destination.title, systemImage: destination.systemImage)
                        .tag(destination.item)
                }
            }
        }
        .listStyle(.sidebar)
        .defaultScrollAnchor(.top)
        // Take the proposed height and scroll. Without a bounded proposal the
        // list reports its document height and the column grows to match.
        .frame(maxHeight: .infinity)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            SidebarFooter()
        }
        .frame(
            minHeight: windowContentHeight > 1 ? windowContentHeight : nil,
            idealHeight: windowContentHeight > 1 ? windowContentHeight : nil,
            maxHeight: windowContentHeight > 1 ? windowContentHeight : .infinity,
            alignment: .top
        )
        .background {
            SidebarLayoutDebug { height in
                guard height > 1, abs(height - windowContentHeight) > 0.5 else { return }
                windowContentHeight = height
            }
        }
    }

    private var emptyText: String {
        switch model.connection {
        case .connected: return "No virtual machines"
        case .noCLI: return "Not set up yet"
        default: return "Waiting for the daemon"
        }
    }
}

/// The fixed sidebar destinations.
struct SidebarDestination: Identifiable {
    let item: SidebarItem
    let title: String
    let systemImage: String

    var id: String { title }
    var label: Label<Text, Image> { Label(title, systemImage: systemImage) }

    static let top = [
        SidebarDestination(item: .overview, title: "Overview", systemImage: "gauge.with.dots.needle.33percent"),
        SidebarDestination(item: .activity, title: "Activity", systemImage: "list.bullet.rectangle.portrait"),
    ]

    static let bottom = [
        SidebarDestination(item: .agents, title: "Agents", systemImage: "sparkles"),
        SidebarDestination(item: .settings, title: "Settings", systemImage: "gearshape"),
    ]
}

/// One VM in the sidebar: OS symbol, name, state, and a badge while an agent is at work.
struct VMSidebarRow: View {
    let vm: VmEntry
    let agentActive: Bool
    let globallyPaused: Bool

    var body: some View {
        Label {
            HStack(spacing: 6) {
                VStack(alignment: .leading, spacing: 1) {
                    Text(vm.name)
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Text(statusLine)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 4)
                if agentActive {
                    Image(systemName: "sparkle")
                        .font(.caption.weight(.bold))
                        .foregroundStyle(.tint)
                        .help("An agent is working on this VM")
                        .accessibilityLabel("Agent active")
                }
                if vm.agent.paused, !globallyPaused {
                    Image(systemName: "pause.circle.fill")
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .help("You’ve taken back control of this VM")
                        .accessibilityLabel("Agents paused on this VM")
                }
                StateDot(state: vm.powerState)
            }
        } icon: {
            Image(systemName: vm.osSymbol)
        }
        .accessibilityElement(children: .combine)
    }

    private var statusLine: String {
        if agentActive { return "Agent working" }
        if !vm.agent.agentControl { return "\(vm.powerState.label) · agents off" }
        if vm.agent.paused { return "\(vm.powerState.label) · agents paused" }
        return vm.powerState.label
    }
}

/// Daemon status at the bottom of the sidebar.
struct SidebarFooter: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        HStack(spacing: 7) {
            Circle()
                .fill(color)
                .frame(width: 7, height: 7)
            Text(text)
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .help(help)
    }

    private var text: String {
        switch model.connection {
        case .connected:
            if model.isMock { return "Sample data (--mock)" }
            if let version = model.daemonVersion { return "Daemon running · v\(version)" }
            return "Daemon running"
        case .checking: return "Connecting…"
        case .starting: return "Starting daemon…"
        case .notRunning: return "Daemon not running"
        case .noCLI: return "Command-line tool not installed"
        }
    }

    private var color: Color {
        switch model.connection {
        case .connected: return model.isMock ? .purple : .green
        case .checking, .starting: return .blue
        case .notRunning: return .orange
        case .noCLI: return .red
        }
    }

    private var help: String {
        if model.isMock { return "Running on built-in sample data; nothing here talks to Parallels Desktop." }
        if let port = model.daemonPort, model.isConnected { return "Connected to 127.0.0.1:\(port)" }
        return text
    }
}
