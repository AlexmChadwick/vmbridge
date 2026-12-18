import SwiftUI

// MARK: - Activity screen

struct ActivityView: View {
    @Environment(AppModel.self) private var model
    @State private var search = ""
    @State private var sortOrder = [KeyPathComparator(\ActivityEvent.sortDate, order: .reverse)]

    var body: some View {
        @Bindable var model = model
        let rows = filteredRows()
        let selected = model.activitySelection.flatMap { id in
            rows.first { $0.id == id } ?? model.feed.events.first { $0.id == id }
        }
        VStack(spacing: 0) {
            content(rows: rows)
            if let selected {
                Divider()
                ActivityDetailPane(event: selected) { model.activitySelection = nil }
                    .frame(height: 216)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
            }
        }
        .animation(.easeOut(duration: 0.18), value: selected?.id)
        .searchable(text: $search, placement: .toolbar, prompt: "Search activity")
        .toolbar {
            ToolbarItem(placement: .automatic) {
                Picker(selection: $model.activityVMFilter) {
                    Text("All VMs").tag(String?.none)
                    Divider()
                    ForEach(vmOptions(), id: \.key) { option in
                        Text(option.name).tag(Optional(option.key))
                    }
                } label: {
                    Label("VM", systemImage: "line.3.horizontal.decrease.circle")
                }
                .pickerStyle(.menu)
                .help("Show activity for one VM")
                .accessibilityLabel("Filter activity by VM")
            }
        }
    }

    @ViewBuilder
    private func content(rows: [ActivityEvent]) -> some View {
        @Bindable var model = model
        if model.feed.events.isEmpty {
            VStack(spacing: 0) {
                ScopedErrorBanner(scope: .activity)
                ContentUnavailableView {
                    Label("No activity yet", systemImage: "list.bullet.rectangle.portrait")
                } description: {
                    Text("Every action an agent takes on a VM shows up here as it happens.")
                }
            }
        } else if rows.isEmpty {
            if !search.isEmpty {
                ContentUnavailableView.search(text: search)
            } else {
                ContentUnavailableView {
                    Label("Nothing for this VM", systemImage: "line.3.horizontal.decrease.circle")
                } description: {
                    Text("No agent has done anything on it yet.")
                } actions: {
                    Button("Show All VMs") { model.activityVMFilter = nil }
                }
            }
        } else {
            VStack(spacing: 0) {
                ScopedErrorBanner(scope: .activity)
                Table(rows, selection: $model.activitySelection, sortOrder: $sortOrder) {
                    TableColumn("", value: \.resultSortKey) { event in
                        ResultMark(ok: event.ok)
                            .frame(maxWidth: .infinity)
                    }
                    .width(min: 24, ideal: 26, max: 30)
                    TableColumn("Time", value: \.sortDate) { event in
                        Text(RelativeTime.clock(event.date))
                            .monospacedDigit()
                            .help(event.date?.formatted(date: .complete, time: .standard) ?? event.ts)
                    }
                    .width(min: 84, ideal: 92, max: 150)
                    TableColumn("VM", value: \.vmLabel) { event in
                        Text(event.vmLabel).lineLimit(1)
                    }
                    .width(min: 84, ideal: 116, max: 240)
                    TableColumn("Agent", value: \.clientSortKey) { event in
                        let name = model.clientName(event)
                        Text(name ?? "None")
                            .foregroundStyle(name == nil ? .secondary : .primary)
                            .lineLimit(1)
                    }
                    .width(min: 76, ideal: 104, max: 200)
                    TableColumn("Source", value: \.sourceLabel) { event in
                        SourceLabel(event: event)
                    }
                    .width(min: 84, ideal: 96, max: 130)
                    TableColumn("Action", value: \.action) { event in
                        Text(event.action)
                            .font(.system(.body, design: .monospaced))
                            .lineLimit(1)
                    }
                    .width(min: 96, ideal: 128, max: 240)
                    TableColumn("Summary", value: \.summary) { event in
                        Text(event.summary)
                            .lineLimit(1)
                            .help(event.error ?? event.summary)
                    }
                    .width(min: 140, ideal: 300)
                }
                .tableStyle(.inset(alternatesRowBackgrounds: true))
            }
        }
    }

