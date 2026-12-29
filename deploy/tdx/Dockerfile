# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#
# The sealed gateway image: the gateway, fugal-core (the router), the fugal-subnet files the
# gateway imports, CPU torch and the pinned backbones, in one linux/amd64 image that builds
# to the same digest on any machine. Every byte is in the TD's measurement (the compose names
# this image by digest), so nothing here is fetched at boot and nothing is unpinned.
#
# Do not build this file directly from a checkout. The build context is a staged tree made
# from `git archive` of three pinned commits (this repo, fugal-core, fugal-subnet):
#
#     deploy/tdx/rebuild.sh        # stages, builds with the pinned BuildKit, prints the digest
#
# Context layout (deploy/tdx/stage.sh writes it):
#     gateway/   this repository at the commit being built
#     core/      fugal-core at pins.json fugal_core.commit (fugal/, scripts/, data/, licence)
#     subnet/    fugal-subnet at pins.json fugal_subnet.commit, only subnet-files.txt
#     data/      data files pinned by sha256 in pins.json that are not in git (today only
#                the follower's v5 pool, pins.json v5_pool; empty when none is pinned)
#
# What makes the bytes the same (docs: deploy/tdx/README.md, "Reproducible build"):
#   - base, frontend and BuildKit pinned by digest; no apt, no index resolution;
#   - Python wheels by URL and sha256 (requirements.txt), installed --no-deps, no cache,
#     no bytecode compiled;
#   - backbones checked against sha256 pins while they are fetched;
#   - file modes set here, not taken from the build machine;
#   - no user created (adding one writes today's date into /etc/shadow): numeric USER;
#   - SOURCE_DATE_EPOCH (the commit time) and rewrite-timestamp=true on the output;
#   - provenance and SBOM attestations off in the image (attached separately in CI, so
#     they do not change the image digest).

ARG BASE=ghcr.io/astral-sh/uv:0.8.14-python3.12-bookworm-slim@sha256:b748a09ec61c993083278020a84e16f0c81485c5349b30c64dd29d6a22da7462

# --- the backbones, checked byte for byte against pins.json -----------------------------
FROM ${BASE} AS backbones
COPY gateway/deploy/tdx/pins.json gateway/deploy/tdx/fetch_backbones.py /fetch/
RUN python3 -I /fetch/fetch_backbones.py --pins /fetch/pins.json --out /backbones

# --- the Python environment: one wheel per package, by URL and hash ---------------------
FROM ${BASE} AS venv
ENV UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=0 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1
COPY gateway/deploy/tdx/requirements.txt /build/requirements.txt
RUN uv venv /app/.venv \
    && uv pip install --python /app/.venv/bin/python --require-hashes --no-deps \
       -r /build/requirements.txt \
    && find /app/.venv -name '__pycache__' -type d -prune -exec rm -rf {} + \
    && find /app/.venv -name '*.pyc' -delete

# --- the code, with modes that do not depend on the build machine -----------------------
FROM ${BASE} AS src
COPY gateway/fugal_gateway /src/app/fugal_gateway
COPY gateway/NOTICE /src/app/
# Data baked like the supplier list (the compose points at /app/src/deploy/): the catalogue,
# the supplier connections and SayGM's approved measurements at the release commit.
COPY gateway/deploy/catalog.production.json gateway/deploy/suppliers.production.json gateway/deploy/saygm-attestation.production.json /src/app/deploy/
# Miner supply (mechanism 1): the relay image's upstream list, the miner model ids and the
# miner terms text, all measured (the compose names them; nothing can change them at run time).
COPY gateway/deploy/relay-upstreams.image2.json gateway/deploy/relay-upstreams.image3.json gateway/deploy/relay-upstreams.image4.json gateway/deploy/miner-model-ids.production.json gateway/deploy/miner-terms.production.md /src/app/deploy/
# The miner deny list (open entry, FUGAL_GATEWAY_MINERS_DENY_FILE: a release to change) and
# the router safety floor's labelled test set (router_floor.py; off in 17a, for Season 2).
COPY gateway/deploy/miners/deny.txt /src/app/deploy/miners/
COPY gateway/deploy/router-floor/launch-holdout-floor-v1.jsonl /src/app/deploy/router-floor/
# The remote GPU router's CA (selection/remote_router.py; off unless the compose names it): the
# only CA its TLS answer is checked against, so the measured image pins which host it is.
COPY gateway/deploy/router-remote/router-ca.pem /src/app/deploy/router-remote/
COPY core /src/core
COPY subnet /src/subnet
COPY data /src/data
RUN find /src -name '__pycache__' -type d -prune -exec rm -rf {} + \
    && find /src -type d -exec chmod 0755 {} + \
    && find /src -type f -exec chmod 0644 {} +

# --- the image ---------------------------------------------------------------------------
FROM ${BASE}

ARG GIT_COMMIT=unknown

# Part of the image config, so of the digest: a label change is a new image.
LABEL org.opencontainers.image.source="https://github.com/fugal-ai/fugal-gateway" \
      org.opencontainers.image.title="fugal-gateway" \
      org.opencontainers.image.description="The Fugal inference gateway with its router, for a TDX confidential VM under dstack. Deploy by digest; rebuild with deploy/tdx/rebuild.sh." \
      org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.vendor="Fugal"

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH="/app/src:/app/core:/app/subnet" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    FUGAL_CORE_DIR=/app/core \
    FUGAL_MODEL=/opt/backbones/Qwen3-0.6B@c1899de289a04d12100db370d81485cdf75e47ca

# Least often changed first, so a code-only change rebuilds one small layer.
COPY --from=backbones /backbones /opt/backbones
COPY --from=venv /app/.venv /app/.venv
COPY --from=src /src/core /app/core
COPY --from=src /src/subnet /app/subnet
COPY --from=src /src/data /app/data
COPY --from=src /src/app /app/src

USER 10001:10001
WORKDIR /app/src

ENTRYPOINT ["/app/.venv/bin/python", "-m", "fugal_gateway.cli"]
CMD ["serve"]
