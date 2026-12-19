#!/usr/bin/env bash
# Remove Hydra's installed files and command symlink. Configuration is kept.
set -euo pipefail

INSTALL_DIR="${HYDRA_INSTALL_DIR:-$HOME/.local/share/hydra}"
BIN_DIR="${HYDRA_BIN_DIR:-$HOME/.local/bin}"
TARGET="$BIN_DIR/hydra"

if [ -L "$TARGET" ] && [ "$(readlink "$TARGET" 2>/dev/null || true)" = "$INSTALL_DIR/hydra" ]; then
  rm -f "$TARGET"
  printf 'Removed command symlink: %s\n' "$TARGET"
fi
if [ -d "$INSTALL_DIR" ]; then
  rm -rf "$INSTALL_DIR"
  printf 'Removed installed files: %s\n' "$INSTALL_DIR"
fi
printf 'Kept configuration at: %s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/hydra"
printf 'To remove it too: rm -rf "%s"\n' "${XDG_CONFIG_HOME:-$HOME/.config}/hydra"
