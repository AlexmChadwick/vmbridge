import SwiftUI

struct AppCommands: Commands {
    let model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some Commands {
        CommandGroup(replacing: .appInfo) {
            Button("About VMBridge") { AboutPanel.show() }
            if SparkleBootstrap.isBundled() {
                Button("Check for Updates…") { SparkleBootstrap.checkForUpdates() }
            }
        }

        // One main window; nothing to create.
        CommandGroup(replacing: .newItem) {}

        CommandGroup(after: .sidebar) {
            Divider()
            Button("Overview") { go(.overview) }
                .keyboardShortcut("1", modifiers: .command)
            Button("Activity") { go(.activity) }
                .keyboardShortcut("2", modifiers: .command)
            Button("Virtual Machines") { goToVMs() }
                .keyboardShortcut("3", modifiers: .command)
            Button("Agents") { go(.agents) }
                .keyboardShortcut("4", modifiers: .command)
            Button("Settings") { go(.settings) }
                .keyboardShortcut("5", modifiers: .command)
            Divider()
            Button("Refresh") { model.refreshAll() }
                .keyboardShortcut("r", modifiers: .command)
            Divider()
        }

        CommandMenu("Agents") {
            Toggle("Pause All Agents", isOn: Binding(
                get: { model.agentsPaused },
                set: { model.setAgentsPaused($0) }
            ))
            .keyboardShortcut("p", modifiers: [.command, .shift])
            .disabled(!model.isConnected)
            Divider()
            Button("Run Diagnostics…") {
                go(.settings)
                model.diagnosticsRequest += 1
            }
            .disabled(!model.isConnected)
        }
    }

    private func go(_ item: SidebarItem) {
        model.selection = item
        openWindow(id: AppSceneID.main)
    }

    /// ⌘3: the selected VM if one is selected, else the first running one, else the first.
    private func goToVMs() {
        if case .vm? = model.selection { return }
        let vms = model.vms
        if let target = vms.first(where: { $0.powerState.isRunning }) ?? vms.first {
            go(.vm(target.uuid))
        } else {
            go(.overview)
        }
    }
}
