#!/usr/bin/env python3
"""
OAuth proxy mode: the MCP server holds ONE fixed Datasphere OAuth client
(client id + secret, purpose "Interactive Usage") and every user must log in first.

    MCP client ──OAuth──► this server ──OAuth (fixed client id/secret)──► Datasphere
                          (authorization server for the MCP client)      (user logs in here)

* The MCP client discovers this server's OAuth endpoints (RFC 9728/8414), registers
  itself (RFC 7591) and sends the user to ``/authorize``. No Datasphere credentials
  are needed on the client side.
* ``/authorize`` redirects the user's browser to Datasphere's authorization endpoint
  using the server's client. After login Datasphere returns to ``/oauth/callback``.
* The server exchanges the Datasphere code for the *user's* tokens, keeps them in
  memory and gives the MCP client its own opaque token. On every MCP request the
  server maps that token to the user's Datasphere token (refreshing it when due).

The OAuth protocol endpoints (/authorize, /token, /register, /revoke, metadata, PKCE)
come from the MCP SDK; this module supplies the provider behind them.

State is held in memory: restarting or scaling to several instances logs users out.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

import aiohttp
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, RegistrationError, TokenError, construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import PlainTextResponse, RedirectResponse

from auth.principal_propagation import JwtValidationError, UserContext

logger = logging.getLogger(__name__)

ACCESS_TOKEN_TTL_S = 3600
CODE_TTL_S = 300
PENDING_TTL_S = 600
REFRESH_MARGIN_S = 60
MAX_SESSIONS = 1000
MAX_REDIRECT_URIS = 5
MAX_CLIENT_NAME = 100

# Redirect URIs an MCP client may register. Without a restriction anyone could register a
# client and receive authorization codes of users who log in through it.
DEFAULT_ALLOWED_REDIRECTS = (
    "http://localhost:*",
    "http://127.0.0.1:*",
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)


def redirect_uri_allowed(uri: str, patterns) -> bool:
    """Exact scheme/host match; ``:*`` allows any port; a path in the pattern must match.

    Parsed rather than wildcard-matched on purpose: ``http://localhost:1@evil.example/``
    starts with ``http://localhost:`` but its host is evil.example.
    """
    try:
        cand = urlparse(uri)
        cand_port = cand.port
    except ValueError:
        return False
    if cand.username or cand.password or cand.fragment or not cand.hostname:
        return False
    for pattern in patterns:
        scheme, _, rest = pattern.partition("://")
        netloc, slash, path = rest.partition("/")
        host, _, port = netloc.partition(":")
        if cand.scheme != scheme or cand.hostname.lower() != host.lower():
            continue
        if port and port != "*" and str(cand_port) != port:
            continue
        if not port and cand_port is not None:
            continue
        if slash and cand.path != "/" + path:
            continue
        return True
    return False


@dataclass
class _Session:
    id: str
    client_id: str
    user: str
    ds_access: str
    ds_refresh: Optional[str]
    ds_expires_at: float
    access_token: str = ""
    refresh_token: str = ""
    access_expires_at: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _user_from_token(token: str) -> str:
    """Display name only (logging). Never used for any access decision."""
    try:
        import jwt
        c = jwt.decode(token, options={"verify_signature": False})
        return str(c.get("user_name") or c.get("email") or c.get("sub") or "unknown")
    except Exception:
        return "unknown"


class DatasphereOAuthProvider:
    def __init__(self, *, client_id: str, client_secret: str, authorize_url: str,
                 token_url: str, public_url: str,
                 allowed_redirects=DEFAULT_ALLOWED_REDIRECTS):
        self._cid, self._secret = client_id, client_secret
        self._authorize_url, self._token_url = authorize_url, token_url
        self.public_url = public_url.rstrip("/")
        self.callback_url = self.public_url + "/oauth/callback"
        self._allowed = tuple(allowed_redirects)
        # Client registrations are stateless: the client id carries the registration and a
        # signature, so they survive restarts (clients cache their id and do not re-register).
        # The key is derived from the fixed Datasphere client secret; rotating that secret
        # invalidates all registrations, which is the right behaviour.
        self._reg_key = hmac.new(client_secret.encode(), b"mcp-client-registration-v1",
                                 hashlib.sha256).digest()
        self._pending: Dict[str, Tuple[str, AuthorizationParams, float]] = {}
        self._codes: Dict[str, Tuple[AuthorizationCode, Dict[str, Any]]] = {}
        self._sessions: Dict[str, _Session] = {}
        self._by_access: Dict[str, str] = {}
        self._by_refresh: Dict[str, str] = {}
        self._http: Optional[aiohttp.ClientSession] = None

    # -- helpers ------------------------------------------------------------

    def _session_http(self) -> aiohttp.ClientSession:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        return self._http

    def _prune(self) -> None:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] + PENDING_TTL_S > now}
        self._codes = {k: v for k, v in self._codes.items() if v[0].expires_at > now}

    async def _ds_token_request(self, form: Dict[str, str]) -> Dict[str, Any]:
        # client_secret_post: BTP client ids contain '!' and '|', which break in HTTP Basic.
        data = {**form, "client_id": self._cid, "client_secret": self._secret}
        async with self._session_http().post(
            self._token_url, data=data, timeout=aiohttp.ClientTimeout(total=20)
        ) as r:
            body = await r.text()
            if r.status != 200:
                logger.error("Datasphere token endpoint: HTTP %s %s", r.status, body[:300])
                raise RuntimeError(f"Datasphere token endpoint returned HTTP {r.status}")
            import json
            return json.loads(body)

    def _issue(self, s: _Session) -> OAuthToken:
        for table, old in ((self._by_access, s.access_token), (self._by_refresh, s.refresh_token)):
            table.pop(old, None)
        s.access_token = secrets.token_urlsafe(32)
        s.refresh_token = secrets.token_urlsafe(32)
        s.access_expires_at = time.time() + ACCESS_TOKEN_TTL_S
        self._by_access[s.access_token] = s.id
        self._by_refresh[s.refresh_token] = s.id
        return OAuthToken(access_token=s.access_token, token_type="Bearer",
                          expires_in=ACCESS_TOKEN_TTL_S, refresh_token=s.refresh_token)

    def _drop(self, s: _Session) -> None:
        self._sessions.pop(s.id, None)
        self._by_access.pop(s.access_token, None)
        self._by_refresh.pop(s.refresh_token, None)

    async def _refresh_datasphere(self, s: _Session) -> None:
        if not s.ds_refresh:
            raise RuntimeError("no Datasphere refresh token")
        data = await self._ds_token_request(
            {"grant_type": "refresh_token", "refresh_token": s.ds_refresh})
        s.ds_access = data["access_token"]
        s.ds_refresh = data.get("refresh_token") or s.ds_refresh
        s.ds_expires_at = time.time() + int(data.get("expires_in", 3600))

    # -- OAuthAuthorizationServerProvider -----------------------------------

    # -- stateless client registration --------------------------------------

    @staticmethod
    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    @staticmethod
    def _unb64(text: str) -> bytes:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))

    def _sign(self, payload: str) -> str:
        return self._b64(hmac.new(self._reg_key, payload.encode(), hashlib.sha256).digest()[:16])

    def _derived_secret(self, client_id: str) -> str:
        return hmac.new(self._reg_key, b"secret:" + client_id.encode(),
                        hashlib.sha256).hexdigest()

    async def get_client(self, client_id: str):
        try:
            payload, signature = client_id.rsplit(".", 1)
            if not hmac.compare_digest(self._sign(payload), signature):
                return None
            reg = json.loads(self._unb64(payload))
            uris = list(reg["r"])
            method = reg.get("m") or "client_secret_post"
        except Exception:
            return None
        # A policy tightened after registration must also apply to existing registrations.
        if not uris or not all(redirect_uri_allowed(u, self._allowed) for u in uris):
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            client_secret=None if method == "none" else self._derived_secret(client_id),
            redirect_uris=uris, client_name=reg.get("n"),
            token_endpoint_auth_method=method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"])

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if (not uris or len(uris) > MAX_REDIRECT_URIS
                or not all(redirect_uri_allowed(u, self._allowed) for u in uris)):
            logger.warning(
                "Client registration rejected: redirect_uris %s not allowed. To permit this "
                "client, add its callback URL to MCP_ALLOWED_REDIRECT_URIS (comma-separated).",
                uris)
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="redirect_uri not allowed (see MCP_ALLOWED_REDIRECT_URIS)")
        method = client_info.token_endpoint_auth_method or "client_secret_post"
        reg = {"r": uris, "m": method}
        if client_info.client_name:
            reg["n"] = client_info.client_name[:MAX_CLIENT_NAME]
        payload = self._b64(json.dumps(reg, separators=(",", ":")).encode())
        # The SDK returns this very object to the client: replace its random id/secret with
        # the signed, self-describing id and the secret derived from it.
        client_info.client_id = f"{payload}.{self._sign(payload)}"
        client_info.client_secret = (None if method == "none"
                                     else self._derived_secret(client_info.client_id))

    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        self._prune()
        pending_id = secrets.token_urlsafe(24)
        self._pending[pending_id] = (client.client_id, params, time.time())
        sep = "&" if "?" in self._authorize_url else "?"
        return self._authorize_url + sep + urlencode({
            "response_type": "code", "client_id": self._cid,
            "redirect_uri": self.callback_url, "state": pending_id})

    async def handle_callback(self, request) -> Any:
        """Datasphere redirects the user's browser back here after login."""
        pending = self._pending.pop(request.query_params.get("state", ""), None)
        if pending is None or pending[2] + PENDING_TTL_S < time.time():
            return PlainTextResponse("Login expired or unknown. Start again from your MCP client.",
                                     status_code=400)
        _, params, _ = pending
        client_redirect = str(params.redirect_uri)

        def back(**kw):
            return RedirectResponse(
                construct_redirect_uri(client_redirect, state=params.state, **kw), status_code=302)

        if request.query_params.get("error"):
            return back(error="access_denied",
                        error_description=request.query_params["error"][:200])
        code = request.query_params.get("code")
        if not code:
            return back(error="invalid_request")
        try:
            data = await self._ds_token_request({
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": self.callback_url})
        except Exception as exc:
            logger.error("Datasphere code exchange failed: %s", exc)
            return back(error="server_error")

        our_code = secrets.token_urlsafe(32)
        self._codes[our_code] = (
            AuthorizationCode(
                code=our_code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL_S,
                client_id=pending[0], code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject=_user_from_token(data["access_token"])),
            {"access": data["access_token"], "refresh": data.get("refresh_token"),
             "expires_in": int(data.get("expires_in", 3600))})
        return back(code=our_code)

    async def load_authorization_code(self, client, authorization_code: str):
        entry = self._codes.get(authorization_code)
        if not entry or entry[0].client_id != client.client_id or entry[0].expires_at < time.time():
            return None
        return entry[0]

    async def exchange_authorization_code(self, client, authorization_code) -> OAuthToken:
        entry = self._codes.pop(authorization_code.code, None)   # single use
        if entry is None:
            raise TokenError(error="invalid_grant", error_description="code already used")
        tokens = entry[1]
        if len(self._sessions) >= MAX_SESSIONS:
            self._drop(next(iter(self._sessions.values())))
        s = _Session(id=secrets.token_hex(16), client_id=client.client_id,
                     user=authorization_code.subject or "unknown",
                     ds_access=tokens["access"], ds_refresh=tokens["refresh"],
                     ds_expires_at=time.time() + tokens["expires_in"])
        self._sessions[s.id] = s
        logger.info("User logged in via Datasphere: %s", s.user)
        return self._issue(s)

    async def load_refresh_token(self, client, refresh_token: str):
        s = self._sessions.get(self._by_refresh.get(refresh_token, ""))
        if not s or s.client_id != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=s.client_id, scopes=[], subject=s.user)

    async def exchange_refresh_token(self, client, refresh_token, scopes) -> OAuthToken:
        s = self._sessions.get(self._by_refresh.get(refresh_token.token, ""))
        if s is None:
            raise TokenError(error="invalid_grant")
        async with s.lock:
            try:
                await self._refresh_datasphere(s)
            except Exception as exc:
                logger.warning("Datasphere refresh failed for %s: %s", s.user, exc)
                self._drop(s)
                raise TokenError(error="invalid_grant",
                                 error_description="login expired, sign in again")
            return self._issue(s)

    async def load_access_token(self, token: str):
        s = self._sessions.get(self._by_access.get(token, ""))
        if not s or s.access_expires_at < time.time():
            return None
        return AccessToken(token=token, client_id=s.client_id, scopes=[],
                           expires_at=int(s.access_expires_at), subject=s.user)

    async def revoke_token(self, token) -> None:
        s = self._sessions.get(self._by_access.get(token.token, "")
                               or self._by_refresh.get(token.token, ""))
        if s:
            self._drop(s)

    async def close(self) -> None:
        if self._http:
            await self._http.close()
            self._http = None

    # -- used by the request middleware -------------------------------------

    async def user_for_access_token(self, token: str) -> UserContext:
        s = self._sessions.get(self._by_access.get(token, ""))
        if not s or s.access_expires_at < time.time():
            raise JwtValidationError("invalid or expired token")
        if s.ds_expires_at - time.time() < REFRESH_MARGIN_S:
            async with s.lock:
                if s.ds_expires_at - time.time() < REFRESH_MARGIN_S:
                    try:
                        await self._refresh_datasphere(s)
                    except Exception as exc:
                        logger.warning("Datasphere refresh failed for %s: %s", s.user, exc)
                        self._drop(s)
                        raise JwtValidationError("login expired, sign in again")
        return UserContext(
            jwt=s.ds_access, user_name=s.user, exp=s.ds_expires_at,
            namespace="s:" + hashlib.sha256(s.id.encode()).hexdigest()[:16])


class OAuthProxyValidator:
    """Adapter so ``XsuaaAuthMiddleware`` can use the provider."""

    def __init__(self, provider: DatasphereOAuthProvider):
        self.provider = provider
        self.authorization_server = provider.public_url

    async def validate(self, token: str) -> UserContext:
        return await self.provider.user_for_access_token(token)

    async def close(self) -> None:
        await self.provider.close()


def build_oauth_routes(provider: DatasphereOAuthProvider, mcp_path: str) -> List[Any]:
    """Protocol endpoints from the MCP SDK plus the Datasphere callback.

    The two discovery documents are served by us rather than by the SDK so that the
    issuer is one exact string everywhere. The SDK serialises a path-less URL with a
    trailing slash ("https://host/") while the resource document names the same server
    as "https://host". RFC 8414 requires the issuer to match what the client used to
    find the metadata, and strict clients stop right after fetching the metadata
    otherwise -- they never reach /register.
    """
    from mcp.server.auth.routes import (build_metadata, cors_middleware,
                                        create_auth_routes)
    from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
    from pydantic import AnyHttpUrl
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    issuer_str = provider.public_url                     # no trailing slash, used everywhere
    registration = ClientRegistrationOptions(enabled=True)
    revocation = RevocationOptions(enabled=True)

    as_metadata = build_metadata(AnyHttpUrl(issuer_str), None, registration,
                                 revocation).model_dump(mode="json", exclude_none=True)
    as_metadata["issuer"] = issuer_str
    # PKCE-only public clients (no secret) are accepted by the token endpoint as well.
    as_metadata["token_endpoint_auth_methods_supported"] = [
        "none", "client_secret_post", "client_secret_basic"]
    resource_metadata = {
        "resource": issuer_str + mcp_path,
        "authorization_servers": [issuer_str],
        "bearer_methods_supported": ["header"],
    }

    async def as_doc(_request):
        return JSONResponse(as_metadata)

    async def resource_doc(_request):
        return JSONResponse(resource_metadata)

    cors = lambda h: cors_middleware(h, ["GET", "OPTIONS"])  # noqa: E731
    routes: List[Any] = [
        Route("/.well-known/oauth-authorization-server", endpoint=cors(as_doc),
              methods=["GET", "OPTIONS"]),
        Route("/.well-known/oauth-protected-resource" + mcp_path, endpoint=cors(resource_doc),
              methods=["GET", "OPTIONS"]),
    ]
    # Registered after ours, so our discovery documents win; the rest is SDK behaviour.
    routes += create_auth_routes(provider, issuer_url=AnyHttpUrl(issuer_str),
                                 client_registration_options=registration,
                                 revocation_options=revocation)
    routes.append(Route("/oauth/callback", endpoint=provider.handle_callback, methods=["GET"]))
    return routes
