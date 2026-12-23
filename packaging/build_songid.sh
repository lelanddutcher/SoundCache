#!/usr/bin/env bash
# Build native/songid into SongID.app: the helper that makes sound prints and names songs.
#
#   packaging/build_songid.sh "dist/Sound Cache.app"   # into a built app, before sign_and_notarize.sh
#   packaging/build_songid.sh                          # for development: build/songid/SongID.app
#
# Song names need a signature by the team that owns the App ID in native/songid/Info.plist, with
# the ShazamKit service turned on. Without it the sound prints still work and Shazam says no.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ $# -gt 0 ]; then OUT="$1/Contents/Helpers/SongID.app"; else OUT="$ROOT/build/songid/SongID.app"; fi
rm -rf "$OUT"
mkdir -p "$OUT/Contents/MacOS"
cp "$ROOT/native/songid/Info.plist" "$OUT/Contents/Info.plist"
xcrun swiftc -O -swift-version 5 -target arm64-apple-macos14.0 "$ROOT/native/songid/main.swift" -o "$OUT/Contents/MacOS/SongID"
IDENTITY="${SC_SIGN_IDENTITY:-$(security find-identity -v -p codesigning | awk -F'"' '/Developer ID Application/{print $2; exit}')}"
codesign --force --options runtime --sign "${IDENTITY:--}" "$OUT"
echo ">> $OUT"
