#!/bin/bash
# Build "Photo Downselector.app" - the double-clickable version of the window.
#
#   ./make_signing_identity.sh   once, ever (skip it if Ableton Loader or Movie Maker already made one)
#   ./make_app.sh                builds into /Applications (~/Applications if that isn't writable)
#   ./make_app.sh /some/dir      builds somewhere else
#
# The app carries a snapshot of the code, so re-run this after changing
# photo_downselector.py or anything in ui/. Your photos are read live from
# wherever you point the app.
#
# The executable is compiled (app/launcher.c), not a shell script, and the app is signed
# with the same self-made certificate every time. That is what lets macOS ask
# "may Photo Downselector read your Desktop?" once and remember the answer
# across rebuilds. See ableton_loader/make_app.sh for the long version.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=signing_keychain.sh
. "$REPO/signing_keychain.sh"

NAME="Photo Downselector"
if [ -n "${1:-}" ]; then
    DEST="$1"
elif [ -w /Applications ]; then
    DEST="/Applications"
else
    DEST="$HOME/Applications"
fi
APP="$DEST/$NAME.app"
PYTHON="/usr/bin/python3"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"
ARCH="$(uname -m)"

# The Steezy Studio engine (a private Python 3.12) is used when it is installed and this
# app's requirements install into it; otherwise the system Python is used as it is.
ENGINE_DIR="${STEEZY_ENGINE_DIR:-$HOME/Library/Application Support/Steezy Studio/engine}"
ENGINE_PY="$ENGINE_DIR/python/bin/python3"
CONSTRAINTS="$ENGINE_DIR/constraints.txt"; [ -f "$CONSTRAINTS" ] || CONSTRAINTS=/dev/null
if [ -x "$ENGINE_PY" ] \
    && "$ENGINE_PY" -c 'import sys; assert sys.version_info >= (3, 12)' >/dev/null 2>&1 \
    && "$ENGINE_PY" -m pip install --quiet --prefer-binary -c "$CONSTRAINTS" -r "$REPO/requirements.txt" >/dev/null 2>&1; then
    PYTHON="$ENGINE_PY"
    ARCH="$("$PYTHON" -c 'import platform; print(platform.machine())')"
fi

# The window cannot start without these; say so now instead of building an app that fails on launch.
if ! "$PYTHON" -c 'import PySide6, PIL, imagehash' >/dev/null 2>&1; then
    echo "$PYTHON is missing PySide6, Pillow or imagehash. Install Steezy Studio's engine, or run:" >&2
    echo "    $PYTHON -m pip install -r \"$REPO/requirements.txt\"" >&2
    exit 1
fi

# Everything the window imports from this folder.
SOURCES=(
    photo_downselector.py
)
# Read at run time relative to the code.
DATA=(
    ui
)

