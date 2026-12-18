import AppKit
import SwiftUI

// How API values read and look in the UI.

// MARK: - VM power state

enum PowerState: Equatable {
    case running, stopped, suspended, paused
    case transitioning(String)
    case unknown(String)

    init(_ raw: String) {
        switch raw.lowercased() {
        case "running": self = .running
        case "stopped": self = .stopped
        case "suspended": self = .suspended
        case "paused": self = .paused
        case "starting", "stopping", "suspending", "resuming", "restarting", "resetting",
             "pausing", "continuing", "snapshoting", "snapshotting", "reverting", "migrating", "deleting":
            self = .transitioning(raw.lowercased())
        default: self = .unknown(raw.lowercased())
        }
    }

    var label: String {
        switch self {
        case .running: return "Running"
        case .stopped: return "Shut down"
        case .suspended: return "Suspended"
        case .paused: return "Paused"
        case .transitioning(let raw):
            switch raw {
            case "snapshoting", "snapshotting": return "Taking snapshot…"
            default: return raw.prefix(1).uppercased() + raw.dropFirst() + "…"
            }
        case .unknown(let raw):
            return raw.isEmpty || raw == "unknown" ? "Unknown" : raw.prefix(1).uppercased() + raw.dropFirst()
        }
    }

    var color: Color {
        switch self {
        case .running: return .green
        case .suspended, .paused: return .orange
        case .transitioning: return .blue
        case .stopped, .unknown: return Color(nsColor: .tertiaryLabelColor)
        }
    }

    var isRunning: Bool { self == .running }
    var isTransitioning: Bool { if case .transitioning = self { return true } else { return false } }

    /// Which power buttons make sense in this state.
    func allows(_ action: PowerAction) -> Bool {
        switch (self, action) {
        case (.stopped, .start): return true
        case (.running, .stop), (.running, .suspend), (.running, .restart), (.running, .pause), (.running, .kill): return true
        case (.suspended, .resume), (.paused, .resume): return true
        case (.paused, .stop), (.paused, .kill): return true
        case (.unknown, .start), (.unknown, .stop), (.unknown, .kill): return true
        case (.transitioning, .kill): return true
        default: return false
        }
    }
}

extension VmEntry {
    var powerState: PowerState { PowerState(state) }

    var osSymbol: String {
        switch osFamily {
        case "windows": return "pc"
        case "macos": return Symbols.first(of: ["apple.logo", "applelogo"], fallback: "desktopcomputer")
        case "linux": return "terminal"
        default: return "shippingbox"
        }
    }

    /// "Windows 11", "Ubuntu", "macOS" … from the Parallels OS id.
    var osDisplayName: String {
        if let os, let name = OSNames.name(for: os) { return name }
        switch osFamily {
        case "windows": return "Windows"
        case "macos": return "macOS"
        case "linux": return "Linux"
        default: return os.map(OSNames.prettify) ?? "Other OS"
        }
    }

    @MainActor var toolsDescription: String { ToolsReadout.describe(self).text }

    @MainActor var toolsAreHealthy: Bool { !ToolsReadout.describe(self).warn }

    var key: String { VMKey.normalize(uuid) }
}

/// How the Parallels Tools row reads. A suspended, paused, or shut-down VM
/// cannot be asked, so a reported "not installed" is not shown as a warning.
@MainActor
enum ToolsReadout {
    struct Display: Equatable {
        var text: String
        var warn: Bool
        var help: String
    }

    private static var lastKnown: [String: String] = [:]

#if DEBUG
    /// Clears cached Tools state between tests. Not compiled into release builds.
    static func resetCachedStateForTesting() {
        lastKnown.removeAll()
    }
#endif

