import AppKit
import SwiftUI
import UserNotifications

/// App settings. Shown in the sidebar and in the standard Settings window (⌘,).
struct SettingsView: View {
    @Environment(AppModel.self) private var model
    /// The sidebar's copy answers Agents › Run Diagnostics…; the Settings window's doesn't.
    var answersDiagnosticsRequests = true
    @State private var showDiagnostics = false
    @State private var showLegal = false

    var body: some View {
        Form {
            Section {
                Toggle(isOn: Binding(get: { model.showMenuBar }, set: { model.setShowMenuBar($0) })) {
                    Text("Show in menu bar")
                    Text("Every VM’s agent switches one click away, and an icon that lights up while agents work.")
                }
            } header: {
                Text("Menu Bar")
            }

            Section {
                Toggle(isOn: Binding(get: { model.policy?.notifyOnAgentStart ?? true }, set: { model.setNotifyOnAgentStart($0) })) {
                    Text("Notify when an agent starts working on a VM")
                    Text("One notification per agent session and VM.")
                }
                .disabled(!model.isConnected)
                if model.notifications.authorization == .denied {
                    HStack(spacing: 8) {
                        Image(systemName: "bell.slash").foregroundStyle(.orange)
                        Text("Notifications for VMBridge are turned off in System Settings.")
                            .font(.callout)
                            .foregroundStyle(.secondary)
                        Spacer()
                        Button("Open System Settings…") { NotificationService.openSystemSettings() }
                    }
                }
            } header: {
                Text("Notifications")
            }

            Section {
                Toggle(isOn: Binding(get: { model.keepRunningInBackground }, set: { model.setKeepRunningInBackground($0) })) {
                    Text("Keep running in the background")
                    Text("Starts the daemon at login and keeps it running after you quit this app, so agents can reach your VMs anytime.")
                }
                .disabled(model.isBusy(.background) || (model.mode == .live && model.cliLocation == nil))
                if model.isBusy(.background) {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(model.keepRunningInBackground ? "Removing the login item…" : "Installing the login item…")
                            .foregroundStyle(.secondary)
                    }
                }
                ScopedError(scope: .background)
            } header: {
                Text("Background")
            }

            ScreenshotSizeSection()
            CLISection()

            Section {
                LabeledContent("Port") {
                    Text(portText).monospacedDigit()
                }
                if let version = model.daemonVersion {
                    LabeledContent("Version", value: version)
                }
                LabeledContent("Diagnostics") {
                    Button("Run Diagnostics…") { showDiagnostics = true }
                        .disabled(!model.isConnected)
                        .accessibilityHint("Runs checks for Parallels Desktop, the daemon, and optionally a VM")
                }
            } header: {
                Text("Daemon")
            } footer: {
                Text("The daemon serves agents on this port, on 127.0.0.1 and the shared network provided by Parallels Desktop.")
                    .footnoteStyle()
            }

            Section {
                LabeledContent("Version", value: AppVersion.display)
                LabeledContent("Developer", value: "Chadwick Labs")
                LabeledContent("Support") {
                    Text("support@vmbridge.app")
                        .textSelection(.enabled)
                }
                Button("Acknowledgements and Legal…") { showLegal = true }
                    .help("License, third-party notices, and privacy")
                    .accessibilityLabel("Acknowledgements and Legal")
            } header: {
                Text("About")
            } footer: {
                Text(Brand.trademarkNotice)
                    .footnoteStyle()
            }
        }
        .formStyle(.grouped)
        .contentMargins(.horizontal, 20, for: .scrollContent)
        .sheet(isPresented: $showDiagnostics) {
            DiagnosticsSheet()
        }
        .sheet(isPresented: $showLegal) {
            LegalSheet()
        }
        .task {
            await model.notifications.refreshAuthorization()
        }
        .onChange(of: model.diagnosticsRequest) {
            if answersDiagnosticsRequests, model.isConnected { showDiagnostics = true }
        }
    }

    private var portText: String {
        let running = model.daemonPort
        let configured = model.policy?.daemonPort
        switch (running, configured) {
        case let (running?, configured?) where running != configured:
            return "\(running) (restart the daemon to use \(configured))"
        case let (running?, _):
            return String(running)
        case let (nil, configured?):
            return String(configured)
        default:
            return "None"
        }
    }

}

