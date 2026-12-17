#!/usr/bin/env python3
"""
Principal propagation for SAP BTP Cloud Foundry.

The MCP server never creates an identity itself, it passes on who asked:

1. The MCP client sends the user's XSUAA JWT as ``Authorization: Bearer``.
2. ``XsuaaAuthMiddleware`` validates it (signature, issuer, audience, expiry)
   and stores it in a context variable for the duration of the request.
3. ``PrincipalPropagationTokenProvider`` sends it to the BTP Destination
   service (``X-user-token``). The destination (type OAuth2SAMLBearerAssertion)
   builds a signed SAML assertion and exchanges it at Datasphere for a token
   carrying the *user's* permissions.

The provider implements the small subset of ``OAuthHandler`` the connector
uses (``get_token``), so the Datasphere connector and all tools stay unchanged.

See DEPLOYMENT_CF.md and the SAP Community blog "MCP server for SAP Datasphere:
access data as the logged-in user with principal propagation".
"""

import contextvars
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp

from auth.oauth_handler import OAuthError, OAuthToken

logger = logging.getLogger(__name__)

DEFAULT_DESTINATION_NAME = "Datasphere_Token_Exchange_MCP"
_EXPIRY_MARGIN_S = 60
_MAX_CACHE_ENTRIES = 256


class PrincipalPropagationError(OAuthError):
    """Raised when the user's identity cannot be propagated to Datasphere."""


class JwtValidationError(Exception):
    """Raised when the client's bearer token is not acceptable."""


# --------------------------------------------------------------------------
# Per-request user context
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class UserContext:
    jwt: str
    user_name: str
    exp: float
    groups: Tuple[str, ...] = ()
    # Cache namespace override. Must be derived from something an attacker cannot
    # forge (e.g. a hash of the exact token), never from unverified claims.
    namespace: Optional[str] = None


_current_user: contextvars.ContextVar[Optional[UserContext]] = contextvars.ContextVar(
    "mcp_current_user", default=None
)


def current_user() -> Optional[UserContext]:
    return _current_user.get()


