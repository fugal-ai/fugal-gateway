#!/bin/sh
# Prelaunch script - runs before starting containers
# The sealed gateway's images are PRIVATE (owner decision 2026-12-14: no package is public
# until the code is published). Pull them from the private Artifact Registry with the VM's
# pull-only service account's short-lived token from the metadata server, so compose finds
# them locally. No secret is in this file (it is measured): the token is asked for at boot
# and kept only in a mode-700 temporary directory that is removed. The images are named BY
# DIGEST, the same two the compose names (tests/tdx holds them equal). This is how the
# 2026-11-27 relay test pulled its private image in fugal-tdx-test.
REG='us-central1-docker.pkg.dev'
IMAGES='us-central1-docker.pkg.dev/fugal-tdx-test/gateway-tdxtest/fugal-gateway@sha256:08450ae5b33b8265d9036accfbb846719b5eea875c591251c6223c44243c460d us-central1-docker.pkg.dev/fugal-tdx-test/gateway-tdxtest/fugal-gateway-tls@sha256:1f92cff5ae0eb5c0013677ecf40fc871e687e253b74b3fe00071af29ad8cb774'
MD='http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token'
if command -v curl >/dev/null 2>&1; then RAW="$(curl -sf -H 'Metadata-Flavor: Google' "$MD")"; else RAW="$(wget -qO- --header 'Metadata-Flavor: Google' "$MD")"; fi
TOKEN="$(printf '%s' "$RAW" | sed -n 's/.*"access_token" *: *"\([^"]*\)".*/\1/p')"
unset RAW
echo "prelaunch: token length ${#TOKEN}"
D="/tmp/regauth.$$"
mkdir -p "$D" && chmod 700 "$D"
if printf '%s' "$TOKEN" | DOCKER_CONFIG="$D" docker login -u oauth2accesstoken --password-stdin "$REG" 2>&1 | sed 's/^/prelaunch: login: /'; then :; fi
for IMG in $IMAGES; do
  DOCKER_CONFIG="$D" docker pull -q "$IMG" 2>&1 | sed 's/^/prelaunch: pull: /' || true
done
rm -rf "$D"
unset TOKEN D