struct ScreenshotSizeSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let policy = model.policy ?? Policy()
        Section {
            LabeledContent("Maximum width") {
                SizeField(name: "Maximum width", value: policy.screenshotMaxWidth, range: 320...3840, step: 64) {
                    model.setScreenshotSize(width: $0)
                }
            }
            LabeledContent("Maximum height") {
                SizeField(name: "Maximum height", value: policy.screenshotMaxHeight, range: 240...2160, step: 50) {
                    model.setScreenshotSize(height: $0)
                }
            }
        } header: {
            Text("Screenshots for Agents")
        } footer: {
            Text("Screenshots agents receive are scaled down to fit. Smaller images are faster and use fewer tokens.")
                .footnoteStyle()
        }
        .disabled(!model.isConnected)
    }
}

/// A pixel value: a number field plus a stepper.
struct SizeField: View {
    let name: String
    let value: Int
    let range: ClosedRange<Int>
    let step: Int
    let onChange: (Int) -> Void

    var body: some View {
        let binding = Binding(get: { value }, set: { onChange(min(max($0, range.lowerBound), range.upperBound)) })
        HStack(spacing: 6) {
            TextField("", value: binding, format: .number.grouping(.never))
                .multilineTextAlignment(.trailing)
                .frame(width: 64)
                .labelsHidden()
                .accessibilityLabel(SizeFieldAccessibility.fieldLabel(name: name))
            Text("px")
                .foregroundStyle(.secondary)
                .accessibilityHidden(true)
            Stepper("", value: binding, in: range, step: step)
                .labelsHidden()
                .accessibilityLabel(SizeFieldAccessibility.stepperLabel(name: name))
        }
    }
}

struct CLISection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Section {
            LabeledContent {
                if model.isMock {
                    Text("Not used with sample data").foregroundStyle(.secondary)
                } else if let location = model.cliLocation {
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(Self.abbreviate(location.url.path))
                            .font(.system(.body, design: .monospaced))
                            .textSelection(.enabled)
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Text(location.sourceDescription)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                } else {
                    Text("Not found").foregroundStyle(.orange)
                }
            } label: {
                Text("Location")
            }
            if model.cliOverrideIsBroken {
                InlineError(message: "The tool you chose (\(Self.abbreviate(model.cliPathOverride ?? ""))) is missing or not executable, so the app is using the default location.")
            }
            HStack(spacing: 8) {
                Spacer()
                if let url = model.cliLocation?.url {
                    Button("Show in Finder") { NSWorkspace.shared.activateFileViewerSelecting([url]) }
                }
                if model.cliPathOverride != nil {
                    Button("Use Default") { model.resetCLIChoice() }
                }
                Button("Choose…") { chooseCLI() }
            }
            .disabled(model.isMock)
            ScopedError(scope: .cli)
        } header: {
            Text("Command-Line Tool")
        } footer: {
            Text("The app runs “vmbridge daemon run” from here when the daemon isn’t running.")
                .footnoteStyle()
        }
    }

    private func chooseCLI() {
        let panel = NSOpenPanel()
        panel.title = "Choose the vmbridge Command-Line Tool"
        panel.prompt = "Choose"
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.showsHiddenFiles = true
        panel.treatsFilePackagesAsDirectories = true
        let localBin = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin")
        panel.directoryURL = model.cliLocation?.url.deletingLastPathComponent()
            ?? (FileManager.default.fileExists(atPath: localBin.path) ? localBin : nil)
        if panel.runModal() == .OK, let url = panel.url {
            model.chooseCLI(url)
        }
    }

    static func abbreviate(_ path: String) -> String {
        (path as NSString).abbreviatingWithTildeInPath
    }
}

/// The Settings window (⌘,) hosts the same form.
struct SettingsWindowContent: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        SettingsView(answersDiagnosticsRequests: false)
            .frame(width: 580, height: 640)
            .background {
                WindowObserver { visible, _ in
                    if model.settingsWindowVisible != visible { model.settingsWindowVisible = visible }
                }
            }
    }
}

// MARK: - Diagnostics

