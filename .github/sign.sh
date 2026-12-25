#!/bin/bash
# Usage: sign.sh DIR  Signs the Mac app in DIR with a Developer ID, has Apple check it (notarization) and attaches Apple's tickets.
# DIR holds the disk image and the archive for updates that build.sh made; both are replaced. Afterwards release.sh signs the archive for the updater.
# Needs the secrets named below. REHEARSE=1 leaves Apple out and takes a throwaway certificate.
set -euo pipefail

fail() { echo "sign: $*" >&2; exit 1; }
# It changes the list of keychains of the user who runs it.
[ "${GITHUB_ACTIONS:-}" = true ] || fail "only for a GitHub machine"
needed=(APPLE_CERTIFICATE APPLE_CERTIFICATE_PASSWORD)
[ -n "${REHEARSE:-}" ] || needed+=(APPLE_API_KEY APPLE_API_KEY_ID APPLE_API_ISSUER)
missing=()
for name in "${needed[@]}"; do [ -n "${!name:-}" ] || missing+=("$name"); done
[ ${#missing[@]} = 0 ] || fail "no release without Apple signing. Missing in the GitHub environment 'release': ${missing[*]}. See desktop/README.md."

cd "$1"
images=(*.dmg)
[ "${#images[@]}" = 1 ] && [ -f "${images[0]}" ] || fail "want one disk image in $1"
image=$PWD/${images[0]} archive=$PWD/${images[0]%.dmg}.app.tar.gz
[ -f "$archive" ] || fail "$archive is missing"

T=$(mktemp -d)
keychain=$T/signing.keychain-db
trap 'security delete-keychain "$keychain" 2>/dev/null || true; rm -rf "${T:?}"' EXIT
base64 -D <<< "$APPLE_CERTIFICATE" > "$T/certificate.p12" || fail "APPLE_CERTIFICATE is not base64"
password=$(uuidgen)
security create-keychain -p "$password" "$keychain"
security set-keychain-settings "$keychain" # never locks by itself
security unlock-keychain -p "$password" "$keychain"
security import "$T/certificate.p12" -f pkcs12 -k "$keychain" -P "$APPLE_CERTIFICATE_PASSWORD" -T /usr/bin/codesign > /dev/null
security set-key-partition-list -S apple-tool:,apple: -s -k "$password" "$keychain" > /dev/null # or codesign asks on the screen
security list-keychains -d user -s "$keychain" login.keychain-db
identity=$(security find-identity -p codesigning "$keychain" | sed -n 's/.* \([0-9A-F]\{40\}\) "Developer ID Application: .*/\1/p' | head -n 1)
[ -n "$identity" ] || fail "APPLE_CERTIFICATE holds no Developer ID Application certificate with its private key"

timestamp=--timestamp
[ -z "${REHEARSE:-}" ] || timestamp=--timestamp=none
sign() { codesign --force --sign "$identity" --options runtime "$timestamp" "$@"; }
entitlement() { # name, file
  plutil -create xml1 "$2"
  plutil -insert "com\.apple\.security\.cs\.$1" -bool true "$2"
}

mkdir "$T/image"
tar xzf "$archive" -C "$T/image"
app=$T/image/Beamos.app core=$app/Contents/Resources/core
files=()
while IFS= read -r -d '' file; do
  case $(file -b --mime-type "$file") in *mach-binary*) files+=("$file") ;; esac
done < <(find "$core" -type f -print0)
echo "signing ${#files[@]} program files and the app"
sign "${files[@]}"
entitlement allow-jit "$T/node.plist" # V8 writes machine code while it runs
sign --entitlements "$T/node.plist" "$core/node"
if [ -n "${REHEARSE:-}" ]; then
  # Python may load only libraries of its own Apple team, and a throwaway certificate has no team.
  entitlement disable-library-validation "$T/python.plist"
  sign --entitlements "$T/python.plist" "$core/python/bin/python3.12"
fi
sign "$app"
codesign --verify --deep --strict "$app"

[ -n "${REHEARSE:-}" ] || printf '%s\n' "$APPLE_API_KEY" > "$T/key.p8"
notarize() { # what to send, what gets the ticket
  [ -z "${REHEARSE:-}" ] || return 0
  local key=(--key "$T/key.p8" --key-id "$APPLE_API_KEY_ID" --issuer "$APPLE_API_ISSUER") answer status
  answer=$(xcrun notarytool submit "$1" "${key[@]}" --wait --timeout 30m --output-format json) ||
    fail "Apple did not finish checking ${1##*/}. Run this job again later. $answer"
  status=$(plutil -extract status raw - <<< "$answer")
  if [ "$status" != Accepted ]; then
    xcrun notarytool log "$(plutil -extract id raw - <<< "$answer")" "${key[@]}" >&2 || true
    fail "Apple refused ${1##*/}: $status"
  fi
  xcrun stapler staple "$2"
}

ditto -c -k --keepParent "$app" "$T/Beamos.zip"
notarize "$T/Beamos.zip" "$app"
COPYFILE_DISABLE=1 tar -czf "$archive" -C "$T/image" Beamos.app
ln -s /Applications "$T/image/Applications"
hdiutil create -quiet -ov -volname Beamos -srcfolder "$T/image" -fs HFS+ -format UDZO -imagekey zlib-level=9 "$image"
codesign --sign "$identity" "$timestamp" "$image"
notarize "$image" "$image"
if [ -z "${REHEARSE:-}" ]; then
  spctl --assess --type execute --verbose=2 "$app"
  spctl --assess --type open --context context:primary-signature --verbose=2 "$image"
fi
