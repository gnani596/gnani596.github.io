#!/usr/bin/env bash
# One-command setup of the Garmin MCP connector on your own server or PC.
#
#   ./setup.sh
#
# Two ways to make it reachable from Claude, picked automatically:
#   * own domain  - you give a domain whose DNS points here, ports 80/443 open;
#                   Caddy gets the HTTPS certificate.
#   * Tailscale   - no domain or open ports needed (good for a home PC):
#                   Tailscale Funnel gives a stable https://<pc>.<tailnet>.ts.net.
#
# Safe to re-run: it keeps an existing .env and Garmin login.
set -euo pipefail
cd "$(dirname "$0")"

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\n\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
rand() { openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
setenv() {  # setenv KEY VALUE  -> write/replace KEY=VALUE in .env
  if grep -q "^$1=" .env; then sed -i.bak "s|^$1=.*|$1=$2|" .env && rm -f .env.bak
  else printf '%s=%s\n' "$1" "$2" >> .env; fi
}
getenv() { grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true; }

command -v docker >/dev/null || die "Docker is not installed: https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is missing (docker compose ...)."
docker info >/dev/null 2>&1 || die "Docker is installed but not running (or needs sudo / the docker group)."

# --- configuration -----------------------------------------------------------
[ -f .env ] || { cp .env.example .env; chmod 600 .env; }

[ -n "$(getenv UPSTREAM_TOKEN)" ]      || setenv UPSTREAM_TOKEN "$(rand)"
[ -n "$(getenv GATEWAY_SIGNING_KEY)" ] || setenv GATEWAY_SIGNING_KEY "$(rand)"

if [ -z "$(getenv OWNER_PASSWORD)" ]; then
  pw="$(rand | cut -c1-24)"
  setenv OWNER_PASSWORD "$pw"
  say "Generated your owner passphrase (also saved in .env):"
  echo "    $pw"
  echo "    You type this once in the browser when Claude connects."
fi

if [ "$(getenv GARMIN_TZ)" = "UTC" ] || [ -z "$(getenv GARMIN_TZ)" ]; then
  tz="$(timedatectl show -p Timezone --value 2>/dev/null || readlink /etc/localtime 2>/dev/null | sed 's|.*/zoneinfo/||' || true)"
  [ -n "$tz" ] && setenv GARMIN_TZ "$tz"
fi

MODE=""
DOMAIN="$(getenv DOMAIN)"
if [ -z "$DOMAIN" ] || [ "$DOMAIN" = "garmin-mcp.example.com" ]; then
  echo
  read -r -p "Domain pointing at this machine (leave empty to use Tailscale Funnel): " DOMAIN
fi
if [ -n "$DOMAIN" ] && [[ "$DOMAIN" != *.ts.net ]]; then
  MODE=caddy
else
  MODE=tailscale
  command -v tailscale >/dev/null || die "No domain given and Tailscale is not installed.
Install it (https://tailscale.com/download), run 'sudo tailscale up', then re-run ./setup.sh."
  DOMAIN="$(tailscale status --json | sed -n 's/.*"DNSName": *"\([^"]*\)\.".*/\1/p' | head -1)"
  [ -n "$DOMAIN" ] || die "Could not read this machine's Tailscale name. Is 'tailscale up' done?"
fi
setenv DOMAIN "$DOMAIN"
say "Connector address: https://$DOMAIN/mcp  (mode: $MODE)"

# --- build -------------------------------------------------------------------
say "Building images (first time takes a few minutes)"
docker compose build

# --- Garmin login --------------------------------------------------------------
if docker compose run --rm --entrypoint garmin-mcp-auth garmin-mcp --verify >/dev/null 2>&1; then
  say "Garmin login already saved - skipping"
else
  say "Log in to Garmin Connect (email, password, and MFA code if asked)"
  docker compose run --rm --entrypoint garmin-mcp-auth garmin-mcp
fi

# --- start -------------------------------------------------------------------
say "Starting"
if [ "$MODE" = caddy ]; then
  docker compose --profile caddy up -d
else
  docker compose up -d
  sudo tailscale funnel --bg 9000 >/dev/null || tailscale funnel --bg 9000 >/dev/null \
    || die "Could not turn on Tailscale Funnel. Enable Funnel for this machine in the Tailscale admin console, then re-run."
fi

say "Waiting for the connector to answer on https://$DOMAIN"
for _ in $(seq 1 60); do
  if curl -fsS "https://$DOMAIN/healthz" >/dev/null 2>&1; then
    ready=1; break
  fi
  sleep 3
done
[ "${ready:-}" = 1 ] || die "https://$DOMAIN/healthz is not answering yet.
Check: docker compose logs --tail 50   (caddy mode: DNS + ports 80/443; tailscale: 'tailscale funnel status')"

say "Done. Add it to Claude:"
cat <<EOF
    Settings -> Connectors -> Add custom connector
      Name: Garmin
      URL:  https://$DOMAIN/mcp
    Click Connect, enter your owner passphrase (in .env as OWNER_PASSWORD), Approve.
EOF
