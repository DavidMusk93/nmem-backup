#!/bin/bash
# Install wrappers, config skeleton and launchd units. Never writes a secret.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="$HOME/.config/nmem-ostore-backup"
CONFIG="$CONFIG_DIR/config.json"
BACKUP_DIR="$HOME/var/nmem-backups"
AGENTS="$HOME/Library/LaunchAgents"

umask 077
mkdir -p "$CONFIG_DIR" "$BACKUP_DIR" "$HOME/bin" "$AGENTS"
chmod 700 "$CONFIG_DIR" "$BACKUP_DIR"

for tool in nmem-backup nmem-restore; do
  ln -sf "$REPO/bin/$tool" "$HOME/bin/$tool"
done

if [ ! -f "$CONFIG" ]; then
  cp "$REPO/config/config.example.json" "$CONFIG"
  chmod 600 "$CONFIG"
  echo "created $CONFIG (0600) — add the ostore token via keychain or \$OSTORE_TOKEN"
fi

for unit in nmem-backup nmem-backup-watchdog; do
  src="$REPO/launchd/com.davidmusk.$unit.plist"
  dst="$AGENTS/com.davidmusk.$unit.plist"
  sed -e "s|__REPO__|$REPO|g" -e "s|__HOME__|$HOME|g" "$src" > "$dst"
  chmod 644 "$dst"
  launchctl unload "$dst" 2>/dev/null || true
  launchctl load "$dst"
  echo "loaded com.davidmusk.$unit"
done

echo
echo "next:"
echo "  nmem-backup doctor --migrate-token"
echo "  nmem-backup backup"
