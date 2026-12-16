#!/bin/sh
# fugal-tls: the TLS front of the sealed gateway (the `tls` container).
#
# Runs inside the TD, as the image's entrypoint. In order:
#   1. Gives this TD a name of its own, once (td-<16 random hex>.<FUGAL_TLS_TD_ZONE>), kept
#      on the encrypted disk. It goes on the certificate beside FUGAL_TLS_NAME so that each
#      release asks Let's Encrypt for a new SET of names (rate limits; design section 2).
#   2. Starts Caddy on port 80 only (Caddyfile.bootstrap), or straight away with TLS when
#      the disk already holds a certificate (a restart).
#   3. Registers this TD's own ACME account (its key is made here and never leaves) and
#      publishes the account URL at http://<ip>/.well-known/fugal/acme-account, because
#      the CAA record must name it before Let's Encrypt will issue (accounturi, RFC 8657).
#   4. Waits for the DNS token, which arrives in the sealed push: the attest container
#      writes it alone to /run/fugal-secrets/acme_dns_token on the shared tmpfs (mounted
#      read-only here), and restores it there from the encrypted disk after a restart.
#   5. Asks for ONE certificate with both names by DNS-01, with a key made here. Retries
#      every FUGAL_TLS_RETRY_S while it fails (CAA not updated yet, token wrong, DNS slow).
#   6. Copies the certificate to /var/lib/fugal/tls/live/ and loads the full Caddyfile.
#      Then checks for renewal every FUGAL_TLS_RENEW_CHECK_S (lego renews when a third of
#      the lifetime is left) and reloads Caddy when the certificate changed.
# If Caddy exits, this script exits, and the container restarts.
#
# Never prints the token: lego reads it from a file (<PROVIDER VAR>_FILE).
set -eu

: "${FUGAL_TLS_NAME:?set in the compose (the public name)}"
: "${FUGAL_TLS_TD_ZONE:?set in the compose (the zone for per-TD names)}"
: "${FUGAL_TLS_DNS_PROVIDER:?set in the compose (a lego DNS provider code)}"
: "${FUGAL_TLS_DNS_TOKEN_ENV:?set in the compose (the provider's token variable)}"
ACME_SERVER=${FUGAL_TLS_ACME_SERVER:-letsencrypt}
RETRY_S=${FUGAL_TLS_RETRY_S:-900}
RENEW_CHECK_S=${FUGAL_TLS_RENEW_CHECK_S:-43200}

STATE=/var/lib/fugal/tls
LEGO_DIR=$STATE/lego
LIVE=$STATE/live
PUBLIC=$STATE/public
TOKEN=/run/fugal-secrets/acme_dns_token
ACCOUNT=gateway
CERT=gateway
FULL=/etc/fugal-tls/Caddyfile
BOOT=/etc/fugal-tls/Caddyfile.bootstrap

log() { echo "fugal-tls: $*"; }
die() { log "$*"; exit 1; }

case "$FUGAL_TLS_DNS_TOKEN_ENV" in
  *[!A-Z0-9_]* | "") die "FUGAL_TLS_DNS_TOKEN_ENV is not a variable name" ;;
esac

publish() {  # file value: a public fact, served on port 80
  printf '%s\n' "$2" >"$PUBLIC/$1.tmp" && mv "$PUBLIC/$1.tmp" "$PUBLIC/$1"
}
set_state() { publish tls-state "$1"; log "state: $1"; }

umask 077
mkdir -p "$LEGO_DIR" "$LIVE"
umask 022
mkdir -p "$PUBLIC"

# 1. This TD's own name.
if [ ! -s "$STATE/td-label" ]; then
  label="td-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
  printf '%s\n' "$label" >"$STATE/td-label.tmp" && mv "$STATE/td-label.tmp" "$STATE/td-label"
fi
label=$(cat "$STATE/td-label")
case "$label" in
  td-[0-9a-f]*) ;;
  *) die "unexpected td-label on disk: $label" ;;
esac
FUGAL_TLS_TD_FQDN="$label.$FUGAL_TLS_TD_ZONE"
export FUGAL_TLS_TD_FQDN
publish td-name "$FUGAL_TLS_TD_FQDN"
log "names: $FUGAL_TLS_NAME $FUGAL_TLS_TD_FQDN"

