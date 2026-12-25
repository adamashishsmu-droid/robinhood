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
# Run the current release when there is one (release.sh). cd -P settles which one at the start, so a new release can't
# change a program that is already running.
RUN="$DIR"
if [ -L "$HOME/scalp-releases/current" ]; then RUN="$HOME/scalp-releases/current"; fi
mkdir -p logs "$HOME/Library/LaunchAgents"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>-c</string><string>cd -P "\$0" &amp;&amp; exec "\$@"</string><string>$RUN</string>
    <string>$PY</string><string>dashboard.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$DIR/logs/dashboard.out</string>
  <key>StandardErrorPath</key><string>$DIR/logs/dashboard.out</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout finishes asynchronously; retry the load for up to 10 s
for i in 1 2 3 4 5 6 7 8 9 10; do
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  [ "$i" = 10 ] && { echo "Couldn't load $LABEL. Run: launchctl bootstrap gui/$(id -u) $PLIST"; exit 1; }
  sleep 1
done
sleep 2
echo
echo "Dashboard is running and will start by itself whenever you log in."
echo
"$PY" dashboard.py --link
echo
echo "Turn it off: launchctl bootout gui/\$(id -u)/$LABEL && rm $PLIST"
