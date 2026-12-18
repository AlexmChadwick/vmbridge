import SwiftUI

enum AppSceneID {
    static let main = "main"
}

/// The main window: sidebar + detail.
struct RootView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openWindow) private var openWindow
    /// Fresh on every launch. A restored collapsed column is what put the
    /// sidebar offscreen; pinning `.all` keeps it visible at every window size.
    @State private var columnVisibility = NavigationSplitViewVisibility.all

    var body: some View {
        NavigationSplitView(columnVisibility: $columnVisibility) {
            SidebarView()
                .navigationSplitViewColumnWidth(min: 210, ideal: 240, max: 340)
        } detail: {
            DetailView()
        }
        .navigationSplitViewStyle(.balanced)
        // An opaque toolbar. A transparent one lets the form scroll through
        // the title (the faded "Parallels Tools" row behind the VM name).
        .toolbarBackground(.visible, for: .windowToolbar)
        .toolbar { MainToolbar() }
        .background {
            WindowObserver { visible, key in
                if model.mainWindowVisible != visible { model.mainWindowVisible = visible }
                if model.mainWindowKey != key { model.mainWindowKey = key }
            }
        }
        .onAppear {
            columnVisibility = .all
            model.openMainWindow = { openWindow(id: AppSceneID.main) }
        }
        .onChange(of: columnVisibility) { _, newValue in
            guard newValue != .all else { return }
            columnVisibility = .all
        }
    }
}

/// Toolbar items shared by every screen.
struct MainToolbar: ToolbarContent {
    @Environment(AppModel.self) private var model

    var body: some ToolbarContent {
        ToolbarItemGroup(placement: .primaryAction) {
            Button {
                model.setAgentsPaused(!model.agentsPaused)
            } label: {
                Image(systemName: model.agentsPaused ? "play.circle" : "pause.circle")
            }
            .help(model.agentsPaused ? "Resume agents (⇧⌘P)" : "Pause agents (⇧⌘P)")
            .accessibilityLabel(model.agentsPaused ? "Resume Agents" : "Pause Agents")
            .accessibilityHint(model.agentsPaused ? "Allows agents to act on VMs again" : "Stops every agent on every VM")
            .disabled(!model.isConnected)

            Button {
                model.refreshAll()
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .help("Refresh (⌘R)")
            .accessibilityLabel("Refresh")
            .accessibilityHint("Reloads VMs, activity, and agent status from the daemon")
            .disabled(model.isBusy(.refreshing))
        }
    }
}

/// Picks the screen for the sidebar selection, under any notices.
struct DetailView: View {
    @Environment(AppModel.self) private var model

    private var selection: SidebarItem { model.selection ?? .overview }

    var body: some View {
        VStack(spacing: 0) {
            NoticeStack()
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .clipped()
        }
        .navigationTitle(title)
        .navigationSubtitle(subtitle)
        .toolbarBackground(.visible, for: .windowToolbar)
    }

    @ViewBuilder
    private var content: some View {
        switch AppShellPresentation.primaryContent(
            connection: model.connection,
            hasData: model.hasData,
            selection: selection
        ) {
        case .onboarding:
            OnboardingView()
        case .waitingForDaemon:
            WaitingForDaemonView()
        case .screen(let item):
            switch item {
            case .overview:
                OverviewView()
            case .activity:
                ActivityView()
            case .vm(let uuid):
                if let vm = model.vm(uuid) {
                    VMDetailView(uuid: vm.uuid)
                        .id(vm.key)
                } else {
                    MissingVMView()
                }
            case .agents:
                AgentsView()
            case .settings:
                SettingsView()
            }
        }
    }

    private var title: String {
        switch selection {
        case .overview: return "Overview"
        case .activity: return "Activity"
        case .vm(let uuid): return model.vm(uuid)?.name ?? "Virtual Machine"
        case .agents: return "Agents"
        case .settings: return "Settings"
        }
    }

    private var subtitle: String {
        switch selection {
        case .vm(let uuid):
            guard let vm = model.vm(uuid) else { return "" }
            return "\(vm.osDisplayName) · \(vm.powerState.label)"
        case .activity:
            let count = model.feed.events.count
            return count == 0 ? "" : "\(count) event\(count == 1 ? "" : "s")"
        default:
            return model.isMock ? "Sample data" : ""
        }
    }
}

/// Connection and pause notices above every screen.
struct NoticeStack: View {
    @Environment(AppModel.self) private var model
    @State private var showDetails = false