# 2. Caddy.
caddy_pid=""
trap 'log "stopping"; [ -n "$caddy_pid" ] && kill -TERM "$caddy_pid" 2>/dev/null; wait; exit 0' TERM INT
if [ -s "$LIVE/cert.pem" ] && [ -s "$LIVE/key.pem" ]; then
  mode=full
  caddy run --config "$FULL" --adapter caddyfile &
else
  mode=bootstrap
  caddy run --config "$BOOT" --adapter caddyfile &
fi
caddy_pid=$!
log "caddy started ($mode)"

alive() { kill -0 "$caddy_pid" 2>/dev/null || die "caddy exited"; }
pause() {  # seconds, waking every 5 s to notice a dead Caddy or a stop
  n=$1
  while [ "$n" -gt 0 ]; do
    alive
    sleep 5
    n=$((n - 5))
  done
}

# 3. This TD's ACME account.
account_url() {
  lego accounts list --path "$LEGO_DIR" 2>/dev/null | sed -n 's/.*Account URL: *//p' | head -n 1
}
url=$(account_url)
while [ -z "$url" ]; do
  lego accounts register --accept-tos --server "$ACME_SERVER" --account-id "$ACCOUNT" \
    --key-type EC256 --path "$LEGO_DIR" || log "account registration failed; retrying in 60 s"
  url=$(account_url)
  [ -n "$url" ] || pause 60
done
publish acme-account "$url"
log "ACME account: $url"

# 4-6. Certificate, then renewals.
install_cert() {  # 0 installed, 1 error, 2 unchanged
  crt=$LEGO_DIR/certificates/$CERT.crt
  key=$LEGO_DIR/certificates/$CERT.key
  if [ ! -s "$crt" ] || [ ! -s "$key" ]; then
    log "lego succeeded but $crt or its key is missing (has lego's storage layout changed?)"
    return 1
  fi
  if cmp -s "$crt" "$LIVE/cert.pem" && cmp -s "$key" "$LIVE/key.pem"; then
    return 2
  fi
  umask 077
  cp "$key" "$LIVE/key.pem.tmp" && cp "$crt" "$LIVE/cert.pem.tmp"
  umask 022
  mv "$LIVE/key.pem.tmp" "$LIVE/key.pem"
  mv "$LIVE/cert.pem.tmp" "$LIVE/cert.pem"
  return 0
}

[ "$mode" = full ] && set_state ready
while :; do
  if [ ! -s "$TOKEN" ]; then
    [ "$mode" = full ] || set_state waiting-for-secret
    while [ ! -s "$TOKEN" ]; do pause 5; done
  fi
  export "${FUGAL_TLS_DNS_TOKEN_ENV}_FILE=$TOKEN"
  [ "$mode" = full ] || set_state requesting-certificate
  # --dns.propagation.disable-rns: lego v5 also waits for the RECURSIVE resolver to see the
  # TXT record, but lego itself asks that resolver for _acme-challenge.<name> (its CNAME
  # check) before the record exists, so the resolver caches the NXDOMAIN for the zone's
  # negative TTL (30 min for fugalai.com) and the 2-minute wait always times out (first test
  # TD, 2026-12-15). The authoritative nameservers are still checked.
  if lego run --accept-tos --server "$ACME_SERVER" --account-id "$ACCOUNT" --key-type EC256 \
    --path "$LEGO_DIR" --dns "$FUGAL_TLS_DNS_PROVIDER" --dns.propagation.disable-rns \
    --cert.name "$CERT" \
    --domains "$FUGAL_TLS_NAME" --domains "$FUGAL_TLS_TD_FQDN" --force-cert-domains; then
    rc=0
    install_cert || rc=$?
    case $rc in
      0)
        caddy reload --config "$FULL" --adapter caddyfile --force
        mode=full
        set_state ready
        log "certificate installed and loaded"
        ;;
      2) [ "$mode" = full ] && set_state ready ;;
      *) set_state error ;;
    esac
    [ "$mode" = full ] && wait_s=$RENEW_CHECK_S || wait_s=$RETRY_S
  else
    [ "$mode" = full ] || set_state waiting-for-certificate
    log "lego failed (CAA record not naming $url yet? DNS token? see above); retry in ${RETRY_S} s"
    wait_s=$RETRY_S
  fi
  pause "$wait_s"
done
