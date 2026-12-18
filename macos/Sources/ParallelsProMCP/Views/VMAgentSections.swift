import SwiftUI

// MARK: - AI Agents (Settings › AI Agents)

struct VMAgentSection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry

    var body: some View {
        let agent = vm.agent
        let globallyPaused = model.agentsPaused
        Section {
            Toggle(isOn: binding(\.agentControl)) {
                Text("Allow agent control of this VM")
                Text("Agents can see the screen, use the keyboard and mouse, run commands, move files, use the clipboard, sign in, power the VM on and off, and take or revert snapshots.")
            }
            Toggle(isOn: binding(\.adminExec)) {
                Text("Allow administrator commands")
                Text("Commands may run as root, SYSTEM or Administrator.")
            }
            .disabled(!agent.agentControl)
            Toggle(isOn: binding(\.paused)) {
                Text("Take back control")
                Text(globallyPaused
                     ? "All agents are paused from Overview, so this VM is paused too."
                     : "Pauses agents on this VM until you turn this off. Nothing else changes.")
            }
            .disabled(globallyPaused)
            Toggle(isOn: binding(\.autoCheckpoint)) {
                Text("Snapshot before agent changes")
                Text("Takes a snapshot before an agent’s first change in each session, and again immediately before a force stop, restart, or snapshot revert. If that later snapshot fails, the destructive action does not run.")
            }
            Toggle(isOn: binding(\.confirmDestructive)) {
                Text("Ask before destructive actions")
                Text("A force stop or a snapshot revert waits for you to allow it in the agent. If the agent cannot show that prompt, the action is refused. Off by default.")
            }
            Toggle(isOn: binding(\.insideAgent)) {
                Text("Agent inside the VM")
                Text("Lets an AI agent running inside this VM connect, with a token that only works for this VM.")
            }
            ScopedError(scope: .vmAgent(vm.uuid))
        } header: {
            Text("AI Agents")
        }
        .disabled(!model.isConnected)
    }

    private func binding(_ keyPath: WritableKeyPath<VmAgent, Bool>) -> Binding<Bool> {
        Binding(
            get: { model.vm(vm.uuid)?.agent[keyPath: keyPath] ?? false },
            set: { newValue in
                var patch = VmAgentPatch()
                switch keyPath {
                case \.agentControl: patch.agentControl = newValue
                case \.paused: patch.paused = newValue
                case \.adminExec: patch.adminExec = newValue
                case \.insideAgent: patch.insideAgent = newValue
                case \.insideSelfManage: patch.insideSelfManage = newValue
                case \.autoCheckpoint: patch.autoCheckpoint = newValue
                case \.confirmDestructive: patch.confirmDestructive = newValue
                default: return
                }
                model.updateAgent(vm.uuid, patch)
            }
        )
    }
}

// MARK: - Agent inside the VM

