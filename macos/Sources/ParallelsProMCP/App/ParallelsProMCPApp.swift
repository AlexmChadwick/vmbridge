import AppKit
import SwiftUI

struct ParallelsProMCPApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @State private var model: AppModel

    init() {
        let model = AppModel(mode: LaunchOptions.current.mock ? .mock : .live)
        _model = State(initialValue: model)
        AppDelegate.model = model
    }

    var body: some Scene {
        // Read here so the scene re-evaluates when the policy changes.
        let showMenuBar = model.showMenuBar
        let _ = MenuBarLog.sceneUpdated(showMenuBar)

        Window("VMBridge", id: AppSceneID.main) {
            RootView()
                .environment(model)
                .frame(minWidth: 980, minHeight: 640)
        }
        .defaultSize(width: 1200, height: 800)
        .windowResizability(.contentMinSize)
        .commands {
            AppCommands(model: model)
        }

        Settings {
            SettingsWindowContent()
                .environment(model)
        }

        MenuBarExtra(isInserted: Binding(get: { showMenuBar }, set: { model.setShowMenuBar($0) })) {
            MenuBarMenu()
                .environment(model)
        } label: {
            MenuBarLabel()
                .environment(model)
        }
        .menuBarExtraStyle(.menu)
    }
}

/// Logs when the scene graph inserts or removes the menu-bar extra (once per change).
@MainActor
enum MenuBarLog {
    private static var last: Bool?

    static func sceneUpdated(_ inserted: Bool) {
        guard inserted != last else { return }
        last = inserted
        AppLog.connection.notice("Menu bar extra \(inserted ? "inserted" : "removed", privacy: .public)")
    }
}
