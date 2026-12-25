#!/usr/bin/env bash
# Usage: release.sh TAG DIR  Makes the GitHub release of a tag from the disk image in DIR. GH=echo only shows the command.
set -euo pipefail

tag=$1
cd "$2"
images=(*.dmg)
[ "${#images[@]}" = 1 ] && [ -f "${images[0]}" ] || { echo "release: want one disk image in $2" >&2; exit 1; }
shasum -a 256 "${images[0]}" > "${images[0]}.sha256"

notes=$(mktemp)
cat > "$notes" <<TEXT
## Mac app

For Macs with Apple silicon and macOS 13.5 or later. Open \`${images[0]}\` and drag Beamos to Applications.

Apple has not checked this app, so macOS refuses to open it the first time. Close that message, open System Settings > Privacy & Security, scroll down to the line about Beamos, and click Open Anyway.

## Server

Set \`BEAMOS_VERSION=${tag#v}\` as the README describes.
TEXT

flags=()
case $tag in *-*) flags+=(--prerelease) ;; esac
# gh uploads the files to a draft first, so nobody sees a release without them.
"${GH:-gh}" release create "$tag" --verify-tag --title "Beamos ${tag#v}" --notes-file "$notes" --generate-notes ${flags[@]+"${flags[@]}"} \
  "${images[0]}" "${images[0]}.sha256"
