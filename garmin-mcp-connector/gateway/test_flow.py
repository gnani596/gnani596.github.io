"""End-to-end check of the OAuth flow a Claude custom connector performs.

Usage: python test_flow.py BASE_URL OWNER_PASSWORD
Runs discovery, dynamic registration, authorize (with the passphrase), the
PKCE token exchange, a refresh, and MCP initialize + tools/list through the
gateway. Also checks that the obvious attacks are refused.
"""

import base64
import hashlib
import re
import secrets
import sys
from urllib.parse import parse_qs, urlsplit

import httpx

BASE, PASSWORD = sys.argv[1].rstrip("/"), sys.argv[2]
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
c = httpx.Client(timeout=30, follow_redirects=False)


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


r = c.post(f"{BASE}/mcp", json={})
ok(r.status_code == 401 and "resource_metadata=" in r.headers.get("www-authenticate", ""),
   "unauthenticated /mcp -> 401 with resource_metadata")
prm = c.get(re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"]).group(1)).json()
asm = c.get(prm["authorization_servers"][0] + "/.well-known/oauth-authorization-server").json()
ok("S256" in asm["code_challenge_methods_supported"], "discovery advertises PKCE S256")

ok(c.post(asm["registration_endpoint"], json={"redirect_uris": ["https://evil.example/cb"]}).status_code == 400,
   "registration with a foreign redirect URI is refused")
reg = c.post(asm["registration_endpoint"], json={
    "redirect_uris": [CALLBACK], "client_name": "Claude", "token_endpoint_auth_method": "none"}).json()
cid = reg["client_id"]
ok(cid.startswith("gmc_"), "dynamic client registration")

verifier = secrets.token_urlsafe(48)
challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
params = {"response_type": "code", "client_id": cid, "redirect_uri": CALLBACK, "state": "xyz",
          "code_challenge": challenge, "code_challenge_method": "S256", "resource": prm["resource"]}
ok(c.get(asm["authorization_endpoint"], params={**params, "redirect_uri": "https://evil.example/cb"}).status_code == 400,
   "authorize with a redirect URI not registered for the client is refused")
page = c.get(asm["authorization_endpoint"], params=params)
ok(page.status_code == 200 and "passphrase" in page.text, "authorize shows the passphrase page")
req = re.search(r'name="req" value="([^"]+)"', page.text).group(1)

bad = c.post(asm["authorization_endpoint"], data={"req": req, "password": "wrong"})
ok(bad.status_code == 200 and "Wrong passphrase" in bad.text, "wrong passphrase is refused")
good = c.post(asm["authorization_endpoint"], data={"req": req, "password": PASSWORD})
ok(good.status_code == 302 and good.headers["location"].startswith(CALLBACK), "approval redirects to Claude")
q = parse_qs(urlsplit(good.headers["location"]).query)
ok(q["state"] == ["xyz"], "state is returned")
code = q["code"][0]

form = {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK, "client_id": cid}
ok(c.post(asm["token_endpoint"], data={**form, "code_verifier": "wrong" * 10}).status_code == 400,
   "token exchange with a wrong PKCE verifier is refused")
tok = c.post(asm["token_endpoint"], data={**form, "code_verifier": verifier}).json()
ok("access_token" in tok and "refresh_token" in tok, "code exchanged for access + refresh tokens")
ok(c.post(asm["token_endpoint"], data={**form, "code_verifier": verifier}).status_code == 400,
   "authorization code cannot be reused")
tok2 = c.post(asm["token_endpoint"], data={"grant_type": "refresh_token", "client_id": cid,
                                           "refresh_token": tok["refresh_token"]}).json()
ok("access_token" in tok2, "refresh grant works")

ok(c.post(f"{BASE}/mcp", json={}, headers={"Authorization": "Bearer " + tok["refresh_token"]}).status_code == 401,
   "a refresh token is not accepted as an access token")

h = {"Authorization": f"Bearer {tok2['access_token']}", "Accept": "application/json, text/event-stream"}
init = c.post(f"{BASE}/mcp", headers=h, json={
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
ok(init.status_code == 200 and "Garmin" in init.text, "MCP initialize through the gateway")
if "mcp-session-id" in init.headers:
    h["Mcp-Session-Id"] = init.headers["mcp-session-id"]
c.post(f"{BASE}/mcp", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
tools = c.post(f"{BASE}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
n = tools.text.count('"inputSchema"')
ok(tools.status_code == 200 and n > 0, f"tools/list through the gateway ({n} tools)")
print("All checks passed.")
