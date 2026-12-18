import AppKit

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    /// Set by the App before launch finishes.
    static var model: AppModel?
    private var terminationSignal: (any DispatchSourceSignal)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.model?.start()
        SparkleBootstrap.startIfBundled()
        // `kill <pid>` (and launchd at logout) quit like ⌘Q, so a daemon this app started
        // is stopped instead of orphaned.
        signal(SIGTERM, SIG_IGN)
        let source = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        source.setEventHandler {
            MainActor.assumeIsolated { NSApp.terminate(nil) }
        }
        source.resume()
        terminationSignal = source
    }

    func applicationWillTerminate(_ notification: Notification) {
        AppLog.connection.notice("Quitting")
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        // Stop the daemon the app started (unless it should keep running) right here: after
        // `.terminateLater` AppKit stops draining the main queue, so a Task would never run.
        Self.model?.prepareForTermination()
        return .terminateNow
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false // The menu-bar extra and the daemon keep working with the window closed.
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag { Self.model?.showMainWindow() }
        return true
    }
}

enum AboutPanel {
    @MainActor
    static func show() {
        let paragraph = NSMutableParagraphStyle()
        paragraph.alignment = .center
        let credits = NSAttributedString(
            string: "VMBridge for Parallels Desktop.\nA native control app for the VMBridge server.\nFree and open source under the MIT License. Copyright © 2026 Chadwick Labs.\nSupport: support@vmbridge.app\n\n\(Brand.trademarkNotice)",
            attributes: [
                .font: NSFont.systemFont(ofSize: NSFont.smallSystemFontSize),
                .foregroundColor: NSColor.secondaryLabelColor,
                .paragraphStyle: paragraph,
            ]
        )
        NSApp.activate()
        var options: [NSApplication.AboutPanelOptionKey: Any] = [
            .applicationName: Brand.productName,
            .applicationVersion: AppVersion.marketing,
            .credits: credits,
        ]
        if let build = AppVersion.build {
            options[.version] = build
        }
        NSApp.orderFrontStandardAboutPanel(options: options)
    }
}

/// Marketing version shown in About and Settings. The bundled app stamps
/// `CFBundleShortVersionString` from `parallels_mcp.__version__` (1.1.0).
/// An unbundled `swift build` has no plist version, so the fallback is 1.1.0.
enum AppVersion {
    static var marketing: String { marketing(info: Bundle.main.infoDictionary) }
    static var build: String? { build(info: Bundle.main.infoDictionary) }
    static var display: String { display(info: Bundle.main.infoDictionary) }
    /// `VMBridge 1.1.0`, or `VMBridge 1.1.0 (abc123)` when Info.plist has `VMBridgeCommit`.
    static var commandVersion: String { commandVersion(info: Bundle.main.infoDictionary) }

    static func marketing(info: [String: Any]?) -> String {
        let trimmed = (info?["CFBundleShortVersionString"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? "1.1.0" : trimmed
    }

    /// Build number, only when it differs from the marketing version.
    static func build(info: [String: Any]?) -> String? {
        let trimmed = (info?["CFBundleVersion"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !trimmed.isEmpty, trimmed != marketing(info: info) else { return nil }
        return trimmed
    }

    static func display(info: [String: Any]?) -> String {
        if let build = build(info: info) { return "\(marketing(info: info)) (\(build))" }
        return marketing(info: info)
    }

    /// Short commit stamped by `scripts/build-macos-app.sh`. Empty when the build had no git HEAD.
    static func commit(info: [String: Any]?) -> String? {
        let trimmed = (info?["VMBridgeCommit"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !trimmed.isEmpty else { return nil }
        if trimmed.compare("unknown", options: .caseInsensitive) == .orderedSame { return nil }
        return trimmed
    }

    static func commandVersion(info: [String: Any]?) -> String {
        let version = marketing(info: info)
        if let commit = commit(info: info) {
            return "VMBridge \(version) (\(commit))"
        }
        return "VMBridge \(version)"
    }
}
