#!/usr/bin/env bash
# install-forma.sh — put the pinned Forma binary (the modeling stage before Blender) on the mini PC.
# Run as your own user; no sudo.
#
#   install [--dry-run]     download the v0.4.6 static musl release, check its pinned sha256, install
#                           $HOME/.local/opt/forma-0.4.6/forma (0755)
#   uninstall [--dry-run]   remove exactly that file and its dir
#
# Forma (https://github.com/wrong-nebula/forma, now named Sculta; GPL-3.0) is a pure-Rust headless
# modeling engine. Pinned by digest: a new upstream build never lands here unless this file changes.
set -euo pipefail

VERSION=0.4.6
DEST="$HOME/.local/opt/forma-$VERSION"
BASE_URL=${FORMA_BASE_URL:-https://github.com/wrong-nebula/forma/releases/download/v$VERSION}
case "$(uname -m)" in
  x86_64) ASSET=forma-linux-x86_64-musl.tar.gz
          SHA=28716daf052b2cbb61773b75af420fb7f5ccf04e3617fb230baa583d2966fcd4 ;;
  aarch64) ASSET=forma-linux-aarch64-musl.tar.gz
           SHA=834b47f404d839d8c5e87c5c0948fba8868d5cf6e2d9c7588976b7ae2a8a8e51 ;;
  *) echo "no Forma build for $(uname -m)" >&2; exit 1 ;;
esac

usage() { echo "usage: $0 install|uninstall [--dry-run]" >&2; exit 2; }
ACTION=${1:-}
DRY=0
case "${2:-}" in "") ;; --dry-run) DRY=1 ;; *) usage ;; esac
[ "$#" -le 2 ] || usage

case "$ACTION" in
  install)
    if [ "$DRY" = 1 ]; then
      echo "would: download $BASE_URL/$ASSET, check sha256 $SHA, install $DEST/forma (0755)"
      exit 0
    fi
    TMP=$(mktemp -d)
    trap 'rm -rf -- "$TMP"' EXIT
    curl -fsSL --proto '=https,file' -o "$TMP/$ASSET" "$BASE_URL/$ASSET"
    echo "$SHA  $TMP/$ASSET" | sha256sum -c --quiet - || { echo "sha256 mismatch: not installed" >&2; exit 1; }
    tar -xzf "$TMP/$ASSET" -C "$TMP" --no-same-owner forma
    [ -f "$TMP/forma" ] && [ ! -L "$TMP/forma" ] || { echo "archive has no forma binary" >&2; exit 1; }
    mkdir -p "$DEST"
    install -m 0755 "$TMP/forma" "$DEST/forma"
    echo "installed: $DEST/forma (v$VERSION, sha256 checked)"
    ;;
  uninstall)
    if [ "$DRY" = 1 ]; then echo "would: rm $DEST/forma and rmdir $DEST"; exit 0; fi
    rm -f -- "$DEST/forma"
    rmdir -- "$DEST" 2>/dev/null || true
    echo "removed $DEST/forma"
    ;;
  *) usage ;;
esac
