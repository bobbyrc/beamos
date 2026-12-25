#!/bin/bash
# Builds the macOS app for Apple silicon: build.sh WORK_FOLDER [VERSION]. The app, its disk image and the archive for updates end up in WORK_FOLDER/out.
# Needs Node, npm and Rust. Everything it downloads goes into WORK_FOLDER. It signs ad hoc only, without an identity.
set -euo pipefail
mkdir -p "$1"
W=$(cd "$1" && pwd) R=$(cd "$(dirname "$0")/.." && pwd) VERSION=${2:-0.0.0}
C=$W/core

fetch() { # url, sha256, folder
  local file
  file=$W/$(basename "$1")
  [ -f "$file" ] || curl -sSfL "$1" -o "$file"
  echo "$2  $file" | shasum -a 256 -c - >/dev/null
  mkdir -p "$3"
  tar xzf "$file" -C "$3" --strip-components 1
}

rm -rf "${W:?}/core" "${W:?}/node" "${W:?}/out"
mkdir -p "$C/web" "$C/desktop" "$C/screens" "$W/out"
fetch https://nodejs.org/dist/v24.24.0/node-v24.24.0-darwin-arm64.tar.gz \
  a729e07b7a04780eaf657544ab0a6d6c25a64a06f835cbc4caf50d9fe4126e14 "$W/node"
fetch https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16+20261215-aarch64-apple-darwin-install_only_stripped.tar.gz \
  608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255 "$C/python"
cp "$W/node/bin/node" "$C/node"
cp "$W/node/LICENSE" "$C/node-LICENSE"

# The same folders as in the repository, because starter.py finds the rest from its own place.
for file in "$R"/*.cjs; do
  case $file in *.test.cjs) ;; *) cp "$file" "$C/" ;; esac
done
cp "$R/package.json" "$R/package-lock.json" "$R/LICENSE" "$C/"
cp "$R"/screens/*.ts "$C/screens/"
rsync -a --exclude __pycache__ "$R/web/beamos_web" "$C/web/"
cp "$R/desktop/starter.py" "$R/desktop/parent.cjs" "$C/desktop/"
npm ci --omit=dev --no-audit --no-fund --prefix "$C"

P=$C/python/bin/python3.12
"$P" -I -m pip install -q --disable-pip-version-check --no-compile --require-hashes -r "$R/web/requirements.txt"
# What the app never uses: Tk, pip, the headers and the other names of the interpreter.
(cd "$C/python" && rm -rf include share lib/tcl* lib/libtcl* lib/tk* lib/itcl* lib/thread* lib/pkgconfig \
  lib/python3.12/idlelib lib/python3.12/tkinter lib/python3.12/turtledemo lib/python3.12/ensurepip \
  lib/python3.12/site-packages/pip* lib/python3.12/lib-dynload/_tkinter*
  find bin -mindepth 1 ! -name python3.12 -delete)
# The app is never written to, so its Python files are compiled here; unchecked, because copying changes their dates.
"$P" -I -m compileall -q -f --invalidation-mode unchecked-hash "$C/python/lib" "$C/web" "$C/desktop"

cd "$R/desktop/app"
npm ci --no-audit --no-fund
# CI=true keeps the disk image step from opening the Finder to arrange icons.
CI=true CARGO_TARGET_DIR=$W/target npx tauri build --config \
  "{\"version\":\"$VERSION\",\"bundle\":{\"resources\":{\"$C/\":\"core/\"}}}" -- --locked
cp -R "$W/target/release/bundle/macos/Beamos.app" "$W"/target/release/bundle/dmg/*_"$VERSION"_*.dmg "$W/out/"
COPYFILE_DISABLE=1 tar -czf "$W/out/Beamos.app.tar.gz" -C "$W/out" Beamos.app
du -sh "$W"/out/*
