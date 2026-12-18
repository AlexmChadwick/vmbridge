import Darwin
import Foundation

/// The outcome of running a command to completion.
struct ProcessResult: Equatable, Sendable {
    var status: Int32
    var output: String
    var timedOut: Bool

    var succeeded: Bool { status == 0 && !timedOut }
}

/// Runs short-lived CLI commands (`daemon install`, `daemon uninstall`) off the main thread.
enum ProcessRunner {
    /// PATH for child processes. GUI apps start with a minimal PATH, which would hide
    /// `prlctl` (/usr/local/bin) and Homebrew from the daemon and the CLI.
    static func childEnvironment(base: [String: String] = ProcessInfo.processInfo.environment) -> [String: String] {
        var environment = base
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let extra = [
            "\(home)/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/Applications/Parallels Desktop.app/Contents/MacOS",
            "/usr/bin", "/bin", "/usr/sbin", "/sbin",
        ]
        var seen = Set<String>()
        let existing = (environment["PATH"] ?? "").split(separator: ":").map(String.init)
        environment["PATH"] = (existing + extra).filter { !$0.isEmpty && seen.insert($0).inserted }.joined(separator: ":")
        environment["PYTHONUNBUFFERED"] = "1"
        return environment
    }

    /// Runs `executable` with `arguments`, collecting stdout and stderr together.
    /// Output goes through a temporary file, not a pipe, so a grandchild that keeps the
    /// descriptor open can never block the read.
    static func run(_ executable: URL, arguments: [String], timeout: TimeInterval) async -> ProcessResult {
        await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: runBlocking(executable, arguments: arguments, timeout: timeout))
            }
        }
    }

    private static func runBlocking(_ executable: URL, arguments: [String], timeout: TimeInterval) -> ProcessResult {
        let outputURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("vmbridge-\(UUID().uuidString).log")
        guard FileManager.default.createFile(atPath: outputURL.path, contents: nil),
              let output = try? FileHandle(forWritingTo: outputURL) else {
            return ProcessResult(status: -1, output: "Couldn’t create a temporary file for the command’s output.", timedOut: false)
        }
        defer {
            try? output.close()
            try? FileManager.default.removeItem(at: outputURL)
        }

        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.environment = childEnvironment()
        process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = output
        process.standardError = output

        let finished = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in finished.signal() }
        do {
            try process.run()
        } catch {
            return ProcessResult(status: -1, output: error.localizedDescription, timedOut: false)
        }

        var timedOut = false
        if finished.wait(timeout: .now() + timeout) == .timedOut {
            timedOut = true
            process.terminate()
            if finished.wait(timeout: .now() + 3) == .timedOut {
                kill(process.processIdentifier, SIGKILL)
                _ = finished.wait(timeout: .now() + 2)
            }
        }

        let text = (try? String(contentsOf: outputURL, encoding: .utf8)) ?? ""
        return ProcessResult(
            status: process.isRunning ? -1 : process.terminationStatus,
            output: text.trimmingCharacters(in: .whitespacesAndNewlines),
            timedOut: timedOut
        )
    }
}
