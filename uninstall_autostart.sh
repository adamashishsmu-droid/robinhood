#!/bin/bash
# Turns off the 8:25 auto-start. The scanner folder stays where it is.
LABEL=com.tradingdesk.scanner
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Auto-start is off. Run it by hand with: cd ~/scalp-scanner && caffeinate -i python3 scanner.py"
echo "If you set a wake schedule, remove it with: sudo pmset repeat cancel"