    private func filteredRows() -> [ActivityEvent] {
        var rows = model.feed.events
        if let filter = model.activityVMFilter {
            rows = rows.filter { $0.vm.map(VMKey.normalize) == filter }
        }
        let query = search.trimmingCharacters(in: .whitespaces).lowercased()
        if !query.isEmpty {
            rows = rows.filter { event in
                [event.summary, event.action, event.vmLabel, model.clientName(event) ?? "", event.sourceLabel, event.error ?? ""]
                    .contains { $0.lowercased().contains(query) }
            }
        }
        return rows.sorted(using: sortOrder)
    }

    private func vmOptions() -> [(key: String, name: String)] {
        // The filter lists only VMs Parallels still has; the feed still shows
        // historical rows (including after vm_delete) with their stored vm_name.
        model.vms.map { (key: $0.key, name: $0.name) }
    }
}

/// Mac / Inside VM / You / CLI, with a matching symbol.
struct SourceLabel: View {
    let event: ActivityEvent

    var body: some View {
        Label(event.sourceLabel, systemImage: symbol)
            .labelStyle(.titleAndIcon)
            .lineLimit(1)
            .foregroundStyle(event.isAgent ? .primary : .secondary)
    }

    private var symbol: String {
        if event.isInsideVM { return "shippingbox" }
        switch event.source {
        case "mac": return "laptopcomputer"
        case "user": return "person.fill"
        case "cli": return "terminal"
        default: return "questionmark.circle"
        }
    }
}

/// A scope's error as a full-width bar (for screens that aren't Forms).
struct ScopedErrorBanner: View {
    @Environment(AppModel.self) private var model
    let scope: ErrorScope

    var body: some View {
        if let message = model.errors[scope] {
            NoticeBar(style: .warning, systemImage: "exclamationmark.triangle.fill", title: "Couldn’t update", message: message) {
                Button("Dismiss") { model.errors[scope] = nil }
            }
        }
    }
}

// MARK: - Details pane

/// The selected event in full, under the table: what happened on the left, the facts on
/// the right. (A pane rather than an inspector column, so the table keeps its width.)
struct ActivityDetailPane: View {
    @Environment(AppModel.self) private var model
    let event: ActivityEvent
    let onClose: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 24) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    ResultMark(ok: event.ok)
                        .font(.title3)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(event.summary.isEmpty ? event.action : event.summary)
                            .font(.headline)
                            .lineLimit(3)
                            .textSelection(.enabled)
                        Text(event.ok ? "Succeeded" : "Failed")
                            .font(.callout.weight(.medium))
                            .foregroundStyle(event.ok ? Color.green : Color.red)
                    }
                }
                if let error = event.error {
                    ScrollView {
                        Text(error)
                            .font(.system(.callout, design: .monospaced))
                            .foregroundStyle(.red)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(8)
                    .background(Color.red.opacity(0.08), in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                }
                Spacer(minLength: 0)
                HStack(spacing: 8) {
                    CopyButton(text: Self.report(event, client: model.clientName(event)), label: "Copy Details", showsTitle: true)
                    if let vm = event.vm, let entry = model.vm(vm) {
                        Button("Show VM") { model.selection = .vm(entry.uuid) }
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)

            Grid(alignment: .leadingFirstTextBaseline, horizontalSpacing: 14, verticalSpacing: 5) {
                fact("Time") {
                    Text(event.date?.formatted(date: .abbreviated, time: .standard) ?? event.ts)
                        + Text(event.date.map { "  " + RelativeTime.short($0) } ?? "").foregroundStyle(.secondary)
                }
                fact("Duration") { Text(event.durationDescription ?? "None") }
                fact("VM") { Text(event.vmLabel) }
                fact("Agent") { Text(model.clientName(event) ?? "None") }
                fact("Source") { Text(Self.sourceDetail(event)) }
                fact("Action") { Text(event.action).font(.system(.body, design: .monospaced)) }
                fact("Session") { Text(event.session.isEmpty ? "None" : event.session).font(.system(.body, design: .monospaced)) }
                fact("Process") { Text(event.pid == 0 ? "None" : String(event.pid)).monospacedDigit() }
            }
            .frame(width: 340, alignment: .topLeading)
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 14)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .background(Color(nsColor: .windowBackgroundColor))
        .overlay(alignment: .topTrailing) {
            Button(action: onClose) {
                Image(systemName: "xmark.circle.fill")
                    .font(.title3)
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.borderless)
            .keyboardShortcut(.cancelAction)
            .help("Close details (Esc)")
            .accessibilityLabel("Close details")
            .padding(10)
        }
    }

    private func fact<Content: View>(_ label: String, @ViewBuilder _ value: () -> Content) -> some View {
        GridRow {
            Text(label)
                .foregroundStyle(.secondary)
                .gridColumnAlignment(.trailing)
            value()
                .lineLimit(1)
                .truncationMode(.middle)
                .textSelection(.enabled)
        }
    }

    static func sourceDetail(_ event: ActivityEvent) -> String {
        if event.isInsideVM { return "An agent inside the VM" }
        switch event.source {
        case "mac": return "An agent on this Mac"
        case "user": return "You"
        case "cli": return "The command line"
        default: return event.source
        }
    }

    static func report(_ event: ActivityEvent, client: String?) -> String {
        var lines = [
            "Time: \(event.ts)",
            "VM: \(event.vmLabel)\(event.vm.map { " (\($0))" } ?? "")",
            "Agent: \(client ?? "None")",
            "Source: \(event.source)",
            "Action: \(event.action)",
            "Summary: \(event.summary)",
            "Result: \(event.ok ? "succeeded" : "failed")",
        ]
        if let error = event.error { lines.append("Error: \(error)") }
        if let duration = event.durationDescription { lines.append("Duration: \(duration)") }
        lines.append("Session: \(event.session), pid \(event.pid)")
        return lines.joined(separator: "\n")
    }
}

