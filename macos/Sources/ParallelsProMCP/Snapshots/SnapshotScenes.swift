import AppKit
import SwiftUI

/// One PNG (per appearance) the snapshot renderer produces.
@MainActor
struct SnapshotScene {
    var name: String
    var size: CGSize
    /// Grow the height until the main scroll view's content fits, so nothing hides below the fold.
    var growToFit = true
    var prepare: (AppModel) -> Void = { _ in }
    var cleanUp: (AppModel) -> Void = { _ in }
    var makeView: (AppModel) -> AnyView
}

@MainActor
enum SnapshotScenes {
    static let windowSize = CGSize(width: 1200, height: 800)

    static var all: [SnapshotScene] {
        [
            window("01-overview", selection: .overview) { OverviewView() },
            window("02-vm-windows-running", selection: .vm(MockFixtures.windowsID)) {
                VMDetailView(uuid: MockFixtures.windowsID)
            },
            window("03-vm-ubuntu-inside-agent", selection: .vm(MockFixtures.ubuntuID)) {
                VMDetailView(uuid: MockFixtures.ubuntuID)
            },
            window("04-vm-macos-stopped", selection: .vm(MockFixtures.macID)) {
                VMDetailView(uuid: MockFixtures.macID)
            },
            window("05-activity", selection: .activity, growToFit: false, prepare: { model in
                model.activitySelection = model.feed.events.last { !$0.ok && $0.isAgent }?.id
            }, cleanUp: { model in
                model.activitySelection = nil
            }) { ActivityView() },
            window("06-agents", selection: .agents) { AgentsView() },
            window("07-settings", selection: .settings) { SettingsView() },
            SnapshotScene(name: "08-settings-window", size: CGSize(width: 580, height: 640)) { model in
                AnyView(SettingsView().environment(model))
            },
            SnapshotScene(name: "09-menu-bar", size: CGSize(width: 700, height: 470), growToFit: false) { model in
                AnyView(MenuBarSnapshot().environment(model))
            },
            window("10-overview-agents-paused", selection: .overview, prepare: { model in
                model.setStatusForSnapshots { status in
                    status.policy.agentsPaused = true
                    for index in status.vms.indices { status.vms[index].agent.paused = true }
                }
            }, cleanUp: { model in
                model.setStatusForSnapshots { status in
                    status.policy.agentsPaused = false
                    for index in status.vms.indices { status.vms[index].agent.paused = false }
                }
            }) { OverviewView() },
            window("11-daemon-lost-stale-data", selection: .vm(MockFixtures.windowsID), prepare: { model in
                model.setConnectionForSnapshots(.notRunning(DaemonProblem(
                    message: "The daemon quit unexpectedly (status 1).",
                    detail: "Traceback (most recent call last):\n  File \"parallels_mcp/daemon.py\", line 88, in serve\nOSError: [Errno 48] Address already in use"
                )), keepData: true)
            }, cleanUp: { model in
                model.setConnectionForSnapshots(.connected, keepData: true)
            }) { VMDetailView(uuid: MockFixtures.windowsID) },
            emptyState("12-daemon-not-running", connection: .notRunning(DaemonProblem(
                message: "The daemon isn’t running", detail: nil
            ))),
            emptyState("13-onboarding-no-cli", connection: .noCLI),
            emptyState("14-starting-daemon", connection: .starting),
            window("15-no-vms", selection: .overview, prepare: { model in
                stash = model.status
                model.setStatusForSnapshots { $0.vms = [] }
            }, cleanUp: { model in
                model.setStatus(stash)
            }) { OverviewView() },
            sheet("16-sheet-take-snapshot", size: CGSize(width: 460, height: 260)) { _ in
                TakeSnapshotSheet(vm: vm(MockFixtures.windowsID))
            },
            sheet("17-sheet-password", size: CGSize(width: 440, height: 250)) { _ in
                PasswordSheet(vm: vm(MockFixtures.windowsID))
            },
            sheet("18-sheet-diagnostics", size: CGSize(width: 600, height: 540)) { _ in
                DiagnosticsSheet()
            },
            sheet("19-sheet-setup-result", size: CGSize(width: 520, height: 330)) { _ in
                SetupResultSheet(report: SetupReport(
                    agentName: "Claude Code", vmName: "Ubuntu 24.04",
                    result: SetupResult(
                        ok: true,
                        message: "Claude Code is set up inside “Ubuntu 24.04”. Restart Claude Code there to load it.",
                        log: "$ claude mcp add --transport http vmbridge http://10.211.55.2:7865/mcp --header \"Authorization: Bearer ••••\"\nChecked that Claude Code is installed in the guest: yes\nWrote /home/alex/.claude.json\nVerified: /home/alex/.claude.json contains server “vmbridge”"
                    )
                ))
            },
        ]
    }

