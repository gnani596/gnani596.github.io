# Deploy on Oracle Cloud Always Free

This is for an Ubuntu 24.04 VM.Standard.E2.1.Micro (x86, 1 GB RAM) at `152.70.134.54`, with the Oracle security list open for TCP 80 and 443. It skips Docker, which is too heavy for 1 GB. `setup-oracle.sh` installs:

- a 2 GB swap file;
- iptables rules for 80 and 443, because Oracle's Ubuntu images reject them even when the security list allows them;
- garmin_mcp and the sign-in gateway as systemd services (`garmin-mcp`, `garmin-mcp-gateway`), listening on 127.0.0.1 only;
- Caddy with automatic HTTPS at `https://152-70-134-54.sslip.io`.

## Run it

From your Mac:

```bash
ssh -i ~/.ssh/oracle_garmin ubuntu@152.70.134.54
```

Then on the server:

```bash
git clone -b claude/youthful-wozniak-ehjygj https://github.com/gnani596/gnani596.github.io.git
cd gnani596.github.io/garmin-mcp-connector
bash oracle/setup-oracle.sh
```

The script asks for:

1. **your time zone**, for example `America/Chicago`;
2. **your Garmin email, password, and MFA code**. You type them on the server. Only Garmin's session tokens are saved, in `/var/lib/garmin-mcp`. Your password is not written anywhere, and nothing goes into the repo.

At the end it prints the connector URL and an **owner passphrase**.

## Add it to Claude

1. Go to **Settings → Connectors → Add custom connector**.
2. Set **Name** to Garmin and **URL** to `https://152-70-134-54.sslip.io/mcp`.
3. Click **Connect** and type the owner passphrase when asked.

To see the passphrase again, run `sudo grep OWNER_PASSWORD /etc/garmin-mcp/gateway.env`.

## Day to day

| Task | Command |
|---|---|
| Logs | `journalctl -u garmin-mcp -u garmin-mcp-gateway -u caddy -f` |
| Restart | `sudo systemctl restart garmin-mcp garmin-mcp-gateway` |
| Update | `git pull`, then `bash oracle/setup-oracle.sh` again. It keeps your secrets and login. |
| Garmin login expired | `sudo -u garmin-mcp env HOME=/var/lib/garmin-mcp GARMINTOKENS=/var/lib/garmin-mcp/.garminconnect /opt/garmin-mcp/server/bin/garmin-mcp-auth --force-reauth`, then restart |
| Revoke Claude's access | Delete the `GATEWAY_SIGNING_KEY=` line in `/etc/garmin-mcp/gateway.env` and re-run the script |
| Limit tools | Set `GARMIN_TOOL_PROFILE=health,activities,training` in `/etc/garmin-mcp/server.env`, then restart |

If Garmin refuses to log in from the cloud IP (you'll see a 429 or "too many requests"), wait a while and re-run the script.
