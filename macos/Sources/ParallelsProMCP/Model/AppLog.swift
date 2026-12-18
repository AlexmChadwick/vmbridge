import os

/// Unified logging (subsystem `com.vmbridge.app`). Read it with:
/// `log show --last 5m --predicate 'subsystem == "com.vmbridge.app"'`
enum AppLog {
    static let subsystem = "com.vmbridge.app"
    static let connection = Logger(subsystem: subsystem, category: "connection")
    static let daemon = Logger(subsystem: subsystem, category: "daemon")
    /// Requests that change something (method and path only, never bodies).
    static let http = Logger(subsystem: subsystem, category: "http")
}

extension ConnectionState {
    /// A short, non-sensitive description for the log.
    var logDescription: String {
        switch self {
        case .checking: return "checking"
        case .starting: return "starting"
        case .connected: return "connected"
        case .notRunning(let problem): return "not running" + (problem.map { " (\($0.message))" } ?? "")
        case .noCLI: return "command-line tool not installed"
        }
    }
}
