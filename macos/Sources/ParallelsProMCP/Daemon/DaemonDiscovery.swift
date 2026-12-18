import Darwin
import Foundation

/// Where the daemon, CLI and app share state.
/// `$VMBRIDGE_HOME`, then `$PARALLELS_MCP_HOME`, then `~/Library/Application Support/VMBridge`.
/// A previous Application Support folder is renamed onto that path on first use.
struct StatePaths: Equatable, Sendable {
    static let appFolderName = "VMBridge"
    /// On-disk name of the folder this product used before it was called VMBridge.
    static let legacyAppFolderName = "Parallels Pro MCP"

    var directory: URL
    /// True when `$VMBRIDGE_HOME` or `$PARALLELS_MCP_HOME` chose the folder (tests, isolated setups).
    var isOverride = false

    var daemonInfo: URL { directory.appendingPathComponent("daemon.json") }
    var installInfo: URL { directory.appendingPathComponent("install.json") }

    /// Where the output of a daemon the app starts goes: ~/Library/Logs normally,
    /// inside the state folder when it is overridden, so isolated runs stay isolated.
    var appDaemonLog: URL {
        if isOverride { return directory.appendingPathComponent("daemon-started-by-app.log") }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/VMBridge", isDirectory: true)
            .appendingPathComponent("daemon-started-by-app.log")
    }

    static func standard(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        home: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> StatePaths {
        if let override = environment["VMBRIDGE_HOME"], !override.isEmpty {
            let expanded = (override as NSString).expandingTildeInPath
            return StatePaths(directory: URL(fileURLWithPath: expanded, isDirectory: true), isOverride: true)
        }
        if let override = environment["PARALLELS_MCP_HOME"], !override.isEmpty {
            let expanded = (override as NSString).expandingTildeInPath
            return StatePaths(directory: URL(fileURLWithPath: expanded, isDirectory: true), isOverride: true)
        }
        let modern = home.appendingPathComponent("Library/Application Support/\(appFolderName)", isDirectory: true)
        let legacy = home.appendingPathComponent("Library/Application Support/\(legacyAppFolderName)", isDirectory: true)
        let chosen = claimStateDirectory(modern: modern, legacy: legacy)
        return StatePaths(directory: chosen)
    }

    /// Rename `legacy` onto `modern` when that is safe. Same rules as `claim_state_dir` in paths.py.
    /// `move` is the directory rename; tests pass a closure that fails so the fallback can be checked.
    static func claimStateDirectory(
        modern: URL,
        legacy: URL,
        fileManager: FileManager = .default,
        move: ((URL, URL) throws -> Void)? = nil
    ) -> URL {
        let moveItem = move ?? { source, destination in
            try fileManager.moveItem(at: source, to: destination)
        }
        for _ in 0..<2 {
            if isDirectory(legacy, fileManager), !fileManager.fileExists(atPath: modern.path) {
                do {
                    try fileManager.createDirectory(at: modern.deletingLastPathComponent(), withIntermediateDirectories: true)
                    try moveItem(legacy, modern)
                    return modern
                } catch {
                    if isDirectory(modern, fileManager) {
                        break
                    }
                    if isDirectory(legacy, fileManager) {
                        return legacy
                    }
                    continue
                }
            }
            break
        }
        if isDirectory(modern, fileManager) {
            return modern
        }
        if isDirectory(legacy, fileManager) {
            return legacy
        }
        return modern
    }

    private static func isDirectory(_ url: URL, _ fileManager: FileManager) -> Bool {
        var isDirectory: ObjCBool = false
        return fileManager.fileExists(atPath: url.path, isDirectory: &isDirectory) && isDirectory.boolValue
    }
}

/// The contents of daemon.json, written by the daemon while it runs.
struct DaemonInfo: Equatable, Sendable {
    var pid: Int32
    var port: Int
    var startedAt: String?
    var version: String?
    var controlToken: String
    var hostToken: String?
    var mcpURLs: [String]
}

extension DaemonInfo: Decodable {
    enum CodingKeys: String, CodingKey {
        case pid, port
        case startedAt = "started_at"
        case version
        case controlToken = "control_token"
        case hostToken = "host_token"
        case mcpURLs = "mcp_urls"
    }

    init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        guard let token = c.lenientText(.controlToken) else {
            throw DecodingError.keyNotFound(
                CodingKeys.controlToken, .init(codingPath: [], debugDescription: "daemon.json has no control_token")
            )
        }
        pid = Int32(clamping: c.lenientInt(.pid) ?? 0)
        port = c.lenientInt(.port) ?? 7865
        startedAt = c.lenientText(.startedAt)
        version = c.lenientText(.version)
        controlToken = token
        hostToken = c.lenientText(.hostToken)
        mcpURLs = c.lenient(.mcpURLs, default: [])
    }
}

/// The contents of install.json, written by `scripts/install.sh`.
struct InstallInfo: Equatable, Sendable, Decodable {
    var cli: String?
    var repo: String?
}

/// Where the CLI was found, and how.
struct CLILocation: Equatable, Sendable {
    enum Source: Equatable, Sendable {
        case userChoice
        case bundled
        case installRecord
        case standardLocation
    }

    var url: URL
    var source: Source

    var sourceDescription: String {
        switch source {
        case .userChoice: return "Chosen by you"
        case .bundled: return "Included in this app"
        case .installRecord: return "Recorded by the installer"
        case .standardLocation: return "Found in a standard location"
        }
    }
}