    static func describe(_ vm: VmEntry) -> Display {
        if vm.powerState.isRunning {
            if vm.tools == "installed" || vm.tools == "outdated" {
                lastKnown[vm.key] = vm.tools
            }
            let text = runningText(vm.tools)
            let warn = vm.tools != "installed" && vm.tools != "unknown"
            return Display(text: text, warn: warn, help: text)
        }
        let why = unreadableBecause(vm.powerState)
        if let known = lastKnown[vm.key] {
            let text = runningText(known)
            return Display(
                text: text,
                warn: false,
                help: "Last known while the VM was running. Tools state can't be read while the VM is \(why)."
            )
        }
        return Display(
            text: "Unknown while \(why)",
            warn: false,
            help: "Tools state can't be read while the VM is \(why)."
        )
    }

    private static func runningText(_ tools: String) -> String {
        switch tools {
        case "installed": return "Installed"
        case "not_installed": return "Not installed"
        case "outdated": return "Update available"
        default: return "Unknown"
        }
    }

    private static func unreadableBecause(_ state: PowerState) -> String {
        switch state {
        case .suspended: return "suspended"
        case .paused: return "paused"
        case .stopped: return "shut down"
        default: return state.label.lowercased()
        }
    }
}

enum OSNames {
    private static let known: [String: String] = [
        "win-11": "Windows 11", "win-10": "Windows 10", "win-8.1": "Windows 8.1", "win-8": "Windows 8",
        "win-7": "Windows 7", "win-2022": "Windows Server 2022", "win-2019": "Windows Server 2019",
        "win-2016": "Windows Server 2016", "macosx": "macOS", "macos": "macOS", "ubuntu": "Ubuntu",
        "debian": "Debian", "fedora": "Fedora", "centos": "CentOS", "rhel": "Red Hat Enterprise Linux",
        "kali": "Kali Linux", "nixos": "NixOS", "opensuse": "openSUSE", "suse": "SUSE Linux",
        "linux": "Linux", "mint": "Linux Mint", "arch": "Arch Linux", "alma": "AlmaLinux",
        "rocky": "Rocky Linux", "freebsd": "FreeBSD", "chrome": "ChromeOS", "android": "Android",
    ]

    static func name(for id: String) -> String? {
        known[id.lowercased()]
    }

    static func prettify(_ id: String) -> String {
        id.split(whereSeparator: { $0 == "-" || $0 == "_" })
            .map { $0.prefix(1).uppercased() + $0.dropFirst() }
            .joined(separator: " ")
    }
}

enum Symbols {
    /// The first SF Symbol that exists on this macOS, else `fallback`.
    static func first(of names: [String], fallback: String) -> String {
        names.first { NSImage(systemSymbolName: $0, accessibilityDescription: nil) != nil } ?? fallback
    }
}

// MARK: - Agents and sources

enum AgentNames {
    private static let known: [String: String] = [
        "claude-code": "Claude Code", "claude": "Claude", "claude-desktop": "Claude Desktop",
        "codex": "Codex", "gemini": "Gemini CLI", "gemini-cli": "Gemini CLI", "cursor": "Cursor",
        "vscode": "VS Code", "vs-code": "VS Code", "windsurf": "Windsurf", "cline": "Cline",
        "antigravity": "Antigravity", "zed": "Zed", "copilot": "GitHub Copilot", "grok": "Grok Build",
        "opencode": "OpenCode", "kiro": "Kiro", "devin": "Devin", "mcp": "MCP client", "app": "This app",
    ]

    /// A person-friendly name for a client id, preferring the daemon's own agent list.
    static func displayName(for client: String, agents: [AgentInfo] = []) -> String {
        if let agent = agents.first(where: { $0.id == client }) { return agent.name }
        if let name = known[client.lowercased()] { return name }
        return OSNames.prettify(client)
    }

    static func symbol(for id: String) -> String {
        switch id.lowercased() {
        case "claude-code", "codex", "gemini", "gemini-cli", "cline", "grok", "opencode", "copilot": return "terminal"
        case "claude-desktop", "claude": return "bubble.left.and.text.bubble.right"
        case "cursor": return "cursorarrow.rays"
        case "vscode", "vs-code", "zed", "kiro", "devin": return "chevron.left.forwardslash.chevron.right"
        case "windsurf": return "wind"
        case "antigravity": return "sparkles"
        default: return "puzzlepiece.extension"
        }
    }
}

