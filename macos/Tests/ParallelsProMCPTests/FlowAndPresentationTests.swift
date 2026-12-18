import Foundation
import Testing
@testable import ParallelsProMCP

@MainActor
@Suite("Shell routing, daemon labels, agents, and tools readout")
struct FlowAndPresentationTests {
    private let start = Date(timeIntervalSince1970: 1_767_225_600)

    private func vm(
        uuid: String = "vm-1",
        state: String = "running",
        tools: String = "installed"
    ) -> VmEntry {
        VmEntry(
            uuid: uuid, name: "Test VM", state: state, os: "ubuntu", osFamily: "linux",
            ip: nil, tools: tools, agent: VmAgent()
        )
    }

    @Test("First-run routing: onboarding, wait, then the selected screen")
    func appShellRouting() {
        #expect(
            AppShellPresentation.primaryContent(
                connection: .connected, hasData: true, selection: .settings
            ) == .screen(.settings)
        )
        #expect(
            AppShellPresentation.primaryContent(
                connection: .noCLI, hasData: false, selection: .overview
            ) == .onboarding
        )
        #expect(
            AppShellPresentation.primaryContent(
                connection: .noCLI, hasData: false, selection: .settings
            ) == .screen(.settings)
        )
        #expect(
            AppShellPresentation.primaryContent(
                connection: .starting, hasData: false, selection: .agents
            ) == .waitingForDaemon
        )
        #expect(
            AppShellPresentation.primaryContent(
                connection: .connected, hasData: true, selection: .agents
            ) == .screen(.agents)
        )
    }

    @Test("Daemon status labels for mock mode, startup, and loss")
    func daemonStatusLabels() {
        let started = start.addingTimeInterval(3600)
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .connected, isMock: true, daemonStartedAt: started)
            == "Sample data (no daemon)"
        )
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .starting, isMock: false, daemonStartedAt: nil)
            == "Starting…"
        )
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .notRunning(nil), isMock: false, daemonStartedAt: nil)
            == "Not running"
        )
        let label = DaemonConnectionPresentation.statusLabel(connection: .connected, isMock: false, daemonStartedAt: started)
        #expect(label.hasPrefix("Running since "))
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .checking, isMock: false, daemonStartedAt: nil)
            == "Connecting…"
        )
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .noCLI, isMock: false, daemonStartedAt: nil)
            == "Not installed"
        )
        #expect(
            DaemonConnectionPresentation.statusLabel(connection: .connected, isMock: false, daemonStartedAt: nil)
            == "Running"
        )
    }

    @Test("Doctor spoken labels do not rely on color alone")
    func doctorSpokenLabels() {
        #expect(DoctorStatus.ok.spokenLabel == "Passed")
        #expect(DoctorStatus.failed.spokenLabel == "Failed")
        #expect(DoctorStatus.warning.spokenLabel == "Warning")
        #expect(DoctorStatus.skipped.spokenLabel == "Skipped")
        #expect(DoctorStatus("weird").spokenLabel == "Unknown status")
        #expect(DoctorStatus("warn").spokenLabel == "Warning")
        #expect(DoctorStatus("skip").spokenLabel == "Skipped")
    }

    @Test("Agent catalog sort and install status strings")
    func agentCatalog() {
        let agents = [
            AgentInfo(id: "b", name: "B", detected: true, configured: false, supportsInside: false),
            AgentInfo(id: "a", name: "A", detected: true, configured: true, supportsInside: true),
            AgentInfo(id: "c", name: "C", detected: false, configured: false, supportsInside: false),
        ]
        let sorted = AgentCatalog.sortedAgents(agents)
        #expect(sorted.map(\.id) == ["a", "b", "c"])
        #expect(AgentCatalog.statusLabel(configured: true, detected: true) == "Connected")
        #expect(AgentCatalog.statusLabel(configured: false, detected: true) == "Installed · not connected")
        #expect(AgentCatalog.addRemoveLabel(configured: false, agentName: "Cursor") == "Add VMBridge to Cursor")
        #expect(AgentCatalog.addRemoveLabel(configured: true, agentName: "Cursor") == "Remove VMBridge from Cursor")
        #expect(AgentCatalog.statusLabel(configured: false, detected: false) == "Not found on this Mac")
        #expect(AgentCatalog.addRemoveHint(configured: false, agentName: "Cursor") == "Adds VMBridge to Cursor")
        #expect(AgentCatalog.addRemoveHint(configured: true, agentName: "Cursor") == "Removes VMBridge from Cursor")
        // Hint is an action result, not the connection status string.
        #expect(AgentCatalog.addRemoveHint(configured: true, agentName: "Cursor") != AgentCatalog.statusLabel(configured: true, detected: true))
        #expect(AgentCatalog.addRemoveHint(configured: false, agentName: "Cursor") != AgentCatalog.statusLabel(configured: false, detected: true))
        #expect(AgentCatalog.addRemoveHint(configured: false, agentName: "Claude") != AgentCatalog.statusLabel(configured: false, detected: false))
    }

    @Test("Background daemon install failures include exit status and log tail")
    func describeFailure() {
        let result = ProcessResult(status: 2, output: "line1\nerror detail", timedOut: false)
        let message = AppModel.describeFailure("daemon install", result, tool: "vmbridge")
        #expect(message.contains("vmbridge daemon install"))
        #expect(message.contains("status 2"))
        #expect(message.contains("error detail"))
        let timeout = ProcessResult(status: -1, output: "", timedOut: true)
        #expect(AppModel.describeFailure("daemon uninstall", timeout).contains("didn’t finish in time"))
    }

    @Test("Onboarding shell quotes unsafe paths")
    func shellQuote() {
        #expect(OnboardingView.shellQuote("/Users/me/vmbridge") == "/Users/me/vmbridge")
        #expect(OnboardingView.shellQuote("/tmp/has space") == "'/tmp/has space'")
        #expect(OnboardingView.shellQuote("/tmp/o'brien") == "'/tmp/o'\\''brien'")
    }

    @MainActor
    @Test("Parallels Tools readout warns while running but not when shut down")
    func toolsReadout() {
        ToolsReadout.resetCachedStateForTesting()
        let running = vm(state: "running", tools: "not_installed")
        let runningReadout = ToolsReadout.describe(running)
        #expect(runningReadout.text == "Not installed")
        #expect(runningReadout.warn)

        let stopped = vm(state: "stopped", tools: "not_installed")
        let stoppedReadout = ToolsReadout.describe(stopped)
        #expect(stoppedReadout.warn == false)
        #expect(stoppedReadout.text.contains("Unknown while"))

        _ = ToolsReadout.describe(vm(state: "running", tools: "installed"))
        let suspended = vm(state: "suspended", tools: "unknown")
        let cached = ToolsReadout.describe(suspended)
        #expect(cached.text == "Installed")
        #expect(cached.warn == false)
        #expect(cached.help.contains("Last known"))
    }

    @Test("Diagnostics report text uses colons, not em dashes")
    func diagnosticsReportText() {
        let report = DoctorReport(
            allOK: false,
            hostChecks: [DoctorCheck(name: "Daemon", status: "ok", detail: "listening")],
            guestChecks: []
        )
        let text = DiagnosticsSheet.reportText(report)
        #expect(!text.contains("—"))
        #expect(text.hasPrefix("VMBridge diagnostics:"))
        #expect(text.contains("Daemon: listening"))
    }

    @Test("Notice spoken labels cover title and message only, never action titles")
    func noticeSpokenLabels() {
        #expect(NoticeAccessibility.spokenLabel(title: "All agents are paused", message: nil) == "All agents are paused")
        #expect(NoticeAccessibility.spokenLabel(title: "All agents are paused", message: "") == "All agents are paused")
        #expect(!NoticeAccessibility.spokenLabel(title: "All agents are paused", message: nil).hasSuffix(". "))
        #expect(!NoticeAccessibility.spokenLabel(title: "All agents are paused", message: nil).contains(". "))
        let withMessage = NoticeAccessibility.spokenLabel(
            title: "All agents are paused",
            message: "No agent can act on any VM until you resume."
        )
        #expect(withMessage == "All agents are paused. No agent can act on any VM until you resume.")
        let actionTitles = ["Resume Agents", "Start Daemon", "Details", "Dismiss"]
        for title in ["The daemon isn’t running", "All agents are paused", "Couldn’t update", "Reconnecting to the daemon…"] {
            let label = NoticeAccessibility.spokenLabel(title: title, message: nil)
            for action in actionTitles {
                #expect(!label.contains(action), "title-only label should not mention \(action)")
            }
        }
        let starting = NoticeAccessibility.spokenLabel(
            title: "Starting the daemon…",
            message: "Showing the last known state until it answers."
        )
        for action in actionTitles {
            #expect(!starting.contains(action), "title-and-message label should not mention \(action)")
        }
        let dismissCase = NoticeAccessibility.spokenLabel(title: "Couldn’t update", message: "The request failed.")
        #expect(dismissCase == "Couldn’t update. The request failed.")
        #expect(!dismissCase.contains("Dismiss"))
    }

    @Test("Screenshot size fields use the setting name, not a combined pixel group")
    func sizeFieldAccessibilityLabels() {
        #expect(SizeFieldAccessibility.fieldLabel(name: "Maximum width") == "Maximum width")
        #expect(SizeFieldAccessibility.fieldLabel(name: "Maximum height") == "Maximum height")
        #expect(SizeFieldAccessibility.stepperLabel(name: "Maximum width") == "Adjust maximum width")
        #expect(SizeFieldAccessibility.stepperLabel(name: "Maximum height") == "Adjust maximum height")
        #expect(!SizeFieldAccessibility.fieldLabel(name: "Maximum width").contains("pixels"))
        #expect(!SizeFieldAccessibility.stepperLabel(name: "Maximum width").contains("pixels"))
    }

    @Test("Menu bar extra hint describes the menu, not a window")
    func menuBarHint() {
        #expect(MenuBarAccessibility.hint == "Shows the VMBridge menu")
        #expect(!MenuBarAccessibility.hint.localizedCaseInsensitiveContains("window"))
    }
}
