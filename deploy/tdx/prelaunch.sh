#!/bin/sh
# Prelaunch script - runs before starting containers
# The sealed gateway's images are PUBLIC (since release 2026.12.17b), named BY DIGEST, the same
# two the compose names (tests/tdx holds them equal). Pull them before compose starts. When the
# VM has a service account, log in with its short-lived token from the metadata server first
# (kept only in a mode-700 temporary directory that is removed); with none, pull anonymously.
# No secret is in this file (it is measured).
REG='us-central1-docker.pkg.dev'
IMAGES='us-central1-docker.pkg.dev/fugal-tdx-test/fugal-public/fugal-gateway@sha256:6e7bde4f6c9340f77f323f8db2cf58165db0861d6f7bace9a709a0e9b2427a90 us-central1-docker.pkg.dev/fugal-tdx-test/fugal-public/fugal-gateway-tls@sha256:d07b385d148155fcbdd1b4e719eec99e6ed700d5343d75de555468b782f51319'
MD='http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token'
if command -v curl >/dev/null 2>&1; then RAW="$(curl -sf -H 'Metadata-Flavor: Google' "$MD" || true)"; else RAW="$(wget -qO- --header 'Metadata-Flavor: Google' "$MD" || true)"; fi
TOKEN="$(printf '%s' "$RAW" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')"
unset RAW
echo "prelaunch: token length ${#TOKEN}"
D="/tmp/regauth.$$"
mkdir -p "$D" && chmod 700 "$D"
if [ -n "$TOKEN" ] && printf '%s' "$TOKEN" | DOCKER_CONFIG="$D" docker login -u oauth2accesstoken --password-stdin "$REG" 2>&1 | sed 's/^/prelaunch: login: /'; then :; fi
for IMG in $IMAGES; do
  DOCKER_CONFIG="$D" docker pull -q "$IMG" 2>&1 | sed 's/^/prelaunch: pull: /' || true
done
rm -rf "$D"
unset TOKEN D