struct DiagnosticsSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var vmChoice: String?
    @State private var result: Result<DoctorReport, ControlAPIError>?
    @State private var running = false
    @State private var runCount = 0

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Image(systemName: "stethoscope")
                    .font(.title2)
                    .foregroundStyle(.tint)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Diagnostics").font(.headline)
                    Text(summary).font(.callout).foregroundStyle(.secondary)
                }
                Spacer()
                Picker("Also check", selection: $vmChoice) {
                    Text("This Mac only").tag(String?.none)
                    Divider()
                    ForEach(model.vms) { vm in
                        Text(vm.name).tag(Optional(vm.uuid))
                    }
                }
                .frame(width: 220)
            }
            .padding(16)
            Divider()
            DiagnosticsResults(result: result, running: running, vmName: vmChoice.flatMap { model.vm($0)?.name })
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            Divider()
            HStack {
                if case .success(let report)? = result {
                    CopyButton(text: Self.reportText(report), label: "Copy Report", showsTitle: true)
                }
                Spacer()
                Button("Run Again") { runCount += 1 }
                    .disabled(running)
                Button("Done") { dismiss() }
                    .keyboardShortcut(.defaultAction)
            }
            .padding(16)
        }
        .frame(width: 600, height: 540)
        .task(id: "\(vmChoice ?? "")#\(runCount)") {
            running = true
            result = await model.runDoctor(vm: vmChoice)
            running = false
        }
    }

    private var summary: String {
        if running { return "Running checks…" }
        switch result {
        case .success(let report):
            return report.allOK ? "Everything looks good." : "Some checks need your attention."
        case .failure:
            return "Couldn’t run the checks."
        case nil:
            return "Checks Parallels Desktop, the daemon and, optionally, a VM."
        }
    }

    static func reportText(_ report: DoctorReport) -> String {
        var lines = ["VMBridge diagnostics: \(report.allOK ? "all OK" : "needs attention")"]
        for (title, checks) in [("This Mac", report.hostChecks), ("VM", report.guestChecks)] where !checks.isEmpty {
            lines.append("")
            lines.append(title)
            for check in checks {
                lines.append("[\(check.status)] \(check.name)\(check.detail.map { ": \($0)" } ?? "")")
            }
        }
        return lines.joined(separator: "\n")
    }
}

struct DiagnosticsResults: View {
    let result: Result<DoctorReport, ControlAPIError>?
    let running: Bool
    let vmName: String?

    var body: some View {
        if running && result == nil {
            ProgressView("Running checks…")
        } else {
            switch result {
            case .success(let report):
                Form {
                    DoctorChecksSection(title: "This Mac", checks: report.hostChecks)
                    if !report.guestChecks.isEmpty || vmName != nil {
                        DoctorChecksSection(title: vmName.map { "“\($0)”" } ?? "VM", checks: report.guestChecks)
                    }
                }
                .formStyle(.grouped)
                .contentMargins(.horizontal, 20, for: .scrollContent)
                .opacity(running ? 0.5 : 1)
            case .failure(let error):
                ContentUnavailableView {
                    Label("Couldn’t run diagnostics", systemImage: "exclamationmark.triangle")
                } description: {
                    Text(error.errorDescription ?? "Unknown error")
                }
            case nil:
                ProgressView()
            }
        }
    }
}

struct DoctorChecksSection: View {
    let title: String
    let checks: [DoctorCheck]

    var body: some View {
        Section(title) {
            if checks.isEmpty {
                Text("No checks reported.").foregroundStyle(.secondary)
            }
            ForEach(checks) { check in
                let status = DoctorStatus(check.status)
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Image(systemName: status.symbol)
                        .foregroundStyle(status.color)
                        .frame(width: 18)
                        .accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(check.name).font(.body.weight(.medium))
                        if let detail = check.detail {
                            Text(detail)
                                .font(.callout)
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    Spacer(minLength: 0)
                    if status == .unknown {
                        Text(check.status).font(.caption).foregroundStyle(.secondary)
                    }
                }
                .accessibilityElement(children: .combine)
                .accessibilityLabel("\(check.name), \(status.spokenLabel)\(check.detail.map { ": \($0)" } ?? "")")
            }
        }
    }
}
