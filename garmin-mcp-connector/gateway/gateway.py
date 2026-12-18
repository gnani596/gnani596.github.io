"""Single-user OAuth 2.1 gateway for a remote MCP server.

Sits in front of garmin_mcp (Streamable HTTP, protected by a static bearer
token) and makes it usable as a Claude custom connector:

  * RFC 9728 protected-resource metadata + RFC 8414 authorization-server
    metadata, so Claude discovers where to log in;
  * RFC 7591 dynamic client registration (stateless: the client_id is a
    signed record of the client's redirect URIs);
  * authorization-code grant with mandatory PKCE (S256) and refresh tokens;
  * an owner passphrase as the only way to approve a client;
  * a streaming reverse proxy that swaps a valid access token for the
    upstream's static token.

All tokens are HMAC-signed and self-contained, so restarts don't log Claude
out. Rotating GATEWAY_SIGNING_KEY revokes every client and token at once.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from urllib.parse import unquote, urlencode, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

log = logging.getLogger("garmin-mcp-gateway")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")


# --- configuration -----------------------------------------------------------

def _require(name: str, min_len: int = 1) -> str:
    value = os.getenv(name, "").strip()
    if len(value) < min_len:
        raise SystemExit(f"{name} must be set (at least {min_len} characters)")
    return value


PUBLIC_URL = _require("PUBLIC_URL").rstrip("/")
UPSTREAM_URL = os.getenv("UPSTREAM_URL", "http://garmin-mcp:8000").rstrip("/")
UPSTREAM_TOKEN = _require("UPSTREAM_TOKEN", 32)
OWNER_PASSWORD = _require("OWNER_PASSWORD", 12)
SIGNING_KEY = _require("GATEWAY_SIGNING_KEY", 32).encode()
ACCESS_TTL = int(os.getenv("ACCESS_TOKEN_TTL", "3600"))
REFRESH_TTL = int(os.getenv("REFRESH_TOKEN_TTL", str(30 * 24 * 3600)))
ALLOWED_REDIRECT_URIS = {
    u.strip()
    for u in os.getenv(
        "ALLOWED_REDIRECT_URIS",
        "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback",
    ).split(",")
    if u.strip()
}
ALLOW_LOOPBACK_REDIRECTS = os.getenv("ALLOW_LOOPBACK_REDIRECTS", "true").lower() in ("1", "true", "yes")
# Optional pre-registered client, for the "OAuth Client ID / Secret" fields in
# Claude's advanced connector settings. Leave unset to rely on DCR.
STATIC_CLIENT_ID = os.getenv("OAUTH_CLIENT_ID", "").strip()
STATIC_CLIENT_SECRET = os.getenv("OAUTH_CLIENT_SECRET", "").strip()

MCP_PATH = "/mcp"
RESOURCE = PUBLIC_URL + MCP_PATH
ISSUER = PUBLIC_URL


# --- signed tokens -----------------------------------------------------------

def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _key(purpose: str) -> bytes:
    # A separate key per token type, so one kind can never pass as another.
    return hmac.new(SIGNING_KEY, purpose.encode(), hashlib.sha256).digest()


def sign(purpose: str, payload: dict) -> str:
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    mac = _b64e(hmac.new(_key(purpose), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def verify(purpose: str, token: str | None) -> dict | None:
    if not token or token.count(".") != 1:
        return None
    body, mac = token.split(".")
    expected = _b64e(hmac.new(_key(purpose), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        return None
    try:
        payload = json.loads(_b64d(body))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if "exp" in payload and payload["exp"] < time.time():
        return None
    return payload


# --- clients -----------------------------------------------------------------

def redirect_allowed(uri: str) -> bool:
    if uri in ALLOWED_REDIRECT_URIS:
        return True
    if ALLOW_LOOPBACK_REDIRECTS:
        parts = urlsplit(uri)
        # RFC 8252 loopback redirects, used by desktop / CLI clients.
        return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    return False


def client_secret_for(client_id: str) -> str:
    return _b64e(hmac.new(_key("client-secret"), client_id.encode(), hashlib.sha256).digest())


def load_client(client_id: str | None) -> dict | None:
    """Return {redirect_uris, auth} for a known client, else None."""
    if not client_id:
        return None
    if STATIC_CLIENT_ID and hmac.compare_digest(client_id, STATIC_CLIENT_ID):
        return {"redirect_uris": None, "auth": "client_secret_post", "static": True}
    if not client_id.startswith("gmc_"):
        return None
    payload = verify("client", client_id[4:])
    if not payload:
        return None
    return {"redirect_uris": payload["r"], "auth": payload["a"], "static": False}


def client_redirect_ok(client: dict, uri: str) -> bool:
    if client["static"]:
        return redirect_allowed(uri)
    return uri in client["redirect_uris"]


def authenticate_client(request: Request, form) -> tuple[str | None, dict | None]:
    """Return (client_id, client) after checking the client's credentials."""
    client_id = form.get("client_id")
    secret = form.get("client_secret")
    header = request.headers.get("authorization", "")
    if header.lower().startswith("basic "):
        try:
            raw = base64.b64decode(header[6:]).decode()
            cid, _, sec = raw.partition(":")
            client_id, secret = unquote(cid), unquote(sec)
        except ValueError:
            return None, None
    client = load_client(client_id)
    if not client:
        return None, None
    if client["static"]:
        if not secret or not hmac.compare_digest(secret, STATIC_CLIENT_SECRET):
            return None, None
    elif client["auth"] != "none":
        if not secret or not hmac.compare_digest(secret, client_secret_for(client_id)):
            return None, None
    return client_id, client


