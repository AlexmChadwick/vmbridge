import Foundation
import Testing
@testable import ParallelsProMCP

@Suite("Daemon discovery")
struct DiscoveryTests {
    /// A throwaway state directory with optional daemon.json / install.json and fake CLIs.
    struct Sandbox {
        let root: URL
        var paths: StatePaths { StatePaths(directory: root.appendingPathComponent("state")) }

        init() throws {
            root = FileManager.default.temporaryDirectory.appendingPathComponent("ppmcp-tests-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: root.appendingPathComponent("state"), withIntermediateDirectories: true)
        }

        func write(_ name: String, _ text: String) throws {
            try Data(text.utf8).write(to: paths.directory.appendingPathComponent(name))
        }

        func makeExecutable(_ name: String, executable: Bool = true) throws -> URL {
            let url = root.appendingPathComponent(name)
            try Data("#!/bin/sh\nexit 0\n".utf8).write(to: url)
            try FileManager.default.setAttributes([.posixPermissions: executable ? 0o755 : 0o644], ofItemAtPath: url.path)
            return url
        }

        func cleanUp() { try? FileManager.default.removeItem(at: root) }
    }

    @Test("VMBRIDGE_HOME and PARALLELS_MCP_HOME override the state folder, like the Python side")
    func statePaths() throws {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent("vmbridge-state-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: home) }
        let standard = StatePaths.standard(environment: [:], home: home)
        #expect(standard.directory.path.hasSuffix("Library/Application Support/VMBridge"))
        #expect(standard.daemonInfo.lastPathComponent == "daemon.json")
        #expect(standard.installInfo.lastPathComponent == "install.json")
        let custom = StatePaths.standard(environment: ["PARALLELS_MCP_HOME": "/tmp/pmcp-home"], home: home)
        #expect(custom.directory.path == "/tmp/pmcp-home")
        let renamed = StatePaths.standard(environment: ["VMBRIDGE_HOME": "/tmp/vmbridge-home"], home: home)
        #expect(renamed.directory.path == "/tmp/vmbridge-home")
        let legacy = home.appendingPathComponent("Library/Application Support/\(StatePaths.legacyAppFolderName)", isDirectory: true)
        try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: true)
        let overridden = StatePaths.standard(environment: ["VMBRIDGE_HOME": "/tmp/vmbridge-isolated"], home: home)
        #expect(overridden.directory.path == "/tmp/vmbridge-isolated")
        #expect(overridden.isOverride)
        #expect(FileManager.default.fileExists(atPath: legacy.path), "an override must not move the real folder")
    }

    @Test("A previous Application Support folder moves to VMBridge")
    func migratesLegacyStateDirectory() throws {
        let fixture = try StateHome()
        defer { fixture.cleanUp() }
        try Data("notes\n".utf8).write(to: fixture.legacy.appendingPathComponent("activity.jsonl"))
        let moved = StatePaths.standard(environment: [:], home: fixture.home)
        #expect(moved.directory.path == fixture.modern.path)
        #expect(try String(contentsOf: fixture.modern.appendingPathComponent("activity.jsonl"), encoding: .utf8) == "notes\n")
        #expect(!FileManager.default.fileExists(atPath: fixture.legacy.path))
        let again = StatePaths.standard(environment: [:], home: fixture.home)
        #expect(again.directory.path == fixture.modern.path)
        #expect(FileManager.default.fileExists(atPath: fixture.modern.appendingPathComponent("activity.jsonl").path))
    }

    @Test("When both folders exist, VMBridge wins without merging")
    func bothFoldersKeepTheNewTree() throws {
        let fixture = try StateHome()
        defer { fixture.cleanUp() }
        try FileManager.default.createDirectory(at: fixture.modern, withIntermediateDirectories: true)
        try Data("keep-me".utf8).write(to: fixture.modern.appendingPathComponent("config.json"))
        try Data("old-config".utf8).write(to: fixture.legacy.appendingPathComponent("config.json"))
        let chosen = StatePaths.standard(environment: [:], home: fixture.home)
        #expect(chosen.directory.path == fixture.modern.path)
        #expect(try String(contentsOf: fixture.modern.appendingPathComponent("config.json"), encoding: .utf8) == "keep-me")
        #expect(try String(contentsOf: fixture.legacy.appendingPathComponent("config.json"), encoding: .utf8) == "old-config")
    }