extension ActivityEvent {
    /// Mac / Inside VM / You / CLI.
    var sourceLabel: String {
        if isInsideVM { return "Inside VM" }
        switch source {
        case "mac": return "Mac"
        case "user": return "You"
        case "cli": return "CLI"
        default: return OSNames.prettify(source)
        }
    }

    /// The agent's name; nil for people (this app logs your own actions with client "app").
    func clientName(agents: [AgentInfo]) -> String? {
        guard source != "user", let client, !client.isEmpty else { return nil }
        return AgentNames.displayName(for: client, agents: agents)
    }

    /// Who did it: the agent's name, "You" for this app, "An agent" otherwise.
    func actorName(agents: [AgentInfo]) -> String {
        if let name = clientName(agents: agents) { return name }
        switch source {
        case "user": return "You"
        case "cli": return "Command line"
        default: return isInsideVM ? "Agent inside the VM" : "An agent"
        }
    }

    var vmLabel: String { vmName ?? vm ?? "None" }

    var durationDescription: String? {
        guard let durationMs else { return nil }
        if durationMs < 1000 { return "\(durationMs) ms" }
        let seconds = Double(durationMs) / 1000
        if seconds < 60 { return String(format: "%.1f s", seconds) }
        let minutes = Int(seconds) / 60
        return "\(minutes) min \(Int(seconds) % 60) s"
    }
}

// MARK: - Diagnostics

enum DoctorStatus: Equatable {
    case ok, warning, failed, skipped, unknown

    init(_ raw: String) {
        switch raw.lowercased() {
        case "ok", "pass", "passed", "success", "good", "true": self = .ok
        case "warn", "warning", "degraded": self = .warning
        case "fail", "failed", "error", "bad", "false", "missing": self = .failed
        case "skip", "skipped", "info", "n/a", "na": self = .skipped
        default: self = .unknown
        }
    }

    var symbol: String {
        switch self {
        case .ok: return "checkmark.circle.fill"
        case .warning: return "exclamationmark.triangle.fill"
        case .failed: return "xmark.octagon.fill"
        case .skipped: return "minus.circle.fill"
        case .unknown: return "questionmark.circle.fill"
        }
    }

    var color: Color {
        switch self {
        case .ok: return .green
        case .warning: return .orange
        case .failed: return .red
        case .skipped, .unknown: return .secondary
        }
    }

    /// Spoken status for VoiceOver (not conveyed by icon color alone).
    var spokenLabel: String {
        switch self {
        case .ok: return "Passed"
        case .warning: return "Warning"
        case .failed: return "Failed"
        case .skipped: return "Skipped"
        case .unknown: return "Unknown status"
        }
    }
}

/// Which primary screen the shell shows under notices (matches `DetailView` routing).
enum AppShellContent: Equatable, Sendable {
    case onboarding
    case waitingForDaemon
    case screen(SidebarItem)
}

enum AppShellPresentation {
    static func primaryContent(
        connection: ConnectionState,
        hasData: Bool,
        selection: SidebarItem
    ) -> AppShellContent {
        if connection == .noCLI, selection != .settings {
            return .onboarding
        }
        if !hasData, selection != .settings {
            return .waitingForDaemon
        }
        return .screen(selection)
    }
}

/// Daemon row on Overview: label text that matches connection state.
enum DaemonConnectionPresentation {
    static func statusLabel(
        connection: ConnectionState,
        isMock: Bool,
        daemonStartedAt: Date?
    ) -> String {
        if isMock { return "Sample data (no daemon)" }
        switch connection {
        case .connected:
            if let started = daemonStartedAt {
                return "Running since \(started.formatted(date: .omitted, time: .shortened))"
            }
            return "Running"
        case .checking: return "Connecting…"
        case .starting: return "Starting…"
        case .notRunning: return "Not running"
        case .noCLI: return "Not installed"
        }
    }
}


