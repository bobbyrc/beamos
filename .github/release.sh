#!/usr/bin/env bash
# Usage: release.sh TAG DIR  Makes the GitHub release of a tag from the disk image and the archive for updates in DIR.
# Signs the archive with the key in TAURI_SIGNING_PRIVATE_KEY (its password in TAURI_SIGNING_PRIVATE_KEY_PASSWORD) and needs
# desktop/app/node_modules for that. GH=echo only shows the command; PUBKEY then stands in for the public key of the app.
set -euo pipefail

tag=$1
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$2"
images=(*.dmg)
[ "${#images[@]}" = 1 ] && [ -f "${images[0]}" ] || { echo "release: want one disk image in $2" >&2; exit 1; }
archive=${images[0]%.dmg}.app.tar.gz
[ -f "$archive" ] || { echo "release: $archive is missing" >&2; exit 1; }
[ -n "${TAURI_SIGNING_PRIVATE_KEY:-}" ] || { echo "release: no key to sign the update with" >&2; exit 1; }
shasum -a 256 "${images[0]}" > "${images[0]}.sha256"

notes=$(mktemp)
cat > "$notes" <<TEXT
## Mac app

For Macs with Apple silicon and macOS 13.5 or later. Open \`${images[0]}\` and drag Beamos to Applications.

Apple has not checked this app, so macOS refuses to open it the first time. Close that message, open System Settings > Privacy & Security, scroll down to the line about Beamos, and click Open Anyway.

## Server

Set \`BEAMOS_VERSION=${tag#v}\` as the README describes.
TEXT

# The names of the merged pull requests, as plain text: the app shows them before it installs.
changes=$("${GH:-gh}" api "repos/$GITHUB_REPOSITORY/releases/generate-notes" -f "tag_name=$tag" --jq .body |
  sed -n 's/^\* \(.*\) by @[^ ]* in http.*/- \1/p')
(cd "$root/desktop/app" && npx --no-install tauri signer sign --app-version "${tag#v}" "$OLDPWD/$archive" > /dev/null)
PUBKEY=${PUBKEY:-} python3 -I - "$root/desktop/app/tauri.conf.json" "$archive" "$tag" "$changes" <<'PY'
import base64, json, os, sys
conf, archive, tag, changes = sys.argv[1:]
public = os.environ["PUBKEY"] or json.load(open(conf))["plugins"]["updater"]["pubkey"]
signature = open(archive + ".sig").read()
key_id = lambda text: base64.b64decode(base64.b64decode(text).splitlines()[1])[2:10]
if not public or key_id(public) != key_id(signature):
    sys.exit("release: the app does not have the public key of this signature, so it could never update")
url = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/download/{tag}/{archive}"
json.dump({"version": tag[1:], "notes": changes, "platforms": {"darwin-aarch64": {"signature": signature, "url": url}}}, open("latest.json", "w"))
PY

flags=()
case $tag in *-*) flags+=(--prerelease) ;; esac
# gh uploads the files to a draft first, so nobody sees a release without them.
"${GH:-gh}" release create "$tag" --verify-tag --title "Beamos ${tag#v}" --notes-file "$notes" --generate-notes ${flags[@]+"${flags[@]}"} \
  "${images[0]}" "${images[0]}.sha256" "$archive" latest.json
