#!/usr/bin/env bash
# Builds the native macOS app into build/VMBridge.app and a DMG beside it.
#
#   scripts/build-macos-app.sh
#
# The packaged app carries its own CPython and a non-editable install of this repo.
# scripts/install.sh remains the developer path (editable uv tool install).
#
# Signing:
#   VMB_SIGN_IDENTITY / APPLE_SIGNING_IDENTITY
#                            "Developer ID Application: ..." enables hardened runtime,
#                            a timestamp, and entitlements. Absent: ad-hoc signature,
#                            which cannot be notarized.
# Notarization:
#   VMB_NOTARY_PROFILE       xcrun notarytool keychain profile name
#   or:
#   VMB_NOTARY_KEY           path to App Store Connect .p8 API key
#   VMB_NOTARY_KEY_ID        App Store Connect Key ID
#   VMB_NOTARY_ISSUER        App Store Connect Issuer ID
#   VMB_TEAM_ID              Apple Developer Team ID
#   VMBRIDGE_SITE_URL            public site (default https://vmbridge.app)
# Optional Sparkle (the app starts the updater only when the framework is embedded):
#   VMB_SPARKLE_FRAMEWORK / SPARKLE_FRAMEWORK   path to Sparkle.framework, or directory
#   VMB_SPARKLE_FEED_URL / SPARKLE_FEED_URL     SUFeedURL
#   VMB_SPARKLE_PUBLIC_KEY / SPARKLE_PUBLIC_ED_KEY SUPublicEDKey
#   BUNDLE_PYTHON_VERSION    CPython to embed (default 3.12)
#
# Needs Xcode (or its command-line tools) with Swift 6, and uv. Re-running replaces
# the previous bundle. Prints the app path and the DMG path.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGE="$ROOT/macos"
BUILD_DIR="$ROOT/build"
# On-screen name. "Parallels Desktop" is the hypervisor, not part of this name.
APP_NAME="VMBridge"
DISTRIBUTION_NAME="vmbridge"
APP="$BUILD_DIR/$APP_NAME.app"
# The process name and CFBundleExecutable. Not "vmbridge": on a case-insensitive
# volume that name is the same path as the CLI launcher, which lives in Resources/cli.
EXECUTABLE="VMBridge"
BUNDLE_ID="com.vmbridge.app"
VERSION="$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$ROOT/parallels_mcp/__init__.py")"
[[ -n "$VERSION" ]] || { echo "error: could not read __version__ from parallels_mcp/__init__.py" >&2; exit 1; }
# CFBundleVersion. Sparkle compares it, so it has to grow with every release
# no matter where the build ran. It is derived from the version
# (MAJOR*10000 + MINOR*100 + PATCH, so 1.1.0 is 10100). CI run numbers are
# not used: a local build and a CI build of the same version must agree.
# There is no room between one patch and the next (1.0.3 derives 10003), so
# the number cannot be raised either: a rebuild of a version that already
# shipped needs a new patch version. VMB_BUILD_NUMBER, if set, must equal the
# derived number; it exists so a pipeline can assert what it expects.
if [[ ! "$VERSION" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
    echo "error: __version__ $VERSION is not MAJOR.MINOR.PATCH" >&2; exit 1
fi
if (( 10#${BASH_REMATCH[2]} > 99 || 10#${BASH_REMATCH[3]} > 99 )); then
    echo "error: __version__ $VERSION: minor and patch must be below 100 for the build number" >&2; exit 1
fi
DERIVED_BUILD=$(( 10#${BASH_REMATCH[1]} * 10000 + 10#${BASH_REMATCH[2]} * 100 + 10#${BASH_REMATCH[3]} ))
BUILD_NUMBER="${VMB_BUILD_NUMBER:-$DERIVED_BUILD}"
if [[ ! "$BUILD_NUMBER" =~ ^[0-9]+$ ]] || (( 10#$BUILD_NUMBER != DERIVED_BUILD )); then
    echo "error: VMB_BUILD_NUMBER=$BUILD_NUMBER must be $DERIVED_BUILD for $VERSION (bump the patch version for a new build)" >&2; exit 1
fi
BUILD_NUMBER=$(( 10#$BUILD_NUMBER ))
MIN_MACOS="14.0"
PY_VERSION="${BUNDLE_PYTHON_VERSION:-3.12}"
IDENTITY="${VMB_SIGN_IDENTITY:-${APPLE_SIGNING_IDENTITY:-}}"
ENTITLEMENTS="$ROOT/macos/entitlements.plist"
# Notarization credentials
NOTARY_PROFILE="${VMB_NOTARY_PROFILE:-}"
NOTARY_KEY="${VMB_NOTARY_KEY:-}"
NOTARY_KEY_ID="${VMB_NOTARY_KEY_ID:-}"
NOTARY_ISSUER="${VMB_NOTARY_ISSUER:-}"
TEAM_ID="${VMB_TEAM_ID:-}"
# Sparkle feed defaults to the configurable public site.
SITE_URL="${VMBRIDGE_SITE_URL:-https://vmbridge.app}"
SITE_URL="${SITE_URL%/}"
SPARKLE_FRAMEWORK="${VMB_SPARKLE_FRAMEWORK:-${SPARKLE_FRAMEWORK:-}}"
SPARKLE_FEED_URL="${VMB_SPARKLE_FEED_URL:-${SPARKLE_FEED_URL:-$SITE_URL/appcast.xml}}"
SPARKLE_PUBLIC_ED_KEY="${VMB_SPARKLE_PUBLIC_KEY:-${SPARKLE_PUBLIC_ED_KEY:-}}"

for tool in swift xcrun iconutil codesign plutil hdiutil file uv python3 ditto; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "error: '$tool' not found. Install Xcode (or the command-line tools) and uv." >&2
        exit 1
    fi
done
[[ -f "$ENTITLEMENTS" ]] || { echo "error: missing $ENTITLEMENTS" >&2; exit 1; }

xml_escape() {
    python3 -c 'import sys; from xml.sax.saxutils import escape; print(escape(sys.argv[1], {"\"": "&quot;"}))' "$1"
}

echo "==> Building (release)"
swift build -c release --package-path "$PACKAGE"
BIN_DIR="$(swift build -c release --package-path "$PACKAGE" --show-bin-path)"
for product in "$EXECUTABLE" make-app-icon; do
    if [[ ! -x "$BIN_DIR/$product" ]]; then
        echo "error: $BIN_DIR/$product was not built" >&2
        exit 1
    fi
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/vmbridge-app.XXXXXX")"
# Sealed bytecode folders are read-only; make them writable so cleanup succeeds.
trap 'chmod -R u+w "$WORK" 2>/dev/null; rm -rf "$WORK"' EXIT

echo "==> Drawing the app icon"
"$BIN_DIR/make-app-icon" "$WORK/AppIcon.iconset" >/dev/null
iconutil -c icns "$WORK/AppIcon.iconset" -o "$WORK/AppIcon.icns"

echo "==> Assembling $APP_NAME.app"
STAGE="$WORK/$APP_NAME.app"
mkdir -p "$STAGE/Contents/MacOS" "$STAGE/Contents/Resources"
cp "$BIN_DIR/$EXECUTABLE" "$STAGE/Contents/MacOS/$EXECUTABLE"
cp "$WORK/AppIcon.icns" "$STAGE/Contents/Resources/AppIcon.icns"
cp "$ENTITLEMENTS" "$STAGE/Contents/Resources/entitlements.plist"

# SwiftPM's default build system records the deployment target (14.0) as the SDK version in
# LC_BUILD_VERSION. AppKit reads that field for its linked-on-or-after checks, so the app
# would run in macOS 14 compatibility mode (older control styles, prominent buttons drawn as
# plain ones) on current macOS. Record the SDK the binary was really built with.
SDK_VERSION="$(xcrun --sdk macosx --show-sdk-version)"
if xcrun --find vtool >/dev/null 2>&1; then
    xcrun vtool -set-build-version macos "$MIN_MACOS" "$SDK_VERSION" -replace \
        -output "$WORK/$EXECUTABLE.fixed" "$STAGE/Contents/MacOS/$EXECUTABLE"
    mv "$WORK/$EXECUTABLE.fixed" "$STAGE/Contents/MacOS/$EXECUTABLE"
    chmod 755 "$STAGE/Contents/MacOS/$EXECUTABLE"
else
    echo "warning: vtool not found; the app will use macOS $MIN_MACOS-era AppKit behaviours" >&2
fi

echo "==> Bundling CPython $PY_VERSION (relocatable, not an editable checkout)"
# Unpinned on purpose. The notice generator records this prefix's BUILD tag
# and pip version. It does not fail when a newer tag replaces the snapshot.
uv python install "$PY_VERSION"
PY_BIN="$(uv python find "$PY_VERSION")"
[[ -n "$PY_BIN" && -e "$PY_BIN" ]] || { echo "error: uv python find $PY_VERSION returned nothing" >&2; exit 1; }
PY_BIN="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$PY_BIN")"
PY_PREFIX="$(cd "$(dirname "$PY_BIN")/.." && pwd -P)"
mkdir -p "$STAGE/Contents/Resources/python"
cp -a "$PY_PREFIX/." "$STAGE/Contents/Resources/python/"
# Drop anything the copy brought in that is not needed at runtime.
# uv's standalone CPython ships EXTERNALLY-MANAGED. The copy is this app's
# private prefix, so that marker must go or `uv pip install` refuses to fill it.
rm -rf "$STAGE/Contents/Resources/python/share/man" \
       "$STAGE/Contents/Resources/python/lib/python"*/test \
       "$STAGE/Contents/Resources/python/lib/python"*/config-*
rm -f "$STAGE/Contents/Resources/python/lib/python"*/EXTERNALLY-MANAGED

BUNDLED_PY="$STAGE/Contents/Resources/python/bin/python3"
if [[ ! -e "$BUNDLED_PY" ]]; then
    BUNDLED_PY="$(find "$STAGE/Contents/Resources/python/bin" -name 'python3.*' ! -name '*.exe' -print -quit)"
fi
[[ -e "$BUNDLED_PY" ]] || { echo "error: bundled interpreter not found under Contents/Resources/python/bin" >&2; exit 1; }
# Follow a symlink so the copied prefix is the real standalone install, not a pointer outside the app.
# realpath STAGE too: mktemp lives under /var/folders, which is a symlink to /private/var/folders,
# so a string prefix check against the unresolved stage path rejects a binary that is inside the app.
PY_REAL="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$BUNDLED_PY")"
STAGE_REAL="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$STAGE")"
if [[ "$PY_REAL" != "$STAGE_REAL"/* ]]; then
    echo "error: bundled Python resolves outside the app ($PY_REAL). Refusing a non-relocatable interpreter." >&2
    exit 1
fi

uv export --frozen --no-dev --no-hashes --no-emit-project --directory "$ROOT" -o "$WORK/requirements.txt"
uv pip install --python "$BUNDLED_PY" --no-cache --requirement "$WORK/requirements.txt"
# The project itself, without re-resolving dependencies and without an editable install.
uv pip install --python "$BUNDLED_PY" --no-cache --no-deps "$ROOT"
# -P and a cleared PYTHONPATH: this script runs from the checkout, and python
# would otherwise import parallels_mcp from the source tree instead of the bundle.
env -u PYTHONPATH "$BUNDLED_PY" -P -c 'import parallels_mcp, sys; print(parallels_mcp.__version__); assert parallels_mcp.__file__.startswith(sys.prefix), parallels_mcp.__file__'
# pip writes console scripts (vmbridge, parallels-pro-mcp, mcp, …) whose shebang
# is the build machine's interpreter, often a /var/folders temp path. The
# supported launchers are Contents/Resources/cli/. Remove those scripts.
python3 - "$STAGE/Contents/Resources/python/bin" "$STAGE_REAL" <<'PY'
import os, sys
bindir, stage = sys.argv[1], sys.argv[2]
if not os.path.isdir(bindir):
    sys.exit(0)
for name in os.listdir(bindir):
    path = os.path.join(bindir, name)
    if os.path.islink(path) or not os.path.isfile(path):
        continue
    if name.startswith("python") or name.startswith("pip"):
        continue
    try:
        with open(path, "rb") as handle:
            first = handle.readline(200)
    except OSError:
        continue
    if not first.startswith(b"#!"):
        continue
    print(f"removing console script with a non-bundled shebang: {name}")
    os.remove(path)
PY
# CPython's bin has 2to3 -> 2to3-3.12, idle3 -> idle3.12, and pydoc3 -> pydoc3.12.
# The loop above deletes the targets (they are shebang scripts, not the
# python/pip interpreters) and leaves the links dangling. codesign --verify
# --deep --strict rejects a bundle that contains one.
find "$STAGE/Contents/Resources/python/bin" -type l ! -exec test -e {} \; -print -delete
# The MIT License and third-party notices ship in the app bundle and in the
# installed dist-info, next to the package metadata.
cp "$ROOT/LICENSE" "$STAGE/Contents/Resources/LICENSE.txt"
cp "$ROOT/LICENSES/MIT-upstream" "$STAGE/Contents/Resources/MIT-upstream.txt"
# Versions come from the staged prefix, including pip, CPython, and OpenSSL
# linked inside cryptography. The repo file supplies the Sparkle preamble.
python3 "$ROOT/scripts/generate_third_party_notices.py" \
    "$STAGE/Contents/Resources/python" \
    "$ROOT/THIRD_PARTY_NOTICES" \
    "$WORK/THIRD_PARTY_NOTICES"
cp "$WORK/THIRD_PARTY_NOTICES" "$STAGE/Contents/Resources/THIRD_PARTY_NOTICES.txt"
cp "$ROOT/macos/Sources/ParallelsProMCP/Resources/PRIVACY.txt" "$STAGE/Contents/Resources/PRIVACY.txt"
DIST_INFO="$(find "$STAGE/Contents/Resources/python" -type d -name 'vmbridge-*.dist-info' -print -quit)"
[[ -n "$DIST_INFO" ]] || { echo "error: vmbridge dist-info was not installed into the app" >&2; exit 1; }
mkdir -p "$DIST_INFO/licenses"
cp "$ROOT/LICENSE" "$DIST_INFO/licenses/LICENSE"
cp "$ROOT/LICENSES/MIT-upstream" "$DIST_INFO/licenses/MIT-upstream"
cp "$WORK/THIRD_PARTY_NOTICES" "$DIST_INFO/licenses/THIRD_PARTY_NOTICES"
# Stamp the commit into the installed package so --version, doctor, and
# agent_status can name the build without a git checkout beside the app.
COMMIT="$(git -C "$ROOT" rev-parse --short=12 HEAD 2>/dev/null || true)"
COMMIT_PLIST=""
if [[ -n "$COMMIT" ]]; then
    PKG="$(env -u PYTHONPATH "$BUNDLED_PY" -P -c 'import parallels_mcp, pathlib; print(pathlib.Path(parallels_mcp.__file__).resolve().parent)')"
    printf '%s\n' "$COMMIT" > "$PKG/COMMIT"
    COMMIT_PLIST="$(cat <<EOF
    <key>VMBridgeCommit</key>
    <string>$(xml_escape "$COMMIT")</string>
EOF
)"
fi

# CLI launchers must not sit in Contents/MacOS. The app executable is VMBridge,
# and the default macOS volume is case-insensitive, so MacOS/vmbridge would
# replace the binary. url(forAuxiliaryExecutable:) would then launch the app
# binary as if it were the CLI.
mkdir -p "$STAGE/Contents/Resources/cli"
cat > "$STAGE/Contents/Resources/cli/parallels-pro-mcp" <<'LAUNCH'
#!/bin/bash
# CLI shipped inside the app. Uses the bundled interpreter, not a checkout.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$ROOT/Resources/python/bin/python3"
if [[ ! -e "$PY" ]]; then
    PY="$(find "$ROOT/Resources/python/bin" -name 'python3.*' ! -name '*.exe' -print -quit)"
fi
if [[ ! -e "$PY" ]]; then
    echo "Bundled Python is missing." >&2
    exit 1
fi
export PYTHONNOUSERSITE=1
export PYTHONDONTWRITEBYTECODE=1
# -P / PYTHONSAFEPATH: `python -m` puts the current directory first on
# sys.path. From a checkout, that imports the checkout's parallels_mcp
# instead of the package installed in this app. PYTHONPATH would do the
# same, so it is cleared. The MCP server (no arguments) and every child,
# including the SDK worker, inherit PYTHONSAFEPATH. -B is the same as
# PYTHONDONTWRITEBYTECODE for this process: a signed bundle must not grow
# new .pyc files.
export PYTHONSAFEPATH=1
unset PYTHONPATH
exec "$PY" -B -P -m parallels_mcp "$@"
LAUNCH
cp "$STAGE/Contents/Resources/cli/parallels-pro-mcp" "$STAGE/Contents/Resources/cli/vmbridge"
cp "$STAGE/Contents/Resources/cli/parallels-pro-mcp" "$STAGE/Contents/Resources/cli/guest-vm-agents"
chmod 755 "$STAGE/Contents/Resources/cli/parallels-pro-mcp" \
    "$STAGE/Contents/Resources/cli/vmbridge" \
    "$STAGE/Contents/Resources/cli/guest-vm-agents"

if [[ -n "${SPARKLE_FRAMEWORK:-}" ]]; then
    if [[ -d "$SPARKLE_FRAMEWORK/Sparkle.framework" ]]; then
        SPARKLE_SRC="$SPARKLE_FRAMEWORK/Sparkle.framework"
    elif [[ "$(basename "$SPARKLE_FRAMEWORK")" == "Sparkle.framework" && -d "$SPARKLE_FRAMEWORK" ]]; then
        SPARKLE_SRC="$SPARKLE_FRAMEWORK"
    else
        echo "error: SPARKLE_FRAMEWORK is set but Sparkle.framework was not found at $SPARKLE_FRAMEWORK" >&2
        exit 1
    fi
    echo "==> Embedding Sparkle.framework"
    mkdir -p "$STAGE/Contents/Frameworks"
    rm -rf "$STAGE/Contents/Frameworks/Sparkle.framework"
    cp -R "$SPARKLE_SRC" "$STAGE/Contents/Frameworks/Sparkle.framework"
    if [[ -z "$SPARKLE_FEED_URL" || -z "$SPARKLE_PUBLIC_ED_KEY" ]]; then
        echo "warning: Sparkle is embedded but SPARKLE_FEED_URL or SPARKLE_PUBLIC_ED_KEY is empty" >&2
    fi
fi

SPARKLE_PLIST=""
if [[ -n "$SPARKLE_FEED_URL" && -n "$SPARKLE_PUBLIC_ED_KEY" ]]; then
    SPARKLE_PLIST="$(cat <<EOF
    <key>SUFeedURL</key>
    <string>$(xml_escape "$SPARKLE_FEED_URL")</string>
    <key>SUPublicEDKey</key>
    <string>$(xml_escape "$SPARKLE_PUBLIC_ED_KEY")</string>
    <key>SUEnableAutomaticChecks</key>
    <true/>
EOF
)"
fi

cat > "$STAGE/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>en</string>
    <key>CFBundleDisplayName</key>
    <string>$(xml_escape "$APP_NAME")</string>
    <key>CFBundleExecutable</key>
    <string>$EXECUTABLE</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>$BUNDLE_ID</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>$(xml_escape "$APP_NAME")</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>$VERSION</string>
    <key>CFBundleVersion</key>
    <string>$BUILD_NUMBER</string>
    <key>LSApplicationCategoryType</key>
    <string>public.app-category.developer-tools</string>
    <key>LSMinimumSystemVersion</key>
    <string>$MIN_MACOS</string>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
    </dict>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSHumanReadableCopyright</key>
    <string>© 2026 Chadwick Labs. MIT License. Upstream portions © 2026 Jarod Wong (MIT). Parallels is a registered trademark of Parallels International GmbH. VMBridge is not affiliated with or endorsed by Parallels.</string>
    <key>NSPrincipalClass</key>
    <string>NSApplication</string>
    <key>NSSupportsAutomaticTermination</key>
    <false/>
    <key>NSSupportsSuddenTermination</key>
    <false/>
${COMMIT_PLIST}
${SPARKLE_PLIST}
</dict>
</plist>
PLIST
plutil -lint "$STAGE/Contents/Info.plist" >/dev/null
printf 'APPL????' > "$STAGE/Contents/PkgInfo"

# codesign --verify --deep --strict fails on a symlink whose target is gone.
# Check the finished bundle, not only python/bin: a later copy can add one.
refuse_dangling_symlinks() {
    local root="$1"
    local list="$WORK/dangling-symlinks.txt"
    find "$root" -type l ! -exec test -e {} \; -print > "$list"
    if [[ -s "$list" ]]; then
        echo "error: dangling symlinks remain in $root. codesign --verify --deep --strict would fail:" >&2
        while IFS= read -r link; do
            [[ -n "$link" ]] || continue
            echo "  $link -> $(readlink "$link")" >&2
        done < "$list"
        exit 1
    fi
}

sign_item() {
    # bash 3.2 (macOS /bin/bash): do not expand an empty array under `set -u`.
    local target="$1"
    local entitlements="${2:-}"
    if [[ -n "$IDENTITY" ]]; then
        if [[ -n "$entitlements" ]]; then
            codesign --force --options runtime --timestamp --entitlements "$entitlements" --sign "$IDENTITY" "$target"
        else
            codesign --force --options runtime --timestamp --sign "$IDENTITY" "$target"
        fi
    else
        # Ad-hoc: no hardened runtime and no timestamp. Those require a Developer ID.
        codesign --force --sign - "$target"
    fi
}

notary_ready() {
    [[ -n "$NOTARY_PROFILE" ]] || [[ -n "$NOTARY_KEY" && -n "$NOTARY_KEY_ID" && -n "$NOTARY_ISSUER" ]]
}

notarize_submit_wait() {
    local artifact="$1"
    local json_out="$WORK/notary-$(basename "$artifact").json"
    if [[ -n "$NOTARY_PROFILE" ]]; then
        xcrun notarytool submit "$artifact" --keychain-profile "$NOTARY_PROFILE" --wait --output-format json > "$json_out"
    else
        xcrun notarytool submit "$artifact" --key "$NOTARY_KEY" --key-id "$NOTARY_KEY_ID" --issuer "$NOTARY_ISSUER" --wait --output-format json > "$json_out"
    fi
    local status
    status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status",""))' "$json_out")"
    if [[ "$status" != "Accepted" ]]; then
        echo "error: notarization of $artifact failed (status: ${status:-unknown})" >&2
        cat "$json_out" >&2
        exit 1
    fi
}

notarize_app_bundle() {
    local app_zip="$WORK/${APP_NAME}-notarize.zip"
    rm -f "$app_zip"
    echo "==> Zipping $APP for notarization"
    ditto -c -k --keepParent "$APP" "$app_zip"
    echo "==> Notarizing $APP (zip)"
    notarize_submit_wait "$app_zip"
    rm -f "$app_zip"
    echo "==> Stapling notarization ticket to $APP"
    xcrun stapler staple "$APP"
    xcrun stapler validate "$APP"
}

# Seal bytecode before signing. A later import must not add a .pyc the
# signature does not cover. -B and PYTHONDONTWRITEBYTECODE stop new writes;
# compileall puts the ones Python would create into the seal.
echo "==> Compiling bundled bytecode"
env -u PYTHONPATH "$BUNDLED_PY" -B -P -m compileall -q -f \
    "$STAGE/Contents/Resources/python/lib" \
    || { echo "error: compileall failed" >&2; exit 1; }
find "$STAGE/Contents/Resources/python" -type d -name '__pycache__' -exec chmod a-w {} +
find "$STAGE/Contents/Resources/python" -name '*.pyc' -exec chmod a-w {} +

refuse_writable_bytecode() {
    local root="$1"
    local list="$WORK/writable-bytecode.txt"
    : > "$list"
    find "$root/Contents/Resources/python" -type d -name '__pycache__' -perm -u+w -print >> "$list"
    find "$root/Contents/Resources/python" -name '*.pyc' -perm -u+w -print >> "$list"
    if [[ -s "$list" ]]; then
        echo "error: writable bytecode in $root would let a later run break codesign --verify --deep --strict:" >&2
        cat "$list" >&2
        exit 1
    fi
    local missing="$WORK/missing-bytecode.txt"
    : > "$missing"
    python3 - "$root/Contents/Resources/python" "$missing" <<'PY'
import os, sys
prefix, dest = sys.argv[1], sys.argv[2]
missing = []
for dirpath, dirnames, filenames in os.walk(prefix):
    dirnames[:] = [name for name in dirnames if name != "__pycache__"]
    py = [name for name in filenames if name.endswith(".py")]
    if not py:
        continue
    cache = os.path.join(dirpath, "__pycache__")
    if not os.path.isdir(cache):
        # Namespace and script-only folders are not imported as modules.
        if any(name == "__init__.py" for name in py):
            missing.append(dirpath)
open(dest, "w").write("\n".join(missing))
PY
    if [[ -s "$missing" ]]; then
        echo "error: imported packages have no __pycache__ (they would be created on first launch):" >&2
        cat "$missing" >&2
        exit 1
    fi
}

refuse_dangling_symlinks "$STAGE"
refuse_writable_bytecode "$STAGE"
echo "==> Signing ($([[ -n "$IDENTITY" ]] && echo "$IDENTITY" || echo "ad hoc (not notarizable)"))"
# Sign the CLI scripts before the Mach-O binaries. codesign refuses to sign
# VMBridge while an unsigned executable sits in the bundle.
for script in "$STAGE/Contents/Resources/cli/"*; do
    [[ -f "$script" && ! -L "$script" ]] || continue
    if ! file -b "$script" | grep -q Mach-O; then
        sign_item "$script"
    fi
done
# Mach-O files deepest-first, then nested bundles deepest-first. Paths may contain spaces.
python3 - "$STAGE/Contents" <<'PY' > "$WORK/sign-macho.txt"
import os, subprocess, sys
root = sys.argv[1]
found = []
for dirpath, dirnames, filenames in os.walk(root):
    for name in filenames:
        path = os.path.join(dirpath, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            kind = subprocess.check_output(["file", "-b", path], text=True)
        except (subprocess.CalledProcessError, OSError):
            continue
        if "Mach-O" in kind:
            found.append(path)
for path in sorted(found, key=len, reverse=True):
    print(path)
PY
while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    entitlements=""
    if [[ "$path" == */bin/python* ]]; then
        entitlements="$ENTITLEMENTS"
    fi
    sign_item "$path" "$entitlements"
done < "$WORK/sign-macho.txt"

python3 - "$STAGE/Contents" <<'PY' > "$WORK/sign-bundles.txt"
import os, sys
root = sys.argv[1]
found = []
for dirpath, dirnames, filenames in os.walk(root):
    for name in dirnames:
        if name.endswith((".framework", ".xpc", ".app")):
            found.append(os.path.join(dirpath, name))
for path in sorted(found, key=len, reverse=True):
    print(path)
PY
while IFS= read -r bundle; do
    [[ -n "$bundle" ]] || continue
    sign_item "$bundle"
done < "$WORK/sign-bundles.txt"

mkdir -p "$BUILD_DIR"
# A previous build sealed its bytecode read-only; unseal it so it can be replaced.
[[ -e "$APP" ]] && chmod -R u+w "$APP"
rm -rf "$APP"
mv "$STAGE" "$APP"
# The staging directory is about to be deleted by the trap; the app now lives in BUILD_DIR.
if [[ -n "$IDENTITY" ]]; then
    codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" --sign "$IDENTITY" "$APP"
else
    codesign --force --sign - "$APP"
fi
refuse_dangling_symlinks "$APP"
refuse_writable_bytecode "$APP"
codesign --verify --deep --strict "$APP"
# Import the server the way a client does, then verify the seal again. On a
# machine without codesign the writable-bytecode check above is the gate.
if command -v codesign >/dev/null 2>&1; then
    env -u PYTHONPATH PYTHONDONTWRITEBYTECODE=1 \
        "$APP/Contents/Resources/python/bin/python3" -B -P -c 'import parallels_mcp.server' \
        || { echo "error: bundled server import failed" >&2; exit 1; }
    codesign --verify --deep --strict "$APP" \
        || { echo "error: codesign --verify --deep --strict failed after importing the server" >&2; exit 1; }
    refuse_writable_bytecode "$APP"
fi

if [[ -n "$IDENTITY" ]] && notary_ready; then
    notarize_app_bundle
elif [[ -n "$IDENTITY" ]]; then
    echo "==> Note: Notarization credentials absent (VMB_NOTARY_PROFILE or VMB_NOTARY_KEY/ID/ISSUER). The app is signed but not notarized."
fi

DMG="$BUILD_DIR/${DISTRIBUTION_NAME}-${VERSION}.dmg"
echo "==> Creating $DMG"
rm -f "$DMG"
DMG_STAGE="$WORK/dmg-stage"
mkdir -p "$DMG_STAGE"
cp -R "$APP" "$DMG_STAGE/$APP_NAME.app"
ln -s /Applications "$DMG_STAGE/Applications"
# Volume name is the product name users see when the DMG opens.
hdiutil create -volname "VMBridge" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG" >/dev/null
# The executable and the CLI launcher must be different files even on a
# case-insensitive volume.
if [[ "$(python3 -c 'import os,sys; print(os.path.samefile(sys.argv[1], sys.argv[2]))' \
    "$APP/Contents/MacOS/VMBridge" "$APP/Contents/Resources/cli/vmbridge")" == "True" ]]; then
    echo "error: VMBridge and vmbridge resolved to the same file" >&2
    exit 1
fi
plutil -extract CFBundleExecutable raw "$APP/Contents/Info.plist" | grep -qx VMBridge
plutil -extract CFBundleName raw "$APP/Contents/Info.plist" | grep -qx VMBridge
plutil -extract CFBundleDisplayName raw "$APP/Contents/Info.plist" | grep -qx VMBridge
if [[ -n "$IDENTITY" ]]; then
    codesign --force --timestamp --sign "$IDENTITY" "$DMG"
    if notary_ready; then
        echo "==> Notarizing $DMG"
        notarize_submit_wait "$DMG"
        echo "==> Stapling notarization ticket to $DMG"
        xcrun stapler staple "$DMG"
        xcrun stapler validate "$DMG"
    fi
else
    echo "==> Note: Developer ID signing identity absent (VMB_SIGN_IDENTITY / APPLE_SIGNING_IDENTITY). App is ad-hoc signed and not notarized."
fi

BUILT_SHORT="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist")"
BUILT_BUILD="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$APP/Contents/Info.plist")"
echo "==> CFBundleShortVersionString $BUILT_SHORT, CFBundleVersion $BUILT_BUILD"
if [[ "$BUILT_BUILD" != "$BUILD_NUMBER" || "$BUILT_SHORT" != "$VERSION" ]]; then
    echo "error: the built Info.plist says $BUILT_SHORT ($BUILT_BUILD), expected $VERSION ($BUILD_NUMBER)" >&2; exit 1
fi
echo "$APP"
echo "$DMG"
