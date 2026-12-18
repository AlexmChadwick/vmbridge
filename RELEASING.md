# Release Process and Packaging

This document describes how to build, sign, notarize, staple, and publish a release of VMBridge for macOS.

## Prerequisites

- macOS 14.0 or later with Xcode 16+ or Command Line Tools
- `swift` 6+, `uv`, `python3`, `hdiutil`, `codesign`, `xcrun`

## Build Script

Run the build script from the repository root:

```bash
./scripts/build-macos-app.sh
```

This creates:
- `build/VMBridge.app`
- `build/vmbridge-<version>.dmg`

The DMG staging directory automatically includes a symlink to `/Applications` alongside `VMBridge.app`.

## Build and Packaging Order

The build strictly follows this verification order:
1. **Compile Native Binaries**: builds the Swift executable and app icon tools in release mode.
2. **Bundle Python Runtime**: embeds a standalone relocatable CPython prefix and non-editable package install.
3. **Compile Bytecode**: runs `compileall` on the bundled library so no new `.pyc` files are generated at runtime.
4. **Make Bytecode Read-Only**: runs `chmod a-w` on all `.pyc` files and `__pycache__` directories.
5. **Pre-Sign Checks**: verifies that no dangling symlinks or writable bytecode files exist.
6. **Code Signing**: signs nested Mach-O files, CLI launchers, and bundles from deepest to top-level.
7. **Signature Verification**: runs `codesign --verify --deep --strict` on the app bundle.
8. **Runtime Import Verification**: executes the bundled Python interpreter with `PYTHONDONTWRITEBYTECODE=1` to ensure the seal remains intact.
9. **DMG Creation**: stages `VMBridge.app` and `/Applications` symlink, then builds UDZO disk image.
10. **DMG Signing**: signs disk image if a signing identity is configured.
11. **Notarization**: submits disk image to Apple Notary Service via `xcrun notarytool submit --wait`.
12. **Stapling**: staples notarization ticket to both the DMG and the app bundle via `xcrun stapler staple`.

## Environment Variables

### Code Signing

- `VMB_SIGN_IDENTITY` (or `APPLE_SIGNING_IDENTITY`): Developer ID Application certificate name (e.g. `"Developer ID Application: Chadwick Labs (TEAMID)"`). Enables hardened runtime (`--options runtime`), secure timestamp (`--timestamp`), and entitlements. When absent, the script performs ad-hoc signing (`codesign --sign -`) and prints a notice that the build cannot be notarized.

### Notarization

When a signing identity is provided, the script can notarize the DMG using either:

1. **Keychain Profile**:
   - `VMB_NOTARY_PROFILE`: Name of the credentials profile saved via `xcrun notarytool store-credentials`.

2. **App Store Connect API Key**:
   - `VMB_NOTARY_KEY`: Path to private key file (`AuthKey_XXXXXXXXXX.p8`).
   - `VMB_NOTARY_KEY_ID`: 10-character Key ID.
   - `VMB_NOTARY_ISSUER`: Issuer UUID from App Store Connect.
   - `VMB_TEAM_ID`: Apple Developer Team ID.

When notarization credentials are not set, the script signs the build and prints a note that notarization was skipped.

### Sparkle Software Update

- `VMB_SPARKLE_FRAMEWORK` (or `SPARKLE_FRAMEWORK`): Path to `Sparkle.framework` directory. When provided, Sparkle is embedded into `Contents/Frameworks/`.
- `VMB_SPARKLE_FEED_URL` (or `SPARKLE_FEED_URL`): Appcast XML URL (defaults to `$VMBRIDGE_SITE_URL/appcast.xml`).
- `VMB_SPARKLE_PUBLIC_KEY` (or `SPARKLE_PUBLIC_ED_KEY`): Base64-encoded Ed25519 public key.

To generate or update the appcast feed:
```bash
./bin/generate_appcast build/
```

### Site and Python Configuration

- `VMBRIDGE_SITE_URL`: Marketing and docs website URL (default: `https://vmbridge.app`).
- `BUNDLE_PYTHON_VERSION`: CPython version to embed (default: `3.12`).

## Local Ad-Hoc Builds

When running locally without Developer ID certificates or notarization credentials:
- Run `./scripts/build-macos-app.sh`.
- The build succeeds with ad-hoc signing.
- The output displays clear notes that Developer ID signing and notarization were not performed.
