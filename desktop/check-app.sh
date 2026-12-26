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

rm -f "$log" # of a run before this one
codesign --verify --strict "$app"
# A plugin that is only a name, for its link to another site: no build should wait for GitHub's sign-in.
plugins="$HOME/Library/Application Support/io.github.bobbyrc.beamos/plugins"
(umask 077 && mkdir -p "$plugins/installed/example")
echo '{"name":"example","apiVersion":1,"title":"Example"}' > "$plugins/installed/example/beamos-plugin.json"
echo '{"plugins":{"example":{"repo":"https://github.com/example/example","commit":"","installedAt":"","private":false}}}' > "$plugins/plugins.json"
browsers="$HOME/Library/Application Support/io.github.bobbyrc.beamos/browser"
mkdir -p "$browsers/chromium_headless_shell-1" # what an earlier app left
open "$app"
wait_for "the window signs in" signed_in 1
wait_for "the relay runs" grep -q '"event":"listening"' "$log"
port=$(lsof -nP -a -c python -iTCP@127.0.0.1 -sTCP:LISTEN -Fn | sed -n 's/^n127\.0\.0\.1://p')
page=$(curl -fsS "http://127.0.0.1:$port/")
[[ $page = *"<title>Beamos"* ]]
echo "ok: the page answers"
browser() { ls "$browsers"/chromium-*/INSTALLATION_COMPLETE; }
wait_for "the hidden browser is downloaded" browser
shell_gone() { [ ! -e "$browsers/chromium_headless_shell-1" ]; }
wait_for "the browser of an earlier app is removed" shell_gone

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
# CI may not ask Safari what it shows, so count the runs of `open`, with which the app opens the link, in the system's log.
opened() { [ "$(/usr/bin/log show --start "$since" --style compact --predicate 'process == "open"' | grep -oE ' open\[[0-9]+' | sort -u | wc -l)" -eq 1 ]; }
wait_for "the page shows its tabs" press Plugins
since=$(date '+%F %T')
wait_for "a link to another site can be clicked" press "example/example"
wait_for "it opens in the browser" opened
sleep 2
wait_for "and only once" opened

press "close button" # the browser is in front now, so not Command-W
sleep 2
open "$app"
wait_for "a closed window comes back signed in" signed_in 2

# The menu opens only for a real click, so this moves the pointer.
from_menu() {
  osascript -l JavaScript - "$1" <<'JS'
ObjC.import('CoreGraphics')
function run([entry]) {
  const app = Application('System Events').processes.whose({ bundleIdentifier: 'io.github.bobbyrc.beamos' })[0]
  const icon = app.menuBars[1].menuBarItems[0], [x, y] = icon.position(), [width, height] = icon.size()
  for (const type of [$.kCGEventLeftMouseDown, $.kCGEventLeftMouseUp]) {
    $.CGEventPost($.kCGHIDEventTap, $.CGEventCreateMouseEvent(null, type, $.CGPointMake(x + width / 2, y + height / 2), $.kCGMouseButtonLeft))
    delay(0.1)
  }
  delay(0.5)
  $.CGWarpMouseCursorPosition($.CGPointMake(300, 300)) // on the icon it brings up a tooltip, which counts as a window
  icon.menus[0].menuItems.byName(entry).click()
}
JS
}
in_front() {
  [ "$(osascript -e 'tell application "System Events" to tell (first process whose frontmost is true) to get {bundle identifier, value of attribute "AXMinimized" of (value of attribute "AXFocusedWindow")}')" = "io.github.bobbyrc.beamos, false" ]
}
other_app() { osascript -e 'tell application "Finder" to activate'; sleep 2; ! in_front; }
wait_for "another app is in front" other_app
from_menu "Open Beamos"
wait_for "the menu brings the window to the front" in_front
osascript -e 'tell application "System Events" to tell (first process whose bundle identifier is "io.github.bobbyrc.beamos") to set value of attribute "AXMinimized" of window 1 to true'
wait_for "another app is in front" other_app
from_menu "Open Beamos"
wait_for "and a minimised one" in_front
sleep 2 # until it is out of the Dock
press "close button"
wait_for "another app is in front" other_app
from_menu "Open Beamos"
wait_for "and a closed one" in_front
wait_for "which is signed in" signed_in 3

osascript -e 'quit app id "io.github.bobbyrc.beamos"'
wait_for "quitting leaves no process" gone
