#!/usr/bin/env bash
# Developer ID sign, notarize, staple, and DMG the macOS app.
#
#   scripts/release-macos.sh
#
# Driven by environment variables (GitHub Actions secrets). When the Apple
# secrets are absent this still builds an ad-hoc app and DMG and exits 0,
# after a warning. It does not publish anything to PyPI.
#
# Signing (all three required, or signing is skipped):
#   APPLE_CERTIFICATE_BASE64     Developer ID Application .p12, base64
#   APPLE_CERTIFICATE_PASSWORD   password for that .p12
#   APPLE_TEAM_ID                Apple Team ID (also required for notarization)
# Notarization (all required, and signing must have succeeded):
#   APPLE_NOTARY_KEY_ID
#   APPLE_NOTARY_ISSUER_ID
#   APPLE_NOTARY_KEY_BASE64      App Store Connect API key (.p8), base64
# Optional, forwarded to scripts/build-macos-app.sh:
#   VMBRIDGE_SITE_URL              public site, default https://vmbridge.app
#   SPARKLE_FRAMEWORK        path to Sparkle.framework (or a directory containing it)
#   SPARKLE_FRAMEWORK_URL    alternatively, a zip or tar archive to download
#   SPARKLE_FEED_URL
#   SPARKLE_PUBLIC_ED_KEY
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/vmbridge-release.XXXXXX")"
KEYCHAIN=""  # Temporary signing keychain path, set only for signed builds.
PREVIOUS_KEYCHAINS=""

