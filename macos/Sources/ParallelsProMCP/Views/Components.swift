import AppKit
import SwiftUI

/// The colored dot for a VM's power state.
struct StateDot: View {
    let state: PowerState
    var size: CGFloat = 8

    var body: some View {
        Circle()
            .fill(state.color)
            .frame(width: size, height: size)
            .overlay(Circle().strokeBorder(.black.opacity(0.12), lineWidth: 0.5))
            .accessibilityLabel(state.label)
    }
}

/// "● Running" in a capsule.
struct StateBadge: View {
    let state: PowerState

    var body: some View {
        HStack(spacing: 5) {
            if state.isTransitioning {
                ProgressView().controlSize(.mini)
            } else {
                StateDot(state: state, size: 7)
            }
            Text(state.label)
        }
        .font(.callout.weight(.medium))
        .padding(.horizontal, 9)
        .padding(.vertical, 3)
        .background(state.color.opacity(0.14), in: Capsule())
        .overlay(Capsule().strokeBorder(state.color.opacity(0.25), lineWidth: 0.5))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Power state: \(state.label)")
    }
}

/// A small tinted tag ("Current", "Connected", …).
struct Tag: View {
    let text: String
    var color: Color = .accentColor
    var systemImage: String?

    var body: some View {
        HStack(spacing: 3) {
            if let systemImage { Image(systemName: systemImage) }
            Text(text)
        }
        .font(.caption.weight(.semibold))
        .foregroundStyle(color)
        .padding(.horizontal, 6)
        .padding(.vertical, 2)
        .background(color.opacity(0.13), in: Capsule())
        .accessibilityLabel(text)
    }
}

/// Copies `text` to the clipboard and briefly confirms with a checkmark.
struct CopyButton: View {
    let text: String
    var label: String = "Copy"
    var showsTitle = false
    @State private var copied = false

    var body: some View {
        Button {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            withAnimation(.easeOut(duration: 0.15)) { copied = true }
            Task {
                try? await Task.sleep(for: .seconds(1.4))
                withAnimation { copied = false }
            }
        } label: {
            if showsTitle {
                Label(copied ? "Copied" : label, systemImage: copied ? "checkmark" : "doc.on.doc")
            } else {
                Image(systemName: copied ? "checkmark" : "doc.on.doc")
                    .frame(width: 14)
            }
        }
        .help(copied ? "Copied" : label)
        .accessibilityLabel(copied ? "Copied" : label)
        .accessibilityHint("Copies the value to the clipboard")
    }
}

/// A token: masked unless revealed, always copyable.
struct SecretField: View {
    let secret: String
    @State private var revealed = false

    var body: some View {
        HStack(spacing: 6) {
            Text(revealed ? secret : Self.mask(secret))
                .font(.system(.body, design: .monospaced))
                .textSelection(.enabled)
                .lineLimit(1)
                .truncationMode(.middle)
            Button {
                revealed.toggle()
            } label: {
                Image(systemName: revealed ? "eye.slash" : "eye").frame(width: 16)
            }
            .help(revealed ? "Hide" : "Show")
            .accessibilityLabel(revealed ? "Hide token" : "Show token")
            .accessibilityHint(revealed ? "Masks the token" : "Reveals the token")
            CopyButton(text: secret, label: "Copy token")
        }
        .buttonStyle(.borderless)
    }

    nonisolated static func mask(_ secret: String) -> String {
        let prefix = secret.prefix { $0 != "_" }
        let tail = secret.suffix(4)
        let lead = prefix.count < secret.count ? String(prefix) + "_" : ""
        return lead + String(repeating: "•", count: 12) + tail
    }
}

/// Monospaced, selectable text with a copy button: URLs, commands.
struct CopyableValue: View {
    let value: String
    var label: String = "Copy"

    var body: some View {
        HStack(spacing: 6) {
            Text(value)
                .font(.system(.body, design: .monospaced))
                .textSelection(.enabled)
                .lineLimit(1)
                .truncationMode(.middle)
            CopyButton(text: value, label: label)
                .buttonStyle(.borderless)
        }
    }
}

/// An inline, dismissible error row for Forms.
struct InlineError: View {
    let message: String
    var onDismiss: (() -> Void)?

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(.red)
            Text(message)
                .foregroundStyle(.primary)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            if let onDismiss {
                Button(action: onDismiss) {
                    Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                }
                .buttonStyle(.borderless)
                .help("Dismiss")
                .accessibilityLabel("Dismiss error")
            }
        }
        .font(.callout)
        .padding(.vertical, 2)
    }
}

/// Shows the model's error for `scope`, if any, as an inline row.
struct ScopedError: View {
    @Environment(AppModel.self) private var model
    let scope: ErrorScope

    var body: some View {
        if let message = model.errors[scope] {
            InlineError(message: message) { model.errors[scope] = nil }
        }
    }
}

/// A full-width notice under the toolbar (daemon down, agents paused, …).
struct NoticeBar<Actions: View>: View {
    enum Style { case warning, critical, info }

