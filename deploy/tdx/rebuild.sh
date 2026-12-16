#!/usr/bin/env bash
# Rebuild the sealed gateway images from a commit and print their digests.
#
#     deploy/tdx/rebuild.sh [--commit REF] [--out DIR] [--core-src P] [--subnet-src P]
#                           [--v5-pool FILE] [--staged DIR]
#                           [--only gateway|tls] [--push TAG] [--check-compose]
#     (--core-src none: a rehearsal without fugal-core; --seed-head DIR|none: see stage.sh)
#
# What a reader runs to check a release: the digests printed must equal the ones
# deploy/tdx/docker-compose.yaml names at that release's tag (--check-compose compares them
# and exits 1 on a difference). Nothing here talks to GCP.
#
# Needs: git, python3, docker with buildx. It builds with the BuildKit version pinned in
# pins.json, in its own builder ("fugal-repro"), so the result does not depend on the
# local Docker's BuildKit. Default output: OCI tarballs in DIR (no registry involved).
# --push TAG pushes to the image names in pins.json instead (CI, at a release).
#
# Same inputs, same digest: the context is `git archive` of pinned commits (stage.sh),
# SOURCE_DATE_EPOCH is the commit time, timestamps are rewritten to it, and no provenance
# or SBOM is attached to the image itself.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../.." && pwd)
commit=HEAD out="" only="" push="" check_compose=0 stage_args=() staged_dir=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --commit) commit=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    --core-src|--subnet-src|--v5-pool|--seed-head) stage_args+=("$1" "$2"); shift 2 ;;
    # A tree stage.sh made earlier (DIR/ctx + DIR/staged.env), e.g. on another machine:
    # builds exactly those bytes, stages nothing. Used for Cloud Build (no git there).
    --staged) staged_dir=$2; shift 2 ;;
    --only) only=$2; shift 2 ;;
    --push) push=$2; shift 2 ;;
    --check-compose) check_compose=1; shift ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "rebuild.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done
# Keep the work on a Linux filesystem: a Windows-mounted drive (WSL /mnt/*) loses file modes.
: "${out:=$(mktemp -d "${TMPDIR:-/tmp}/fugal-tdx-build.XXXXXX")}"
mkdir -p "$out"

if [[ -n "$staged_dir" ]]; then
  staged=$(sed "s#^ctx=.*#ctx=$(cd "$staged_dir" && pwd)/ctx#" "$staged_dir/staged.env")
else
  staged=$("$here/stage.sh" --out "$out" --commit "$commit" "${stage_args[@]}")
fi
full=$(sed -n 's/^commit=//p' <<<"$staged")
epoch=$(sed -n 's/^source_date_epoch=//p' <<<"$staged")
ctx=$(sed -n 's/^ctx=//p' <<<"$staged")
if [[ ( -e "$ctx/core/NO_CORE" || -e "$ctx/data/NO_SEED_HEAD" ) && -n "$push" ]]; then
  echo "rebuild.sh: refusing to push a rehearsal or no-head build" >&2
  exit 1
fi
pin() { python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
  "$ctx/gateway/deploy/tdx/pins.json" "$1"; }
buildkit=$(pin buildkit)

builder=fugal-repro
if ! docker buildx inspect "$builder" >/dev/null 2>&1; then
  docker buildx create --name "$builder" --driver docker-container \
    --driver-opt "image=$buildkit" >/dev/null
fi
running=$(docker buildx inspect "$builder" --bootstrap | sed -n 's/^ *BuildKit version: *//p' | head -1)
want=$(sed -E 's/^.*:(v[0-9.]+)@.*$/\1/' <<<"$buildkit")
if [[ "$running" != "$want" ]]; then
  echo "rebuild.sh: builder $builder runs BuildKit '$running', pins.json wants $want;" \
       "remove it (docker buildx rm $builder) and run again" >&2
  exit 1
fi

build() {  # name dockerfile image
  local name=$1 file=$2 image=$3 output
  if [[ -n "$push" ]]; then
    output="type=image,name=$image:$push,push=true,oci-mediatypes=true,rewrite-timestamp=true"
  else
    output="type=oci,dest=$out/$name.oci.tar,oci-mediatypes=true,rewrite-timestamp=true"
  fi
  docker buildx build --builder "$builder" --platform linux/amd64 \
    --provenance=false --sbom=false --pull --no-cache \
    --build-arg "SOURCE_DATE_EPOCH=$epoch" --build-arg "GIT_COMMIT=$full" \
    --file "$ctx/gateway/deploy/tdx/$file" \
    --metadata-file "$out/$name.meta.json" \
    --output "$output" "$ctx" >&2
  python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["containerimage.digest"])' \
    "$out/$name.meta.json"
}

declare -A digest
[[ -z "$only" || "$only" == gateway ]] && digest[gateway]=$(build gateway Dockerfile "$(pin image)")
[[ -z "$only" || "$only" == tls ]] && digest[tls]=$(build tls Dockerfile.tls "$(pin tls_image)")

if [[ -e "$ctx/core/NO_CORE" ]]; then
  echo "mode=rehearsal (no fugal-core: these digests are NOT a release's)"
elif [[ -e "$ctx/data/NO_SEED_HEAD" ]]; then
  echo "mode=no-head (the gateway digest is NOT a release's: /app/data holds a marker, not the head)"
else
  echo "mode=release"
fi
echo "commit=$full"
echo "source_date_epoch=$epoch"
for name in "${!digest[@]}"; do echo "$name=${digest[$name]}"; done | sort

if [[ $check_compose == 1 ]]; then
  # The compose of the checkout (the release tag), not of --commit: a compose can only name
  # an image digest once the image exists, so the release commit is always a later commit
  # than the image's (the image's commit is FUGAL_ATTEST_COMMIT in that compose).
  compose=$(git -C "$repo" show "HEAD:deploy/tdx/docker-compose.yaml")
  status=0
  for name in "${!digest[@]}"; do
    image=$( [[ $name == gateway ]] && pin image || pin tls_image )
    if grep -q "image: $image@${digest[$name]}" <<<"$compose"; then
      echo "compose names the same $name image: ok"
    else
      echo "compose does NOT name $image@${digest[$name]}" >&2
      status=1
    fi
  done
  exit $status
fi
