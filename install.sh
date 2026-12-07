#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
INSTALL_ROOT="$HOME/.local/share/dohevc"
BIN_LINK="$HOME/.local/bin/dohevc"

mkdir -p "$INSTALL_ROOT/src" "$INSTALL_ROOT/bin" "$HOME/.local/bin"

cp -p "$REPO_DIR/dohevc_cli.py" "$INSTALL_ROOT/src/dohevc_cli.py"
cp -p "$REPO_DIR/dohevc_engine.swift" "$INSTALL_ROOT/src/dohevc_engine.swift"
chmod +x "$INSTALL_ROOT/src/dohevc_cli.py"

echo "Compiling dohevc_engine with swiftc -O ..."
swiftc -O "$INSTALL_ROOT/src/dohevc_engine.swift" -o "$INSTALL_ROOT/bin/dohevc_engine"

ln -sf "$INSTALL_ROOT/src/dohevc_cli.py" "$BIN_LINK"
echo "Installed: $BIN_LINK -> $INSTALL_ROOT/src/dohevc_cli.py"
