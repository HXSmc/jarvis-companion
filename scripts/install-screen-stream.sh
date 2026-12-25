#!/usr/bin/env bash
# install-screen-stream.sh — compile the Mac H.264 capture helper that gateway/stream.py runs.
#
#   scripts/install-screen-stream.sh [--dry-run]
#
# Builds mac/screen/stream_helper.swift into $HOME/.jarvis/bin/jarvis-screen-stream (dir 0700).
# Needs the Xcode command line tools. No binary is kept in the repo. Uninstall: rm that file.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)/mac/screen/stream_helper.swift"
DIR="$HOME/.jarvis/bin"
DEST="$DIR/jarvis-screen-stream"

case "$#:${1:-}" in
  0:) ;;
  1:--dry-run)
    echo "would: create $DIR (0700)"
    echo "would: swiftc -O $SRC to a temp file in $DIR"
    echo "would: mv it to $DEST"
    exit 0 ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

[ "$(uname -s)" = Darwin ] || { echo "macOS only: ScreenCaptureKit and VideoToolbox" >&2; exit 1; }
command -v swiftc >/dev/null || { echo "swiftc not found: run xcode-select --install" >&2; exit 1; }

mkdir -p "$DIR"
chmod 700 "$DIR"
TMP=$(mktemp -d "$DIR/.build.XXXXXX")  # same volume as DEST, so the mv is atomic for a running gateway
trap 'rm -rf -- "$TMP"' EXIT
swiftc -O -o "$TMP/helper" "$SRC"
mv -f "$TMP/helper" "$DEST"
echo "installed: $DEST"