    @Test("A failed move keeps reading the previous folder")
    func failedMoveFallsBackToThePreviousFolder() throws {
        let fixture = try StateHome()
        defer { fixture.cleanUp() }
        try Data("still-here".utf8).write(to: fixture.legacy.appendingPathComponent("activity.jsonl"))
        let chosen = StatePaths.claimStateDirectory(modern: fixture.modern, legacy: fixture.legacy) { _, _ in
            throw CocoaError(.fileWriteNoPermission)
        }
        #expect(chosen.path == fixture.legacy.path)
        #expect(try String(contentsOf: fixture.legacy.appendingPathComponent("activity.jsonl"), encoding: .utf8) == "still-here")
        #expect(!FileManager.default.fileExists(atPath: fixture.modern.path))
        let again = StatePaths.claimStateDirectory(modern: fixture.modern, legacy: fixture.legacy) { _, _ in
            throw CocoaError(.fileWriteNoPermission)
        }
        #expect(again.path == fixture.legacy.path)
    }

    private struct StateHome {
        let home: URL
        var support: URL { home.appendingPathComponent("Library/Application Support", isDirectory: true) }
        var legacy: URL { support.appendingPathComponent(StatePaths.legacyAppFolderName, isDirectory: true) }
        var modern: URL { support.appendingPathComponent(StatePaths.appFolderName, isDirectory: true) }

        init() throws {
            home = FileManager.default.temporaryDirectory.appendingPathComponent("vmbridge-migrate-\(UUID().uuidString)", isDirectory: true)
            try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: true)
        }

        func cleanUp() { try? FileManager.default.removeItem(at: home) }
    }

