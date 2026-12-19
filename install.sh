#!/usr/bin/env bash
# Hydra installer — installs per-user, with no sudo.
#
#   curl -fsSL https://raw.githubusercontent.com/Sean-McRae/Hydra/main/install.sh | bash
#
# Environment overrides:
#   HYDRA_INSTALL_DIR  install location       (default: ~/.local/share/hydra)
#   HYDRA_BIN_DIR      command symlink folder (default: ~/.local/bin)
#   HYDRA_BRANCH       git branch             (default: main)
#   HYDRA_REPO_URL     git clone URL
#   HYDRA_ARCHIVE_URL  tarball URL
#   HYDRA_SOURCE_DIR   install from a local checkout instead of downloading
set -euo pipefail

BRANCH="${HYDRA_BRANCH:-main}"
REPO_URL="${HYDRA_REPO_URL:-https://github.com/Sean-McRae/Hydra.git}"
ARCHIVE_URL="${HYDRA_ARCHIVE_URL:-https://github.com/Sean-McRae/Hydra/archive/refs/heads/${BRANCH}.tar.gz}"
INSTALL_DIR="${HYDRA_INSTALL_DIR:-$HOME/.local/share/hydra}"
BIN_DIR="${HYDRA_BIN_DIR:-$HOME/.local/bin}"

info() { printf '  -> %s\n' "$*"; }
ok()   { printf '  ok  %s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

is_checkout() {
  [ -f "$1/hydra" ] && [ -f "$1/hydra_cli/cli.py" ]
}

TMP=""
cleanup() {
  if [ -n "$TMP" ] && [ -d "$TMP" ]; then rm -rf "$TMP"; fi
}
trap cleanup EXIT

SRC=""
if [ -n "${HYDRA_SOURCE_DIR:-}" ]; then
  SRC="$HYDRA_SOURCE_DIR"
elif [ -n "${BASH_SOURCE[0]:-}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"
  if [ -n "$SCRIPT_DIR" ] && is_checkout "$SCRIPT_DIR"; then
    SRC="$SCRIPT_DIR"
  fi
fi

if [ -z "$SRC" ]; then
  command -v curl >/dev/null 2>&1 || fail "curl is required (or clone the repo and run ./install.sh)"
  TMP="$(mktemp -d)"
  info "Downloading Hydra ($BRANCH)..."
  if curl -fsSL "$ARCHIVE_URL" -o "$TMP/hydra.tar.gz"; then
    tar -xzf "$TMP/hydra.tar.gz" -C "$TMP"
    CANDIDATE="$(find "$TMP" -maxdepth 3 -type f -name hydra 2>/dev/null | while read -r f; do
      d="$(dirname "$f")"
      if is_checkout "$d"; then printf '%s\n' "$d"; break; fi
    done | head -n 1)"
    if [ -n "$CANDIDATE" ]; then
      SRC="$CANDIDATE"
    fi
  fi
  if [ -z "$SRC" ]; then
    command -v git >/dev/null 2>&1 || fail "download failed and git is not available"
    info "Tarball download failed; cloning $REPO_URL..."
    git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TMP/repo" >/dev/null 2>&1 || fail "could not download Hydra from $REPO_URL"
    SRC="$TMP/repo"
  fi
fi

is_checkout "$SRC" || fail "Hydra source not found at $SRC"

command -v python3 >/dev/null 2>&1 || fail "python3 is required (Python 3.9 or newer)"
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' \
  || fail "Python 3.9 or newer is required (found $(python3 --version 2>&1))"

printf '\nHydra installer\n\n'
ok "Python $(python3 -c 'import platform; print(platform.python_version())')"
info "Installing to $INSTALL_DIR"

mkdir -p "$INSTALL_DIR" "$BIN_DIR"
STAGE="$INSTALL_DIR.stage.$$"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp -R "$SRC/hydra_cli" "$STAGE/hydra_cli"
cp "$SRC/hydra" "$STAGE/hydra"
for extra in LICENSE README.md CHANGELOG.md; do
  [ -f "$SRC/$extra" ] && cp "$SRC/$extra" "$STAGE/$extra"
done
find "$STAGE" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
chmod +x "$STAGE/hydra"

OLD="$INSTALL_DIR.previous.$$"
if [ -e "$INSTALL_DIR" ]; then
  rm -rf "$OLD"
  mv "$INSTALL_DIR" "$OLD"
fi
mv "$STAGE" "$INSTALL_DIR"
rm -rf "$OLD"
ok "installed files"

if [ -e "$BIN_DIR/hydra" ] && [ ! -L "$BIN_DIR/hydra" ]; then
  BACKUP="$BIN_DIR/hydra.bak.$(date +%Y%m%d%H%M%S)"
  mv "$BIN_DIR/hydra" "$BACKUP"
  ok "backed up existing command to $BACKUP"
fi
ln -sfn "$INSTALL_DIR/hydra" "$BIN_DIR/hydra"
ok "linked $BIN_DIR/hydra"

case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    printf '\nAdd this line to your shell profile (~/.bashrc or ~/.zshrc):\n'
    printf '  export PATH="%s:$PATH"\n' "$BIN_DIR"
    ;;
esac

VERSION="$(python3 "$INSTALL_DIR/hydra" --version 2>/dev/null || echo 'hydra')"
printf '\n%s installed.\n\n' "$VERSION"
printf 'Next steps:\n'
printf '  hydra init          find local model servers and installed agent CLIs\n'
printf '  hydra discover      scan standard local ports\n'
printf '  hydra --help        every command and option\n\n'
printf 'Docs: https://github.com/Sean-McRae/Hydra\n\n'
