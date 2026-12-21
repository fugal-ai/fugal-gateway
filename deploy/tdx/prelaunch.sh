#!/bin/sh
# Prelaunch script - runs before starting containers
# The sealed gateway's images are PUBLIC (since release 2026.12.17b), named BY DIGEST, the same
# two the compose names (tests/tdx holds them equal). Pull them before compose starts. When the
# VM has a service account, log in with its short-lived token from the metadata server first
# (kept only in a mode-700 temporary directory that is removed); with none, pull anonymously.
# No secret is in this file (it is measured).
REG='us-central1-docker.pkg.dev'
IMAGES='us-central1-docker.pkg.dev/fugal-tdx-test/fugal-public/fugal-gateway@sha256:778ac447e5075174ccbab976c684fd19402f8c517f1e39cbe8a1c14a398ac07e us-central1-docker.pkg.dev/fugal-tdx-test/fugal-public/fugal-gateway-tls@sha256:62341289a68f4d6531cc7a9898fc81b873de6491fab188869c43333c91be2096'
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
