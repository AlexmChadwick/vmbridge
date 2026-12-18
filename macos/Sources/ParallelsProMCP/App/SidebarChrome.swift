import AppKit
import SwiftUI

/// Read-only layout log, plus the window slot the sidebar column should fill.
///
/// `VMBRIDGE_DEBUG_LAYOUT=1` prints one stderr line when the numbers change:
/// the sidebar safe area, the window frame, `contentLayoutRect`, the list
/// scroll offset, and the sidebar root's frame height against the window height.
enum SidebarChrome {
    static var debugLogging: Bool {
        ProcessInfo.processInfo.environment["VMBRIDGE_DEBUG_LAYOUT"] == "1"
    }

    static func log(_ line: String) {
        guard debugLogging, let data = (line + "\n").data(using: .utf8) else { return }
        try? FileHandle.standardError.write(contentsOf: data)
    }

    /// Height the sidebar column should take.
    ///
    /// The list's ideal height is its outline (about 1200pt on a full
    /// library). A split view or content view that tall has grown with the
    /// document, so it is not the slot. Prefer the laid-out split view when
    /// it still fits in the window, then the content view, then the window.
    static func columnSlot(splitHeight: CGFloat, contentHeight: CGFloat, windowHeight: CGFloat) -> CGFloat {
        guard windowHeight > 1 else { return 0 }
        if splitHeight > 1, splitHeight <= windowHeight + 0.5 { return splitHeight }
        if contentHeight > 1, contentHeight <= windowHeight + 0.5 { return contentHeight }
        return windowHeight
    }
}

/// Background probe. A zero ideal size, so it cannot make the column taller.
/// Reports the window slot (never this view's own bounds) so the sidebar can
/// be locked to that height and the list can scroll inside it.
struct SidebarLayoutDebug: NSViewRepresentable {
    var onWindowContentHeight: (CGFloat) -> Void

    func makeNSView(context: Context) -> DebugView {
        let view = DebugView()
        view.onWindowContentHeight = onWindowContentHeight
        return view
    }

    func updateNSView(_ view: DebugView, context: Context) {
        view.onWindowContentHeight = onWindowContentHeight
        view.needsLayout = true
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView: DebugView, context: Context) -> CGSize? {
        CGSize(width: proposal.width ?? 0, height: proposal.height ?? 0)
    }

    final class DebugView: NSView {
        var onWindowContentHeight: ((CGFloat) -> Void)?
        private var lastLog = ""
        private var lastSent: CGFloat = 0

        override var intrinsicContentSize: NSSize {
            NSSize(width: NSView.noIntrinsicMetric, height: NSView.noIntrinsicMetric)
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            reportSlot()
        }

        override func layout() {
            super.layout()
            reportSlot()
            logIfNeeded()
        }

        /// The column slot. This probe's own bounds follow the list document
        /// (about 1200pt) and must not be fed back as the lock height.
        private func reportSlot() {
            guard let window else { return }
            let splitHeight = enclosingSplitView()?.bounds.height ?? 0
            let contentHeight = window.contentView?.bounds.height ?? 0
            let height = SidebarChrome.columnSlot(
                splitHeight: splitHeight,
                contentHeight: contentHeight,
                windowHeight: window.frame.height
            )
            guard height > 1, abs(height - lastSent) > 0.5 else { return }
            lastSent = height
            let callback = onWindowContentHeight
            DispatchQueue.main.async {
                callback?(height)
            }
        }

        private func logIfNeeded() {
            guard SidebarChrome.debugLogging, let window, let content = window.contentView else { return }
            let sidebar = convert(bounds, to: nil)
            let contentTop = content.convert(CGPoint(x: 0, y: content.bounds.maxY), to: nil).y
            let scroll = overlappingScrollView(probe: sidebar)
            let safe = scroll?.safeAreaInsets ?? safeAreaInsets
            let origin = scroll?.contentView.bounds.origin
            let originText = origin.map { String(format: "(%.1f, %.1f)", $0.x, $0.y) } ?? "unavailable"
            let slot = SidebarChrome.columnSlot(
                splitHeight: enclosingSplitView()?.bounds.height ?? 0,
                contentHeight: content.bounds.height,
                windowHeight: window.frame.height
            )
            let line = String(
                format: "VMBridge layout: safeArea top=%.1f leading=%.1f bottom=%.1f trailing=%.1f windowFrame=%@ contentLayoutRect=%@ scrollOffset=%@ sidebarFrame=%@ sidebarHeight=%.1f windowHeight=%.1f contentHeight=%.1f slotHeight=%.1f aboveWindow=%.1f",
                safe.top, safe.left, safe.bottom, safe.right,
                Self.rect(window.frame) as NSString,
                Self.rect(window.contentLayoutRect) as NSString,
                originText as NSString,
                Self.rect(sidebar) as NSString,
                sidebar.height,
                window.frame.height,
                content.bounds.height,
                slot,
                sidebar.maxY - contentTop
            )
            guard line != lastLog else { return }
            lastLog = line
            SidebarChrome.log(line)
        }

        private func enclosingSplitView() -> NSSplitView? {
            var node: NSView? = superview
            while let current = node {
                if let split = current as? NSSplitView {
                    return split
                }
                node = current.superview
            }
            return nil
        }

        private func overlappingScrollView(probe: CGRect) -> NSScrollView? {
            guard probe.width > 1 else { return nil }
            var node: NSView? = superview
            var hops = 0
            while let current = node, hops < 8 {
                if let found = overlappingScrollView(in: current, probe: probe) {
                    return found
                }
                node = current.superview
                hops += 1
            }
            return nil
        }

        private func overlappingScrollView(in view: NSView, probe: CGRect) -> NSScrollView? {
            if view === self { return nil }
            if let scroll = view as? NSScrollView {
                let frame = scroll.convert(scroll.bounds, to: nil)
                if frame.minX < probe.maxX, frame.maxX > probe.minX {
                    return scroll
                }
            }
            for subview in view.subviews {
                if let found = overlappingScrollView(in: subview, probe: probe) {
                    return found
                }
            }
            return nil
        }

        private static func rect(_ rect: CGRect) -> String {
            String(format: "(%.1f, %.1f, %.1f, %.1f)", rect.origin.x, rect.origin.y, rect.size.width, rect.size.height)
        }
    }
}