def current_user_namespace() -> Optional[str]:
    """Cache namespace for the current user (None outside a user request)."""
    user = _current_user.get()
    if user is None:
        return None
    if user.namespace:
        return user.namespace
    return "u:" + hashlib.sha256(user.user_name.lower().encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# Service credentials (VCAP_SERVICES or environment)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class XsuaaCredentials:
    url: str
    clientid: str
    clientsecret: str
    xsappname: str


@dataclass(frozen=True)
class DestinationCredentials:
    url: str            # token endpoint host (uaa)
    uri: str            # destination service API host
    clientid: str
    clientsecret: str


def _vcap_credentials(label: str) -> Optional[Dict[str, Any]]:
    raw = os.getenv("VCAP_SERVICES")
    if not raw:
        return None
    try:
        services = json.loads(raw)
    except json.JSONDecodeError:
        return None
    instances = services.get(label) or []
    return (instances[0].get("credentials") or None) if instances else None


def load_xsuaa_credentials() -> XsuaaCredentials:
    c = _vcap_credentials("xsuaa") or {
        "url": os.getenv("XSUAA_URL"),
        "clientid": os.getenv("XSUAA_CLIENT_ID"),
        "clientsecret": os.getenv("XSUAA_CLIENT_SECRET"),
        "xsappname": os.getenv("XSUAA_XSAPPNAME"),
    }
    missing = [k for k in ("url", "clientid", "xsappname") if not c.get(k)]
    if missing:
        raise PrincipalPropagationError(
            "XSUAA credentials missing (%s). Bind an xsuaa service instance "
            "(VCAP_SERVICES) or set XSUAA_URL, XSUAA_CLIENT_ID, "
            "XSUAA_CLIENT_SECRET, XSUAA_XSAPPNAME." % ", ".join(missing)
        )
    return XsuaaCredentials(c["url"].rstrip("/"), c["clientid"],
                            c.get("clientsecret") or "", c["xsappname"])


def load_destination_credentials() -> DestinationCredentials:
    c = _vcap_credentials("destination") or {
        "url": os.getenv("DESTINATION_URL"),
        "uri": os.getenv("DESTINATION_URI"),
        "clientid": os.getenv("DESTINATION_CLIENT_ID"),
        "clientsecret": os.getenv("DESTINATION_CLIENT_SECRET"),
    }
    missing = [k for k in ("url", "uri", "clientid", "clientsecret") if not c.get(k)]
    if missing:
        raise PrincipalPropagationError(
            "Destination service credentials missing (%s). Bind a destination "
            "service instance (VCAP_SERVICES) or set DESTINATION_URL, "
            "DESTINATION_URI, DESTINATION_CLIENT_ID, DESTINATION_CLIENT_SECRET."
            % ", ".join(missing)
        )
    return DestinationCredentials(c["url"].rstrip("/"), c["uri"].rstrip("/"),
                                  c["clientid"], c["clientsecret"])


# --------------------------------------------------------------------------
# JWT validation (XSUAA)
# --------------------------------------------------------------------------

class XsuaaJwtValidator:
    """Validates user tokens issued by the bound XSUAA instance.

    Keys are fetched from ``<xsuaa url>/token_keys``. The ``jku`` header of an
    incoming token is deliberately ignored: trusting a URL named by the token
    would let an attacker supply their own keys.
    """

    def __init__(self, creds: XsuaaCredentials, jwks_ttl_s: int = 3600):
        self._creds = creds
        self._ttl = jwks_ttl_s
        self._keys: Dict[str, Any] = {}
        self._fetched_at = 0.0
        self._session: Optional[aiohttp.ClientSession] = None

    async def _refresh_keys(self) -> None:
        import jwt  # PyJWT

        if self._session is None:
            self._session = aiohttp.ClientSession()
        url = f"{self._creds.url}/token_keys"
        async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            r.raise_for_status()
            data = await r.json()
        keys = {}
        for jwk in data.get("keys", []):
            if jwk.get("kty") == "RSA" and jwk.get("kid"):
                keys[jwk["kid"]] = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
        if not keys:
            raise JwtValidationError("XSUAA returned no usable signing keys")
        self._keys = keys
        self._fetched_at = time.time()

    async def _key_for(self, kid: str):
        stale = time.time() - self._fetched_at > self._ttl
        if stale or kid not in self._keys:
            # Unknown kid may mean key rotation; refetch, but at most every 30 s
            # so garbage tokens cannot be used to hammer XSUAA.
            if stale or time.time() - self._fetched_at > 30:
                try:
                    await self._refresh_keys()
                except Exception as exc:
                    logger.error("Could not fetch XSUAA token keys: %s", exc)
                    if not self._keys:
                        raise JwtValidationError("token keys unavailable") from exc
        key = self._keys.get(kid)
        if key is None:
            raise JwtValidationError("unknown signing key")
        return key

    async def validate(self, token: str) -> UserContext:
        import jwt  # PyJWT

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise JwtValidationError("malformed token") from exc
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise JwtValidationError("unsupported token algorithm")
        key = await self._key_for(header["kid"])
        try:
            claims = jwt.decode(
                token, key, algorithms=["RS256"],
                options={"require": ["exp", "iss"], "verify_aud": False},
                leeway=10,
            )
        except jwt.ExpiredSignatureError as exc:
            raise JwtValidationError("token expired") from exc
        except jwt.PyJWTError as exc:
            raise JwtValidationError("invalid token") from exc

        iss = str(claims.get("iss", "")).rstrip("/")
        if not (iss == self._creds.url or iss.startswith(self._creds.url + "/")):
            raise JwtValidationError("unexpected issuer")

        aud = claims.get("aud") or []
        aud = [aud] if isinstance(aud, str) else list(aud)
        accepted = {self._creds.clientid, self._creds.xsappname}
        if not (accepted & set(aud) or claims.get("cid") in accepted
                or claims.get("client_id") in accepted):
            raise JwtValidationError("token was not issued for this application")

        user_name = claims.get("user_name")
        if not user_name:
            raise JwtValidationError("token carries no user (user_name claim missing)")

        groups = tuple(claims.get("xs.system.attributes", {})
                       .get("xs.saml.groups", []) or [])
        if "sac" not in groups:
            logger.warning(
                "Token for %s has no SAML group 'sac' -- Datasphere will reject the "
                "propagated identity (see blog step 4: add Groups=sac in IAS).",
                user_name,
            )
        return UserContext(jwt=token, user_name=str(user_name),
                           exp=float(claims["exp"]), groups=groups)

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None


# --------------------------------------------------------------------------
# Destination service -> Datasphere token
# --------------------------------------------------------------------------

class PrincipalPropagationTokenProvider:
    """Drop-in for ``OAuthHandler`` in ``DatasphereAuthConnector``.

    ``get_token()`` returns a Datasphere token for the user of the *current
    request*. Tokens are cached per user and never outlive the user's own JWT.
    """

    def __init__(self, creds: DestinationCredentials,
                 destination_name: str = DEFAULT_DESTINATION_NAME):
        self._creds = creds
        self._destination = destination_name
        self._session: Optional[aiohttp.ClientSession] = None
        self._service_token: Optional[Tuple[str, float]] = None
        self._cache: Dict[str, Tuple[OAuthToken, float]] = {}
        self._stats = {"exchanges": 0, "cache_hits": 0}

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _get_service_token(self) -> str:
        if self._service_token and self._service_token[1] > time.time():
            return self._service_token[0]
        # client_secret_post: BTP client ids contain '!' and '|' which break
        # when URL-encoded into HTTP Basic credentials.
        async with self._http().post(
            f"{self._creds.url}/oauth/token",
            data={"grant_type": "client_credentials",
                  "client_id": self._creds.clientid,
                  "client_secret": self._creds.clientsecret},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            if r.status != 200:
                raise PrincipalPropagationError(
                    f"Destination service token request failed (HTTP {r.status})")
            data = await r.json()
        ttl = int(data.get("expires_in", 300))
        self._service_token = (data["access_token"], time.time() + ttl - _EXPIRY_MARGIN_S)
        return self._service_token[0]

    async def get_token(self, force_refresh: bool = False) -> OAuthToken:
        user = current_user()
        if user is None:
            raise PrincipalPropagationError(
                "No authenticated user for this request (principal propagation "
                "needs the user's XSUAA token).")
        key = hashlib.sha256(user.jwt.encode()).hexdigest()
        if not force_refresh:
            hit = self._cache.get(key)
            if hit and hit[1] > time.time():
                self._stats["cache_hits"] += 1
                return hit[0]

        token = await self._exchange(user)
        self._stats["exchanges"] += 1
        # Never outlive the user's own token or the exchanged token.
        valid_until = min(time.time() + token.expires_in - _EXPIRY_MARGIN_S, user.exp)
        if len(self._cache) >= _MAX_CACHE_ENTRIES:
            now = time.time()
            self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
            if len(self._cache) >= _MAX_CACHE_ENTRIES:
                self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (token, valid_until)
        return token

    async def _exchange(self, user: UserContext) -> OAuthToken:
        svc_token = await self._get_service_token()
        url = (f"{self._creds.uri}/destination-configuration/v1/destinations/"
               f"{quote(self._destination, safe='')}")
        async with self._http().get(
            url,
            headers={"Authorization": f"Bearer {svc_token}",
                     "X-user-token": user.jwt},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            body = await r.text()
            if r.status != 200:
                logger.error("Destination lookup failed: HTTP %s %s", r.status, body[:500])
                raise PrincipalPropagationError(
                    f"Destination '{self._destination}' lookup failed (HTTP {r.status}). "
                    "See the troubleshooting table in DEPLOYMENT_CF.md.")
            data = json.loads(body)

        tokens: List[Dict[str, Any]] = data.get("authTokens") or []
        if not tokens:
            raise PrincipalPropagationError(
                f"Destination '{self._destination}' returned no auth token. "
                "Check that its Authentication is OAuth2SAMLBearerAssertion.")
        first = tokens[0]
        if first.get("error"):
            # e.g. "Cannot determine user to propagate", "Bad credentials", ...
            logger.error("Destination token exchange error: %s", first["error"])
            raise PrincipalPropagationError(
                f"Token exchange for the user failed: {first['error']}")
        value = first.get("value")
        if not value:
            raise PrincipalPropagationError("Destination returned an empty token")
        return OAuthToken(
            access_token=value,
            token_type=first.get("type") or "Bearer",
            expires_in=int(first.get("expires_in") or 300),
        )

    def get_health_status(self) -> Dict[str, Any]:
        return {"mode": "principal_propagation", "destination": self._destination,
                "cached_user_tokens": len(self._cache), **self._stats}

    async def revoke_token(self) -> None:
        """Called by the connector on close: drop all cached user tokens."""
        self._cache.clear()
        self._service_token = None

    async def close(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None


# --------------------------------------------------------------------------
# Token passthrough (Datasphere "Interactive Usage" / authorization code)
# --------------------------------------------------------------------------

class PassthroughValidator:
    """Accepts a Datasphere access token obtained by the MCP client itself.

    The client logs in at Datasphere (OAuth authorization code, client of type
    "Interactive Usage") and sends the resulting token as Bearer. The server
    cannot verify its signature, so it does **not** trust it: Datasphere
    validates the token on every call it is forwarded with. Locally we only
    require a JWT that has not expired. The expiry check matters because tool
    results are cached per token; an expired token must not be able to read
    entries cached while it was still valid.
    """

    def __init__(self, authorization_server: Optional[str] = None):
        self.authorization_server = (authorization_server or "").rstrip("/") or None

    async def validate(self, token: str) -> UserContext:
        import jwt  # PyJWT

        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise JwtValidationError("token is not a JWT") from exc
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)):
            raise JwtValidationError("token has no expiry")
        if exp < time.time():
            raise JwtValidationError("token expired")
        user = str(claims.get("user_name") or claims.get("email")
                   or claims.get("sub") or "unknown")
        digest = hashlib.sha256(token.encode()).hexdigest()[:16]
        return UserContext(jwt=token, user_name=user, exp=float(exp),
                           namespace="t:" + digest)

    async def close(self) -> None:
        pass


class PassthroughTokenProvider:
    """``OAuthHandler`` stand-in that hands the client's own token to Datasphere."""

    def __init__(self):
        self._stats = {"forwarded": 0}

    async def get_token(self, force_refresh: bool = False) -> OAuthToken:
        user = current_user()
        if user is None:
            raise PrincipalPropagationError(
                "No authenticated user for this request (send the Datasphere "
                "access token as Bearer).")
        self._stats["forwarded"] += 1
        return OAuthToken(access_token=user.jwt, token_type="Bearer",
                          expires_in=max(1, int(user.exp - time.time())))

    def get_health_status(self) -> Dict[str, Any]:
        return {"mode": "token_passthrough", **self._stats}

    async def revoke_token(self) -> None:
        pass

    async def close(self) -> None:
        pass


# --------------------------------------------------------------------------
# ASGI middleware
# --------------------------------------------------------------------------

class XsuaaAuthMiddleware:
    """Pure-ASGI bearer-token check that publishes the user to the request context.

    ``/health``, ``/.well-known/*`` and the OAuth endpoints stay open.
    """

    OPEN_PREFIXES = ("/health", "/.well-known/",
                     # OAuth proxy mode: login endpoints must be reachable without a token
                     "/authorize", "/token", "/register", "/revoke", "/oauth/callback")

    def __init__(self, app, validator: XsuaaJwtValidator):
        self.app = app
        self.validator = validator

    async def _reject(self, scope, send, status: int, message: str):
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode()
        proto = headers.get(b"x-forwarded-proto", scope.get("scheme", "https").encode()).decode()
        challenge = 'Bearer error="invalid_token"' if status == 401 else "Bearer"
        if host:
            challenge += (f', resource_metadata="{proto}://{host}'
                          '/.well-known/oauth-protected-resource"')
        body = json.dumps({"error": message}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"www-authenticate", challenge.encode()),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(self.OPEN_PREFIXES):
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode()
        if not auth.lower().startswith("bearer ") or not auth[7:].strip():
            return await self._reject(scope, send, 401, "missing bearer token")
        try:
            user = await self.validator.validate(auth[7:].strip())
        except JwtValidationError as exc:
            logger.warning("Rejected request: %s", exc)
            return await self._reject(scope, send, 401, str(exc))

        ctx = _current_user.set(user)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user.reset(ctx)
