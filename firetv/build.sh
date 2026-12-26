#!/bin/bash
# Builds the app with the SDK's own tools: firetv/build.sh OUT.apk
# Needs JAVA_HOME and ANDROID_HOME with platform 34 and build tools 35.0.1. The app is signed with a key made for this run,
# so it can be tested but not updated by another build: remove it from the TV before installing one.
set -euo pipefail
apk=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
cd "$(dirname "$0")"
tools=$ANDROID_HOME/build-tools/35.0.1 jar=$ANDROID_HOME/platforms/android-34/android.jar
export PATH=$JAVA_HOME/bin:$PATH
out=$(mktemp -d)
trap 'rm -r "${out:?}"' EXIT
mkdir "$out/classes"
"$tools/aapt2" compile --dir res -o "$out/res.zip"
"$tools/aapt2" link -I "$jar" --manifest AndroidManifest.xml -o "$out/a.apk" "$out/res.zip"
javac -Xlint:all,-serial,-deprecation -Werror --release 11 -encoding UTF-8 -cp "$jar" -d "$out/classes" src/io/github/bobbyrc/beamos/tv/*.java
find "$out/classes" -name '*.class' -print0 | xargs -0 "$tools/d8" --release --min-api 28 --lib "$jar" --output "$out"
(cd "$out" && zip -q a.apk classes.dex)
"$tools/zipalign" -f 4 "$out/a.apk" "$out/b.apk"
keytool -genkeypair -keystore "$out/key" -storepass for-this-run -alias test -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Beamos test build" 2>/dev/null
"$tools/apksigner" sign --ks "$out/key" --ks-pass pass:for-this-run --v4-signing-enabled false --out "$apk" "$out/b.apk"
"$tools/apksigner" verify "$apk"
"$tools/aapt2" dump permissions "$apk"
