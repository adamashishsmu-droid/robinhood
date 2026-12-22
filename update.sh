#!/bin/bash
# Get the latest scanner from GitHub, run the tests, and restart what's running.
#   bash update.sh
main() {
  set -euo pipefail
  local DIR TMP U
  DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  cd "$DIR"
  if [ -d .git ]; then
    # connected to GitHub: pull, never overwrite local changes
    git pull --ff-only origin scalp-scanner
  else
    TMP="$(mktemp -d)"
    curl -fsSL -o "$TMP/s.zip" https://codeload.github.com/adamashishsmu-droid/robinhood/zip/refs/heads/scalp-scanner
    unzip -oq "$TMP/s.zip" -d "$TMP"
    cp -R "$TMP/robinhood-scalp-scanner/." "$DIR/"
    rm -rf "$TMP"
  fi
  python3 -m pytest -q
  U="gui/$(id -u)"
  if launchctl print "$U/com.tradingdesk.dashboard" >/dev/null 2>&1; then
    launchctl kickstart -k "$U/com.tradingdesk.dashboard" && echo "Dashboard restarted on the new version."
  fi
  if launchctl print "$U/com.tradingdesk.scanner" >/dev/null 2>&1; then
    launchctl kickstart -k "$U/com.tradingdesk.scanner" && echo "Scanner restarted on the new version (it exits on its own outside market hours)."
  fi
  echo "Updated."
}
main "$@"
exit