    /// Read-only scenes for `--snapshot-source live`: the real daemon's data, no made-up states.
    static func live(_ model: AppModel) -> [SnapshotScene] {
        var scenes = [window("live-01-overview", selection: .overview) { OverviewView() }]
        for (index, vm) in model.vms.enumerated() {
            let uuid = vm.uuid
            let slug = vm.name.lowercased().map { $0.isLetter || $0.isNumber ? $0 : "-" }
            scenes.append(window("live-02-vm-\(index + 1)-\(String(slug))", selection: .vm(uuid)) { VMDetailView(uuid: uuid) })
        }
        scenes.append(window("live-03-activity", selection: .activity, growToFit: false, prepare: { model in
            model.activitySelection = model.feed.events.last?.id
        }, cleanUp: { model in
            model.activitySelection = nil
        }) { ActivityView() })
        scenes.append(window("live-04-agents", selection: .agents) { AgentsView() })
        scenes.append(window("live-05-settings", selection: .settings) { SettingsView() })
        scenes.append(SnapshotScene(name: "live-06-menu-bar", size: CGSize(width: 700, height: 470), growToFit: false) { model in
            AnyView(MenuBarSnapshot().environment(model))
        })
        scenes.append(sheet("live-07-sheet-diagnostics", size: CGSize(width: 600, height: 540)) { _ in DiagnosticsSheet() })
        return scenes
    }

    private static var stash: StatusResponse?
    private static var snapshotModel: AppModel?

    private static func vm(_ uuid: String) -> VmEntry {
        snapshotModel?.vm(uuid) ?? MockFixtures.vms()[0].entry
    }

    /// A main-window composition: title bar, sidebar rendition and the real detail view.
    private static func window<Content: View>(
        _ name: String,
        selection: SidebarItem,
        growToFit: Bool = true,
        prepare: @escaping (AppModel) -> Void = { _ in },
        cleanUp: @escaping (AppModel) -> Void = { _ in },
        @ViewBuilder content: @escaping () -> Content
    ) -> SnapshotScene {
        SnapshotScene(name: name, size: windowSize, growToFit: growToFit, prepare: { model in
            snapshotModel = model
            model.selection = selection
            prepare(model)
        }, cleanUp: cleanUp) { model in
            AnyView(SnapshotWindowFrame(selection: selection) { content() }.environment(model))
        }
    }

    /// The window before there's any data: the real DetailView decides what to show.
    private static func emptyState(_ name: String, connection: ConnectionState) -> SnapshotScene {
        SnapshotScene(name: name, size: windowSize, growToFit: false, prepare: { model in
            stash = model.status
            model.setConnectionForSnapshots(connection, keepData: false)
            if connection == .noCLI {
                model.setRepositoryHint(DaemonDiscovery.repositoryHint(paths: model.paths))
            }
            model.selection = .overview
        }, cleanUp: { model in
            model.setStatus(stash)
            model.setConnectionForSnapshots(.connected, keepData: true)
        }) { model in
            AnyView(SnapshotWindowFrame(selection: .overview, showsDetailChrome: false) { DetailView() }.environment(model))
        }
    }

