#!/bin/bash
# Builds the app: build.sh WORK_FOLDER [VERSION]. On a Mac it is for Apple silicon, and the app, its disk image and the archive for
# updates end up in WORK_FOLDER/out. On Windows, in Git Bash, it is for x64, and the installer ends up there.
# Needs Node, npm and Rust. Everything it downloads goes into WORK_FOLDER. It signs ad hoc only, without an identity, and on Windows not at all.
set -euo pipefail
mkdir -p "$1"
W=$(cd "$1" && pwd) R=$(cd "$(dirname "$0")/.." && pwd) VERSION=${2:-0.0.0}
C=$W/core
case $(uname) in
  Darwin) WINDOWS= SHA256="shasum -a 256" TAR=tar ;;
  *) WINDOWS=1 SHA256=sha256sum TAR=/c/Windows/System32/tar.exe ;; # Git's own tar cannot read a zip
esac

fetch() { # url, sha256, folder
  local file
  file=$W/$(basename "$1")
  [ -f "$file" ] || curl -sSfL "$1" -o "$file"
  echo "$2  $file" | $SHA256 -c - >/dev/null
  mkdir -p "$3"
  "$TAR" xf "$file" -C "$3" --strip-components 1
}

rm -rf "${W:?}/core" "${W:?}/node" "${W:?}/out"
mkdir -p "$C/web" "$C/desktop" "$C/screens" "$W/out"
if [ "$WINDOWS" ]; then
  fetch https://nodejs.org/dist/v24.24.0/node-v24.24.0-win-x64.zip \
    97cde0e6f2bfc44422cdb37ea507ca06f257b8bd70852ee532d44684e46561fc "$W/node"
  fetch https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16+20261215-x86_64-pc-windows-msvc-install_only_stripped.tar.gz \
    51ce1061f62891598a63d3adefd55d4e6381ac82f2d2dbc7fe352511789831da "$C/python"
  cp "$W/node/node.exe" "$C/node.exe"
  P=$C/python/python.exe LIB=$C/python/Lib
else
  fetch https://nodejs.org/dist/v24.24.0/node-v24.24.0-darwin-arm64.tar.gz \
    a729e07b7a04780eaf657544ab0a6d6c25a64a06f835cbc4caf50d9fe4126e14 "$W/node"
  fetch https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16+20261215-aarch64-apple-darwin-install_only_stripped.tar.gz \
    608715a9847420a9928bdf8d2fb8138b85fdd688880a5f957c25513160597255 "$C/python"
  cp "$W/node/bin/node" "$C/node"
  P=$C/python/bin/python3.12 LIB=$C/python/lib
fi
cp "$W/node/LICENSE" "$C/node-LICENSE"

# The same folders as in the repository, because starter.py finds the rest from its own place.
for file in "$R"/*.cjs; do
  case $file in *.test.cjs) ;; *) cp "$file" "$C/" ;; esac
done
cp "$R/package.json" "$R/package-lock.json" "$R/LICENSE" "$C/"
cp "$R"/screens/*.ts "$C/screens/"
cp -R "$R/web/beamos_web" "$C/web/"
find "$C/web" -name __pycache__ -prune -exec rm -r {} +
cp "$R/desktop/starter.py" "$R/desktop/parent.cjs" ${WINDOWS:+"$R/desktop/windows.py"} "$C/desktop/"
npm ci --omit=dev --no-audit --no-fund --prefix "$C"

"$P" -I -m pip install -q --disable-pip-version-check --no-compile --require-hashes -r "$R/web/requirements.txt"
# What the app never uses: Tk, pip, the headers and the other names of the interpreter.
if [ "$WINDOWS" ]; then
  (cd "$C/python" && rm -rf include libs tcl Scripts pythonw.exe DLLs/_tkinter.pyd DLLs/tcl* DLLs/tk* \
    Lib/idlelib Lib/tkinter Lib/turtledemo Lib/ensurepip Lib/site-packages/pip*)
else
  (cd "$C/python" && rm -rf include share lib/tcl* lib/libtcl* lib/tk* lib/itcl* lib/thread* lib/pkgconfig \
    lib/python3.12/idlelib lib/python3.12/tkinter lib/python3.12/turtledemo lib/python3.12/ensurepip \
    lib/python3.12/site-packages/pip* lib/python3.12/lib-dynload/_tkinter*
    find bin -mindepth 1 ! -name python3.12 -delete)
fi
# The app is never written to, so its Python files are compiled here; unchecked, because copying changes their dates.
"$P" -I -m compileall -q -f --invalidation-mode unchecked-hash "$LIB" "$C/web" "$C/desktop"

cd "$R/desktop/app"
npm ci --no-audit --no-fund
if [ "$WINDOWS" ]; then C=$(cygpath -m "$C"); fi # inside the JSON nothing turns it into a Windows path
# CI=true keeps the disk image step from opening the Finder to arrange icons.
CI=true CARGO_TARGET_DIR=$W/target npx tauri build --config \
  "{\"version\":\"$VERSION\",\"bundle\":{\"resources\":{\"$C/\":\"core/\"}}}" -- --locked
if [ "$WINDOWS" ]; then
  cp "$W"/target/release/bundle/nsis/*_"$VERSION"_x64-setup.exe "$W/out/"
else
  cp -R "$W/target/release/bundle/macos/Beamos.app" "$W"/target/release/bundle/dmg/*_"$VERSION"_*.dmg "$W/out/"
  COPYFILE_DISABLE=1 tar -czf "$W/out/Beamos.app.tar.gz" -C "$W/out" Beamos.app
fi
du -sh "$W"/out/*
