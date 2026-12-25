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
  "$@" >&2 || true # once more, to see why
  return 1
}
signed_in() { [ "$(grep -c 'app window signed in' "$log")" = "$1" ]; }
gone() { ! pgrep -f "$app/Contents"; }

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

# A click in the page, as VoiceOver does it. A failure lists what the page has.
press() {
  osascript - "$1" <<'AS'
on run {wanted}
  set seen to ""
  tell application "System Events" to tell (first process whose bundle identifier is "io.github.bobbyrc.beamos")
    repeat with thing in (get entire contents of window 1)
      try
        if role of thing is in {"AXLink", "AXButton"} then
          set texts to {title of thing, description of thing}
          try
            set end of texts to value of static text 1 of thing
          end try
          if wanted is in texts then
            perform action "AXPress" of thing
            return
          end if
          repeat with one in texts
            set seen to seen & one & ", "
          end repeat
        end if
      end try
    end repeat
  end tell
  error "no " & wanted & " among: " & seen
end run
AS
}
tabs() { osascript -e 'tell application "Safari" to get URL of tabs of windows' | { grep -o 'github\.com/login' || true; } | wc -l; }
opened() { [ $(tabs) = $((before + 1)) ]; }
before=$(tabs)
wait_for "the page shows its tabs" press Plugins
wait_for "the GitHub sign-in starts" press "Sign in to GitHub"
wait_for "a link to another site can be clicked" press "Open GitHub"
wait_for "it opens once in the browser" opened

osascript -e 'tell application "System Events" to keystroke "w" using command down'
sleep 2
open "$app"
wait_for "a closed window comes back signed in" signed_in 2

osascript -e 'quit app id "io.github.bobbyrc.beamos"'
wait_for "quitting leaves no process" gone
