#!/bin/bash
# Keeps the dashboard running on this Mac (starts at login, restarts if it stops).
# Run once:  bash install_dashboard.sh
set -euo pipefail
LABEL=com.tradingdesk.dashboard
DIR="$(cd "$(dirname "$0")" && pwd -P)"
if [ "$DIR" != "$HOME/scalp-scanner" ]; then
  echo "Stop: run bash install_autostart.sh first (it moves the folder to ~/scalp-scanner)."; exit 1
fi
cd "$DIR"
PY="$(python3 -c 'import sys; print(sys.executable)')"
"$PY" dashboard.py --setup >/dev/null
mkdir -p logs "$HOME/Library/LaunchAgents"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/dashboard.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$DIR/logs/dashboard.out</string>
  <key>StandardErrorPath</key><string>$DIR/logs/dashboard.out</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 2
echo
echo "Dashboard is running and will start by itself whenever you log in."
echo "If macOS asks whether Python may accept incoming connections, click Allow."
echo
"$PY" dashboard.py --link
echo
echo "Turn it off: launchctl bootout gui/\$(id -u)/$LABEL && rm $PLIST"