struct InsideAgentSection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry
    @State private var confirmRotate = false
    @State private var setupReport: SetupReport?
    @State private var settingUp: String?
    @State private var snippetKey = "claude-code"
    @State private var showManualSetup = false

    /// The agents offered for one-click setup inside the guest.
    static let setupAgents: [(id: String, name: String)] = [
        ("claude-code", "Claude Code"), ("codex", "Codex"), ("gemini", "Gemini CLI"),
    ]

    var body: some View {
        let info = model.insideInfo(for: vm.uuid)
        Section {
            if let info {
                if info.urls.isEmpty {
                    LabeledContent("MCP URL") { Text("Not reported").foregroundStyle(.secondary) }
                }
                ForEach(info.urls, id: \.self) { url in
                    LabeledContent {
                        CopyableValue(value: url, label: "Copy URL")
                    } label: {
                        Text("MCP URL")
                        if info.urls.count > 1 { Text(MCPEndpointLabel.networkName(for: url)) }
                    }
                }
                LabeledContent("Token") {
                    if let token = info.token {
                        SecretField(secret: token)
                    } else {
                        Text("Not issued yet").foregroundStyle(.secondary)
                    }
                }
                LabeledContent {
                    HStack(spacing: 8) {
                        ForEach(Self.setupAgents, id: \.id) { agent in
                            Button {
                                runSetup(agent.id, name: agent.name)
                            } label: {
                                if settingUp == agent.id {
                                    HStack(spacing: 5) {
                                        ProgressView().controlSize(.mini)
                                        Text(agent.name)
                                    }
                                } else {
                                    Text(agent.name)
                                }
                            }
                            .disabled(settingUp != nil || !vm.powerState.isRunning)
                        }
                    }
                } label: {
                    Text("Set up in VM")
                    Text(vm.powerState.isRunning
                         ? "Writes the agent’s MCP config inside the guest."
                         : "Start the VM to set up an agent inside it.")
                }
                if !info.snippets.isEmpty {
                    DisclosureGroup("Set up by hand", isExpanded: $showManualSetup) {
                        SnippetPicker(snippets: info.snippets, selection: $snippetKey)
                    }
                    .onAppear {
                        // Snapshots show the snippets so their layout gets checked too.
                        if model.mode == .snapshot, model.isMock { showManualSetup = true }
                    }
                }
            } else if model.isBusy(.insideLoad(vm.uuid)) || model.errors[.inside(vm.uuid)] == nil {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Loading connection details…").foregroundStyle(.secondary)
                }
            }

            Toggle(isOn: Binding(
                get: { model.vm(vm.uuid)?.agent.insideSelfManage ?? false },
                set: { model.updateAgent(vm.uuid, VmAgentPatch(insideSelfManage: $0)) }
            )) {
                Text("Inside agent may snapshot, revert and restart this VM")
                Text("Off means the agent inside can use the VM but not roll it back or reboot it.")
            }

            HStack {
                Spacer()
                Button("Rotate Token…") { confirmRotate = true }
                    .disabled(model.isBusy(.insideRotate(vm.uuid)))
            }
            ScopedError(scope: .inside(vm.uuid))
        } header: {
            Text("Agent Inside the VM")
        } footer: {
            Text("The agent in “\(vm.name)” connects to your Mac over the shared network provided by Parallels Desktop. Its token can’t reach any other VM.")
                .footnoteStyle()
        }
        .disabled(!model.isConnected)
        .alert("Rotate the token for “\(vm.name)”?", isPresented: $confirmRotate) {
            Button("Rotate Token", role: .destructive) { model.rotateInsideToken(vm.uuid) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Agents inside the VM that use the current token lose access until you set them up again.")
        }
        .sheet(item: $setupReport) { report in
            SetupResultSheet(report: report)
        }
    }

    private func runSetup(_ agent: String, name: String) {
        settingUp = agent
        Task {
            let result = await model.setUpInside(vm.uuid, agent: agent)
            settingUp = nil
            setupReport = SetupReport(agentName: name, vmName: vm.name, result: result)
        }
    }
}

/// Per-agent config snippets for setting up the inside agent by hand.
struct SnippetPicker: View {
    let snippets: [String: String]
    @Binding var selection: String

    private var keys: [String] {
        let preferred = ["claude-code", "codex", "gemini", "json"]
        let known = preferred.filter { snippets[$0] != nil }
        return known + snippets.keys.filter { !preferred.contains($0) }.sorted()
    }

    var body: some View {
        let current = snippets[selection] != nil ? selection : (keys.first ?? "")
        VStack(alignment: .leading, spacing: 8) {
            if keys.count <= 6 {
                picker.pickerStyle(.segmented).labelsHidden()
            } else {
                picker.pickerStyle(.menu).fixedSize()
            }
            HStack(alignment: .top, spacing: 8) {
                Text(snippets[current] ?? "")
                    .font(.system(.callout, design: .monospaced))
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                CopyButton(text: snippets[current] ?? "", label: "Copy snippet")
                    .buttonStyle(.borderless)
            }
            .padding(10)
            .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 6))
        }
        .padding(.vertical, 4)
    }

    private var picker: some View {
        Picker("Agent", selection: $selection) {
            ForEach(keys, id: \.self) { key in
                Text(Self.title(key)).tag(key)
            }
        }
    }

    static func title(_ key: String) -> String {
        switch key {
        case "json": return "JSON"
        default: return AgentNames.displayName(for: key)
        }
    }
}

struct SetupReport: Identifiable {
    let id = UUID()
    let agentName: String
    let vmName: String
    let result: SetupResult
}