# --- brute-force protection and single-use codes -----------------------------

_failures: dict[str, deque] = defaultdict(deque)
_used_codes: dict[str, float] = {}
FAIL_WINDOW, FAIL_LIMIT, GLOBAL_FAIL_LIMIT = 900, 5, 20


def _prune(q: deque, now: float) -> None:
    while q and q[0] < now - FAIL_WINDOW:
        q.popleft()


def locked_out(ip: str) -> bool:
    now = time.time()
    _prune(_failures[ip], now)
    _prune(_failures["*"], now)
    return len(_failures[ip]) >= FAIL_LIMIT or len(_failures["*"]) >= GLOBAL_FAIL_LIMIT


def record_failure(ip: str) -> None:
    now = time.time()
    _failures[ip].append(now)
    _failures["*"].append(now)


def consume_code(jti: str, exp: float) -> bool:
    now = time.time()
    for k in [k for k, v in _used_codes.items() if v < now]:
        del _used_codes[k]
    if jti in _used_codes:
        return False
    _used_codes[jti] = exp
    return True


def client_ip(request: Request) -> str:
    # Caddy sets X-Forwarded-For; the gateway is only reachable through it.
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "?"


# --- metadata ----------------------------------------------------------------

async def protected_resource(_: Request) -> JSONResponse:
    return JSONResponse({
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "bearer_methods_supported": ["header"],
        "resource_name": "Garmin Connect (garmin_mcp)",
    })


async def authorization_server(_: Request) -> JSONResponse:
    return JSONResponse({
        "issuer": ISSUER,
        "authorization_endpoint": f"{PUBLIC_URL}/authorize",
        "token_endpoint": f"{PUBLIC_URL}/token",
        "registration_endpoint": f"{PUBLIC_URL}/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": ["mcp"],
        "authorization_response_iss_parameter_supported": True,
    })


# --- registration ------------------------------------------------------------

def oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status,
                        headers={"Cache-Control": "no-store"})


async def register(request: Request) -> JSONResponse:
    try:
        meta = await request.json()
    except ValueError:
        return oauth_error("invalid_client_metadata", "body must be JSON")
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        return oauth_error("invalid_redirect_uri", "redirect_uris is required")
    bad = [u for u in uris if not redirect_allowed(u)]
    if bad:
        log.warning("Registration refused, redirect URI not allowed: %s "
                    "(add it to ALLOWED_REDIRECT_URIS if this is your Claude client)", bad)
        return oauth_error("invalid_redirect_uri", f"redirect URI not allowed: {bad[0]}")
    auth = meta.get("token_endpoint_auth_method", "none")
    if auth not in ("none", "client_secret_post", "client_secret_basic"):
        return oauth_error("invalid_client_metadata", f"unsupported token_endpoint_auth_method {auth}")
    issued = int(time.time())
    client_id = "gmc_" + sign("client", {"r": uris, "a": auth, "iat": issued})
    body = {
        "client_id": client_id,
        "client_id_issued_at": issued,
        "redirect_uris": uris,
        "token_endpoint_auth_method": auth,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "client_name": str(meta.get("client_name", ""))[:200],
    }
    if auth != "none":
        body["client_secret"] = client_secret_for(client_id)
        body["client_secret_expires_at"] = 0
    log.info("Registered client %r for %s", body["client_name"], uris)
    return JSONResponse(body, status_code=201, headers={"Cache-Control": "no-store"})


# --- authorization -----------------------------------------------------------

PAGE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:[0-9]{1,5})?$|^http://\[[0-9A-Fa-f:]+\](:[0-9]{1,5})?$")


