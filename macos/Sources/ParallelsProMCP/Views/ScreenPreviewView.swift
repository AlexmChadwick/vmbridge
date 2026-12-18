import SwiftUI

/// A live view of the VM's screen, refreshed about once a second while the VM runs and
/// this window is key. Polling stops when the page goes away or the window loses focus.
struct ScreenPreview: View {
    @Environment(AppModel.self) private var model
    let vm: VmEntry

    private var isLive: Bool {
        model.mode != .snapshot ? model.mainWindowKey : true
    }

    var body: some View {
        let frame = model.screenFrame(for: vm.uuid)
        let problem = model.screenProblem(for: vm.uuid)
        ZStack {
            Color.black
            if vm.powerState.isRunning, let frame {
                Image(nsImage: frame.image)
                    .resizable()
                    .interpolation(.high)
                    .aspectRatio(contentMode: .fit)
                    .accessibilityLabel("Screen of \(vm.name)")
            } else {
                placeholder(problem: problem)
            }
        }
        .aspectRatio(aspect(of: frame), contentMode: .fit)
        .frame(maxWidth: .infinity, maxHeight: 560)
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(Color.primary.opacity(0.15), lineWidth: 1)
        }
        .overlay(alignment: .topLeading) {
            if vm.powerState.isRunning, frame != nil {
                LiveBadge(live: isLive && problem == nil && model.isConnected)
                    .padding(10)
            }
        }
        .overlay(alignment: .bottom) {
            if vm.powerState.isRunning, frame != nil, case .failed(let message)? = problem {
                Label(message, systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .lineLimit(2)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(.ultraThinMaterial, in: Capsule())
                    .padding(10)
            }
        }
        .task(id: "\(vm.key)|\(vm.state)|\(model.mainWindowKey)|\(model.isConnected)") {
            await poll()
        }
    }

    /// The live frame's own shape when there is one (VMs run at 4:3, 16:10, …), else 16:10.
    private func aspect(of frame: ScreenFrame?) -> CGFloat {
        guard vm.powerState.isRunning, let size = frame?.image.size, size.width > 0, size.height > 0 else { return 16.0 / 10.0 }
        return min(max(size.width / size.height, 1.0), 2.4)
    }

    private func poll() async {
        guard model.mode != .snapshot, model.isConnected, vm.powerState.isRunning, model.mainWindowKey else { return }
        while !Task.isCancelled {
            await model.refreshScreen(vm.uuid)
            let healthy = model.screenProblem(for: vm.uuid) == nil
            try? await Task.sleep(for: .seconds(healthy ? 1 : 3))
        }
    }

    @ViewBuilder
    private func placeholder(problem: ScreenProblem?) -> some View {
        let state = vm.powerState
        VStack(spacing: 10) {
            if state.isTransitioning {
                ProgressView().controlSize(.large).tint(.white)
                Text(state.label).font(.headline).foregroundStyle(.white)
            } else if state.isRunning {
                if case .failed(let message)? = problem {
                    Image(systemName: "exclamationmark.triangle")
                        .font(.system(size: 30))
                        .foregroundStyle(.orange)
                    Text("Can’t show the screen")
                        .font(.headline)
                        .foregroundStyle(.white)
                    Text(message)
                        .font(.callout)
                        .foregroundStyle(.white.opacity(0.7))
                        .multilineTextAlignment(.center)
                        .frame(maxWidth: 420)
                } else if !model.mainWindowKey && model.mode != .snapshot {
                    Image(systemName: "pause.rectangle")
                        .font(.system(size: 30))
                        .foregroundStyle(.white.opacity(0.6))
                    Text("Live view pauses while this window is in the background")
                        .font(.callout)
                        .foregroundStyle(.white.opacity(0.7))
                } else {
                    ProgressView().controlSize(.large).tint(.white)
                    Text("Connecting to the screen…")
                        .font(.callout)
                        .foregroundStyle(.white.opacity(0.7))
                }
            } else {
                Image(systemName: vm.osSymbol)
                    .font(.system(size: 34, weight: .light))
                    .foregroundStyle(.white.opacity(0.55))
                Text("“\(vm.name)” is \(state.label.lowercased())")
                    .font(.headline)
                    .foregroundStyle(.white)
                Text(state.allows(.resume) ? "Resume it to see its screen here." : "Start it to see its screen here.")
                    .font(.callout)
                    .foregroundStyle(.white.opacity(0.7))
                if state.allows(.start) || state.allows(.resume) {
                    Button(state.allows(.resume) ? "Resume" : "Start") {
                        model.power(state.allows(.resume) ? .resume : .start, vm: vm.uuid)
                    }
                    .controlSize(.large)
                    .disabled(model.isBusy(.power(vm.uuid)) || !model.isConnected)
                    .padding(.top, 4)
                }
            }
        }
        .padding(24)
        .environment(\.colorScheme, .dark)
    }
}

/// "● Live" / "Paused" over the preview.
struct LiveBadge: View {
    let live: Bool

    var body: some View {
        HStack(spacing: 5) {
            Circle()
                .fill(live ? Color.red : Color.gray)
                .frame(width: 7, height: 7)
            Text(live ? "Live" : "Paused")
                .font(.caption.weight(.semibold))
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(.black.opacity(0.55), in: Capsule())
        .foregroundStyle(.white)
        .help(live ? "Updating about once a second" : "Updates resume when this window is active")
    }
}