    @Test("daemon.json is read; a missing or broken file is no daemon")
    func daemonInfo() throws {
        let sandbox = try Sandbox()
        defer { sandbox.cleanUp() }
        #expect(DaemonDiscovery.readDaemonInfo(sandbox.paths) == nil)
        try sandbox.write("daemon.json", "{ not json")
        #expect(DaemonDiscovery.readDaemonInfo(sandbox.paths) == nil)
        try sandbox.write("daemon.json", #"{"pid": 42, "port": 7999, "control_token": "pmcpc_x", "mcp_urls": []}"#)
        let info = try #require(DaemonDiscovery.readDaemonInfo(sandbox.paths))
        #expect(info.pid == 42 && info.port == 7999 && info.controlToken == "pmcpc_x")
    }

    @Test("Process liveness")
    func liveness() {
        #expect(DaemonDiscovery.isProcessAlive(getpid()))
        #expect(DaemonDiscovery.isProcessAlive(1)) // launchd: alive, owned by root (EPERM counts as alive)
        #expect(!DaemonDiscovery.isProcessAlive(0))
        #expect(!DaemonDiscovery.isProcessAlive(-5))
        #expect(!DaemonDiscovery.isProcessAlive(Int32.max - 7))
    }

    @Test("The bundled CLI is the script in Resources/cli, not the VMBridge executable")
    func bundledCLI() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vmbridge-cli-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("Resources", isDirectory: true)
        let cli = resources.appendingPathComponent("cli", isDirectory: true)
        try FileManager.default.createDirectory(at: cli, withIntermediateDirectories: true)
        let launcher = cli.appendingPathComponent("vmbridge")
        try Data("#!/bin/sh\nexit 0\n".utf8).write(to: launcher)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: launcher.path)
        let executable = root.appendingPathComponent("VMBridge")
        var magic = Data([0xCF, 0xFA, 0xED, 0xFE])
        magic.append(Data(repeating: 0, count: 8))
        try magic.write(to: executable)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: executable.path)
        #expect(DaemonDiscovery.isMachO(executable))
        #expect(!DaemonDiscovery.isMachO(launcher))
        let found = DaemonDiscovery.bundledCLI(resourceDirectory: resources, auxiliaryExecutable: { _ in executable })
        #expect(found == launcher)
        let legacy = DaemonDiscovery.bundledCLI(resourceDirectory: nil, auxiliaryExecutable: { name in
            name == "vmbridge" ? launcher : nil
        })
        #expect(legacy == launcher)
    }

    @Test("CLI lookup order: your choice, install.json, standard locations — never PATH")
    func cliOrder() throws {
        let sandbox = try Sandbox()
        defer { sandbox.cleanUp() }
        let chosen = try sandbox.makeExecutable("chosen")
        let recorded = try sandbox.makeExecutable("recorded")
        let standard = try sandbox.makeExecutable("standard")
        let notExecutable = try sandbox.makeExecutable("plain", executable: false)
        try sandbox.write("install.json", #"{"cli": "\#(recorded.path)", "repo": "/src"}"#)

        let pick = { (override: String?) in
            DaemonDiscovery.locateCLI(override: override, paths: sandbox.paths, candidates: [standard])
        }
        #expect(pick(chosen.path) == CLILocation(url: chosen, source: .userChoice))
        #expect(pick(nil) == CLILocation(url: recorded, source: .installRecord))
        // A broken choice falls through instead of failing.
        #expect(pick(notExecutable.path)?.source == .installRecord)
        #expect(pick("/nonexistent/parallels-pro-mcp")?.source == .installRecord)

        try sandbox.write("install.json", #"{"cli": "/nonexistent/cli"}"#)
        #expect(pick(nil) == CLILocation(url: standard, source: .standardLocation))

        #expect(DaemonDiscovery.locateCLI(override: nil, paths: sandbox.paths, candidates: [notExecutable]) == nil)
        #expect(DaemonDiscovery.locateCLI(override: nil, paths: sandbox.paths, candidates: [sandbox.root]) == nil) // a directory
    }

    @Test("Standard locations")
    func candidates() {
        let paths = DaemonDiscovery.standardCLICandidates(home: URL(fileURLWithPath: "/Users/me")).map(\.path)
        #expect(paths == [
            "/Users/me/.local/bin/vmbridge", "/opt/homebrew/bin/vmbridge", "/usr/local/bin/vmbridge",
            "/Users/me/.local/bin/guest-vm-agents", "/opt/homebrew/bin/guest-vm-agents", "/usr/local/bin/guest-vm-agents",
            "/Users/me/.local/bin/parallels-pro-mcp", "/opt/homebrew/bin/parallels-pro-mcp", "/usr/local/bin/parallels-pro-mcp",
        ])
    }

    @Test("Running a command collects its output and status")
    func processRunner() async throws {
        let ok = await ProcessRunner.run(URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", "echo hello; echo oops >&2"], timeout: 10)
        #expect(ok.succeeded)
        #expect(ok.output.contains("hello") && ok.output.contains("oops"))
        let failed = await ProcessRunner.run(URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", "exit 3"], timeout: 10)
        #expect(failed.status == 3 && !failed.succeeded)
        let slow = await ProcessRunner.run(URL(fileURLWithPath: "/bin/sleep"), arguments: ["30"], timeout: 0.5)
        #expect(slow.timedOut && !slow.succeeded)
        let missing = await ProcessRunner.run(URL(fileURLWithPath: "/nonexistent/tool"), arguments: [], timeout: 1)
        #expect(missing.status == -1)
    }

    @Test("Child processes get a PATH that finds prlctl and Homebrew")
    func childPath() {
        let env = ProcessRunner.childEnvironment(base: ["PATH": "/usr/bin:/bin", "HOME": "/Users/me"])
        let path = env["PATH"] ?? ""
        #expect(path.hasPrefix("/usr/bin:/bin:"))
        #expect(path.contains("/usr/local/bin"))
        #expect(path.contains("/opt/homebrew/bin"))
        #expect(path.components(separatedBy: ":").filter { $0 == "/usr/bin" }.count == 1)
        #expect(env["PYTHONUNBUFFERED"] == "1")
        #expect(env["HOME"] == "/Users/me")
    }
}

@Suite("Launch options")
struct LaunchOptionsTests {
    @Test("Flags")
    func flags() {
        let none = LaunchOptions(arguments: [])
        #expect(!none.mock && none.snapshotDirectory == nil && none.errors.isEmpty)

        let mock = LaunchOptions(arguments: ["-NSDocumentRevisionsDebugMode", "YES", "--mock"])
        #expect(mock.mock && mock.errors.isEmpty)

        let snaps = LaunchOptions(arguments: ["--render-snapshots", "/tmp/out", "--snapshot-engine", "imagerenderer", "--snapshot-only", "vm", "--snapshot-source", "live"])
        #expect(snaps.snapshotDirectory?.path == "/tmp/out")
        #expect(snaps.snapshotEngine == .imageRenderer)
        #expect(snaps.snapshotFilter == "vm")
        #expect(snaps.snapshotLive)

        #expect(!LaunchOptions(arguments: ["--render-snapshots"]).errors.isEmpty)
        #expect(!LaunchOptions(arguments: ["--snapshot-engine", "webkit"]).errors.isEmpty)
        #expect(!LaunchOptions(arguments: ["--snapshot-source", "prod"]).errors.isEmpty)
    }
}

@MainActor
@Suite("Daemon supervisor", .serialized)
struct SupervisorTests {
    /// A fake CLI: `<script> daemon run` runs `body`.
    private func script(_ body: String) throws -> (cli: URL, log: URL) {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ppmcp-sup-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let cli = dir.appendingPathComponent("parallels-pro-mcp")
        try Data("#!/bin/sh\n\(body)\n".utf8).write(to: cli)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: cli.path)
        return (cli, dir.appendingPathComponent("daemon.log"))
    }

    /// Waits until the child has printed `marker` (so its signal handling is in place).
    private func waitFor(_ marker: String, in log: URL) throws {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            if let text = try? String(contentsOf: log, encoding: .utf8), text.contains(marker) { return }
            usleep(20_000)
        }
        Issue.record("the child never printed \(marker)")
    }

    @Test("Quitting stops the child within the timeout, without an async hop")
    func stopsChild() throws {
        let (cli, log) = try script("echo started; exec sleep 30")
        let supervisor = DaemonSupervisor(logURL: log)
        var unexpected = false
        supervisor.onUnexpectedExit = { _ in unexpected = true }
        try supervisor.launch(cli: cli)
        try waitFor("started", in: log)
        #expect(supervisor.isChildRunning)
        let pid = try #require(supervisor.childPID)
        let start = Date()
        supervisor.stopChildBlocking(timeout: 3)
        #expect(Date().timeIntervalSince(start) < 2)
        #expect(kill(pid, 0) != 0)
        #expect(!unexpected)
    }

    @Test("A child that ignores SIGTERM is killed")
    func escalates() throws {
        let (cli, log) = try script("trap '' TERM; echo ready; exec sleep 30")
        let supervisor = DaemonSupervisor(logURL: log)
        try supervisor.launch(cli: cli)
        try waitFor("ready", in: log)
        let pid = try #require(supervisor.childPID)
        let start = Date()
        supervisor.stopChildBlocking(timeout: 0.6)
        let elapsed = Date().timeIntervalSince(start)
        #expect(elapsed >= 0.5 && elapsed < 2.5)
        #expect(kill(pid, 0) != 0)
    }

    @Test("A child that dies on its own is reported, with its output")
    func reportsCrash() async throws {
        let (cli, log) = try script("echo 'OSError: [Errno 48] Address already in use' >&2; exit 3")
        let supervisor = DaemonSupervisor(logURL: log)
        var exit: DaemonSupervisor.Exit?
        supervisor.onUnexpectedExit = { exit = $0 }
        try supervisor.launch(cli: cli)
        for _ in 0..<50 where exit == nil { try await Task.sleep(for: .milliseconds(100)) }
        #expect(exit?.status == 3)
        #expect(exit?.wasSignal == false)
        #expect(supervisor.logTail()?.contains("Address already in use") == true)
        #expect(!supervisor.isChildRunning)
    }

    @Test("A new launch truncates a previous log and keeps the file owner-only")
    func truncatesLogAndSetsPrivateMode() throws {
        let (cli, log) = try script("echo short-run; exit 0")
        let stale = String(repeating: "STALE-LOG-LINE\n", count: 40)
        try Data(stale.utf8).write(to: log)
        let supervisor = DaemonSupervisor(logURL: log)
        try supervisor.launch(cli: cli)
        try waitFor("short-run", in: log)
        let deadline = Date().addingTimeInterval(5)
        while supervisor.isChildRunning && Date() < deadline { usleep(20_000) }
        let text = try String(contentsOf: log, encoding: .utf8)
        #expect(text.contains("short-run"))
        #expect(!text.contains("STALE-LOG-LINE"))
        let fileMode = try FileManager.default.attributesOfItem(atPath: log.path)[.posixPermissions] as? NSNumber
        let dirMode = try FileManager.default.attributesOfItem(atPath: log.deletingLastPathComponent().path)[.posixPermissions] as? NSNumber
        #expect(((fileMode?.uint16Value ?? 0o777) & 0o077) == 0)
        #expect(((dirMode?.uint16Value ?? 0o777) & 0o077) == 0)
    }

    @Test("A symlink at the log path is replaced and its target is left untouched")
    func replacesSymlinkAtLogPath() throws {
        let (cli, log) = try script("echo short-run; exit 0")
        let target = log.deletingLastPathComponent().appendingPathComponent("other-file.txt")
        let secret = "DO-NOT-TRUNCATE-OR-WRITE\n"
        try Data(secret.utf8).write(to: target)
        let before = try FileManager.default.attributesOfItem(atPath: target.path)
        try FileManager.default.createSymbolicLink(at: log, withDestinationURL: target)
        let supervisor = DaemonSupervisor(logURL: log)
        try supervisor.launch(cli: cli)
        try waitFor("short-run", in: log)
        let deadline = Date().addingTimeInterval(5)
        while supervisor.isChildRunning && Date() < deadline { usleep(20_000) }

        let values = try log.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey])
        #expect(values.isSymbolicLink == false)
        #expect(values.isRegularFile == true)
        let fileMode = try FileManager.default.attributesOfItem(atPath: log.path)[.posixPermissions] as? NSNumber
        #expect((fileMode?.uint16Value ?? 0) == 0o600)
        let text = try String(contentsOf: log, encoding: .utf8)
        #expect(text.contains("short-run"))
        #expect(try String(contentsOf: target, encoding: .utf8) == secret)
        let afterMode = try FileManager.default.attributesOfItem(atPath: target.path)[.posixPermissions] as? NSNumber
        #expect(afterMode?.uint16Value == (before[.posixPermissions] as? NSNumber)?.uint16Value)
        #expect(!text.contains("DO-NOT-TRUNCATE-OR-WRITE"))
    }
}
