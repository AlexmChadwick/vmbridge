#!/usr/bin/env bash
# Publish site/out from AlexmChadwick/vmbridge to vmbridgeapp/vmbridgeapp.github.io (branch root).
# GitHub Pages serves that repository from main, folder /.
#
# Requires VMBRIDGE_PAGES_TOKEN with contents write on
# vmbridgeapp/vmbridgeapp.github.io.

set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
origin="${VMBRIDGE_SITE_URL:-https://vmbridge.app}"
origin="${origin%/}"
pages_repo="${VMBRIDGE_PAGES_REPO:-vmbridgeapp/vmbridgeapp.github.io}"

if [ "$origin" != "https://vmbridge.app" ]; then
  echo "This script publishes only https://vmbridge.app (got ${origin})." >&2
  exit 1
fi

if [ -z "${VMBRIDGE_DMG:-}" ] || [ ! -f "${VMBRIDGE_DMG:-}" ]; then
  echo "Refusing to publish: VMBRIDGE_DMG must name the notarized DMG." >&2
  exit 1
fi

if [ -z "${VMBRIDGE_PAGES_TOKEN:-}" ]; then
  cat >&2 <<'EOF'
VMBRIDGE_PAGES_TOKEN is not set, so this script cannot push.

Create a fine-grained token that can write contents on
vmbridgeapp/vmbridgeapp.github.io, export it as VMBRIDGE_PAGES_TOKEN,
and run this script again. On GitHub Actions, store the same value as
the secret VMBRIDGE_PAGES_TOKEN and run the Site workflow.
EOF
  exit 2
fi

export VMBRIDGE_SITE_URL="$origin"
python3 "$root/site/build_site.py" --out "$root/site/out"
version="$(python3 -c 'from parallels_mcp import __version__; print(__version__)')"
cp "$VMBRIDGE_DMG" "$root/site/out/vmbridge-${version}.dmg"

# The built appcast carries template placeholders. Publishing needs a filled-in
# copy (signature, DMG length, date, build number), passed as VMBRIDGE_APPCAST.
if [ -n "${VMBRIDGE_APPCAST:-}" ]; then
  cp "$VMBRIDGE_APPCAST" "$root/site/out/appcast.xml"
fi
if ! python3 "$root/site/build_site.py" --check-appcast "$root/site/out/appcast.xml" --dmg "$VMBRIDGE_DMG"; then
  echo "Refusing to publish: set VMBRIDGE_APPCAST to the signed appcast for this release." >&2
  exit 1
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
git -c "http.extraheader=AUTHORIZATION: bearer ${VMBRIDGE_PAGES_TOKEN}" \
  clone --depth 1 "https://github.com/${pages_repo}.git" "$work/pages"

python3 - "$root" "$work/pages" <<'PY'
import shutil
import sys
from pathlib import Path

root = Path(sys.argv[1])
dst = Path(sys.argv[2])
src = root / "site" / "out"
keep = {".git", ".github", "site", "macos", "parallels_mcp", "README.md", "CNAME", ".nojekyll"}
for path in src.rglob("*"):
    rel = path.relative_to(src)
    target = dst / rel
    if path.is_dir():
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
for path in list(dst.rglob("*")):
    rel = path.relative_to(dst)
    if not rel.parts or rel.parts[0] in keep:
        continue
    if path.is_file() and not (src / rel).is_file():
        path.unlink()
shutil.copy2(root / "site" / "build_site.py", dst / "site" / "build_site.py")
PY

git -C "$work/pages" config user.name "${GIT_AUTHOR_NAME:-VMBridge site publish}"
git -C "$work/pages" config user.email "${GIT_AUTHOR_EMAIL:-52672371+AlexmChadwick@users.noreply.github.com}"
git -C "$work/pages" add -A
if git -C "$work/pages" diff --cached --quiet; then
  echo "GitHub Pages already matches this build."
  exit 0
fi
git -C "$work/pages" commit -m "Publish the built site."
git -C "$work/pages" -c "http.extraheader=AUTHORIZATION: bearer ${VMBRIDGE_PAGES_TOKEN}" \
  push origin HEAD:main
echo "Pushed to https://github.com/${pages_repo}"
