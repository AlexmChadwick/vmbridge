import Foundation

/// VMBridge for Parallels Desktop.
///
/// "Parallels" is a registered trademark of Parallels International GmbH and is
/// not part of the product name. Keep these constants in step with `parallels_mcp/brand.py`.
enum Brand {
    static let productName = "VMBridge"
    static let tagline = "for Parallels Desktop"
    static let trademarkNotice = "Parallels is a registered trademark of Parallels International GmbH. VMBridge is not affiliated with or endorsed by Parallels."
    static let distributionName = "vmbridge"
    static let repositoryURL = URL(string: "https://github.com/AlexmChadwick/vmbridge")!
}