    var body: some View {
        VStack(spacing: 0) {
            if model.hasData {
                connectionNotice
            }
            if model.isConnected, model.agentsPaused {
                NoticeBar(
                    style: .critical,
                    systemImage: "pause.circle.fill",
                    title: "All agents are paused",
                    message: "No agent can act on any VM until you resume."
                ) {
                    Button("Resume Agents") { model.setAgentsPaused(false) }
                        .controlSize(.large)
                        .accessibilityHint("Allows agents to act on VMs again")
                }
            }
        }
    }

    @ViewBuilder
    private var connectionNotice: some View {
        switch model.connection {
        case .connected, .noCLI:
            EmptyView()
        case .checking:
            NoticeBar(style: .info, systemImage: "antenna.radiowaves.left.and.right", title: "Reconnecting to the daemon…") {
                ProgressView().controlSize(.small)
            }
        case .starting:
            NoticeBar(style: .info, systemImage: "bolt.horizontal.circle", title: "Starting the daemon…",
                      message: "Showing the last known state until it answers.") {
                ProgressView().controlSize(.small)
            }
        case .notRunning(let problem):
            NoticeBar(
                style: .warning,
                systemImage: "exclamationmark.triangle.fill",
                title: problem?.message ?? "The daemon isn’t running",
                message: "Agents can’t reach your VMs until it’s back. Showing the last known state."
            ) {
                if problem?.detail != nil {
                    Button("Details") { showDetails.toggle() }
                        .popover(isPresented: $showDetails, arrowEdge: .bottom) {
                            DaemonProblemDetails(problem: problem)
                        }
                }
                Button("Start Daemon") { model.startDaemon() }
                    .controlSize(.large)
                    .disabled(model.isBusy(.daemonStart) || model.isMock)
                    .accessibilityHint("Starts the background service that connects agents to your VMs")
            }
        }
    }
}

/// The daemon's last log lines, for a failed start.
struct DaemonProblemDetails: View {
    let problem: DaemonProblem?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(problem?.message ?? "The daemon isn’t running").font(.headline)
            if let detail = problem?.detail {
                ScrollView {
                    Text(detail)
                        .font(.system(.caption, design: .monospaced))
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 220)
                .padding(8)
                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 6))
                HStack {
                    Spacer()
                    CopyButton(text: detail, label: "Copy", showsTitle: true)
                }
            }
        }
        .padding(14)
        .frame(width: 460)
    }
}

/// Shown instead of a screen while there's no data from the daemon yet.
struct WaitingForDaemonView: View {
    @Environment(AppModel.self) private var model
    @State private var showDetails = false

    var body: some View {
        switch model.connection {
        case .notRunning(let problem):
            ContentUnavailableView {
                Label(problem?.message ?? "The daemon isn’t running", systemImage: "power.circle")
            } description: {
                Text("VMBridge talks to Parallels Desktop through a small background service. Start it to see your VMs.")
            } actions: {
                HStack {
                    Button("Start Daemon") { model.startDaemon() }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.large)
                        .disabled(model.isBusy(.daemonStart))
                        .accessibilityHint("Starts the background service that connects agents to your VMs")
                    if problem?.detail != nil {
                        Button("Details") { showDetails.toggle() }
                            .controlSize(.large)
                            .popover(isPresented: $showDetails) { DaemonProblemDetails(problem: problem) }
                    }
                }
            }
        case .starting:
            progress("Starting the daemon…", detail: "This can take a few seconds the first time.")
        case .checking:
            progress("Connecting to the daemon…", detail: nil)
        case .connected:
            progress("Loading…", detail: nil)
        case .noCLI:
            OnboardingView()
        }
    }

    private func progress(_ title: String, detail: String?) -> some View {
        VStack(spacing: 12) {
            ProgressView().controlSize(.large)
            Text(title).font(.title3.weight(.medium))
            if let detail {
                Text(detail).foregroundStyle(.secondary)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

/// The selected VM disappeared (deleted or unregistered).
struct MissingVMView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        ContentUnavailableView {
            Label("This VM is gone", systemImage: "questionmark.square.dashed")
        } description: {
            Text("It was removed from Parallels Desktop, or renamed and given a new identity.")
        } actions: {
            Button("Show Overview") { model.selection = .overview }
        }
    }
}
