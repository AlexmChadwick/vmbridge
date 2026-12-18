import Darwin
import Foundation

/// Runs `<cli> daemon run` as a child process of the app and keeps the handle so the app
/// can stop it when it quits.
///
/// The child's output goes to a log file rather than a pipe: if the app quits while the
/// daemon keeps running ("Keep running in the background"), a pipe would break under it.
@MainActor
final class DaemonSupervisor {
    struct Exit: Equatable, Sendable {
        var status: Int32
        var wasSignal: Bool
        var ranFor: TimeInterval
    }

    let logURL: URL
    private(set) var child: Process?
    private(set) var childStartedAt: Date?
    private(set) var lastExit: Exit?
    private var expectingExit = false

    /// Called on the main actor when a child the app did not stop on purpose exits.
    var onUnexpectedExit: ((Exit) -> Void)?

    init(logURL: URL = StatePaths.standard().appDaemonLog) {
        self.logURL = logURL
    }

    var isChildRunning: Bool { child?.isRunning ?? false }
    var childPID: Int32? { isChildRunning ? child?.processIdentifier : nil }

    /// Starts `<cli> daemon run`. Throws if the process cannot be launched at all.
    func launch(cli: URL) throws {
        if isChildRunning { return }
        let fileManager = FileManager.default
        let logDirectory = logURL.deletingLastPathComponent()
        try fileManager.createDirectory(
            at: logDirectory,
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try? fileManager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: logDirectory.path)
        let log = try openLogForLaunch()

        let process = Process()
        process.executableURL = cli
        process.arguments = ["daemon", "run"]
        process.environment = ProcessRunner.childEnvironment()
        process.currentDirectoryURL = fileManager.homeDirectoryForCurrentUser
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = log
        process.standardError = log
        process.terminationHandler = { [weak self] finished in
            let pid = finished.processIdentifier
            let status = finished.terminationStatus
            let wasSignal = finished.terminationReason == .uncaughtSignal
            Task { @MainActor [weak self] in
                self?.childDidExit(pid: pid, status: status, wasSignal: wasSignal)
            }
        }
        expectingExit = false
        lastExit = nil
        do {
            try process.run()
        } catch {
            try? log.close()
            throw error
        }
        try? log.close() // the child holds its own descriptor
        child = process
        childStartedAt = Date()
    }

    /// Asks the child to stop (SIGTERM), escalating to SIGKILL after `timeout`.
    func stopChild(timeout: TimeInterval = 3) async {
        guard let process = child, process.isRunning else { return }
        expectingExit = true
        process.terminate()
        let deadline = Date().addingTimeInterval(timeout)
        while process.isRunning, Date() < deadline {
            try? await Task.sleep(for: .milliseconds(100))
        }
        if process.isRunning {
            kill(process.processIdentifier, SIGKILL)
            try? await Task.sleep(for: .milliseconds(200))
        }
    }

    /// Stops the child and waits for it, blocking the calling thread for at most
    /// `timeout` (+0.5 s if SIGKILL is needed). For quitting: once the app answers
    /// `applicationShouldTerminate`, AppKit no longer drains the main queue, so async work
    /// started then never runs.
    func stopChildBlocking(timeout: TimeInterval = 3) {
        guard let process = child, process.isRunning else { return }
        expectingExit = true
        let pid = process.processIdentifier
        process.terminate()
        let deadline = Date().addingTimeInterval(timeout)
        while process.isRunning, kill(pid, 0) == 0, Date() < deadline {
            usleep(20_000)
        }
        if process.isRunning {
            kill(pid, SIGKILL)
            let killDeadline = Date().addingTimeInterval(0.5)
            while process.isRunning, Date() < killDeadline { usleep(20_000) }
        }
    }

    /// Open the daemon log for this launch as a regular mode 0600 file.
    ///
    /// `O_NOFOLLOW` refuses a symlink at the log path, so truncate cannot land
    /// on some other file. A symlink is unlinked (the link, not its target)
    /// and a new file is created. `O_TRUNC` still clears a regular file, so a
    /// shorter run does not leave a stale tail. `open` masks the mode with
    /// umask, so `fchmod` sets 0600 on the descriptor afterwards.
    private func openLogForLaunch() throws -> FileHandle {
        let path = logURL.path
        let flags = O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC
        var fd = Darwin.open(path, flags, 0o600)
        if fd < 0 && errno == ELOOP {
            // O_NOFOLLOW fails with ELOOP when the last path component is a symlink.
            // Remove that link only. destinationOfSymbolicLink throws for a regular file.
            if (try? FileManager.default.destinationOfSymbolicLink(atPath: path)) != nil {
                if Darwin.unlink(path) != 0 {
                    throw CocoaError(.fileWriteUnknown)
                }
                fd = Darwin.open(path, flags, 0o600)
            }
        }
        guard fd >= 0 else {
            throw CocoaError(.fileWriteUnknown)
        }
        if Darwin.fchmod(fd, 0o600) != 0 {
            Darwin.close(fd)
            throw CocoaError(.fileWriteUnknown)
        }
        return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }

    /// The last lines of the child's log, for error messages.
    func logTail(maxLines: Int = 15) -> String? {
        guard let data = try? Data(contentsOf: logURL), !data.isEmpty else { return nil }
        let text = String(decoding: data.suffix(16_384), as: UTF8.self)
        let lines = text.split(separator: "\n", omittingEmptySubsequences: true).suffix(maxLines)
        let tail = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        return tail.isEmpty ? nil : tail
    }

    private func childDidExit(pid: Int32, status: Int32, wasSignal: Bool) {
        guard let current = child, current.processIdentifier == pid else { return }
        let exit = Exit(status: status, wasSignal: wasSignal, ranFor: Date().timeIntervalSince(childStartedAt ?? Date()))
        lastExit = exit
        child = nil
        childStartedAt = nil
        if expectingExit {
            expectingExit = false
        } else {
            onUnexpectedExit?(exit)
        }
    }
}