    private static func sheet<Content: View>(
        _ name: String, size: CGSize, @ViewBuilder content: @escaping (AppModel) -> Content
    ) -> SnapshotScene {
        SnapshotScene(name: name, size: size, growToFit: false, prepare: { model in
            snapshotModel = model
        }) { model in
            AnyView(content(model).environment(model))
        }
    }
}

/// Approximates the main window for snapshots: a title bar, the sidebar's rows, and the
/// real screen on the right. (The real sidebar's vibrancy and selection highlight can't be
/// captured offscreen, so the rows sit on a plain background with a drawn highlight.)
struct SnapshotWindowFrame<Content: View>: View {
    @Environment(AppModel.self) private var model
    let selection: SidebarItem
    var showsDetailChrome = true
    @ViewBuilder var content: () -> Content

    var body: some View {
        VStack(spacing: 0) {
            titleBar
            Rectangle().fill(Color.primary.opacity(0.1)).frame(height: 1)
            HStack(spacing: 0) {
                SnapshotSidebar(selection: selection)
                    .frame(width: 240)
                Rectangle().fill(Color.primary.opacity(0.1)).frame(width: 1)
                VStack(spacing: 0) {
                    if showsDetailChrome {
                        NoticeStack()
                    }
                    content()
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
    }

    private var titleBar: some View {
        HStack(spacing: 8) {
            HStack(spacing: 8) {
                Circle().fill(Color(red: 1, green: 0.37, blue: 0.34)).frame(width: 12, height: 12)
                Circle().fill(Color(red: 1, green: 0.74, blue: 0.18)).frame(width: 12, height: 12)
                Circle().fill(Color(red: 0.16, green: 0.79, blue: 0.25)).frame(width: 12, height: 12)
            }
            .frame(width: 228, alignment: .leading)
            VStack(alignment: .leading, spacing: 0) {
                Text(title).font(.headline)
                if !subtitle.isEmpty {
                    Text(subtitle).font(.caption).foregroundStyle(.secondary)
                }
            }
            Spacer()
            Image(systemName: model.agentsPaused ? "play.circle" : "pause.circle")
                .font(.title3)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 6)
            Image(systemName: "arrow.clockwise")
                .font(.title3)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 6)
        }
        .padding(.horizontal, 14)
        .frame(height: 52)
        .background(Color(nsColor: .windowBackgroundColor))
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
        if case .vm(let uuid) = selection, let vm = model.vm(uuid) {
            return "\(vm.osDisplayName) · \(vm.powerState.label)"
        }
        if selection == .activity { return "\(model.feed.events.count) events" }
        return model.isMock && model.isConnected ? "Sample data" : ""
    }
}

/// The sidebar's rows (the real row views) laid out like the source list.
struct SnapshotSidebar: View {
    @Environment(AppModel.self) private var model
    let selection: SidebarItem

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            ForEach(SidebarDestination.top) { destination in
                row(destination.item) { destination.label }
            }
            header("Virtual Machines")
            if model.vms.isEmpty {
                Text(model.isConnected ? "No virtual machines" : "Waiting for the daemon")
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
            }
            ForEach(model.vms) { vm in
                row(.vm(vm.uuid)) {
                    VMSidebarRow(vm: vm, agentActive: model.agentIsActive(on: vm), globallyPaused: model.agentsPaused)
                }
            }
            header("Setup")
            ForEach(SidebarDestination.bottom) { destination in
                row(destination.item) { destination.label }
            }
            Spacer()
            SidebarFooter()
                .padding(.horizontal, -6)
        }
        .padding(.horizontal, 10)
        .padding(.top, 10)
        .frame(maxHeight: .infinity, alignment: .top)
        .background(Color(nsColor: .underPageBackgroundColor).opacity(0.55))
    }

    private func header(_ title: String) -> some View {
        Text(title)
            .font(.caption.weight(.semibold))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 10)
            .padding(.top, 14)
            .padding(.bottom, 2)
    }

    private func row<Content: View>(_ item: SidebarItem, @ViewBuilder content: () -> Content) -> some View {
        let selected = item == selection
        return content()
            .labelStyle(SnapshotSidebarLabelStyle(selected: selected))
            .foregroundStyle(selected ? Color.white : Color.primary)
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(selected ? Color.accentColor : Color.clear, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
            .environment(\.backgroundProminence, selected ? .increased : .standard)
    }
}