cleanup() {
    if [[ -n "$KEYCHAIN" && -f "$KEYCHAIN" ]]; then
        security delete-keychain "$KEYCHAIN" >/dev/null 2>&1 || true
    fi
    if [[ -n "$PREVIOUS_KEYCHAINS" ]]; then
        # shellcheck disable=SC2086
        security list-keychains -d user -s $PREVIOUS_KEYCHAINS >/dev/null 2>&1 || true
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

decode_b64() {
    python3 -c 'import sys, base64; sys.stdout.buffer.write(base64.b64decode(sys.stdin.read()))'
}

have() { [[ -n "${!1:-}" ]]; }

SIGNING_READY=1
for var in APPLE_CERTIFICATE_BASE64 APPLE_CERTIFICATE_PASSWORD APPLE_TEAM_ID; do
    if ! have "$var"; then
        echo "warning: $var is not set; Developer ID signing will be skipped" >&2
        SIGNING_READY=0
    fi
done

NOTARY_READY=1
for var in APPLE_NOTARY_KEY_ID APPLE_NOTARY_ISSUER_ID APPLE_NOTARY_KEY_BASE64 APPLE_TEAM_ID; do
    if ! have "$var"; then
        NOTARY_READY=0
    fi
done
if [[ $NOTARY_READY -eq 0 ]]; then
    echo "warning: notarization secrets are incomplete; notarytool and stapler will be skipped" >&2
fi

if [[ -z "${SPARKLE_FRAMEWORK:-}" && -n "${SPARKLE_FRAMEWORK_URL:-}" ]]; then
    echo "==> Downloading Sparkle"
    archive="$WORK/sparkle-archive"
    curl -fsSL "$SPARKLE_FRAMEWORK_URL" -o "$archive"
    mkdir -p "$WORK/sparkle"
    if ! tar -xf "$archive" -C "$WORK/sparkle" 2>/dev/null; then
        unzip -q "$archive" -d "$WORK/sparkle"
    fi
    SPARKLE_FRAMEWORK="$(find "$WORK/sparkle" -type d -name Sparkle.framework -print -quit)"
    [[ -n "$SPARKLE_FRAMEWORK" ]] || { echo "error: Sparkle.framework was not in $SPARKLE_FRAMEWORK_URL" >&2; exit 1; }
    export SPARKLE_FRAMEWORK
fi

if [[ $SIGNING_READY -eq 1 ]]; then
    echo "==> Importing the Developer ID certificate into a temporary keychain"
    P12="$WORK/developer-id.p12"
    decode_b64 <<<"$APPLE_CERTIFICATE_BASE64" > "$P12"
    KEYCHAIN="$WORK/signing.keychain-db"
    KEYCHAIN_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    PREVIOUS_KEYCHAINS="$(security list-keychains -d user | sed -e 's/^ *//' -e 's/"//g' | tr '\n' ' ')"
    security create-keychain -p "$KEYCHAIN_PASS" "$KEYCHAIN"
    security set-keychain-settings -lut 21600 "$KEYCHAIN"
    security unlock-keychain -p "$KEYCHAIN_PASS" "$KEYCHAIN"
    security import "$P12" -k "$KEYCHAIN" -P "$APPLE_CERTIFICATE_PASSWORD" -T /usr/bin/codesign -T /usr/bin/security >/dev/null
    security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$KEYCHAIN_PASS" "$KEYCHAIN" >/dev/null
    security list-keychains -d user -s "$KEYCHAIN" $PREVIOUS_KEYCHAINS >/dev/null
    IDENTITY="$(security find-identity -v -p codesigning "$KEYCHAIN" | sed -n 's/.*"\(Developer ID Application:.*\)"/\1/p' | head -n 1)"
    if [[ -z "$IDENTITY" ]]; then
        echo "error: the keychain has no Developer ID Application identity" >&2
        exit 1
    fi
    if [[ "$IDENTITY" != *"$APPLE_TEAM_ID"* ]]; then
        echo "warning: identity '$IDENTITY' does not contain APPLE_TEAM_ID=$APPLE_TEAM_ID" >&2
    fi
    export APPLE_SIGNING_IDENTITY="$IDENTITY"
    echo "==> Signing identity: $IDENTITY"
else
    unset APPLE_SIGNING_IDENTITY || true
fi

"$ROOT/scripts/build-macos-app.sh"

VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$ROOT/parallels_mcp/__init__.py")"
DMG="$ROOT/build/vmbridge-${VERSION}.dmg"
APP="$ROOT/build/VMBridge.app"
[[ -f "$DMG" && -d "$APP" ]] || { echo "error: build did not produce $DMG" >&2; exit 1; }
[[ -x "$APP/Contents/MacOS/VMBridge" ]] || { echo "error: $APP has no VMBridge executable" >&2; exit 1; }
[[ -x "$APP/Contents/Resources/cli/vmbridge" ]] || { echo "error: $APP is missing the vmbridge CLI" >&2; exit 1; }
for key in CFBundleExecutable CFBundleName CFBundleDisplayName; do
    value="$(plutil -extract "$key" raw "$APP/Contents/Info.plist")"
    [[ "$value" == "VMBridge" ]] || { echo "error: $key is '$value', expected VMBridge" >&2; exit 1; }
done
[[ "$(plutil -extract CFBundleIdentifier raw "$APP/Contents/Info.plist")" == "com.vmbridge.app" ]] \
    || { echo "error: bundle id changed" >&2; exit 1; }

if [[ $SIGNING_READY -eq 1 && $NOTARY_READY -eq 1 ]]; then
    echo "==> Notarizing $DMG"
    KEY_PATH="$WORK/AuthKey_${APPLE_NOTARY_KEY_ID}.p8"
    decode_b64 <<<"$APPLE_NOTARY_KEY_BASE64" > "$KEY_PATH"
    chmod 600 "$KEY_PATH"
    xcrun notarytool submit "$DMG" \
        --key "$KEY_PATH" \
        --key-id "$APPLE_NOTARY_KEY_ID" \
        --issuer "$APPLE_NOTARY_ISSUER_ID" \
        --wait
    echo "==> Stapling the notarization ticket"
    xcrun stapler staple "$DMG"
    xcrun stapler staple "$APP"
    xcrun stapler validate "$DMG"
else
    echo "warning: DMG was not notarized. Set the Apple secrets to sign and notarize." >&2
fi

echo "$DMG"
