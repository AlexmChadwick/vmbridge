import SwiftUI

/// The AI agents on this Mac, and one-click Add / Remove for each.
struct AgentsView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        Form {
            Section {
                HStack(alignment: .top, spacing: 12) {
                    Image(systemName: "sparkles")
                        .font(.title2)
                        .foregroundStyle(.tint)
                        .frame(width: 30)
                    VStack(alignment: .leading, spacing: 4) {
                        Text("Connect your AI agents").font(.headline)
                        Text(introText)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                .padding(.vertical, 4)
            }

            Section {
                if !model.agentsLoaded {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text("Looking for agents…").foregroundStyle(.secondary)
                    }
                } else if model.agents.isEmpty {
                    Text("The daemon didn’t report any agents.")
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(sortedAgents) { agent in
                        AgentRow(agent: agent, showsInsideTag: !insideIsUniversal)
                    }
                }
                ScopedError(scope: .agents)
            } header: {
                HStack {
                    Text("On This Mac")
                    Spacer()
                    if model.isBusy(.agentsLoad), model.agentsLoaded {
                        ProgressView().controlSize(.small)
                    }
                }
            }

            Section {
                if let url = model.mcpURLs.first(where: MCPEndpointLabel.isLoopback) ?? model.mcpURLs.first {
                    LabeledContent("URL") { CopyableValue(value: url, label: "Copy URL") }
                }
                LabeledContent("Token") {
                    if let token = model.hostToken {
                        SecretField(secret: token)
                    } else {
                        Text("Shown when the daemon is running").foregroundStyle(.secondary)
                    }
                }
            } header: {
                Text("Other MCP Clients")
            } footer: {
                Text("Any MCP client that speaks streamable HTTP can connect with this URL. Send the token as “Authorization: Bearer <token>”. Keep it private: it lets an agent use every VM you allow.")
                    .footnoteStyle()
            }
        }
        .formStyle(.grouped)
        .contentMargins(.horizontal, 20, for: .scrollContent)
        .disabled(!model.isConnected)
        .task {
            guard model.mode != .snapshot else { return }
            await model.loadAgents()
        }
    }

    /// True when every agent can also run inside a VM, so a per-row tag would say nothing.
    private var insideIsUniversal: Bool {
        !model.agents.isEmpty && model.agents.allSatisfy(\.supportsInside)
    }

    private var introText: String {
        var text = "Add VMBridge to an agent and it can work with your VMs, within the limits you set on each VM’s page. After adding, quit and reopen the agent so it loads the new server."
        if insideIsUniversal {
            text += " Each of these can also run inside a VM; set that up on the VM’s page."
        }
        return text
    }

    /// Connected first, then installed, then the rest; otherwise the daemon's order.
    private var sortedAgents: [AgentInfo] {
        AgentCatalog.sortedAgents(model.agents)
    }
}

struct AgentRow: View {
    @Environment(AppModel.self) private var model
    let agent: AgentInfo
    var showsInsideTag = true

    var body: some View {
        let busy = model.isBusy(.agent(agent.id))
        HStack(alignment: .center, spacing: 12) {
            RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(agent.detected ? AnyShapeStyle(.tint.opacity(0.14)) : AnyShapeStyle(.quaternary))
                .frame(width: 32, height: 32)
                .overlay {
                    Image(systemName: AgentNames.symbol(for: agent.id))
                        .foregroundStyle(agent.detected ? AnyShapeStyle(.tint) : AnyShapeStyle(.secondary))
                }
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 6) {
                    Text(agent.name)
                        .font(.body.weight(.medium))
                        .lineLimit(1)
                        .truncationMode(.tail)
                        .help(agent.configPath.map { "Config: \(CLISection.abbreviate($0))" } ?? agent.name)
                    if agent.supportsInside, showsInsideTag {
                        Tag(text: "Also inside VMs", color: .secondary)
                            .lineLimit(1)
                            .fixedSize()
                            .layoutPriority(1)
                            .help("Can also be set up inside a VM from that VM’s page")
                    }
                }
                status
                if let notes = agent.notes {
                    Text(notes)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                        .lineLimit(4)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let message = model.agentMessages[agent.id] {
                    Label(message, systemImage: "info.circle")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let error = model.errors[.agent(agent.id)] {
                    InlineError(message: error) { model.errors[.agent(agent.id)] = nil }
                }
            }
            Spacer(minLength: 12)
            if busy {
                ProgressView().controlSize(.small)
            }
            Button(agent.configured ? "Remove" : "Add") {
                model.connectAgent(agent.id, connect: !agent.configured)
            }
            .disabled(busy)
            .help(AgentCatalog.addRemoveLabel(configured: agent.configured, agentName: agent.name))
            .accessibilityLabel(AgentCatalog.addRemoveLabel(configured: agent.configured, agentName: agent.name))
            .accessibilityHint(AgentCatalog.addRemoveHint(configured: agent.configured, agentName: agent.name))
        }
        .padding(.vertical, 3)
    }

    @ViewBuilder
    private var status: some View {
        let label = AgentCatalog.statusLabel(configured: agent.configured, detected: agent.detected)
        if agent.configured {
            Label(label, systemImage: "checkmark.circle.fill")
                .font(.callout)
                .foregroundStyle(.green)
                .accessibilityLabel("Status: \(label)")
        } else {
            Text(label)
                .font(.callout)
                .foregroundStyle(agent.detected ? .secondary : .tertiary)
                .accessibilityLabel("Status: \(label)")
        }
    }
}