/// Spoken text for accessibility. Kept as plain functions so tests can pin the wording.
enum NoticeAccessibility {
    /// Title and optional message only. No trailing ". " when `message` is missing, and never action titles.
    static func spokenLabel(title: String, message: String?) -> String {
        guard let message, !message.isEmpty else { return title }
        return "\(title). \(message)"
    }
}

enum SizeFieldAccessibility {
    static func fieldLabel(name: String) -> String { name }

    static func stepperLabel(name: String) -> String { "Adjust \(name.lowercased())" }
}

enum MenuBarAccessibility {
    static let hint = "Shows the VMBridge menu"
}

/// Agents page: sort order and install/connect status strings.
enum AgentCatalog {
    static func sortedAgents(_ agents: [AgentInfo]) -> [AgentInfo] {
        agents.enumerated().sorted { lhs, rhs in
            let l = (lhs.element.configured ? 0 : lhs.element.detected ? 1 : 2, lhs.offset)
            let r = (rhs.element.configured ? 0 : rhs.element.detected ? 1 : 2, rhs.offset)
            return l < r
        }.map(\.element)
    }

    static func statusLabel(configured: Bool, detected: Bool) -> String {
        if configured { return "Connected" }
        if detected { return "Installed · not connected" }
        return "Not found on this Mac"
    }

    static func addRemoveLabel(configured: Bool, agentName: String) -> String {
        configured ? "Remove VMBridge from \(agentName)" : "Add VMBridge to \(agentName)"
    }

    /// Action result for the Add/Remove button hint, not the connection status.
    static func addRemoveHint(configured: Bool, agentName: String) -> String {
        configured ? "Removes VMBridge from \(agentName)" : "Adds VMBridge to \(agentName)"
    }
}

// MARK: - MCP URLs

enum MCPEndpointLabel {
    /// "On this Mac" for loopback; for VMs, which Parallels network the address is on.
    static func label(for url: String) -> String {
        let host = URLComponents(string: url)?.host ?? ""
        if isLoopback(url) { return "On this Mac" }
        if host.hasPrefix("10.211.55.") { return "From VMs · Shared network" }
        if host.hasPrefix("10.37.129.") { return "From VMs · Host-only network" }
        return "From VMs"
    }

    /// The network name alone, for URLs that are only ever used from inside a VM.
    static func networkName(for url: String) -> String {
        let host = URLComponents(string: url)?.host ?? ""
        if host.hasPrefix("10.211.55.") { return "Shared network" }
        if host.hasPrefix("10.37.129.") { return "Host-only network" }
        return host
    }

    static func isLoopback(_ url: String) -> Bool {
        let host = URLComponents(string: url)?.host ?? ""
        return host == "127.0.0.1" || host == "localhost" || host == "::1"
    }
}

// MARK: - Dates

enum RelativeTime {
    /// "now", "12 s ago", "4 min ago", "Yesterday", …
    static func short(_ date: Date?, now: Date = Date()) -> String {
        guard let date else { return "None" }
        let seconds = now.timeIntervalSince(date)
        if seconds < 5 { return "now" }
        if seconds < 60 { return "\(Int(seconds)) s ago" }
        return date.formatted(.relative(presentation: .numeric, unitsStyle: .abbreviated))
    }

    /// "14:22:03" today, "Yesterday 14:22", "Oct 9, 14:22" otherwise.
    static func clock(_ date: Date?, now: Date = Date()) -> String {
        guard let date else { return "None" }
        let calendar = Calendar.current
        if calendar.isDate(date, inSameDayAs: now) {
            return date.formatted(date: .omitted, time: .standard)
        }
        if let yesterday = calendar.date(byAdding: .day, value: -1, to: now), calendar.isDate(date, inSameDayAs: yesterday) {
            return "Yesterday " + date.formatted(date: .omitted, time: .shortened)
        }
        return date.formatted(.dateTime.month(.abbreviated).day().hour().minute())
    }
}
