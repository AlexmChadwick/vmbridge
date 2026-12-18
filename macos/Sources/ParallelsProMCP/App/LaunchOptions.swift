import Foundation

/// Command-line flags:
///
/// - `--mock` runs the whole app on built-in sample data, without a daemon.
/// - `--render-snapshots <dir>` renders the main screens to PNGs (light and dark) and exits.
/// - `--snapshot-engine appkit|imagerenderer` picks how snapshots are drawn (default appkit).
/// - `--snapshot-only <text>` renders only the scenes whose name contains `<text>`.
/// - `--snapshot-source mock|live` renders the built-in sample data (default) or, read-only,
///   whatever the running daemon reports.
/// - `--no-notifications` never posts notifications or asks to (for automated checks).
struct LaunchOptions: Equatable, Sendable {
    enum SnapshotEngine: String, Sendable {
        /// An offscreen NSHostingView captured with cacheDisplay: renders AppKit-backed
        /// controls (Form, Table, Toggle, Button) faithfully.
        case appKit = "appkit"
        /// SwiftUI's ImageRenderer: only SwiftUI-drawn content; AppKit-backed controls
        /// come out blank or as placeholders.
        case imageRenderer = "imagerenderer"
    }

    var mock = false
    var snapshotDirectory: URL?
    var snapshotEngine: SnapshotEngine = .appKit
    var snapshotFilter: String?
    var snapshotLive = false
    var suppressNotifications = false
    var errors: [String] = []

    static let current = LaunchOptions(arguments: Array(CommandLine.arguments.dropFirst()))

    init(arguments: [String]) {
        var index = 0
        while index < arguments.count {
            let argument = arguments[index]
            switch argument {
            case "--mock":
                mock = true
            case "--no-notifications":
                suppressNotifications = true
            case "--render-snapshots":
                if index + 1 < arguments.count {
                    index += 1
                    snapshotDirectory = URL(fileURLWithPath: (arguments[index] as NSString).expandingTildeInPath, isDirectory: true)
                } else {
                    errors.append("--render-snapshots needs a directory")
                }
            case "--snapshot-only":
                if index + 1 < arguments.count {
                    index += 1
                    snapshotFilter = arguments[index]
                } else {
                    errors.append("--snapshot-only needs part of a scene name")
                }
            case "--snapshot-source":
                if index + 1 < arguments.count, ["mock", "live"].contains(arguments[index + 1].lowercased()) {
                    index += 1
                    snapshotLive = arguments[index].lowercased() == "live"
                } else {
                    errors.append("--snapshot-source takes mock or live")
                }
            case "--snapshot-engine":
                if index + 1 < arguments.count, let engine = SnapshotEngine(rawValue: arguments[index + 1].lowercased()) {
                    index += 1
                    snapshotEngine = engine
                } else {
                    errors.append("--snapshot-engine takes appkit or imagerenderer")
                }
            default:
                break // AppKit passes its own arguments (-NSDocumentRevisionsDebugMode, -psn_…); ignore them.
            }
            index += 1
        }
    }
}