def login_page_headers(redirect_uri: str) -> dict:
    # Browsers apply form-action to the redirect after the POST too, so the
    # approval page must also allow the client's registered callback origin.
    parts = urlsplit(redirect_uri)
    origin = f"{parts.scheme}://{parts.netloc}"
    form_action = "'self'" + (f" {origin}" if _ORIGIN_RE.match(origin) else "")
    csp = f"default-src 'none'; style-src 'unsafe-inline'; form-action {form_action}; frame-ancestors 'none'"
    return {**PAGE_HEADERS, "Content-Security-Policy": csp}


def login_page(req_token: str, client_label: str, redirect_uri: str, error: str = "") -> HTMLResponse:
    redirect_host = urlsplit(redirect_uri).hostname or redirect_uri
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect Garmin MCP</title>
<style>
body{{font-family:system-ui,sans-serif;background:#f4f4f2;color:#1f1f1f;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
main{{background:#fff;border-radius:12px;padding:2rem;max-width:24rem;width:90%;box-shadow:0 1px 4px rgba(0,0,0,.08)}}
h1{{font-size:1.25rem;margin:0 0 .5rem}} p{{line-height:1.45}} .muted{{color:#666;font-size:.9rem}}
input{{width:100%;box-sizing:border-box;padding:.6rem;font-size:1rem;border:1px solid #ccc;border-radius:8px}}
button{{margin-top:1rem;width:100%;padding:.65rem;font-size:1rem;border:0;border-radius:8px;background:#1f1f1f;color:#fff;cursor:pointer}}
.err{{color:#b00020}}
</style></head><body><main>
<h1>Allow access to your Garmin data?</h1>
<p><strong>{html.escape(client_label)}</strong> wants read and write access to your Garmin Connect account.</p>
<p class="muted">After approval you'll be sent back to <strong>{html.escape(redirect_host)}</strong>.</p>
{err}
<form method="post" action="/authorize">
<input type="hidden" name="req" value="{html.escape(req_token)}">
<label for="pw">Owner passphrase</label>
<input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>
<button type="submit">Approve</button>
</form></main></body></html>""", headers=login_page_headers(redirect_uri))


def error_page(message: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(f"<!DOCTYPE html><title>Error</title><p>{html.escape(message)}</p>",
                        status_code=status, headers=PAGE_HEADERS)


async def authorize_get(request: Request) -> Response:
    q = request.query_params
    client_id, redirect_uri = q.get("client_id"), q.get("redirect_uri")
    client = load_client(client_id)
    if not client:
        return error_page("Unknown client. Remove and re-add the connector.")
    if not redirect_uri or not client_redirect_ok(client, redirect_uri):
        # Never redirect to an unverified URI.
        return error_page("redirect_uri does not match the registered client.")

    def back(error: str, desc: str) -> RedirectResponse:
        params = {"error": error, "error_description": desc, "iss": ISSUER}
        if q.get("state"):
            params["state"] = q["state"]
        sep = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(f"{redirect_uri}{sep}{urlencode(params)}", status_code=302)

    if q.get("response_type") != "code":
        return back("unsupported_response_type", "only response_type=code is supported")
    if not q.get("code_challenge") or q.get("code_challenge_method", "plain") != "S256":
        return back("invalid_request", "PKCE with code_challenge_method=S256 is required")
    resource = q.get("resource")
    if resource and resource.rstrip("/") not in (RESOURCE, PUBLIC_URL):
        return back("invalid_target", "unknown resource")

    req_token = sign("authreq", {
        "c": client_id, "r": redirect_uri, "s": q.get("state"), "cc": q["code_challenge"],
        "scope": q.get("scope", "mcp"), "exp": time.time() + 600,
    })
    label = "Claude" if "claude" in (urlsplit(redirect_uri).hostname or "") else "An MCP client"
    return login_page(req_token, label, redirect_uri)


async def authorize_post(request: Request) -> Response:
    form = await request.form()
    req = verify("authreq", form.get("req"))
    if not req:
        return error_page("This login page expired. Start the connection again from Claude.")
    redirect_host = urlsplit(req["r"]).hostname or req["r"]
    label = "Claude" if "claude" in redirect_host else "An MCP client"
    ip = client_ip(request)
    if locked_out(ip):
        log.warning("Login locked out for %s", ip)
        return login_page(form["req"], label, req["r"], "Too many failed attempts. Try again in 15 minutes.")
    password = form.get("password") or ""
    if not hmac.compare_digest(password.encode(), OWNER_PASSWORD.encode()):
        record_failure(ip)
        log.warning("Wrong passphrase from %s", ip)
        return login_page(form["req"], label, req["r"], "Wrong passphrase.")

    code = sign("code", {
        "c": req["c"], "r": req["r"], "cc": req["cc"], "scope": req["scope"],
        "jti": secrets.token_urlsafe(16), "exp": time.time() + 300,
    })
    params = {"code": code, "iss": ISSUER}
    if req.get("s"):
        params["state"] = req["s"]
    sep = "&" if "?" in req["r"] else "?"
    log.info("Approved client for %s", redirect_host)
    return RedirectResponse(f"{req['r']}{sep}{urlencode(params)}", status_code=302)


# --- token -------------------------------------------------------------------

def issue_tokens(client_id: str, scope: str) -> JSONResponse:
    now = time.time()
    access = sign("access", {"c": client_id, "aud": RESOURCE, "scope": scope, "exp": now + ACCESS_TTL})
    refresh = sign("refresh", {"c": client_id, "scope": scope, "jti": secrets.token_urlsafe(8),
                               "exp": now + REFRESH_TTL})
    return JSONResponse(
        {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
         "refresh_token": refresh, "scope": scope},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


async def token(request: Request) -> JSONResponse:
    form = await request.form()
    client_id, client = authenticate_client(request, form)
    if not client:
        return oauth_error("invalid_client", "client authentication failed", 401)
    grant = form.get("grant_type")

    if grant == "authorization_code":
        code = verify("code", form.get("code"))
        if not code or code["c"] != client_id:
            return oauth_error("invalid_grant", "invalid or expired code")
        if form.get("redirect_uri") != code["r"]:
            return oauth_error("invalid_grant", "redirect_uri mismatch")
        verifier = form.get("code_verifier") or ""
        challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
        if not verifier or not hmac.compare_digest(challenge, code["cc"]):
            return oauth_error("invalid_grant", "PKCE verification failed")
        if not consume_code(code["jti"], code["exp"]):
            return oauth_error("invalid_grant", "code already used")
        return issue_tokens(client_id, code["scope"])

    if grant == "refresh_token":
        rt = verify("refresh", form.get("refresh_token"))
        if not rt or rt["c"] != client_id:
            return oauth_error("invalid_grant", "invalid or expired refresh token")
        return issue_tokens(client_id, rt["scope"])

    return oauth_error("unsupported_grant_type", f"unsupported grant_type {grant}")


# --- MCP proxy ---------------------------------------------------------------

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
              "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
FORWARD_REQUEST = {"accept", "content-type", "mcp-session-id", "mcp-protocol-version",
                   "last-event-id", "user-agent"}

upstream = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=None, write=60, pool=10))


def unauthorized(desc: str) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_token", "error_description": desc},
        status_code=401,
        headers={"WWW-Authenticate": (
            f'Bearer error="invalid_token", error_description="{desc}", '
            f'resource_metadata="{PUBLIC_URL}/.well-known/oauth-protected-resource"')},
    )


async def mcp_proxy(request: Request) -> Response:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return unauthorized("missing bearer token")
    claims = verify("access", header[7:].strip())
    if not claims or claims.get("aud") != RESOURCE:
        return unauthorized("invalid or expired token")

    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST}
    headers["authorization"] = f"Bearer {UPSTREAM_TOKEN}"
    body = await request.body()
    upstream_req = upstream.build_request(
        request.method, UPSTREAM_URL + MCP_PATH,
        params=request.query_params, headers=headers, content=body or None,
    )
    try:
        resp = await upstream.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        log.error("Upstream unreachable: %s", exc)
        return JSONResponse({"error": "upstream_unavailable"}, status_code=502)
    out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_BY_HOP}
    out_headers["X-Accel-Buffering"] = "no"
    return StreamingResponse(resp.aiter_raw(), status_code=resp.status_code, headers=out_headers,
                             background=BackgroundTask(resp.aclose))


async def healthz(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


routes = [
    Route("/.well-known/oauth-protected-resource", protected_resource),
    Route("/.well-known/oauth-protected-resource/mcp", protected_resource),
    Route("/.well-known/oauth-authorization-server", authorization_server),
    Route("/.well-known/oauth-authorization-server/mcp", authorization_server),
    Route("/register", register, methods=["POST"]),
    Route("/authorize", authorize_get, methods=["GET"]),
    Route("/authorize", authorize_post, methods=["POST"]),
    Route("/token", token, methods=["POST"]),
    Route(MCP_PATH, mcp_proxy, methods=["GET", "POST", "DELETE"]),
    Route(MCP_PATH + "/", mcp_proxy, methods=["GET", "POST", "DELETE"]),
    Route("/healthz", healthz),
]

@contextlib.asynccontextmanager
async def lifespan(_app):
    yield
    await upstream.aclose()


app = Starlette(routes=routes, lifespan=lifespan)
log.info("Gateway for %s -> %s (redirects allowed: %s%s)", RESOURCE, UPSTREAM_URL,
         ", ".join(sorted(ALLOWED_REDIRECT_URIS)), ", loopback" if ALLOW_LOOPBACK_REDIRECTS else "")
