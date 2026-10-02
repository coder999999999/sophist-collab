"""Local-only request guard for the web UI server.

Binding to 127.0.0.1 keeps other machines out, but not other web pages:
any site open in the user's browser can reach localhost. This guard is
the one place that decides what a request may do.

- Host allowlist on every request. Stops DNS rebinding: a page on
  attacker.example re-pointed at 127.0.0.1 still sends its own Host.
- Writes (/api/* other than GET/HEAD/OPTIONS) and the WebSocket need the
  per-launch token and, when the browser sends one, a same-origin Origin.
  The token is injected into index.html (see ``render_index``); a page on
  another origin can't read it, and a custom header forces a CORS
  preflight that this server never answers.
- Read-only GETs need only the Host check, so ``curl localhost:8765/api/state``
  keeps working. Cross-origin pages can send them but can't read the reply.
- ``server.auth_token`` (optional, for LAN binds): every request needs a
  ``sophist_auth`` cookie equal to it. Visit any page once with
  ``?auth=<token>`` to set it.
"""

from __future__ import annotations

import hmac
import json
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit

import structlog
from starlette.types import ASGIApp, Receive, Scope, Send

logger = structlog.get_logger(__name__)

TOKEN_META = "sophist-token"
TOKEN_HEADER = "x-sophist-token"
AUTH_COOKIE = "sophist_auth"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# The name `sophist start` opens. Browsers resolve every *.localhost name to
# loopback without asking DNS (RFC 6761), so no attacker can point one at
# us: the Host check accepts the whole suffix.
APP_HOST = "sophist.localhost"
_WILDCARD_BINDS = frozenset({"0.0.0.0", "::", ""})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def allowed_hosts_for(bind_host: str) -> frozenset[str] | None:
    """Host names the server answers to; None means any (wildcard bind)."""
    host = bind_host.strip().lower().strip("[]")
    if host in _WILDCARD_BINDS:
        return None
    return LOOPBACK_HOSTS | {host}


def _hostname(netloc: str) -> str:
    """'localhost:8765' → 'localhost', '[::1]:8765' → '::1'."""
    return (urlsplit(f"//{netloc}").hostname or "").lower()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class LocalGuard:
    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str,
        allowed_hosts: frozenset[str] | None,
        auth_token: str | None = None,
    ) -> None:
        self.app = app
        self.token = token
        self.allowed_hosts = allowed_hosts
        self.auth_token = auth_token or None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        host = headers.get("host", "")
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        path: str = scope["path"]

        problem = self._check(kind, scope.get("method", ""), path, host, headers, query)
        if problem is None:
            await self.app(scope, receive, send)
            return
        if isinstance(problem, str):  # "set-auth-cookie"
            await self._set_auth_cookie(path, query, send)
            return
        status, detail = problem
        logger.warning("server.request_refused", type=kind, path=path, host=host, reason=detail)
        if kind == "websocket":
            # Closing before accept makes the server refuse the handshake (403).
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": detail}).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    def _check(
        self,
        kind: str,
        method: str,
        path: str,
        host: str,
        headers: dict[str, str],
        query: dict[str, list[str]],
    ) -> tuple[int, str] | str | None:
        name = _hostname(host)
        if self.allowed_hosts is not None and name not in self.allowed_hosts and not name.endswith(".localhost"):
            return 400, f"Invalid Host header. Open Sophist at http://{APP_HOST}:<port>."

        if self.auth_token is not None:
            given = query.get("auth", [""])[0]
            if kind == "http" and given and _same(given, self.auth_token):
                return "set-auth-cookie"
            cookie = SimpleCookie(headers.get("cookie", ""))
            morsel = cookie.get(AUTH_COOKIE)
            if morsel is None or not _same(morsel.value, self.auth_token):
                return 401, "server.auth_token is set: open Sophist once with ?auth=<token>."

        needs_token = kind == "websocket" or (path.startswith("/api/") and method not in _SAFE_METHODS)
        if not needs_token:
            return None

        origin = headers.get("origin")
        if origin is not None and (urlsplit(origin).netloc.lower() != host.lower() or not host):
            return 403, "Cross-origin request refused."
        given = headers.get(TOKEN_HEADER, "") if kind == "http" else query.get("token", [""])[0]
        if not given or not _same(given, self.token):
            return 403, "Missing or stale session token. Reload the Sophist page."
        return None

    async def _set_auth_cookie(self, path: str, query: dict[str, list[str]], send: Send) -> None:
        rest = {k: v for k, v in query.items() if k != "auth"}
        location = path + (f"?{urlencode(rest, doseq=True)}" if rest else "")
        cookie = f"{AUTH_COOKIE}={self.auth_token}; Path=/; HttpOnly; SameSite=Strict"
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [
                (b"location", location.encode("latin-1")),
                (b"set-cookie", cookie.encode("latin-1")),
                (b"content-length", b"0"),
            ],
        })
        await send({"type": "http.response.body", "body": b""})


def render_index(html: str, token: str) -> str:
    """index.html with the per-launch token as a <meta> tag."""
    meta = f'<meta name="{TOKEN_META}" content="{token}" />'
    return html.replace("</head>", f"  {meta}\n</head>", 1)
