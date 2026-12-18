#!/usr/bin/env bash
# Native (no Docker) install of the Garmin MCP connector on an Oracle Cloud
# Always Free VM: Ubuntu 24.04, VM.Standard.E2.1.Micro (x86, 1 GB RAM).
#
#   bash oracle/setup-oracle.sh            # run on the server, over SSH
#
# What it does (safe to re-run; it keeps your secrets and Garmin login):
#   1. adds a 2 GB swap file (1 GB RAM is tight for pip installs)
#   2. opens TCP 80/443 in Ubuntu's own iptables (Oracle images reject them)
#   3. installs garmin_mcp (pinned commit) and the OAuth sign-in gateway in
#      Python venvs under /opt/garmin-mcp, run by systemd on 127.0.0.1 only
#   4. asks for your Garmin email/password/MFA *here on the server* and saves
#      only Garmin's session tokens (in /var/lib/garmin-mcp, mode 700); the
#      password itself is never written anywhere
#   5. puts Caddy in front with automatic HTTPS (Let's Encrypt)
#
# Override the hostname with DOMAIN=... if your public IP changes.
set -euo pipefail

DOMAIN="${DOMAIN:-152-70-134-54.sslip.io}"
GARMIN_MCP_COMMIT=8358db9d56a519317652468096f88cf0877d0988

