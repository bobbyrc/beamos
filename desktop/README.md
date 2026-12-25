# The Mac and Windows app

This folder makes the app that runs Beamos on one computer, without a server or containers. It is not released yet, and the Windows app has only run on GitHub's machines so far.

- `starter.py` runs the relay and the web program, and stops them with the window. `parent.cjs` makes the relay stop when the starter is gone.
- `windows.py` is what `starter.py` needs only on Windows.
- `app/` is the window and the menu bar or taskbar icon, made with [Tauri](https://tauri.app). It shows the web program's page in the system's web view. The page cannot call anything in the app.
- `build.sh WORK_FOLDER [VERSION]` builds the app with its own Node and Python: on a Mac for Apple silicon and macOS 13.5 or later, on Windows, in Git Bash, an installer for x64. It needs Node, npm and Rust.
- `check-app.sh` starts, closes, reopens and quits a built Mac app. `check-windows.cjs` also installs and uninstalls the Windows app. Both are for CI.

The relay opens web pages in a hidden Chromium. The app downloads it with Playwright when it starts for the first time, or after an update that needs another version: about 100 MB, and 210 MB on the disk. The page shows the progress.

The app keeps settings, plugins and that browser in `~/Library/Application Support/io.github.bobbyrc.beamos` and its log in `~/Library/Logs/io.github.bobbyrc.beamos`. On Windows both are in `%LOCALAPPDATA%\io.github.bobbyrc.beamos`. The installer there needs no administrator, and it is not signed.

## Updates

The Windows app does not update itself yet. On a Mac, the app asks GitHub for `latest.json` of the newest release one minute after it starts and then once a day, unless that is switched off in Settings. The request carries nothing about the user or the Mac. `app/src/update.rs` does the work with Tauri's updater: it downloads only after a click in the app's own dialog, and installs only an archive that is signed with the updater's key for exactly the version on offer. The dialog waits until the app's window can be seen, so it never comes up over a film in full screen.

The app updates itself only when `plugins.updater.pubkey` in `app/tauri.conf.json` holds the public key. It is still empty, and Settings then says that this build does not update itself.

To set it up, once, before the first release:

1. Make the key outside every repository, with a password: `npx tauri signer generate -w ~/.config/beamos/updater.key` in `app/`, after `npm ci`.
2. Keep the key file and the password in a password manager, and a second copy offline. Without them, installed apps can never be updated again: people would have to download the app by hand. Whoever has both can send an update to every installed app.
3. On GitHub, make the environment `release`, let only tags `v*` use it, and require your own approval. Add the secrets `TAURI_SIGNING_PRIVATE_KEY` (what is in the file) and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` to it.
4. Put what is in `updater.key.pub` into `plugins.updater.pubkey`, with a pull request. It is not a secret.

Only the release job of a tag gets the key. It signs the archive that the app job built, and stops when the app does not hold the matching public key.

Tests: `python -m unittest test_starter` in this folder, with the packages of `web/requirements.txt`.
