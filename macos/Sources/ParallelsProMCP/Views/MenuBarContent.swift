import AppKit
import SwiftUI

/// What the menu-bar menu shows, derived from the model. Both the real menu and the
/// snapshot rendition read this, so they can't drift apart.
struct MenuBarMenuModel: Equatable {
    struct VMItem: Equatable, Identifiable {
        var id: String { uuid }
        var uuid: String
        var name: String
        var symbol: String
        var stateLine: String
        var agentActive: Bool
        var controlAllowed: Bool
        var paused: Bool
        var pauseLockedByGlobal: Bool
        /// The one power action that fits the state, if any.
        var power: (action: PowerAction, title: String)?

        static func == (lhs: VMItem, rhs: VMItem) -> Bool {
            lhs.uuid == rhs.uuid && lhs.name == rhs.name && lhs.symbol == rhs.symbol && lhs.stateLine == rhs.stateLine
                && lhs.agentActive == rhs.agentActive && lhs.controlAllowed == rhs.controlAllowed
                && lhs.paused == rhs.paused && lhs.pauseLockedByGlobal == rhs.pauseLockedByGlobal
                && lhs.power?.action == rhs.power?.action && lhs.power?.title == rhs.power?.title
        }
    }

    var headline: String
    var connected: Bool
    var canStartDaemon: Bool
    var vms: [VMItem]
    var agentsPaused: Bool

    @MainActor
    init(model: AppModel) {
        headline = model.menuHeadline
        connected = model.isConnected
        canStartDaemon = model.mode == .live && model.connection != .noCLI && !model.isConnected
        agentsPaused = model.agentsPaused
        vms = model.vms.map { vm in
            let state = vm.powerState
            var stateLine = state.label
            if let ip = vm.ip, state.isRunning { stateLine += " · \(ip)" }
            let power: (action: PowerAction, title: String)?
            if state.allows(.resume) {
                power = (.resume, "Resume")
            } else if state.allows(.start) {
                power = (.start, "Start")
            } else if state.allows(.stop) {
                power = (.stop, "Shut Down")
            } else {
                power = nil
            }
            return VMItem(
                uuid: vm.uuid, name: vm.name, symbol: vm.osSymbol, stateLine: stateLine,
                agentActive: model.agentIsActive(on: vm), controlAllowed: vm.agent.agentControl,
                paused: vm.agent.paused, pauseLockedByGlobal: model.agentsPaused, power: power
            )
        }
    }
}

/// The menu-bar extra's menu.
struct MenuBarMenu: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openWindow) private var openWindow
    @Environment(\.openSettings) private var openSettings

    var body: some View {
        let menu = MenuBarMenuModel(model: model)
        Text(menu.headline)

        Divider()

        if menu.connected {
            if menu.vms.isEmpty {
                Text("No virtual machines")
            }
            ForEach(menu.vms) { vm in
                Menu {
                    Text(vm.stateLine)
                    Divider()
                    Toggle("Allow Agent Control", isOn: Binding(
                        get: { vm.controlAllowed },
                        set: { model.updateAgent(vm.uuid, VmAgentPatch(agentControl: $0)) }
                    ))
                    Toggle("Take Back Control", isOn: Binding(
                        get: { vm.paused },
                        set: { model.updateAgent(vm.uuid, VmAgentPatch(paused: $0)) }
                    ))
                    .disabled(vm.pauseLockedByGlobal)
                    Divider()
                    if let power = vm.power {
                        Button(power.title) { model.power(power.action, vm: vm.uuid) }
                    }
                    Button("Show in VMBridge…") { open(.vm(vm.uuid)) }
                } label: {
                    Label(vm.agentActive ? "\(vm.name), agent working" : vm.name, systemImage: vm.symbol)
                        .accessibilityLabel(vm.agentActive ? "\(vm.name), agent working" : vm.name)
                }
            }
            Divider()
            Toggle("Pause All Agents", isOn: Binding(
                get: { menu.agentsPaused },
                set: { model.setAgentsPaused($0) }
            ))
        } else if menu.canStartDaemon {
            Button("Start Daemon") { model.startDaemon() }
                .disabled(model.isBusy(.daemonStart))
        }

        Divider()
        Button("Open VMBridge…") { open(nil) }
        Button("Settings…") {
            NSApp.activate()
            openSettings()
        }
        .keyboardShortcut(",", modifiers: .command)
        Divider()
        Button("Quit VMBridge") { NSApp.terminate(nil) }
            .keyboardShortcut("q", modifiers: .command)
    }

    private func open(_ item: SidebarItem?) {
        if let item { model.selection = item }
        NSApp.activate()
        openWindow(id: AppSceneID.main)
    }
}

/// The menu-bar icon: filled and blinking while agents work, a pause symbol when paused.
struct MenuBarLabel: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Image(systemName: model.menuBarSymbol)
            .accessibilityLabel("VMBridge, \(model.menuHeadline)")
            .accessibilityHint(MenuBarAccessibility.hint)
            .onAppear {
                AppLog.connection.notice("Menu bar extra shown")
                if model.openMainWindow == nil {
                    model.openMainWindow = { openWindow(id: AppSceneID.main) }
                }
            }
            .onDisappear {
                AppLog.connection.notice("Menu bar extra hidden")
            }
    }
}