struct SetupResultSheet: View {
    let report: SetupReport
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: report.result.ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
                    .font(.system(size: 30))
                    .foregroundStyle(report.result.ok ? Color.green : Color.red)
                VStack(alignment: .leading, spacing: 4) {
                    Text(report.result.ok
                         ? "\(report.agentName) is set up in “\(report.vmName)”"
                         : "Couldn’t set up \(report.agentName)")
                        .font(.headline)
                    if let message = report.result.message {
                        Text(message)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .textSelection(.enabled)
                    }
                    if report.result.ok, report.result.message == nil {
                        Text("Restart \(report.agentName) inside the VM so it loads the new server.")
                            .foregroundStyle(.secondary)
                    }
                }
            }
            if let log = report.result.log {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Log").font(.subheadline.weight(.semibold))
                    ScrollView {
                        Text(log)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(10)
                    }
                    .frame(minHeight: 90, maxHeight: 220)
                    .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 6))
                }
            }
            HStack {
                if let log = report.result.log {
                    CopyButton(text: log, label: "Copy Log", showsTitle: true)
                }
                Spacer()
                Button("Done") { dismiss() }
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 520)
    }
}

// MARK: - Sign-in password

struct PasswordSection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry
    @State private var showSheet = false
    @State private var confirmRemove = false

    var body: some View {
        let agent = vm.agent
        Section {
            LabeledContent("Account") {
                if let user = agent.signinUser {
                    Text(user).textSelection(.enabled)
                } else {
                    Text("None").foregroundStyle(.secondary)
                }
            }
            LabeledContent("Password") {
                if agent.hasPassword {
                    Label("Saved on this Mac", systemImage: "key.fill")
                } else {
                    Text("Not set").foregroundStyle(.secondary)
                }
            }
            HStack(spacing: 8) {
                Spacer()
                if model.isBusy(.password(vm.uuid)) {
                    ProgressView().controlSize(.small)
                }
                if agent.hasPassword {
                    Button("Remove…", role: .destructive) { confirmRemove = true }
                }
                Button(agent.hasPassword ? "Change…" : "Set Password…") { showSheet = true }
            }
            ScopedError(scope: .password(vm.uuid))
        } header: {
            Text("Sign-in Password")
        } footer: {
            Text("Agents can type this at the VM’s login screen. The daemon keeps it in a private file on this Mac; agents never see it.")
                .footnoteStyle()
        }
        .disabled(!model.isConnected)
        .sheet(isPresented: $showSheet) {
            PasswordSheet(vm: vm)
        }
        .alert("Remove the sign-in password for “\(vm.name)”?", isPresented: $confirmRemove) {
            Button("Remove", role: .destructive) { model.removePassword(vm.uuid) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Agents won’t be able to sign in to this VM until you set it again.")
        }
    }
}

struct PasswordSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let vm: VmEntry
    @State private var user = ""
    @State private var password = ""
    @State private var error: String?
    @State private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: "key.fill")
                    .font(.system(size: 26))
                    .foregroundStyle(.tint)
                    .frame(width: 36)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Sign-in Password for “\(vm.name)”").font(.headline)
                    Text("Stored in a private file on this Mac. Agents can type it at the login screen, but never see it.")
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Form {
                TextField("Account", text: $user, prompt: Text("Guest user name"))
                    .textContentType(.username)
                SecureField("Password", text: $password, prompt: Text("Required"))
                    .textContentType(.password)
            }
            .formStyle(.columns)
            if let error {
                InlineError(message: error)
            }
            HStack {
                Spacer()
                if saving { ProgressView().controlSize(.small) }
                Button("Cancel", role: .cancel) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("Save") { save() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(user.trimmingCharacters(in: .whitespaces).isEmpty || password.isEmpty || saving)
            }
        }
        .padding(20)
        .frame(width: 440)
        .onAppear { user = vm.agent.signinUser ?? "" }
    }

    private func save() {
        saving = true
        error = nil
        let account = user.trimmingCharacters(in: .whitespaces)
        let secret = password
        Task {
            let failure = await model.setPassword(vm.uuid, user: account, password: secret)
            saving = false
            if let failure {
                error = failure
            } else {
                password = ""
                dismiss()
            }
        }
    }
}