enum DaemonDiscovery {
    /// Standard install locations, checked in order. GUI apps don't get the shell's PATH,
    /// so the app never looks the CLI up through PATH.
    static func standardCLICandidates(home: URL = FileManager.default.homeDirectoryForCurrentUser) -> [URL] {
        let names = ["vmbridge", "guest-vm-agents", "parallels-pro-mcp"]
        let directories = [
            home.appendingPathComponent(".local/bin"),
            URL(fileURLWithPath: "/opt/homebrew/bin"),
            URL(fileURLWithPath: "/usr/local/bin"),
        ]
        return names.flatMap { name in directories.map { $0.appendingPathComponent(name) } }
    }

    static func readDaemonInfo(_ paths: StatePaths) -> DaemonInfo? {
        guard let data = try? Data(contentsOf: paths.daemonInfo) else { return nil }
        return try? JSONDecoder().decode(DaemonInfo.self, from: data)
    }

    static func readInstallInfo(_ paths: StatePaths) -> InstallInfo? {
        guard let data = try? Data(contentsOf: paths.installInfo) else { return nil }
        return try? JSONDecoder().decode(InstallInfo.self, from: data)
    }

    /// True when a process with this pid exists (even if owned by someone else).
    static func isProcessAlive(_ pid: Int32) -> Bool {
        guard pid > 0 else { return false }
        if kill(pid, 0) == 0 { return true }
        return errno == EPERM
    }

    static func isExecutable(_ url: URL) -> Bool {
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory), !isDirectory.boolValue else {
            return false
        }
        return FileManager.default.isExecutableFile(atPath: url.path)
    }

    /// The CLI shipped inside the .app.
    ///
    /// Current builds put it in `Contents/Resources/cli/vmbridge`. It cannot live
    /// in `Contents/MacOS`: the app executable is `VMBridge`, and a case-insensitive
    /// volume would treat `vmbridge` as the same file. Older builds kept the
    /// launcher in `Contents/MacOS`.
    static func bundledCLI(bundle: Bundle = .main) -> URL? {
        bundledCLI(resourceDirectory: bundle.resourceURL, auxiliaryExecutable: bundle.url(forAuxiliaryExecutable:))
    }

    static func bundledCLI(
        resourceDirectory: URL?,
        auxiliaryExecutable: (String) -> URL?
    ) -> URL? {
        let names = ["vmbridge", "guest-vm-agents", "parallels-pro-mcp"]
        if let resourceDirectory {
            for name in names {
                let url = resourceDirectory.appendingPathComponent("cli").appendingPathComponent(name)
                if isExecutable(url) { return url }
            }
        }
        for name in names {
            // Skip a case-insensitive hit on the VMBridge Mach-O executable.
            if let url = auxiliaryExecutable(name), isExecutable(url), !isMachO(url) { return url }
        }
        return nil
    }

    /// True for a Mach-O file, so the app executable is not treated as the CLI.
    static func isMachO(_ url: URL) -> Bool {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return false }
        defer { try? handle.close() }
        let magic = handle.readData(ofLength: 4)
        guard magic.count == 4 else { return false }
        // Assemble little-endian. `load(as:)` can trap when the buffer is not aligned.
        let bytes = [UInt8](magic)
        let value = UInt32(bytes[0])
            | (UInt32(bytes[1]) << 8)
            | (UInt32(bytes[2]) << 16)
            | (UInt32(bytes[3]) << 24)
        let magics: Set<UInt32> = [
            0xFEEDFACE, 0xFEEDFACF, 0xCEFAEDFE, 0xCFFAEDFE, 0xCAFEBABE, 0xBEBAFECA,
        ]
        return magics.contains(value)
    }

    /// The CLI to run: the user's choice, then the copy inside this app, then install.json, then the standard locations.
    static func locateCLI(
        override: String?,
        paths: StatePaths,
        candidates: [URL] = standardCLICandidates(),
        bundled: URL? = nil
    ) -> CLILocation? {
        if let override, !override.isEmpty {
            let url = URL(fileURLWithPath: (override as NSString).expandingTildeInPath)
            if isExecutable(url) { return CLILocation(url: url, source: .userChoice) }
        }
        if let bundled, isExecutable(bundled) {
            return CLILocation(url: bundled, source: .bundled)
        }
        if let cli = readInstallInfo(paths)?.cli, !cli.isEmpty {
            let url = URL(fileURLWithPath: (cli as NSString).expandingTildeInPath)
            if isExecutable(url) { return CLILocation(url: url, source: .installRecord) }
        }
        for url in candidates where isExecutable(url) {
            return CLILocation(url: url, source: .standardLocation)
        }
        return nil
    }

    /// The repository checkout the installer lives in, if the app can tell: from
    /// install.json, or because the app was built into `<repo>/build/`.
    static func repositoryHint(paths: StatePaths, bundleURL: URL = Bundle.main.bundleURL) -> URL? {
        var candidates: [URL] = []
        if let repo = readInstallInfo(paths)?.repo, !repo.isEmpty {
            candidates.append(URL(fileURLWithPath: (repo as NSString).expandingTildeInPath, isDirectory: true))
        }
        if bundleURL.pathExtension == "app" {
            candidates.append(bundleURL.deletingLastPathComponent().deletingLastPathComponent())
        }
        let fileManager = FileManager.default
        return candidates.first { url in
            fileManager.fileExists(atPath: url.appendingPathComponent("scripts/install.sh").path)
                || (fileManager.fileExists(atPath: url.appendingPathComponent("pyproject.toml").path)
                    && fileManager.fileExists(atPath: url.appendingPathComponent("parallels_mcp").path))
        }
    }
}
