# The Mac and Windows app

This folder makes the app that runs Beamos on one computer, without a server or containers. It is not released yet, and the Windows app has only run on GitHub's machines so far.

- `starter.py` runs the relay and the web program, and stops them with the window. `parent.cjs` makes the relay stop when the starter is gone.
- `windows.py` is what `starter.py` needs only on Windows.
- `app/` is the window and the menu bar or taskbar icon, made with [Tauri](https://tauri.app). It shows the web program's page in the system's web view. The page cannot call anything in the app.
- `build.sh WORK_FOLDER [VERSION]` builds the app with its own Node and Python: on a Mac for Apple silicon and macOS 13.5 or later, on Windows, in Git Bash, an installer for x64. It needs Node, npm and Rust.
- `check-app.sh` starts, closes, reopens and quits a built Mac app. `check-windows.cjs` also installs and uninstalls the Windows app. Both are for CI.

The relay opens web pages in a hidden Chromium, the complete one. The app downloads it with Playwright when it starts for the first time, or after an update that needs another version: about 200 MB, and 400 MB on the disk of a Mac. The page shows the progress. Earlier versions of the app used the smaller headless shell. The app removes it once the complete Chromium is there and nothing plays.

Some pages need Firefox. The app downloads Playwright's Firefox when a page first needs it: about 115 MB on a Mac and 135 MB on Windows, and 305 MB on the disk of a Mac. The relay asks for it with the empty file `wanted-firefox` in the browser folder. The file stays, so an update of the app that needs another version of Firefox downloads that at its start.

The app keeps settings, plugins and that browser in `~/Library/Application Support/io.github.bobbyrc.beamos` and its log in `~/Library/Logs/io.github.bobbyrc.beamos`. On Windows both are in `%LOCALAPPDATA%\io.github.bobbyrc.beamos`. The installer there needs no administrator, and it is not signed.

## Updates

The Windows app does not update itself yet. On a Mac, the app asks GitHub for `latest.json` of the newest release one minute after it starts and then once a day, unless that is switched off in Settings. The request carries nothing about the user or the Mac. `app/src/update.rs` does the work with Tauri's updater: it downloads only after a click in the app's own dialog, and installs only an archive that is signed with the updater's key for exactly the version on offer. The dialog waits until the app's window can be seen, so it never comes up over a film in full screen.

The app updates itself only when `plugins.updater.pubkey` in `app/tauri.conf.json` holds the public key. It is still empty, and Settings then says that this build does not update itself.

To set it up, once, before the first release:

1. Make the key outside every repository, with a password: `npx tauri signer generate -w ~/.config/beamos/updater.key` in `app/`, after `npm ci`.
2. Keep the key file and the password in a password manager, and a second copy offline. Without them, installed apps can never be updated again: people would have to download the app by hand. Whoever has both can send an update to every installed app.
3. On GitHub, make the environment `release`, let only tags `v*` use it, and require your own approval. Add the secrets `TAURI_SIGNING_PRIVATE_KEY` (what is in the file) and `TAURI_SIGNING_PRIVATE_KEY_PASSWORD` to it.
4. Put what is in `updater.key.pub` into `plugins.updater.pubkey`, with a pull request. It is not a secret.

Only the release job of a tag gets the key. It signs the archive after Apple's signing below, and stops when the app does not hold the matching public key.

## Signing for macOS

Without Apple's signing, macOS refuses to open a downloaded app until the user allows it in System Settings. Builds of pull requests and of main stay like that: they are signed ad hoc, which names nobody.

The signed build is made only in the release job in `.github/workflows/ci.yml`, which runs for a tag `v*` and in the environment `release`. `.github/sign.sh` takes the app that the app job built and signs every program file in it with the hardened runtime. The only entitlement is the one Node needs to run JavaScript fast (`allow-jit`). Then Apple checks the app (notarization), and its tickets are attached to the app and the disk image, so that a Mac without a connection can open them too. The updater's signature comes last, over the finished archive. Without the secrets the job stops and names the missing ones, and nothing is released. Pull requests run the same script with a throwaway certificate and without Apple.

To set it up, once:

1. Join the [Apple Developer Program](https://developer.apple.com/programs/enroll/) (99 USD a year). As an individual you must give your legal name.
2. Make a certificate of the kind **Developer ID Application**, not Developer ID Installer or Apple Distribution: in Keychain Access, Certificate Assistant > Request a Certificate From a Certificate Authority, saved to disk; then upload that file at [Certificates](https://developer.apple.com/account/resources/certificates/list), and open the certificate you get back.
3. In Keychain Access, under My Certificates, export that certificate with its private key as a `.p12` file with a password. Keep both in a password manager.
4. Make a key for the notarization: in [App Store Connect](https://appstoreconnect.apple.com/access/integrations/api), Users and Access > Integrations > App Store Connect API > **Team Keys**, with the access **Developer**. An individual key does not work here. The `.p8` file can be downloaded only once.
5. Add these secrets to the environment `release` on GitHub, not to the repository. The commands read the files, so nothing secret is typed or shown; the others ask for the value.

| Secret | What it is | Command |
| --- | --- | --- |
| `APPLE_CERTIFICATE` | the `.p12` file in base64 | `base64 -i cert.p12 \| gh secret set APPLE_CERTIFICATE --env release` |
| `APPLE_CERTIFICATE_PASSWORD` | its password | `gh secret set APPLE_CERTIFICATE_PASSWORD --env release` |
| `APPLE_API_KEY` | the text of the `.p8` file | `gh secret set APPLE_API_KEY --env release < AuthKey.p8` |
| `APPLE_API_KEY_ID` | the Key ID next to the key | `gh secret set APPLE_API_KEY_ID --env release` |
| `APPLE_API_ISSUER` | the Issuer ID above the list of keys | `gh secret set APPLE_API_ISSUER --env release` |

What becomes public: the certificate holds the name of the account and its Team ID, as in `Developer ID Application: Legal Name (TEAMID)`. For an individual that is the legal name. Everybody who has the app can read it, for example with `codesign -dvv Beamos.app`, and macOS may show it, for example under Login Items. The certificate holds no email or postal address. Only an account of a registered organization shows another name.

A certificate that has expired signs no new releases, but the apps it signed still open. If the `.p12` file and its password get into other hands, revoke the certificate: installed apps that it signed then stop opening.

Tests: `python -m unittest test_starter` in this folder, with the packages of `web/requirements.txt`.
