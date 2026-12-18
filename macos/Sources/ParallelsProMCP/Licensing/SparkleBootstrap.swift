import Darwin
import Foundation
import ObjectiveC

/// Starts Sparkle when the release build embedded Sparkle.framework.
///
/// A build without the framework (the default, until the owner sets
/// `SPARKLE_FRAMEWORK`) does nothing. Feed URL and public key live in
/// Info.plist (`SUFeedURL`, `SUPublicEDKey`), filled by `scripts/build-macos-app.sh`
/// from Actions secrets. See `macos/Sparkle/appcast-template.xml`.
enum SparkleBootstrap {
    @MainActor
    private static var retainedController: AnyObject?

    static func frameworkURL(bundle: Bundle = .main) -> URL? {
        guard let url = bundle.privateFrameworksURL?.appendingPathComponent("Sparkle.framework") else { return nil }
        return FileManager.default.fileExists(atPath: url.path) ? url : nil
    }

    /// Load Sparkle and start its standard updater. Safe to call when Sparkle is absent.
    @MainActor
    static func startIfBundled(bundle: Bundle = .main) {
        guard retainedController == nil, let framework = frameworkURL(bundle: bundle) else { return }
        guard Bundle(url: framework)?.load() == true else { return }
        guard let cls = NSClassFromString("SPUStandardUpdaterController") as? NSObject.Type else { return }
        retainedController = makeController(cls)
    }

    /// True when this build embeds Sparkle, so the app can offer "Check for Updates…".
    static func isBundled(bundle: Bundle = .main) -> Bool {
        frameworkURL(bundle: bundle) != nil
    }

    /// Run Sparkle's user-initiated check (`-[SPUStandardUpdaterController checkForUpdates:]`).
    /// Does nothing when Sparkle is absent or failed to start.
    @MainActor
    static func checkForUpdates() {
        guard let controller = retainedController as? NSObject else { return }
        let selector = NSSelectorFromString("checkForUpdates:")
        guard controller.responds(to: selector) else { return }
        _ = controller.perform(selector, with: nil)
    }

    /// Sparkle 2's `-[SPUStandardUpdaterController initWithStartingUpdater:updaterDelegate:userDriverDelegate:]`.
    @MainActor
    private static func makeController(_ cls: NSObject.Type) -> AnyObject? {
        let selector = NSSelectorFromString("initWithStartingUpdater:updaterDelegate:userDriverDelegate:")
        guard let method = class_getInstanceMethod(cls, selector) else { return nil }
        // `NSObject.alloc()` is unavailable to Swift. Call it through the runtime.
        let allocSelector = NSSelectorFromString("alloc")
        guard let allocMethod = class_getClassMethod(cls, allocSelector) else { return nil }
        typealias Alloc = @convention(c) (AnyClass, Selector) -> AnyObject
        typealias Init = @convention(c) (AnyObject, Selector, Bool, AnyObject?, AnyObject?) -> AnyObject?
        let allocate = unsafeBitCast(method_getImplementation(allocMethod), to: Alloc.self)
        let initialize = unsafeBitCast(method_getImplementation(method), to: Init.self)
        return initialize(allocate(cls, allocSelector), selector, true, nil, nil)
    }
}
