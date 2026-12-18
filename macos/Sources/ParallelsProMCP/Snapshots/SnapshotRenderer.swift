import AppKit
import SwiftUI

/// `--render-snapshots <dir>`: renders the main screens with the mock data into PNGs,
/// in light and dark appearance, then exits.
///
/// SwiftUI's `ImageRenderer` only draws SwiftUI-rendered content: grouped `Form`s come out
/// blank and `Table`, `NavigationSplitView` and other AppKit-backed views as placeholders.
/// So the default engine hosts each scene in an offscreen window and captures it with
/// `cacheDisplay`, which renders those controls for real. `--snapshot-engine imagerenderer`
/// uses `ImageRenderer` instead, for comparison.
@MainActor
enum SnapshotRenderer {
    static func run(outputDirectory: URL, engine: LaunchOptions.SnapshotEngine, only filter: String? = nil, live: Bool = false) -> Never {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            let status = await render(to: outputDirectory, engine: engine, filter: filter, live: live)
            exit(status)
        }
        app.run()
        exit(0)
    }

    private static func render(to directory: URL, engine: LaunchOptions.SnapshotEngine, filter: String?, live: Bool) async -> Int32 {
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        } catch {
            FileHandle.standardError.write(Data("Couldn’t create \(directory.path): \(error.localizedDescription)\n".utf8))
            return 73 // EX_CANTCREAT
        }
        let model = AppModel(mode: .snapshot)
        if live {
            guard await model.prepareForLiveSnapshots() else {
                FileHandle.standardError.write(Data("No running daemon answered (daemon.json, pid and GET /api/status).\n".utf8))
                return 69 // EX_UNAVAILABLE
            }
        } else {
            await model.prepareForSnapshots()
        }

        var written: [String] = []
        var failures: [String] = []
        let catalog = live ? SnapshotScenes.live(model) : SnapshotScenes.all
        let scenes = catalog.filter { filter == nil || $0.name.contains(filter!) }
        guard !scenes.isEmpty else {
            FileHandle.standardError.write(Data("No snapshot scene matches “\(filter ?? "")”.\n".utf8))
            return 64
        }
        for scene in scenes {
            for dark in [false, true] {
                scene.prepare(model)
                let view = scene.makeView(model)
                let name = "\(scene.name)-\(dark ? "dark" : "light").png"
                let url = directory.appendingPathComponent(name)
                let png: Data?
                switch engine {
                case .appKit:
                    png = await captureWithAppKit(view, size: scene.size, growToFit: scene.growToFit, dark: dark)
                case .imageRenderer:
                    png = captureWithImageRenderer(view, size: scene.size, dark: dark)
                }
                scene.cleanUp(model)
                if let png, (try? png.write(to: url)) != nil {
                    written.append(url.path)
                } else {
                    failures.append(name)
                }
            }
        }
        print("Rendered \(written.count) snapshots (\(engine.rawValue)) into \(directory.path)")
        for path in written { print("  \(path)") }
        if !failures.isEmpty {
            FileHandle.standardError.write(Data("Failed: \(failures.joined(separator: ", "))\n".utf8))
            return 1
        }
        return 0
    }

    // MARK: Engines

    /// The window's NSAppearance drives light/dark for the AppKit engine. Forcing
    /// `colorScheme` there as well makes AppKit-backed controls draw their inactive look
    /// (e.g. `.borderedProminent` loses its accent), so it is only set for ImageRenderer.
    private static func decorate(_ view: AnyView, size: CGSize, dark: Bool, forceScheme: Bool = false) -> AnyView {
        let framed = view
            .frame(width: size.width, height: size.height)
            .background(Color(nsColor: .windowBackgroundColor))
            .environment(\.appearsActive, true)
        if forceScheme {
            return AnyView(framed.environment(\.colorScheme, dark ? .dark : .light))
        }
        return AnyView(framed)
    }

    private static func captureWithAppKit(_ view: AnyView, size: CGSize, growToFit: Bool, dark: Bool) async -> Data? {
        var size = size
        let window = NSWindow(
            contentRect: CGRect(origin: CGPoint(x: -30_000, y: -30_000), size: size),
            styleMask: [.borderless], backing: .buffered, defer: false
        )
        window.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        window.isReleasedWhenClosed = false
        let host = NSHostingView(rootView: decorate(view, size: size, dark: dark))
        host.frame = CGRect(origin: .zero, size: size)
        window.contentView = host
        window.orderFrontRegardless()
        await settle(host)

        if growToFit, let extra = overflow(in: host), extra > 1 {
            size.height = min(size.height + extra, 6000)
            host.rootView = decorate(view, size: size, dark: dark)
            window.setContentSize(size)
            host.frame = CGRect(origin: .zero, size: size)
            await settle(host)
        }

        defer {
            window.orderOut(nil)
            window.contentView = nil
        }
        guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return nil }
        host.cacheDisplay(in: host.bounds, to: rep)
        return rep.representation(using: .png, properties: [:])
    }

    private static func settle(_ host: NSView) async {
        host.layoutSubtreeIfNeeded()
        // Let SwiftUI finish layout, tables load rows and `.task`s fetch their data.
        try? await Task.sleep(for: .milliseconds(450))
        host.layoutSubtreeIfNeeded()
        host.display()
    }

    /// How much taller the content of the tallest scroll view is than the scroll view.
    private static func overflow(in view: NSView) -> CGFloat? {
        var best: CGFloat?
        func visit(_ view: NSView) {
            if let scroll = view as? NSScrollView, let document = scroll.documentView {
                let hidden = document.frame.height - scroll.contentView.bounds.height
                if hidden > (best ?? 0) { best = hidden }
            }
            view.subviews.forEach(visit)
        }
        visit(view)
        return best
    }

    private static func captureWithImageRenderer(_ view: AnyView, size: CGSize, dark: Bool) -> Data? {
        let renderer = ImageRenderer(content: decorate(view, size: size, dark: dark, forceScheme: true))
        renderer.scale = 2
        var image: NSImage?
        (NSAppearance(named: dark ? .darkAqua : .aqua) ?? NSAppearance.currentDrawing()).performAsCurrentDrawingAppearance {
            image = renderer.nsImage
        }
        guard let tiff = image?.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff) else { return nil }
        return bitmap.representation(using: .png, properties: [:])
    }
}
