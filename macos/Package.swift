// swift-tools-version: 6.0
//
// Native macOS control app for VMBridge (for Parallels Desktop).
// Build the .app bundle with `scripts/build-macos-app.sh` from the repository root.

import PackageDescription

let package = Package(
    name: "ParallelsProMCP",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "VMBridge", targets: ["ParallelsProMCP"]),
        .executable(name: "make-app-icon", targets: ["AppIconTool"]),
    ],
    targets: [
        // The app itself: SwiftUI + AppKit, no third-party dependencies.
        .executableTarget(
            name: "ParallelsProMCP",
            path: "Sources/ParallelsProMCP",
            resources: [
                .copy("Resources/LICENSE.txt"),
                .copy("Resources/THIRD_PARTY_NOTICES.txt"),
                .copy("Resources/MIT-upstream.txt"),
                .copy("Resources/PRIVACY.txt"),
            ]
        ),
        // Draws the app icon with CoreGraphics into an .iconset (used by the build script).
        .executableTarget(
            name: "AppIconTool",
            path: "Sources/AppIconTool"
        ),
        .testTarget(
            name: "ParallelsProMCPTests",
            dependencies: ["ParallelsProMCP"],
            path: "Tests/ParallelsProMCPTests"
        ),
    ],
    swiftLanguageModes: [.v6]
)
