import AppKit
import SwiftUI

/// Shown when the command-line tool (and with it the daemon) isn't installed.
struct OnboardingView: View {
    @Environment(AppModel.self) private var model
    @State private var checking = false

    private var installCommand: String {
        if let repo = model.repositoryHint {
            return "cd \(Self.shellQuote(repo.path)) && ./scripts/install.sh"
        }
        return "./scripts/install.sh"
    }

    var body: some View {
        ScrollView {
            VStack(spacing: 22) {
                VStack(spacing: 10) {
                    AppIconImage(size: 96)
                        .accessibilityHidden(true)
                    Text("Install the VMBridge tools")
                        .font(.title.weight(.semibold))
                    Text("VMBridge for Parallels Desktop. This app is the control panel for a small background service, the daemon, that connects AI agents to the virtual machines. It comes with the vmbridge command (parallels-pro-mcp still works). Install it once and you’re set.")
                        .multilineTextAlignment(.center)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: 520)
                        .fixedSize(horizontal: false, vertical: true)
                }

                VStack(alignment: .leading, spacing: 14) {
                    OnboardingStep(number: 1, title: model.repositoryHint == nil
                                   ? "Open Terminal in your copy of the VMBridge repository"
                                   : "Open Terminal") {
                        if let repo = model.repositoryHint {
                            Text("Your repository is at \(CLISection.abbreviate(repo.path)).")
                                .foregroundStyle(.secondary)
                        } else {
                            Text("The folder that contains scripts/install.sh.")
                                .foregroundStyle(.secondary)
                        }
                    }
                    OnboardingStep(number: 2, title: "Run the installer") {
                        HStack(spacing: 8) {
                            Text(installCommand)
                                .font(.system(.body, design: .monospaced))
                                .textSelection(.enabled)
                                .lineLimit(2)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 6)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 6))
                            CopyButton(text: installCommand, label: "Copy command")
                                .buttonStyle(.borderless)
                        }
                        Text("It installs the vmbridge command and records where it put it. parallels-pro-mcp and guest-vm-agents are the same command.")
                            .foregroundStyle(.secondary)
                    }
                    OnboardingStep(number: 3, title: "Come back here") {
                        Text("The app finds the tool and starts the daemon by itself.")
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(20)
                .frame(maxWidth: 580, alignment: .leading)
                .background(.background.secondary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(.separator))

                HStack(spacing: 10) {
                    Button {
                        checking = true
                        model.recheckInstallation()
                        Task {
                            try? await Task.sleep(for: .seconds(1))
                            checking = false
                        }
                    } label: {
                        if checking {
                            ProgressView().controlSize(.small)
                        } else {
                            Text("Check Again")
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .accessibilityLabel(checking ? "Checking installation" : "Check Again")
                    .accessibilityHint("Looks for the vmbridge command-line tool")
                    Button("Choose the Tool…") { chooseCLI() }
                        .controlSize(.large)
                        .accessibilityHint("Select the vmbridge executable manually")
                }

                VStack(spacing: 4) {
                    Text("Looked for it in")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    ForEach(searchedLocations, id: \.self) { path in
                        Text(path)
                            .font(.system(.caption, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .textSelection(.enabled)
                    }
                }
                ScopedError(scope: .cli)
                    .frame(maxWidth: 520)
            }
            .padding(32)
            .frame(maxWidth: .infinity)
        }
    }

    private var searchedLocations: [String] {
        var paths: [String] = []
        if let override = model.cliPathOverride { paths.append(CLISection.abbreviate(override) + "  (your choice)") }
        paths.append(CLISection.abbreviate(model.paths.installInfo.path) + "  (installer record)")
        paths += DaemonDiscovery.standardCLICandidates().map { CLISection.abbreviate($0.path) }
        return paths
    }

    private func chooseCLI() {
        let panel = NSOpenPanel()
        panel.title = "Choose the vmbridge Command-Line Tool"
        panel.prompt = "Choose"
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.showsHiddenFiles = true
        if panel.runModal() == .OK, let url = panel.url {
            model.chooseCLI(url)
        }
    }

    static func shellQuote(_ path: String) -> String {
        if path.allSatisfy({ $0.isLetter || $0.isNumber || "/._-~".contains($0) }) { return path }
        return "'" + path.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}

struct OnboardingStep<Content: View>: View {
    let number: Int
    let title: String
    @ViewBuilder var content: () -> Content

    var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Text("\(number)")
                .font(.callout.weight(.bold))
                .foregroundStyle(.white)
                .frame(width: 24, height: 24)
                .background(Circle().fill(.tint))
            VStack(alignment: .leading, spacing: 6) {
                Text(title).font(.headline)
                content()
            }
        }
    }
}
