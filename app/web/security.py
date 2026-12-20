"""Security headers and the cross-origin / host allowlists."""

from __future__ import annotations

from collections.abc import Sequence

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.web.errors import error_response, new_reference

CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "manifest-src 'self'",
        "worker-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)
PERMISSIONS_POLICY = "camera=(), geolocation=(), microphone=(), payment=(), usb=()"
HSTS = "max-age=31536000; includeSubDomains"


class SecurityHeadersMiddleware:
    """Adds the static security headers to every HTTP response, error pages included."""

    def __init__(self, app: ASGIApp, hsts: bool = False) -> None:
        self.app = app
        self.headers: dict[str, str] = {
            "Content-Security-Policy": CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "Permissions-Policy": PERMISSIONS_POLICY,
        }
        if hsts:
            self.headers["Strict-Transport-Security"] = HSTS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _hostname(host_header: str) -> str:
    """The host without its port, lower-cased; IPv6 literals keep their brackets."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1] if "]" in host else host
    return host.split(":")[0]


def host_allowed(host_header: str, allowed_hosts: Sequence[str]) -> bool:
    host = _hostname(host_header)
    if not host:
        return False
    for pattern in allowed_hosts:
        pattern = pattern.lower()
        if pattern == "*" or host == pattern:
            return True
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
    return False


class AllowedHostMiddleware:
    """Host allowlist (development may use ``*.x``; production forbids wildcards).

    Starlette's TrustedHostMiddleware answers with a bare text "Invalid host header". This one
    renders the same friendly 400 page as every other error, so nothing differs on the wire.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: Sequence[str]) -> None:
        self.app = app
        self.allowed_hosts = list(allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if host_allowed(Headers(scope=scope).get("host", ""), self.allowed_hosts):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await error_response(400, new_reference())(scope, receive, send)


OWNER_PREFIX = "/owner"
OWNER_LOGIN_PATH = "/owner/login"
# The methods the owner's routes (and their catch-all) answer; anything else (TRACE, CONNECT, an
# invented one) under /owner is the standard 404 for everybody, before routing.
OWNER_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Set by ``app.web.owner_deps.get_owner`` in the request state once the owner cookie was looked up.
OWNER_RESOLVED_STATE = "owner_resolved"
_TOKEN_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_MAX_OWNER_TOKEN = 128  # app.auth.sessions.MAX_TOKEN_LENGTH (a real token has 43 characters)


def is_owner_path(path: str) -> bool:
    return path == OWNER_PREFIX or path.startswith(OWNER_PREFIX + "/")


def plausible_token(value: str | None) -> bool:
    """A cookie value that could be a session token (``secrets.token_urlsafe``); never a lookup."""
    if not value or len(value) > _MAX_OWNER_TOKEN:
        return False
    return set(value) <= _TOKEN_ALPHABET


class OwnerAreaGuardMiddleware:
    """The platform owner's area answers the standard 404 to anybody who is not a signed-in owner,
    before routing and before the body is parsed (phase I, docs/design/20-owner-dashboard-plan.md):

    * every path under ``/owner``, ``/owner/login`` included, for a method no owner route uses
      (TRACE, CONNECT, ...): no 405 and no route-specific ``Allow``;
    * every path under ``/owner`` but the sign-in page when the request carries no owner session
      cookie, or one that cannot be a token: so a malformed body (a multipart without boundary)
      is never parsed and never answers 400 where an unknown path answers 404;
    * with a plausible cookie, the request goes on (the dependencies look the session up, and
      ``require_owner`` answers 404); a 400 that comes back before that lookup ran (the body
      could not be parsed) becomes the standard 404 as well.

    The 404 is ``error_response(404, ...)``, the page every unknown path gets; this layer sits
    inside the error boundary, so the outer layers add the same security headers, request id and
    ``no-store``.
    """

    def __init__(self, app: ASGIApp, cookie_name: str) -> None:
        self.app = app
        self.cookie_name = cookie_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_owner_path(scope["path"]):
            await self.app(scope, receive, send)
            return
        if scope["method"] not in OWNER_METHODS:
            await error_response(404, new_reference())(scope, receive, send)
            return
        if scope["path"] == OWNER_LOGIN_PATH:
            await self.app(scope, receive, send)
            return
        cookies = cookie_parser(Headers(scope=scope).get("cookie", ""))
        if not plausible_token(cookies.get(self.cookie_name)):
            await error_response(404, new_reference())(scope, receive, send)
            return
        replaced = False

        async def send_or_404(message: Message) -> None:
            nonlocal replaced
            if replaced:
                return  # the body of the response that was replaced
            if (
                message["type"] == "http.response.start"
                and message["status"] == 400
                and not scope.get("state", {}).get(OWNER_RESOLVED_STATE)
            ):
                replaced = True
                await error_response(404, new_reference())(scope, receive, send)
                return
            await send(message)

        await self.app(scope, receive, send_or_404)


class DefaultCacheControlMiddleware:
    """``Cache-Control: no-store`` unless the response chose its own (static files, /sw.js).

    Pages will hold tenant data, so the safe default is that nothing is stored.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_default(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "cache-control" not in headers:
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_default)


__all__ = [
    "CSP",
    "PERMISSIONS_POLICY",
    "AllowedHostMiddleware",
    "DefaultCacheControlMiddleware",
    "OwnerAreaGuardMiddleware",
    "SecurityHeadersMiddleware",
    "host_allowed",
]