    let style: Style
    let systemImage: String
    let title: String
    var message: String?
    @ViewBuilder var actions: () -> Actions

    private var tint: Color {
        switch style {
        case .warning: return .orange
        case .critical: return .red
        case .info: return .accentColor
        }
    }

    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            Image(systemName: systemImage)
                .font(.title3)
                .foregroundStyle(tint)
                .frame(width: 24)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                    .font(.headline)
                    .fixedSize(horizontal: false, vertical: true)
                if let message {
                    Text(message)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            // Combine only this column so Resume Agents, Start Daemon,
            // Details, and Dismiss stay separate reachable controls.
            .accessibilityElement(children: .combine)
            .accessibilityLabel(NoticeAccessibility.spokenLabel(title: title, message: message))
            HStack(spacing: 8) { actions() }
                .fixedSize(horizontal: true, vertical: true)
                .layoutPriority(1)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .fixedSize(horizontal: false, vertical: true)
        .background(tint.opacity(0.11))
        .overlay(alignment: .bottom) {
            Rectangle().fill(tint.opacity(0.28)).frame(height: 1)
        }
    }
}

/// Success / failure mark for activity rows.
struct ResultMark: View {
    let ok: Bool

    var body: some View {
        Image(systemName: ok ? "checkmark.circle.fill" : "xmark.octagon.fill")
            .foregroundStyle(ok ? Color.green : Color.red)
            .accessibilityLabel(ok ? "Succeeded" : "Failed")
            .help(ok ? "Succeeded" : "Failed")
    }
}

/// The OS symbol for a VM in a rounded tile.
struct OSTile: View {
    let vm: VmEntry
    var size: CGFloat = 40

    var body: some View {
        RoundedRectangle(cornerRadius: size * 0.24, style: .continuous)
            .fill(.tint.opacity(0.14))
            .frame(width: size, height: size)
            .overlay {
                Image(systemName: vm.osSymbol)
                    .font(.system(size: size * 0.46, weight: .medium))
                    .foregroundStyle(.tint)
            }
    }
}

/// The app icon from the bundle, or a drawn stand-in when running unbundled.
struct AppIconImage: View {
    var size: CGFloat

    @MainActor private static let bundleIcon: NSImage? = Bundle.main
        .url(forResource: "AppIcon", withExtension: "icns")
        .flatMap(NSImage.init(contentsOf:))

    var body: some View {
        if let icon = Self.bundleIcon {
            Image(nsImage: icon)
                .resizable()
                .interpolation(.high)
                .frame(width: size, height: size)
        } else {
            RoundedRectangle(cornerRadius: size * 0.22, style: .continuous)
                .fill(LinearGradient(colors: [Color(red: 0.36, green: 0.49, blue: 0.98), Color(red: 0.13, green: 0.12, blue: 0.43)],
                                     startPoint: .top, endPoint: .bottom))
                .frame(width: size * 0.82, height: size * 0.82)
                .overlay {
                    Image(systemName: "sparkles")
                        .font(.system(size: size * 0.36, weight: .semibold))
                        .foregroundStyle(.white)
                }
                .frame(width: size, height: size)
        }
    }
}

/// Reports whether its window is visible and key (for polling cadence).
struct WindowObserver: NSViewRepresentable {
    var onChange: (_ visible: Bool, _ key: Bool) -> Void

    func makeNSView(context: Context) -> ObserverView {
        let view = ObserverView()
        view.onChange = onChange
        return view
    }

    func updateNSView(_ nsView: ObserverView, context: Context) {
        nsView.onChange = onChange
    }

    final class ObserverView: NSView {
        var onChange: ((Bool, Bool) -> Void)?
        private var tokens: [NSObjectProtocol] = []

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            tokens.forEach(NotificationCenter.default.removeObserver)
            tokens.removeAll()
            guard let window else {
                onChange?(false, false)
                return
            }
            let names: [Notification.Name] = [
                NSWindow.didBecomeKeyNotification, NSWindow.didResignKeyNotification,
                NSWindow.didChangeOcclusionStateNotification, NSWindow.didMiniaturizeNotification,
                NSWindow.didDeminiaturizeNotification, NSWindow.willCloseNotification,
            ]
            for name in names {
                tokens.append(NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] note in
                    let closing = note.name == NSWindow.willCloseNotification
                    MainActor.assumeIsolated { self?.report(closing: closing) }
                })
            }
            report(closing: false)
        }

        private func report(closing: Bool) {
            guard let window, !closing else {
                onChange?(false, false)
                return
            }
            let visible = window.isVisible && window.occlusionState.contains(.visible) && !window.isMiniaturized
            onChange?(visible, window.isKeyWindow)
        }
    }
}

extension View {
    /// Footnote styling for explanatory text under a Form section.
    func footnoteStyle() -> some View {
        font(.callout)
            .foregroundStyle(.secondary)
            .multilineTextAlignment(.leading)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}