case "$DEST" in
    "$HOME"/Desktop|"$HOME"/Desktop/*|"$HOME"/Documents|"$HOME"/Documents/*|"$HOME"/Downloads|"$HOME"/Downloads/*)
        echo "Refusing to build into $DEST - macOS protects Desktop, Documents" >&2
        echo "and Downloads, and an app kept there is a permissions headache." >&2
        exit 1
        ;;
esac

IDENTITY=""
if [ -f "$SIGNING_KEYCHAIN" ]; then
    open_signing_keychain
    trap close_signing_keychain EXIT
    IDENTITY="$(signing_identity)"
fi
if [ -z "$IDENTITY" ]; then
    echo "No signing identity yet. Run ./make_signing_identity.sh once first." >&2
    exit 1
fi

# Build beside the destination and swap it in at the end, so a failed build
# never leaves you with a missing or half-made app.
mkdir -p "$DEST"
STAGE="$(mktemp -d "$DEST/.build-XXXXXX")"
trap 'rm -rf "$STAGE"; close_signing_keychain' EXIT
BUNDLE="$STAGE/$NAME.app"
mkdir -p "$BUNDLE/Contents/MacOS" "$BUNDLE/Contents/Resources"
RESOURCES="$BUNDLE/Contents/Resources"

for source in "${SOURCES[@]}"; do
    cp "$REPO/$source" "$RESOURCES/"
done
for item in "${DATA[@]}"; do
    mkdir -p "$RESOURCES/$(dirname "$item")"
    cp -R "$REPO/$item" "$RESOURCES/$item"
done
find "$RESOURCES" -name __pycache__ -type d -prune -exec rm -rf {} +

# ui/logo.svg -> the icon (render_logo.py keeps the transparency).
ICONSET="$STAGE/icon.iconset"
mkdir -p "$ICONSET"
"$PYTHON" "$REPO/render_logo.py" "$STAGE/master.png" 1024 2>/dev/null \
    || /usr/bin/python3 "$REPO/render_logo.py" "$STAGE/master.png" 1024
for size in 16 32 128 256 512; do
    sips -z $size $size "$STAGE/master.png" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
    sips -z $((size * 2)) $((size * 2)) "$STAGE/master.png" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$RESOURCES/$NAME.icns"

cat > "$BUNDLE/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>$NAME</string>
    <key>CFBundleDisplayName</key>
    <string>$NAME</string>
    <key>CFBundleIdentifier</key>
    <string>com.stefan.photodownselector</string>
    <key>CFBundleVersion</key>
    <string>1.0</string>
    <key>CFBundleShortVersionString</key>
    <string>1.0</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleExecutable</key>
    <string>$NAME</string>
    <key>CFBundleIconFile</key>
    <string>$NAME</string>
    <key>NSDesktopFolderUsageDescription</key>
    <string>Photo Downselector reads the photos in the folder you choose, and sorts them into best and backup folders.</string>
    <key>NSDocumentsFolderUsageDescription</key>
    <string>Photo Downselector reads the photos in the folder you choose, and sorts them into best and backup folders.</string>
    <key>NSDownloadsFolderUsageDescription</key>
    <string>Photo Downselector reads the photos in the folder you choose, and sorts them into best and backup folders.</string>
    <key>NSRemovableVolumesUsageDescription</key>
    <string>Photo Downselector reads photos from a drive or card.</string>
    <key>NSHighResolutionCapable</key>
    <true/>
</dict>
</plist>
PLIST

clang -O2 -Wall -Werror \
    -DPYTHON="\"$PYTHON\"" -DSCRIPT='"photo_downselector.py"' -DAPP_NAME="\"$NAME\"" \
    -DLOG_NAME='"photo_downselector.log"' -DARCH="\"$ARCH\"" \
    -o "$BUNDLE/Contents/MacOS/$NAME" "$REPO/app/launcher.c"

codesign --force --sign "$IDENTITY" "$BUNDLE"
codesign --verify --strict "$BUNDLE"

_B="${STEEZY_BUILD:-$REPO/../steezy_studio/build}"
if [ -f "$_B/appswap.py" ]; then /usr/bin/python3 "$_B/appswap.py" "$BUNDLE" "$APP"      # no gap for a Dock pin
else rm -rf "$APP"; mv "$BUNDLE" "$APP"; fi

# A second copy elsewhere is how the Dock silently goes stale; only when building into /Applications.
if [ "$DEST" = "/Applications" ] && [ -e "$HOME/Applications/$NAME.app" ]; then
    echo "Moving ~/Applications/$NAME.app to $APP." >&2
    [ -f "$_B/dock_repin.py" ] && /usr/bin/python3 "$_B/dock_repin.py" "$HOME/Applications/$NAME.app" "$APP" || true
    rm -rf "$HOME/Applications/$NAME.app"
fi
echo "Built $APP"
echo "Double-click it, or drag it to your Dock."
echo "Log: ~/Library/Logs/photo_downselector.log"
