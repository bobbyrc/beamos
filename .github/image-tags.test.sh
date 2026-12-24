#!/bin/sh
# Table test for image-tags.sh; runs under sh and bash.
set -u

dir=$(cd "$(dirname "$0")" && pwd)
nlref=$(printf 'refs/tags/v1.2.3\nx')
fails=0

check() { # expected output, or REFUSE; then the ref
  want=$1; ref=$2
  got=$(sh "$dir/image-tags.sh" "$ref" 2>/dev/null) && rc=0 || rc=$?
  if [ "$want" = REFUSE ]; then
    if [ "$rc" -eq 0 ] || [ -n "$got" ]; then
      echo "FAIL accepted: $ref (rc=$rc, out='$got')"; fails=$((fails + 1))
    fi
  elif [ "$rc" -ne 0 ] || [ "$got" != "$want" ]; then
    echo "FAIL $ref: want '$want', got rc=$rc out='$got'"; fails=$((fails + 1))
  fi
}

check edge refs/heads/main
check "1.2.3 latest" refs/tags/v1.2.3
check "1.0.0-rc.1" refs/tags/v1.0.0-rc.1
check "10.20.30 latest" refs/tags/v10.20.30
check REFUSE refs/heads/other
check REFUSE refs/pull/5/merge
check REFUSE refs/tags/v1.2
check REFUSE refs/tags/v1.2.3+build
check REFUSE refs/tags/1.2.3
check REFUSE refs/tags/v01.2.3
check REFUSE 'refs/tags/v1.2.3;id'
check REFUSE "$nlref"
check REFUSE ""

if [ "$fails" -ne 0 ]; then
  echo "$fails image-tags test(s) failed" >&2
  exit 1
fi
echo "image-tags tests passed"