private struct SnapshotSidebarLabelStyle: LabelStyle {
    let selected: Bool

    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 7) {
            configuration.icon
                .foregroundStyle(selected ? AnyShapeStyle(Color.white) : AnyShapeStyle(.tint))
                .frame(width: 20)
            configuration.title
        }
    }
}

/// The menu-bar menu drawn from `MenuBarMenuModel`, with the first VM's submenu open,
/// plus the three icon states. (NSMenu can't be captured offscreen.)
struct MenuBarSnapshot: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let menu = MenuBarMenuModel(model: model)
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 18) {
                iconSample("cpu", "Idle")
                iconSample("cpu.fill", "Agents working")
                iconSample("pause.circle", "Agents paused")
            }
            HStack(alignment: .top, spacing: 2) {
                panel(width: 300) {
                    item(menu.headline, disabled: true)
                    separator
                    ForEach(menu.vms) { vm in
                        item(vm.agentActive ? "\(vm.name), agent working" : vm.name, symbol: vm.symbol, submenu: true,
                             highlighted: vm.id == menu.vms.first?.id)
                    }
                    separator
                    item("Pause All Agents", checked: menu.agentsPaused)
                    separator
                    item("Open VMBridge…")
                    item("Settings…", shortcut: "⌘,")
                    separator
                    item("Quit VMBridge", shortcut: "⌘Q")
                }
                if let vm = menu.vms.first {
                    panel(width: 260) {
                        item(vm.stateLine, disabled: true)
                        separator
                        item("Allow Agent Control", checked: vm.controlAllowed)
                        item("Take Back Control", checked: vm.paused, disabled: vm.pauseLockedByGlobal)
                        separator
                        if let power = vm.power { item(power.title) }
                        item("Show in VMBridge…")
                    }
                    .padding(.top, 34)
                }
            }
        }
        .padding(20)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private func iconSample(_ symbol: String, _ caption: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: symbol)
                .font(.system(size: 15))
                .frame(width: 30, height: 22)
                .background(.quaternary, in: RoundedRectangle(cornerRadius: 5))
            Text(caption).font(.caption).foregroundStyle(.secondary)
        }
    }

    private func panel<Content: View>(width: CGFloat, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: 0) { content() }
            .padding(5)
            .frame(width: width)
            .background(Color(nsColor: .windowBackgroundColor), in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 9, style: .continuous).strokeBorder(Color.primary.opacity(0.14)))
            .shadow(color: .black.opacity(0.18), radius: 10, y: 4)
    }

    private var separator: some View {
        Rectangle().fill(Color.primary.opacity(0.1)).frame(height: 1).padding(.horizontal, 8).padding(.vertical, 4)
    }

    private func item(_ title: String, symbol: String? = nil, checked: Bool? = nil, submenu: Bool = false,
                      shortcut: String? = nil, disabled: Bool = false, highlighted: Bool = false) -> some View {
        HStack(spacing: 6) {
            Text(checked == true ? "✓" : " ")
                .font(.system(size: 12, weight: .semibold))
                .frame(width: 12)
            if let symbol {
                Image(systemName: symbol).frame(width: 18)
            }
            Text(title).lineLimit(1)
            Spacer(minLength: 12)
            if let shortcut {
                Text(shortcut).foregroundStyle(highlighted ? Color.white.opacity(0.8) : .secondary)
            }
            if submenu {
                Image(systemName: "chevron.right").font(.system(size: 10, weight: .semibold))
            }
        }
        .font(.system(size: 13))
        .foregroundStyle(highlighted ? Color.white : (disabled ? Color.secondary : Color.primary))
        .padding(.horizontal, 6)
        .padding(.vertical, 3)
        .background(highlighted ? Color.accentColor : Color.clear, in: RoundedRectangle(cornerRadius: 5))
    }
}
