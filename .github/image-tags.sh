#!/bin/sh
# Prints the image tags for a git ref, or refuses it (stderr, exit 1, no stdout).
set -eu

ref=${1-}
nl='
'
fail() { echo "image-tags: refused ref: $ref" >&2; exit 1; }

case $ref in
  refs/heads/main) echo edge; exit 0 ;;
esac

# grep works line by line, so a newline inside the ref would let one line pass alone.
case $ref in *"$nl"*) fail ;; esac
case $ref in refs/tags/v*) ;; *) fail ;; esac

v=${ref#refs/tags/v}
core='(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
if printf '%s\n' "$v" | LC_ALL=C grep -Eqx "$core"; then
  echo "$v latest"
elif printf '%s\n' "$v" | LC_ALL=C grep -Eqx "$core-[0-9A-Za-z][0-9A-Za-z.-]*"; then
  echo "$v"
else
  fail
fi
