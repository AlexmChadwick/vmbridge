import AppKit
import Foundation

@main
enum Main {
    @MainActor
    static func main() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments.contains("--version") {
            FileHandle.standardOutput.write(Data(AppVersion.commandVersion.appending("\n").utf8))
            exit(0)
        }
        let options = LaunchOptions.current
        if !options.errors.isEmpty {
            for error in options.errors {
                FileHandle.standardError.write(Data("vmbridge: \(error)\n".utf8))
            }
            exit(64) // EX_USAGE
        }
        if let directory = options.snapshotDirectory {
            SnapshotRenderer.run(outputDirectory: directory, engine: options.snapshotEngine, only: options.snapshotFilter,
                                 live: options.snapshotLive)
        }
        ParallelsProMCPApp.main()
    }
}
