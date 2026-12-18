# Releasing the macOS app

This fork is **not** published to a Python package index. The workflow in
`.github/workflows/release.yml` builds a macOS DMG. It does not upload a wheel,
and it must not be pointed at upstream's project name.

The product is **VMBridge** for Parallels Desktop. The Python distribution name
is `vmbridge` (`parallels_mcp/brand.py`, `pyproject.toml`). The command is
`vmbridge`. `parallels-pro-mcp` and `guest-vm-agents` are aliases. The app is
`VMBridge.app`, bundle id `com.vmbridge.app`. Parallels is a registered trademark of Parallels International GmbH. VMBridge is not affiliated with or endorsed by Parallels.

`scripts/install.sh` is the developer install (editable `uv tool install` from
a checkout). The DMG embeds a relocatable CPython and a non-editable install of
this repo under `Contents/Resources/python`. The app prefers
`Contents/Resources/cli/vmbridge` over `install.json`. The app executable is `Contents/MacOS/VMBridge`; the CLI launcher is not beside it, because a case-insensitive volume would treat `vmbridge` as the same file.

## What you need before a release

GitHub Actions secrets (the job skips signing and notarization, with a warning,
when these are absent):

| Secret | Purpose |
|---|---|
| `APPLE_CERTIFICATE_BASE64` | Developer ID Application `.p12`, base64 |
| `APPLE_CERTIFICATE_PASSWORD` | Password for that `.p12` |
| `APPLE_TEAM_ID` | Apple Team ID |
| `APPLE_NOTARY_KEY_ID` | App Store Connect API key id |
| `APPLE_NOTARY_ISSUER_ID` | API issuer id |
| `APPLE_NOTARY_KEY_BASE64` | API key (`.p8`) , base64 |
| `VMBRIDGE_SITE_URL` | Public site origin. Default `https://vmbridge.app`. Alternative `https://vmbridge.pages.dev`. |
| `SPARKLE_FEED_URL` | Optional. Defaults to `$VMBRIDGE_SITE_URL/appcast.xml`. |
| `SPARKLE_PUBLIC_ED_KEY` | Optional. Sparkle ed25519 public key |
| `SPARKLE_FRAMEWORK_URL` | Optional. zip or tar that contains `Sparkle.framework` |

Sparkle does nothing unless the framework is inside the app. The feed template
is `macos/Sparkle/appcast-template.xml`. Sign updates with Sparkle's
`sign_update` and the private key that matches `SUPublicEDKey`.

## Local build

```bash
scripts/build-macos-app.sh
```

With `APPLE_SIGNING_IDENTITY` unset this writes an ad-hoc signed
`build/VMBridge.app` and `build/vmbridge-<version>.dmg`.
Ad-hoc builds are not notarized. Set the identity to
`Developer ID Application: <name>` for a hardened-runtime signature. Entitlements
are `macos/entitlements.plist` (JIT and unsigned executable memory for the
bundled interpreter, no app sandbox).

`scripts/release-macos.sh` imports the `.p12` into a temporary keychain, runs
the build, then `notarytool` and `stapler` when the notarization secrets are
present.

## Cutting a release

1. Run the unit tests (`uv run python -m unittest discover -s tests`).
2. Move `CHANGELOG.md` entries out of `## [Unreleased]` and bump
   `__version__` in `parallels_mcp/__init__.py`.
3. Tag `vX.Y.Z` and push the tag. The macOS release workflow builds the DMG,
   uploads it as an artifact, and attaches it to the GitHub release when the
   ref is a `v*` tag.
4. On a Mac, open the DMG, confirm `spctl` assessment if it was notarized, and
   verify that the app starts and Settings displays the MIT License and third-party notices.
5. On the Mac, use Sparkle's `bin/sign_update` and write a filled appcast:

   ```bash
   SIG=$(sign_update --account vmbridge -p vmbridge-X.Y.Z.dmg)
   python3 site/build_site.py --write-appcast appcast.xml --dmg vmbridge-X.Y.Z.dmg --signature "$SIG"
   ```

6. Publish the appcast and the same notarized DMG to the site:

   ```bash
   VMBRIDGE_APPCAST=appcast.xml VMBRIDGE_DMG=vmbridge-X.Y.Z.dmg scripts/publish-site.sh
   ```