APP=/opt/garmin-mcp
DATA=/var/lib/garmin-mcp
CONF=/etc/garmin-mcp
SVC_USER=garmin-mcp

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\n\033[33mWarning: %s\033[0m\n' "$*" >&2; }
die()  { printf '\n\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
rand() { openssl rand -hex 32; }
getkey() { [ -f "$2" ] && grep -E "^$1=" "$2" | tail -1 | cut -d= -f2- || true; }

if [ "$(id -u)" -ne 0 ]; then exec sudo bash "$0" "$@"; fi
SRC="$(cd "$(dirname "$0")/.." && pwd)"     # the garmin-mcp-connector folder
[ -f "$SRC/gateway/gateway.py" ] || die "Run this from a clone of the repo (gateway/gateway.py not found)."
[ -t 0 ] || [ -e /dev/tty ] || die "Run this in an interactive SSH session (it asks for your Garmin login)."
export DEBIAN_FRONTEND=noninteractive

# --- 1. swap -----------------------------------------------------------------
if [ -n "$(swapon --show --noheadings)" ]; then
  say "Swap already present - skipping"
else
  say "Adding a 2 GB swap file"
  fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
echo 'vm.swappiness=10' > /etc/sysctl.d/99-garmin-mcp-swap.conf
sysctl -q -p /etc/sysctl.d/99-garmin-mcp-swap.conf

# --- 2. packages + firewall ----------------------------------------------------
say "Installing packages"
echo 'iptables-persistent iptables-persistent/autosave_v4 boolean true' | debconf-set-selections
echo 'iptables-persistent iptables-persistent/autosave_v6 boolean true' | debconf-set-selections
apt-get update -q
apt-get install -y -q python3-venv git curl gnupg openssl iptables-persistent

if ! command -v caddy >/dev/null; then
  say "Adding Caddy's official apt repository"
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -q
  apt-get install -y -q caddy
fi

say "Opening TCP 80 and 443 in iptables"
for port in 80 443; do
  iptables -C INPUT -p tcp -m conntrack --ctstate NEW --dport "$port" -j ACCEPT 2>/dev/null \
    || iptables -I INPUT 1 -p tcp -m conntrack --ctstate NEW --dport "$port" -j ACCEPT
done
netfilter-persistent save >/dev/null

# --- 3. app install --------------------------------------------------------------
say "Installing the connector (first run takes a few minutes)"
id "$SVC_USER" >/dev/null 2>&1 \
  || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$SVC_USER"
install -d -m 700 -o "$SVC_USER" -g "$SVC_USER" "$DATA"
install -d -m 755 "$APP" "$APP/gateway/app"
install -d -m 700 "$CONF"

[ -x "$APP/server/bin/python" ] || python3 -m venv "$APP/server"
"$APP/server/bin/pip" install -q --no-cache-dir --upgrade pip
"$APP/server/bin/pip" install -q --no-cache-dir \
  "garmin-mcp @ git+https://github.com/taxuspt/garmin_mcp.git@$GARMIN_MCP_COMMIT"

[ -x "$APP/gateway/bin/python" ] || python3 -m venv "$APP/gateway"
"$APP/gateway/bin/pip" install -q --no-cache-dir --upgrade pip
"$APP/gateway/bin/pip" install -q --no-cache-dir -r "$SRC/gateway/requirements.txt"
install -m 644 "$SRC/gateway/gateway.py" "$APP/gateway/app/gateway.py"

# --- 4. secrets + settings (root-only files, read by systemd) ---------------------
UPSTREAM_TOKEN="$(getkey GARMIN_MCP_HTTP_TOKEN "$CONF/server.env")"
[ -n "$UPSTREAM_TOKEN" ] || UPSTREAM_TOKEN="$(rand)"
SIGNING_KEY="$(getkey GATEWAY_SIGNING_KEY "$CONF/gateway.env")"
[ -n "$SIGNING_KEY" ] || SIGNING_KEY="$(rand)"
OWNER_PASSWORD="$(getkey OWNER_PASSWORD "$CONF/gateway.env")"
[ -n "$OWNER_PASSWORD" ] || OWNER_PASSWORD="$(rand | cut -c1-24)"

TOOL_PROFILE="$(getkey GARMIN_TOOL_PROFILE "$CONF/server.env")"
TZ_NAME="$(getkey GARMIN_TZ "$CONF/server.env")"
while [ -z "$TZ_NAME" ]; do
  read -r -p "Your time zone, for Garmin dates (e.g. America/Chicago) [UTC]: " TZ_NAME </dev/tty
  TZ_NAME="${TZ_NAME:-UTC}"
  [ -f "/usr/share/zoneinfo/$TZ_NAME" ] || { echo "Unknown time zone: $TZ_NAME"; TZ_NAME=""; }
done

umask 077
cat > "$CONF/server.env" <<EOF
GARMIN_MCP_HTTP_TOKEN=$UPSTREAM_TOKEN
GARMIN_TZ=$TZ_NAME
# Optional: limit tools, e.g. GARMIN_TOOL_PROFILE=health,activities,training
GARMIN_TOOL_PROFILE=${TOOL_PROFILE:-all}
EOF
cat > "$CONF/gateway.env" <<EOF
PUBLIC_URL=https://$DOMAIN
UPSTREAM_URL=http://127.0.0.1:8000
UPSTREAM_TOKEN=$UPSTREAM_TOKEN
OWNER_PASSWORD=$OWNER_PASSWORD
GATEWAY_SIGNING_KEY=$SIGNING_KEY
EOF
umask 022

# --- 5. Garmin login (typed here, only tokens are saved) ---------------------------
as_svc() {
  (cd / && sudo -u "$SVC_USER" env HOME="$DATA" GARMINTOKENS="$DATA/.garminconnect" "$@")
}
if as_svc "$APP/server/bin/garmin-mcp-auth" --verify >/dev/null 2>&1; then
  say "Garmin login already saved - skipping"
else
  say "Log in to Garmin Connect (email, password, and MFA code if asked)"
  echo "    Your password is sent to Garmin only; just the session tokens are saved."
  as_svc "$APP/server/bin/garmin-mcp-auth" </dev/tty \
    || die "Garmin login failed. Re-run this script to try again."
fi

# --- 6. systemd services -------------------------------------------------------------
say "Installing systemd services"
cat > /etc/systemd/system/garmin-mcp.service <<EOF
[Unit]
Description=Garmin MCP server (loopback only)
After=network-online.target
Wants=network-online.target

[Service]
User=$SVC_USER
Group=$SVC_USER
WorkingDirectory=$DATA
EnvironmentFile=$CONF/server.env
Environment=HOME=$DATA GARMINTOKENS=$DATA/.garminconnect PYTHONUNBUFFERED=1
Environment=GARMIN_MCP_TRANSPORT=streamable-http GARMIN_MCP_HOST=127.0.0.1 GARMIN_MCP_PORT=8000 GARMIN_MCP_STATELESS_HTTP=true
ExecStart=$APP/server/bin/garmin-mcp
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/garmin-mcp-gateway.service <<EOF
[Unit]
Description=Garmin MCP OAuth sign-in gateway (loopback only)
After=garmin-mcp.service
Requires=garmin-mcp.service

[Service]
DynamicUser=true
EnvironmentFile=$CONF/gateway.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP/gateway/bin/uvicorn gateway:app --app-dir $APP/gateway/app --host 127.0.0.1 --port 9000 --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-server-header
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable -q garmin-mcp garmin-mcp-gateway
systemctl restart garmin-mcp garmin-mcp-gateway

# --- 7. Caddy (automatic HTTPS) ------------------------------------------------------
say "Configuring Caddy for https://$DOMAIN"
[ -f /etc/caddy/Caddyfile.orig ] || cp -a /etc/caddy/Caddyfile /etc/caddy/Caddyfile.orig 2>/dev/null || true
cat > /etc/caddy/Caddyfile <<EOF
{
	# Oracle's security list opens TCP only, so skip HTTP/3 (UDP).
	servers {
		protocols h1 h2
	}
}

$DOMAIN {
	encode zstd gzip
	header -Server

	# Only the paths the connector needs; everything else is a 404.
	@connector path /mcp /mcp/ /authorize /token /register /healthz /.well-known/oauth-protected-resource* /.well-known/oauth-authorization-server*
	handle @connector {
		reverse_proxy 127.0.0.1:9000 {
			# Stream MCP's server-sent events without buffering.
			flush_interval -1
		}
	}
	handle {
		respond 404
	}
}
EOF
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
systemctl enable -q caddy
systemctl reload-or-restart caddy

# --- 8. checks -------------------------------------------------------------------------
wait_for() {  # wait_for SECONDS CMD...
  local n=$(( $1 / 3 )); shift
  for _ in $(seq 1 "$n"); do "$@" >/dev/null 2>&1 && return 0; sleep 3; done
  return 1
}
say "Checking"
wait_for 60 curl -fsS http://127.0.0.1:8000/healthz \
  || die "garmin-mcp did not start. See: journalctl -u garmin-mcp -n 50"
wait_for 30 curl -fsS http://127.0.0.1:9000/healthz \
  || die "The gateway did not start. See: journalctl -u garmin-mcp-gateway -n 50"
wait_for 60 curl -fsS http://127.0.0.1:8000/readyz \
  || warn "Garmin login is not ready yet. Check: journalctl -u garmin-mcp -n 50"
# A certificate can only be issued if Let's Encrypt reached us on 80/443 from outside.
wait_for 120 curl -fsS --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/healthz" \
  || die "No HTTPS certificate yet for $DOMAIN. Check ports 80/443 (Oracle security list + iptables) and: journalctl -u caddy -n 50"
code="$(curl -s -o /dev/null -w '%{http_code}' --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/mcp")"
[ "$code" = 401 ] || warn "Expected 401 from /mcp without a token, got $code."

say "Done. Add it to Claude:"
cat <<EOF
    Settings -> Connectors -> Add custom connector
      Name: Garmin
      URL:  https://$DOMAIN/mcp
    Click Connect, then type this owner passphrase on the page that opens:

      $OWNER_PASSWORD

    (It stays in $CONF/gateway.env; show it again with:
     sudo grep OWNER_PASSWORD $CONF/gateway.env)

    Logs:    journalctl -u garmin-mcp -u garmin-mcp-gateway -u caddy -f
    Restart: sudo systemctl restart garmin-mcp garmin-mcp-gateway
EOF
