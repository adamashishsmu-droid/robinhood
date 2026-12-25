#!/bin/bash
# Get the latest scanner from GitHub, test it in a temporary folder, then switch to it and restart
# what's running. If a test fails, nothing here changes.
#   bash update.sh
main() {
  set -euo pipefail
  local NEW U PY
  DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  cd "$DIR"
  WORK="$(mktemp -d)"
  trap 'cd "$DIR"; git worktree remove --force "$WORK/new" >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT
  NEW="$WORK/new"
  if [ -d .git ]; then
    git fetch -q origin scalp-scanner
    git worktree add -q --detach "$NEW" FETCH_HEAD
  else
    curl -fsSL -o "$WORK/s.zip" https://codeload.github.com/adamashishsmu-droid/robinhood/zip/refs/heads/scalp-scanner
    unzip -oq "$WORK/s.zip" -d "$WORK"
    mv "$WORK/robinhood-scalp-scanner" "$NEW"
  fi
  PY=python3
  if ! cmp -s requirements.txt "$NEW/requirements.txt"; then
    echo "The new version needs other package versions. Trying them in the temporary folder first."
    python3 -m venv --system-site-packages "$WORK/venv"
    PY="$WORK/venv/bin/python3"
    "$PY" -m pip install -q -r "$NEW/requirements.txt"
  fi
  echo "Testing the new version..."
  (cd "$NEW" && "$PY" verify.py) || { echo "Not updated: the new version fails its checks."; exit 1; }
  if [ -d .git ]; then
    git merge --ff-only FETCH_HEAD        # stops if it would overwrite your own changes
  else
    cp -R "$NEW/." "$DIR/"
  fi
  if [ "$PY" != python3 ]; then
    python3 -m pip install -q -r requirements.txt || {
      echo "The code is updated, but its packages aren't. Run this before the next 8:25 start:"
      echo "  python3 -m pip install -r $DIR/requirements.txt"; exit 1; }
  fi
  if [ -L "$HOME/scalp-releases/current" ]; then    # the programs run from a release: make a new one from this version
    bash release.sh
    echo "Updated."
    return
  fi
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
