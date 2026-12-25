# The Mac app

This folder makes the app that runs Beamos on one Mac, without a server or containers. It is not released yet, and it has no browser of its own yet, so it cannot open web pages.

- `starter.py` runs the relay and the web program, and stops them with the window. `parent.cjs` makes the relay stop when the starter is gone.
- `app/` is the window and the menu bar icon, made with [Tauri](https://tauri.app). It shows the web program's page in the web view of macOS. The page cannot call anything in the app.
- `build.sh WORK_FOLDER [VERSION]` builds the app with its own Node and Python for Apple silicon and macOS 13.5 or later. It needs Node, npm and Rust.
- `check-app.sh` starts, closes, reopens and quits a built app. It is for CI.

The app keeps settings and plugins in `~/Library/Application Support/io.github.bobbyrc.beamos` and its log in `~/Library/Logs/io.github.bobbyrc.beamos`.

Tests: `python -m unittest test_starter` in this folder, with the packages of `web/requirements.txt`.
