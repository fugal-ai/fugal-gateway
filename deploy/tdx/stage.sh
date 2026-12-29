#!/usr/bin/env bash
# Stage the build context of the sealed gateway image from three pinned commits.
#
#     deploy/tdx/stage.sh --out DIR [--commit REF] [--core-src PATH|URL] [--subnet-src PATH|URL]
#                         [--v5-pool FILE] [--seed-head DIR]
#
# Writes DIR/ctx/{gateway,core,subnet,data} (see deploy/tdx/Dockerfile) from `git archive`, never
# from a working tree, so line endings, untracked files and local edits cannot reach the
# image. Prints three lines a build needs:
#     commit=<full sha of the gateway commit>
#     source_date_epoch=<its committer time, unix seconds>
#     ctx=<DIR/ctx>
#
# --core-src / --subnet-src: a local clone that contains the pinned commit, or a git URL to
# fetch it from (default: the repo URLs in pins.json; both repositories are public).
# Every pinned commit is checked: the staged tree is that commit or the script stops.
#
# --core-src none: a REHEARSAL context without fugal-core (core/ holds one marker file). It
# exercises everything else (backbones, torch, the venv, the gateway, the subnet files) so
# CI can show two builds agree without a fugal-core credential. Its digest is not a
# release's and the image has no router.
#
# --v5-pool FILE: when pins.json names a `v5_pool` (the follower's protocol-5 pool file,
# which is not in git), the file to put in data/; its sha256 must equal the pin or the
# script stops. --seed-head DIR: when pins.json names a `seed_head`, the directory holding
# those files (pointer, head, landing record, menu); each is checked against its sha256 and
# copied to data/<seed_head.dir>/. Default: deploy/pinned-head/ at the commit, when it is
# there. --seed-head none stages a marker instead (only the image's /app/data layer then
# differs from a release's). Without these pins, data/ stays empty. Also writes DIR/staged.env (the three
# lines above) so a build can run later from the staged tree alone (rebuild.sh --staged).
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(cd "$here/../.." && pwd)
out="" commit="HEAD" core_src="" subnet_src="" v5_pool="" seed_head=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) out=$2; shift 2 ;;
    --commit) commit=$2; shift 2 ;;
    --core-src) core_src=$2; shift 2 ;;
    --subnet-src) subnet_src=$2; shift 2 ;;
    --v5-pool) v5_pool=$2; shift 2 ;;
    --seed-head) seed_head=$2; shift 2 ;;
    -h|--help) sed -n '2,28p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "stage.sh: unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$out" ]] || { echo "stage.sh: --out is required" >&2; exit 2; }

# No line-ending or attribute conversion, whatever the user's git config says.
g() { git -c core.autocrlf=false -c core.eol=lf -c core.safecrlf=false "$@"; }

