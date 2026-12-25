#!/bin/bash
# Usage: check-app.sh APP  Starts the app, closes and reopens its window, quits it, and checks that nothing is left running.
# It uses the app's real folders and types on the screen, so run it only on a CI machine.
set -euo pipefail
[ "${CI:-}" = true ] || { echo "check-app: only for CI" >&2; exit 2; }

app=$1
log=$HOME/Library/Logs/io.github.bobbyrc.beamos/beamos.log
trap 'status=$?; [ $status = 0 ] || { echo "--- beamos.log"; cat "$log"; pgrep -fl "$app/Contents" || true; }' EXIT

wait_for() { # what, command...
  local what=$1; shift
  for _ in $(seq 60); do
    if "$@" >/dev/null 2>&1; then echo "ok: $what"; return; fi
    sleep 1
  done
  echo "FAIL: $what" >&2
  return 1
}
signed_in() { [ "$(grep -c 'app window signed in' "$log")" = "$1" ]; }
gone() { ! pgrep -f "$app/Contents"; }

rm -f "$log" # of a run before this one
codesign --verify --strict "$app"
open "$app"
wait_for "the window signs in" signed_in 1
wait_for "the relay runs" grep -q '"event":"listening"' "$log"
port=$(lsof -nP -a -c python -iTCP@127.0.0.1 -sTCP:LISTEN -Fn | sed -n 's/^n127\.0\.0\.1://p')
page=$(curl -fsS "http://127.0.0.1:$port/")
[[ $page = *"<title>Beamos"* ]]
echo "ok: the page answers"
browser() { ls "$HOME/Library/Application Support/io.github.bobbyrc.beamos/browser/"chromium_headless_shell-*/INSTALLATION_COMPLETE; }
wait_for "the hidden browser is downloaded" browser

osascript -e 'tell application "System Events" to keystroke "w" using command down'
sleep 2
open "$app"
wait_for "a closed window comes back signed in" signed_in 2

osascript -e 'quit app id "io.github.bobbyrc.beamos"'
wait_for "quitting leaves no process" gone
