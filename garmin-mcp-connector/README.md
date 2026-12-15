# Garmin MCP as a Claude custom connector

This folder deploys [taxuspt/garmin_mcp](https://github.com/taxuspt/garmin_mcp) as a remote MCP server that you can add to Claude as a custom connector. It runs with Docker Compose, uses Streamable HTTP, and puts OAuth 2.1 in front of the server.

```
Claude ──HTTPS──▶ Caddy (Let's Encrypt) ──▶ oauth-gateway ──static token──▶ garmin-mcp ──▶ Garmin Connect
```

- **garmin-mcp** is built from upstream at a pinned commit. It serves Streamable HTTP and uses its built-in `GARMIN_MCP_HTTP_TOKEN` bearer check. It has no published port.
- **oauth-gateway** (`gateway/gateway.py`) is a small single-user OAuth 2.1 server and reverse proxy. It provides what Claude's connector flow needs:
  - protected-resource metadata (RFC 9728) and authorization-server metadata (RFC 8414)
  - dynamic client registration (RFC 7591)
  - authorization code with mandatory PKCE S256, plus refresh tokens

  You approve a client by typing your owner passphrase once in the browser. A valid access token is swapped for the upstream's static token, so that token never leaves the server.
- **Caddy** handles TLS and only forwards the paths the connector uses.

## What you need

- A small Linux VPS (1 vCPU / 512 MB is enough) with Docker and Docker Compose v2.
- A domain or subdomain with an A/AAAA record pointing at the VPS, for example `garmin-mcp.example.com`.
- Ports 80 and 443 open.

## Deploy

```bash
git clone <this repo> && cd <repo>/garmin-mcp-connector
cp .env.example .env
# Set DOMAIN and OWNER_PASSWORD, then:
sed -i "s/^UPSTREAM_TOKEN=.*/UPSTREAM_TOKEN=$(openssl rand -hex 32)/" .env
sed -i "s/^GATEWAY_SIGNING_KEY=.*/GATEWAY_SIGNING_KEY=$(openssl rand -hex 32)/" .env
chmod 600 .env

docker compose build

# One-time Garmin login (handles MFA). Tokens go into the garmin-tokens volume
# and last about 6 months; re-run this when they expire.
docker compose run --rm --entrypoint garmin-mcp-auth garmin-mcp

docker compose up -d
docker compose logs -f
```

Check it:

```bash
curl https://$DOMAIN/healthz                                      # ok
curl -i https://$DOMAIN/mcp                                       # 401 + WWW-Authenticate resource_metadata=...
curl https://$DOMAIN/.well-known/oauth-authorization-server
```

## Add it to Claude

1. In Claude, open **Settings → Connectors → Add custom connector**. On Team/Enterprise, an owner adds it under **Organization settings → Connectors**.
2. **Name:** Garmin. **Remote MCP server URL:** `https://<DOMAIN>/mcp`.
3. Leave **Advanced settings** empty. Claude registers itself automatically.
4. Click **Connect**. A page asks for your **owner passphrase**. After you approve, you're sent back to Claude and the Garmin tools appear.

The same connector works on Claude web, desktop and mobile. For Claude Code, run `claude mcp add --transport http garmin https://<DOMAIN>/mcp` (this uses a localhost callback, which is allowed by default).

**If a Claude app is refused at registration**, for example because a newer app uses a different callback URL, the gateway logs `Registration refused, redirect URI not allowed: [...]`. Add that URI to `ALLOWED_REDIRECT_URIS` in `.env` and run `docker compose up -d`.

**If you'd rather use a fixed client instead of dynamic registration**, set `OAUTH_CLIENT_ID` and `OAUTH_CLIENT_SECRET` in `.env` (for the secret, use `openssl rand -hex 32`). Enter the same values in the connector's Advanced settings.

## Security notes

- The connector has **full read/write access to your Garmin account**: activities, workouts, gear, weight and more. To narrow it, set `GARMIN_TOOL_PROFILE` (for example `health,activities,training`) or `GARMIN_DISABLED_TOOLS` in `.env`.
- Only someone who knows `OWNER_PASSWORD` can approve a client. Failed attempts are limited to 5 per IP and 20 in total per 15 minutes. Clients can only register Claude's callback URLs or localhost.
- Access tokens last 1 hour and refresh tokens last 30 days. Both are HMAC-signed, so a restart doesn't disconnect Claude.
- **To revoke everything**, change `GATEWAY_SIGNING_KEY` and run `docker compose up -d`. Then reconnect in Claude.
- Back up the `garmin-tokens` volume, or just re-run `garmin-mcp-auth`. Never commit `.env`.
- To update upstream, change the commit in `docker-compose.yml`, review the upstream diff, then run `docker compose build && docker compose up -d`.

## No public IP?

Use a tunnel instead of Caddy, for example Cloudflare Tunnel or Tailscale Funnel:

1. Remove the `caddy` service.
2. Point the tunnel at `oauth-gateway:9000`.
3. Keep `DOMAIN` set to the tunnel's public hostname.

## Testing

`gateway/test_flow.py` runs the full connector flow against a running deployment:

- discovery
- dynamic client registration
- passphrase approval
- PKCE token exchange and refresh
- MCP `initialize` and `tools/list`
- negative checks: foreign redirect URIs, a wrong verifier, code reuse, a refresh token used as an access token

```bash
pip install httpx && python gateway/test_flow.py https://$DOMAIN "$OWNER_PASSWORD"
```

Each test run registers one more client. Clients are stateless, so nothing piles up.
