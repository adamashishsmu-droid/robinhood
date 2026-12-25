#!/bin/bash
# Makes a fixed copy of the last commit, tests it, and points the scanner and dashboard at it. Edits in this folder can't
# reach what is running until the next release. Your records stay here; the copy only links to them.
#   bash release.sh           release the last commit
#   bash release.sh --back    go back to the release before this one
main() {
  set -euo pipefail
  local DIR REL ID NEW U said
  DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  REL="${RELEASES:-$HOME/scalp-releases}"
  mkdir -p "$REL"
  point() {                                       # swap a link in one step, so it's never missing
    ln -s "$2" "$REL/.link.$$"
    python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$REL/.link.$$" "$REL/$1"
  }
  if [ "${1:-}" = "--back" ]; then
    [ -L "$REL/previous" ] || { echo "There is no earlier release to go back to."; exit 1; }
    local WAS; WAS="$(readlink "$REL/current")"
    point current "$(readlink "$REL/previous")"
    point previous "$WAS"
  else
    ID="$(git -C "$DIR" rev-parse HEAD)"
    if [ ! -d "$REL/${ID:0:12}" ]; then
      NEW="$REL/.new.$$"
      trap 'rm -rf "'"$NEW"'"' EXIT
      mkdir "$NEW"
      git -C "$DIR" archive "$ID" | tar -x -C "$NEW"
      echo "$ID" > "$NEW/COMMIT"
      echo "Testing ${ID:0:7}..."
      (cd "$NEW" && python3 verify.py) || { echo "Not released: it fails its checks. Nothing changed."; exit 1; }
      rm -rf "$NEW/logs"
      mkdir -p "$DIR/logs" "$DIR/archive"
      for f in logs archive positions.toml local.toml LEDGER.md; do ln -s "$DIR/$f" "$NEW/$f"; done
      find "$NEW" -type f -exec chmod a-w {} +      # links aren't followed: your own files stay as they are
      mv "$NEW" "$REL/${ID:0:12}"
    fi
    if [ -L "$REL/current" ] && [ "$(readlink "$REL/current")" != "${ID:0:12}" ]; then point previous "$(readlink "$REL/current")"; fi
    point current "${ID:0:12}"
  fi
  echo "Current release: $(readlink "$REL/current")"
  [ -z "${NO_RESTART:-}" ] || return 0
  U="gui/$(id -u)"
  for job in dashboard scanner; do
    said="$(launchctl print "$U/com.tradingdesk.$job" 2>/dev/null)" || continue
    if [[ "$said" != *scalp-releases/current* ]]; then
      echo "The $job still runs from $DIR. To move it to releases, run once: bash install_$([ $job = scanner ] && echo autostart || echo dashboard).sh"
    else
      launchctl kickstart -k "$U/com.tradingdesk.$job" && echo "Restarted the $job."
    fi
  done
}
main "$@"
exit
