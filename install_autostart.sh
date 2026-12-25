#!/bin/bash
# Makes the scanner start by itself at 8:25 CT every weekday and stop after the
# 3:10 evening check. Run once:  bash install_autostart.sh
set -euo pipefail
LABEL=com.tradingdesk.scanner
SRC="$(cd "$(dirname "$0")" && pwd -P)"
DEST="$HOME/scalp-scanner"

# macOS blocks background jobs from reading the Desktop, so the folder lives in your
# home folder and ~/Desktop/scalp-scanner becomes a shortcut to it (same commands work).
if [ "$SRC" != "$DEST" ]; then
  if [ -e "$DEST" ]; then echo "Stop: $DEST already exists. Move it away and run again."; exit 1; fi
  mv "$SRC" "$DEST"
  ln -s "$DEST" "$SRC"
  echo "Moved the scanner to $DEST (shortcut left at $SRC)."
fi
cd "$DEST"

PY="$(python3 -c 'import sys; print(sys.executable)')"
"$PY" -c 'import yfinance, pandas' || { echo "Stop: $PY can't import yfinance. Run: python3 -m pip install -r requirements.txt"; exit 1; }

TZ_NOW="$(date +%Z)"
case "$TZ_NOW" in CST|CDT) ;; *) echo "Note: this Mac's clock is on $TZ_NOW, not Central. The 8:25 start uses the Mac's time zone.";; esac

# Run the current release when there is one (release.sh). cd -P settles which one at the start, so a new release can't
# change a program that is already running.
RUN="$DEST"
if [ -L "$HOME/scalp-releases/current" ]; then RUN="$HOME/scalp-releases/current"; fi
mkdir -p logs "$HOME/Library/LaunchAgents"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DAYS=""
for d in 1 2 3 4 5; do
  DAYS="$DAYS<dict><key>Weekday</key><integer>$d</integer><key>Hour</key><integer>8</integer><key>Minute</key><integer>25</integer></dict>"
done
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>-c</string><string>cd -P "\$0" &amp;&amp; exec "\$@"</string><string>$RUN</string>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>$PY</string><string>scanner.py</string><string>--until-evening</string>
  </array>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StartCalendarInterval</key><array>$DAYS</array>
  <key>StandardOutPath</key><string>$DEST/logs/launchd.log</string>
  <key>StandardErrorPath</key><string>$DEST/logs/launchd.log</string>
</dict></plist>
PL

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout finishes asynchronously; retry the load for up to 10 s
for i in 1 2 3 4 5 6 7 8 9 10; do
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  [ "$i" = 10 ] && { echo "Couldn't load $LABEL. Run: launchctl bootstrap gui/$(id -u) $PLIST"; exit 1; }
  sleep 1
done
echo
echo "Done. The scanner now starts at 8:25 CT Mon-Fri and stops after the 3:10 evening check."
echo "Holidays: it sees the market is closed and exits right away."
echo "Start it now (during market hours):  launchctl kickstart gui/$(id -u)/$LABEL"
echo "Watch it:                            tail -f $DEST/logs/scanner.log"
echo "Turn auto-start off:                 bash $DEST/uninstall_autostart.sh"
