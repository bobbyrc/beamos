#!/usr/bin/env bash
# Usage: publish.sh DEST TAG...  Run in a directory holding images-<arch>/<image>.tar.
set -euo pipefail

dest=$1; shift
[ $# -ge 1 ] || { echo "usage: publish.sh DEST TAG..." >&2; exit 2; }
images=(beamos beamos-web)
arches=(amd64 arm64)

for image in "${images[@]}"; do
  podman manifest create "$image"
  for arch in "${arches[@]}"; do
    podman manifest add "$image" "docker-archive:images-$arch/$image.tar"
  done
  platforms=$(podman manifest inspect "$image" \
    | jq -r '.manifests[] | "\(.platform.os)/\(.platform.architecture)"' | sort -u | paste -sd' ' -)
  if [ "$platforms" != "linux/amd64 linux/arm64" ]; then
    echo "publish: $image has platforms '$platforms', want 'linux/amd64 linux/arm64'" >&2
    exit 1
  fi
done

# Each tag is finished for both images before the next tag starts.
for tag in "$@"; do
  for image in "${images[@]}"; do
    podman manifest push --all "$image" "$dest/$image:$tag"
  done
done
