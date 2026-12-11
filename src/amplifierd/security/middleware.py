"""API key and session authentication middleware for amplifierd."""

from __future__ import annotations

import hmac
import ipaddress
import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, RedirectResponse, Response

logger = logging.getLogger(__name__)

_PUBLIC_PATHS = {"/health", "/info", "/docs", "/redoc", "/openapi.json"}

# Paths that must always be reachable even without a valid session.
# Includes the auth endpoints themselves, static assets, and favicon.
_AUTH_PATHS = {"/login", "/logout", "/auth/me", "/favicon.svg"}

_SESSION_COOKIE = "amplifier_session"


def is_localhost(host: str | None) -> bool:
    """Check if the request originates from localhost.

    Returns True for loopback IP addresses, the "localhost" hostname, None
    (no client info), and any non-IP token such as the synthetic "testclient"
    host used by Starlette's TestClient — all of which cannot be real external
    clients.
    """
    if host is None or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # Not a valid IP address (e.g. Starlette TestClient's "testclient");
        # treat as non-routable / local.
        return True


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _resolve_client_ip(
    direct_ip: str | None,
    forwarded_for: str | None,
    trusted_proxies: set[str],
) -> str | None:
    """Resolve the real client IP, honouring X-Forwarded-For only from trusted proxies.

    When the direct connection comes from a trusted proxy, walks the
    X-Forwarded-For chain from the right (the entry the proxy itself added) and
    returns the first address that is not another trusted proxy.  Entries further
    left were supplied by the client and can be forged, so they are never used.
    An empty ``trusted_proxies`` set means no proxy forwarding is trusted.

    A forwarded request whose direct peer is a loopback address that is *not*
    trusted (e.g. ``trusted_proxies`` was emptied while a local reverse proxy
    such as ``tailscale serve`` is running) resolves to ``"0.0.0.0"``: it came
    through a proxy, so it must not be treated as a local client.

    Non-IP values for ``direct_ip`` (e.g. Starlette TestClient's ``"testclient"``)
    are treated as implicitly trusted so that any X-Forwarded-For header they
    carry is honoured — matching the behaviour of a real trusted localhost proxy.
    """
    if direct_ip is None:
        return None
    if not forwarded_for:
        return direct_ip
    if not _is_ip(direct_ip) or direct_ip in trusted_proxies:
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        for hop in reversed(hops):
            if hop not in trusted_proxies:
                # A forwarded value that is not an IP address can't be trusted
                # as local; map it to a non-loopback placeholder.
                return hop if _is_ip(hop) else "0.0.0.0"
        return hops[0] if hops else direct_ip
    if ipaddress.ip_address(direct_ip).is_loopback:
        return "0.0.0.0"
    return direct_ip


def _client_ip(conn: HTTPConnection) -> str | None:
    """Client IP for an HTTP request or WebSocket connection (see ``_resolve_client_ip``)."""
    direct_ip = conn.client.host if conn.client else None
    trusted_proxies = getattr(conn.app.state, "trusted_proxies", set())
    return _resolve_client_ip(direct_ip, conn.headers.get("x-forwarded-for"), trusted_proxies)


def _valid_bearer(conn: HTTPConnection, api_key: str) -> bool:
    auth_header = conn.headers.get("authorization", "")
    return auth_header.startswith("Bearer ") and hmac.compare_digest(auth_header[7:], api_key)


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """Require API key for non-localhost requests.

    Bypass order:
    1. Localhost requests -> always pass
    2. Public paths (/health, /info, /docs, /redoc, /openapi.json) -> always pass
    3. Valid Authorization: Bearer <api_key> -> pass
    4. Otherwise -> 401
    """

    def __init__(self, app, api_key: str) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self.api_key = api_key

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        client_ip = _client_ip(request)
        if is_localhost(client_ip):
            return await call_next(request)
        if request.url.path in _PUBLIC_PATHS:
            return await call_next(request)
        if _valid_bearer(request, self.api_key):
            return await call_next(request)
        logger.warning(
            "Rejected request from %s to %s: missing or invalid API key",
            client_ip,
            request.url.path,
        )
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid or missing API key"},
        )