// MARK: - Compact rows (VM page)

struct VMActivitySection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry

    var body: some View {
        let events = model.recentEvents(forVM: vm.uuid, limit: 20)
        Section {
            if events.isEmpty {
                Text("No activity on this VM yet.")
                    .foregroundStyle(.secondary)
            } else {
                TimelineView(.periodic(from: .now, by: 15)) { context in
                    ForEach(events) { event in
                        CompactActivityRow(event: event, now: context.date)
                    }
                }
            }
        } header: {
            HStack {
                Text("Recent Activity")
                Spacer()
                Button("Show All") {
                    model.activityVMFilter = vm.key
                    model.selection = .activity
                }
                .disabled(events.isEmpty)
            }
        }
    }
}

struct CompactActivityRow: View {
    @Environment(AppModel.self) private var model
    let event: ActivityEvent
    let now: Date

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            ResultMark(ok: event.ok)
            VStack(alignment: .leading, spacing: 2) {
                Text(event.summary.isEmpty ? event.action : event.summary)
                    .lineLimit(2)
                if let error = event.error {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .lineLimit(2)
                }
                Text(detailLine)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            Spacer(minLength: 8)
            Text(RelativeTime.short(event.date, now: now))
                .font(.caption)
                .foregroundStyle(.secondary)
                .monospacedDigit()
        }
        .padding(.vertical, 1)
        .contentShape(Rectangle())
        .onTapGesture(count: 2) {
            model.activityVMFilter = event.vm.map(VMKey.normalize)
            model.activitySelection = event.id
            model.selection = .activity
        }
        .help("Double-click to open in Activity")
    }

    private var detailLine: String {
        var parts = [event.actorName(agents: model.agents)]
        if event.isAgent { parts.append(event.sourceLabel) }
        parts.append(event.action)
        if let duration = event.durationDescription { parts.append(duration) }
        return parts.joined(separator: " · ")
    }
}

// MARK: - Sort keys

extension ActivityEvent {
    var sortDate: Date { date ?? .distantPast }
    var clientSortKey: String { client ?? "" }
    var resultSortKey: Int { ok ? 1 : 0 }
}