full=$(g -C "$repo" rev-parse --verify "$commit^{commit}")
epoch=$(g -C "$repo" log -1 --format=%ct "$full")
pins_json=$(g -C "$repo" show "$full:deploy/tdx/pins.json")
pin() { python3 -I -c 'import json,sys; d=json.loads(sys.argv[1])
for k in sys.argv[2].split("."): d=d[k]
print(" ".join(d) if isinstance(d,list) else d)' "$pins_json" "$1"; }

core_commit=$(pin fugal_core.commit)
core_paths=$(pin fugal_core.paths)
subnet_commit=$(pin fugal_subnet.commit)
: "${core_src:=$(pin fugal_core.repo)}"
: "${subnet_src:=$(pin fugal_subnet.repo)}"

mkdir -p "$out"
ctx="$out/ctx"
rm -rf "$ctx" "$out/src"
mkdir -p "$ctx/gateway" "$ctx/core" "$ctx/subnet" "$ctx/data" "$out/src"

# A git dir holding $2 (a commit) from $1 (a local clone or a URL).
obtain() {
  local src=$1 want=$2 name=$3 dir
  if [[ -d "$src" ]] && g -C "$src" cat-file -e "$want^{commit}" 2>/dev/null; then
    echo "$src"; return
  fi
  dir="$out/src/$name"
  g init -q "$dir"
  g -C "$dir" fetch -q --depth 1 "$src" "$want"
  echo "$dir"
}

# This repository: only what the Dockerfile reads.
g -C "$repo" archive --format=tar "$full" fugal_gateway NOTICE deploy/tdx \
  deploy/catalog.production.json deploy/suppliers.production.json \
  deploy/saygm-attestation.production.json deploy/relay-upstreams.image2.json deploy/relay-upstreams.image3.json deploy/relay-upstreams.image4.json \
  deploy/miner-model-ids.production.json deploy/miner-terms.production.md \
  deploy/miners/deny.txt deploy/router-floor/launch-holdout-floor-v1.jsonl \
  deploy/router-remote/router-ca.pem \
  | tar -x -C "$ctx/gateway"

if [[ "$core_src" == none ]]; then
  echo "REHEARSAL: no fugal-core in this context (not a release build)" >&2
  printf 'rehearsal build: fugal-core %s was not staged\n' "$core_commit" >"$ctx/core/NO_CORE"
else
  core_dir=$(obtain "$core_src" "$core_commit" core)
  [[ $(g -C "$core_dir" rev-parse "$core_commit^{commit}") == "$core_commit" ]] \
    || { echo "stage.sh: fugal-core $core_commit not found" >&2; exit 1; }
  # shellcheck disable=SC2086  # the paths are words from pins.json
  g -C "$core_dir" archive --format=tar "$core_commit" $core_paths | tar -x -C "$ctx/core"
fi

subnet_dir=$(obtain "$subnet_src" "$subnet_commit" subnet)
[[ $(g -C "$subnet_dir" rev-parse "$subnet_commit^{commit}") == "$subnet_commit" ]] \
  || { echo "stage.sh: fugal-subnet $subnet_commit not found" >&2; exit 1; }
mapfile -t subnet_files < <(grep -v '^#' "$ctx/gateway/deploy/tdx/subnet-files.txt" | sed '/^$/d')
g -C "$subnet_dir" archive --format=tar "$subnet_commit" -- "${subnet_files[@]}" | tar -x -C "$ctx/subnet"

# The follower's v5 pool file, only when pins.json names one (checked byte for byte).
pool_sha=$(python3 -I -c 'import json,sys; print((json.loads(sys.argv[1]).get("v5_pool") or {}).get("sha256",""))' "$pins_json")
if [[ -n "$pool_sha" ]]; then
  pool_name=$(pin v5_pool.file)
  [[ "$pool_name" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "stage.sh: bad v5_pool.file" >&2; exit 1; }
  if [[ -z "$v5_pool" && "$core_src" == none ]]; then
    # A rehearsal (no fugal-core, so no follower) on a machine without the private pool
    # file (CI): a marker instead, so the rest of the image still builds and is compared.
    printf 'rehearsal build: v5 pool %s was not staged\n' "$pool_sha" >"$ctx/data/NO_V5_POOL"
  else
  [[ -n "$v5_pool" && -f "$v5_pool" ]] \
    || { echo "stage.sh: pins.json names a v5 pool file; pass it with --v5-pool" >&2; exit 1; }
  got=$(sha256sum "$v5_pool" | cut -d' ' -f1)
  [[ "$got" == "$pool_sha" ]] \
    || { echo "stage.sh: --v5-pool sha256 $got is not the pinned $pool_sha" >&2; exit 1; }
  cp "$v5_pool" "$ctx/data/$pool_name"
  fi
elif [[ -n "$v5_pool" ]]; then
  echo "stage.sh: --v5-pool given but pins.json names no v5_pool" >&2; exit 1
fi

# The seed head, only when pins.json names one (every file checked byte for byte). Since
# 2026.12.17b the pinned head is published in this repository (deploy/pinned-head/): with no
# --seed-head, it is taken from the commit itself (git archive, like everything else).
if [[ -z "$seed_head" ]] && g -C "$repo" cat-file -e "$full:deploy/pinned-head" 2>/dev/null; then
  mkdir -p "$out/src/seed"
  g -C "$repo" archive --format=tar "$full" deploy/pinned-head | tar -x -C "$out/src/seed"
  seed_head="$out/src/seed/deploy/pinned-head"
fi
seed_list=$(python3 -I -c 'import json,sys; s=json.loads(sys.argv[1]).get("seed_head") or {}
[print(s["dir"], n, h) for n, h in s.get("files", {}).items()]' "$pins_json")
if [[ -n "$seed_list" && ( "$seed_head" == none || ( -z "$seed_head" && "$core_src" == none ) ) ]]; then
  # --seed-head none (or a rehearsal of a commit without deploy/pinned-head): a marker
  # instead, so only the image's data layer (/app/data, the head and nothing else) differs.
  printf 'build without the seed head: data/%s was not staged\n' "$(pin seed_head.dir)" >"$ctx/data/NO_SEED_HEAD"
elif [[ -n "$seed_list" ]]; then
  [[ -n "$seed_head" && -d "$seed_head" ]] \
    || { echo "stage.sh: pins.json names a seed head; pass its directory with --seed-head" >&2; exit 1; }
  while read -r sdir name want; do
    [[ "$sdir" =~ ^[A-Za-z0-9._-]+$ && "$name" =~ ^[A-Za-z0-9._/-]+$ && "$name" != *..* ]] \
      || { echo "stage.sh: bad seed_head entry $sdir/$name" >&2; exit 1; }
    got=$(sha256sum "$seed_head/$name" | cut -d' ' -f1)
    [[ "$got" == "$want" ]] \
      || { echo "stage.sh: seed head $name sha256 $got is not the pinned $want" >&2; exit 1; }
    mkdir -p "$(dirname "$ctx/data/$sdir/$name")"
    cp "$seed_head/$name" "$ctx/data/$sdir/$name"
  done <<<"$seed_list"
elif [[ -n "$seed_head" && "$seed_head" != none ]]; then
  echo "stage.sh: --seed-head given but pins.json names no seed_head" >&2; exit 1
fi

# Directory mtimes: `git archive` gives each directory its commit's time, which can be older
# than SOURCE_DATE_EPOCH and so survives rewrite-timestamp, while a copy of the staged tree
# (Cloud Build's upload) gives directories the copy time. Set them to now, so BuildKit clamps
# every directory to SOURCE_DATE_EPOCH on any machine (file mtimes are left as staged).
find "$ctx" -type d -exec touch {} +

printf 'commit=%s\nsource_date_epoch=%s\nctx=%s\n' "$full" "$epoch" "$ctx" | tee "$out/staged.env"