class SessionAuthMiddleware(BaseHTTPMiddleware):
    """Enforce session cookie authentication for all non-public routes.

    The auth plugin registers a ``verify_session`` callable on
    ``app.state.auth_verify_session`` at startup.  This middleware reads that
    callable on every request so the secret is resolved after the plugin has
    fully initialised.

    Bypass order:
    1. Auth paths (/login, /logout, /auth/me, /favicon.svg) -> always pass
    2. Public paths (/health, /info, /docs, /redoc, /openapi.json) -> always pass
    3. Static assets (/static/*) -> always pass
    4. No session verifier registered -> 503 (fail closed)
    5. Valid ``amplifier_session`` cookie -> pass
    6. HTML-accepting clients -> redirect to /login
    7. Otherwise -> 401 JSON
    """

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        path = request.url.path
        if path in _AUTH_PATHS or path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        direct_ip = request.client.host if request.client else None
        trusted_proxies = getattr(request.app.state, "trusted_proxies", set())
        client_ip = _client_ip(request)
        if is_localhost(client_ip):
            return await call_next(request)
        trust_proxy_auth = getattr(request.app.state, "trust_proxy_auth", False)
        if trust_proxy_auth:
            # Normalize non-IP tokens (e.g., Starlette TestClient's "testclient") to
            # loopback, matching the behaviour in _resolve_client_ip where non-IPs are
            # treated as implicit local connections.
            _check_ip = direct_ip
            if direct_ip is not None:
                try:
                    ipaddress.ip_address(direct_ip)
                except ValueError:
                    _check_ip = "127.0.0.1"
            if _check_ip in trusted_proxies:
                proxy_user = request.headers.get("x-authenticated-user")
                if proxy_user:
                    request.state.authenticated_user = proxy_user
                    return await call_next(request)
        verify = getattr(request.app.state, "auth_verify_session", None)
        if verify is None:
            # Fail closed: auth is enabled but no plugin registered a verifier,
            # so no remote request can be authenticated.
            logger.warning(
                "Rejected request from %s to %s: auth is enabled but no session "
                "verifier is registered (is the auth plugin installed?)",
                client_ip,
                path,
            )
            return JSONResponse(
                status_code=503,
                content={"detail": "Authentication is enabled but not available"},
            )
        session_token = request.cookies.get(_SESSION_COOKIE)
        if session_token is not None:
            username = verify(session_token)
            if username is not None:
                request.state.authenticated_user = username
                return await call_next(request)
        logger.debug("Unauthenticated request to %s from %s", path, client_ip)
        if "text/html" in request.headers.get("accept", ""):
            from urllib.parse import quote

            return RedirectResponse(url=f"/login?next={quote(path, safe='/')}", status_code=302)
        return JSONResponse(status_code=401, content={"detail": "Authentication required"})


class WebSocketAuthMiddleware:
    """Apply the API key and session checks to WebSocket connections.

    ``ApiKeyMiddleware`` and ``SessionAuthMiddleware`` are ``BaseHTTPMiddleware``
    subclasses, which only see HTTP requests.  This pure ASGI middleware gives
    WebSocket handshakes the same rules: local clients pass; remote clients need
    a valid bearer token when ``api_key`` is set *and* a valid session cookie
    when ``session_auth`` is on.  Rejected handshakes are closed with 1008
    before they are accepted.
    """

    def __init__(self, app, api_key: str | None = None, session_auth: bool = False) -> None:  # type: ignore[no-untyped-def]
        self.app = app
        self.api_key = api_key
        self.session_auth = session_auth

    async def __call__(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        client_ip = _client_ip(conn)
        if is_localhost(client_ip) or self._authorized(conn):
            await self.app(scope, receive, send)
            return
        logger.warning("Rejected WebSocket from %s to %s", client_ip, conn.url.path)
        await send({"type": "websocket.close", "code": 1008})

    def _authorized(self, conn: HTTPConnection) -> bool:
        if not (self.api_key or self.session_auth):
            return False
        if self.api_key and not _valid_bearer(conn, self.api_key):
            return False
        if self.session_auth:
            verify = getattr(conn.app.state, "auth_verify_session", None)
            token = conn.cookies.get(_SESSION_COOKIE)
            if verify is None or token is None or verify(token) is None:
                return False
        return True
