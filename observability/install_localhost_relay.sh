#!/usr/bin/env bash
# Install (or remove with --uninstall) the localhost relay as a launchd agent: starts at login, restarts if it dies.
# See localhost_relay.py for what it does. Log: ~/Library/Logs/change-intel-localhost-relay.log
set -euo pipefail
LABEL=com.change-intelligence.localhost-relay
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python3 || true)"
[ -x /opt/homebrew/bin/python3 ] && PY=/opt/homebrew/bin/python3
[ -x /usr/bin/python3 ] && [ -z "$PY" ] && PY=/usr/bin/python3

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--uninstall" ]; then
  rm -f "$PLIST"; echo "removed $LABEL"; exit 0
fi

mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>-I</string><string>$HERE/localhost_relay.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/change-intel-localhost-relay.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/change-intel-localhost-relay.log</string>
</dict></plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed $LABEL ($PY $HERE/localhost_relay.py)"
