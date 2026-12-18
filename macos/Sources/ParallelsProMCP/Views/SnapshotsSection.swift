import SwiftUI

struct SnapshotsSection: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry
    @State private var showTakeSheet = false
    @State private var pendingRevert: VMSnapshot?
    @State private var pendingDelete: VMSnapshot?

    var body: some View {
        let state = model.snapshotsState(for: vm.uuid)
        let working = model.isBusy(.snapshotOperation(vm.uuid))
        Section {
            if !state.loaded {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Loading snapshots…").foregroundStyle(.secondary)
                }
            } else if state.items.isEmpty {
                HStack(spacing: 10) {
                    Image(systemName: "camera")
                        .foregroundStyle(.secondary)
                        .frame(width: 20)
                    Text("No snapshots yet. Take one before letting an agent make big changes.")
                        .foregroundStyle(.secondary)
                }
            } else {
                ForEach(state.items) { snapshot in
                    SnapshotRow(
                        snapshot: snapshot,
                        disabled: working || !model.isConnected,
                        onRevert: { pendingRevert = snapshot },
                        onDelete: { pendingDelete = snapshot }
                    )
                }
            }
            ScopedError(scope: .snapshots(vm.uuid))
        } header: {
            HStack {
                Text("Snapshots")
                Spacer()
                if working {
                    ProgressView().controlSize(.small)
                        .padding(.trailing, 4)
                }
                Button("Take Snapshot…") { showTakeSheet = true }
                    .disabled(working || !model.isConnected)
            }
        }
        .sheet(isPresented: $showTakeSheet) {
            TakeSnapshotSheet(vm: vm)
        }
        .alert(
            "Revert “\(vm.name)” to “\(pendingRevert?.name ?? "")”?",
            isPresented: Binding(get: { pendingRevert != nil }, set: { if !$0 { pendingRevert = nil } }),
            presenting: pendingRevert
        ) { snapshot in
            Button("Revert", role: .destructive) { model.revertSnapshot(vm.uuid, id: snapshot.id) }
            Button("Cancel", role: .cancel) {}
        } message: { _ in
            Text("Everything that changed in the VM since this snapshot is lost, unless you take another snapshot first.")
        }
        .alert(
            "Delete the snapshot “\(pendingDelete?.name ?? "")”?",
            isPresented: Binding(get: { pendingDelete != nil }, set: { if !$0 { pendingDelete = nil } }),
            presenting: pendingDelete
        ) { snapshot in
            Button("Delete", role: .destructive) { model.deleteSnapshot(vm.uuid, id: snapshot.id) }
            Button("Cancel", role: .cancel) {}
        } message: { _ in
            Text("You can’t undo this. The VM itself is not affected.")
        }
    }
}

struct SnapshotRow: View {
    let snapshot: VMSnapshot
    let disabled: Bool
    let onRevert: () -> Void
    let onDelete: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: snapshot.current ? "location.fill" : "clock.arrow.circlepath")
                .foregroundStyle(snapshot.current ? AnyShapeStyle(.tint) : AnyShapeStyle(.secondary))
                .frame(width: 20)
                .help(snapshot.current ? "The VM is running from this snapshot" : "")
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(snapshot.name)
                        .lineLimit(1)
                        .textSelection(.enabled)
                    if snapshot.current {
                        Tag(text: "Current")
                    }
                }
                Text(dateText)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 8)
            Button("Revert…", action: onRevert)
                .controlSize(.small)
                .disabled(disabled)
            Button(role: .destructive, action: onDelete) {
                Image(systemName: "trash")
            }
            .controlSize(.small)
            .help("Delete this snapshot")
            .accessibilityLabel("Delete snapshot")
            .disabled(disabled)
        }
        .contextMenu {
            Button("Revert to This Snapshot…", action: onRevert).disabled(disabled)
            Button("Delete Snapshot…", role: .destructive, action: onDelete).disabled(disabled)
        }
    }

    private var dateText: String {
        guard let date = snapshot.parsedDate else { return snapshot.date ?? "Date unknown" }
        let absolute = date.formatted(date: .abbreviated, time: .shortened)
        if Date().timeIntervalSince(date) < 86_400 * 2 {
            return absolute + " · " + RelativeTime.short(date)
        }
        return absolute
    }
}

struct TakeSnapshotSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let vm: VmEntry
    @State private var name = ""
    @State private var description = ""
    @State private var saving = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: "camera.fill")
                    .font(.system(size: 24))
                    .foregroundStyle(.tint)
                    .frame(width: 36)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Take a Snapshot of “\(vm.name)”").font(.headline)
                    Text("Saves the VM’s current state so you can return to it later.")
                        .foregroundStyle(.secondary)
                }
            }
            Form {
                TextField("Name", text: $name)
                TextField("Description", text: $description, prompt: Text("Optional"), axis: .vertical)
                    .lineLimit(2...4)
            }
            .formStyle(.columns)
            if let error = model.errors[.snapshots(vm.uuid)], !saving {
                InlineError(message: error)
            }
            HStack {
                Spacer()
                if saving {
                    ProgressView().controlSize(.small)
                    Text("Taking snapshot…").foregroundStyle(.secondary)
                }
                Button("Cancel", role: .cancel) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .disabled(saving)
                Button("Take Snapshot") { save() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(name.trimmingCharacters(in: .whitespaces).isEmpty || saving)
            }
        }
        .padding(20)
        .frame(width: 460)
        .onAppear {
            model.errors[.snapshots(vm.uuid)] = nil
            name = "Snapshot " + Date().formatted(date: .abbreviated, time: .shortened)
        }
    }

    private func save() {
        saving = true
        let title = name.trimmingCharacters(in: .whitespaces)
        let notes = description.trimmingCharacters(in: .whitespacesAndNewlines)
        Task {
            let ok = await model.takeSnapshot(vm.uuid, name: title, description: notes.isEmpty ? nil : notes)
            saving = false
            if ok { dismiss() }
        }
    }
}
