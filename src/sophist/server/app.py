"""FastAPI app factory and lifecycle."""

from __future__ import annotations

import secrets
from pathlib import Path

import structlog
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import HTMLResponse, Response
from starlette.types import Scope

from ..context import Context
from .routes_api import build_api_router
from .routes_ws import build_ws_router
from .security import LocalGuard, allowed_hosts_for, render_index

logger = structlog.get_logger(__name__)


class RevalidatingStaticFiles(StaticFiles):
    """StaticFiles that makes browsers revalidate every asset.

    The UI is unbundled ES modules; app.js imports its siblings without a
    version query, so heuristic freshness can pin stale modules across an
    upgrade. ``no-cache`` forces an ETag round-trip (a cheap 304 on
    localhost) instead.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(ctx: Context, static_dir: Path) -> FastAPI:
    app = FastAPI(
        title="Sophist",
        description="Local conversation analysis from a configurable viewpoint",
        version="0.1.0",
    )

    # Per-launch token for writes and the WebSocket; see server/security.py.
    token = secrets.token_urlsafe(32)
    app.state.session_token = token
    server_cfg = ctx.config.server
    allowed_hosts = allowed_hosts_for(server_cfg.host)
    if allowed_hosts is None:
        logger.warning(
            "server.wildcard_bind",
            host=server_cfg.host,
            hint="Anyone who can reach this port can open the UI. Set server.auth_token.",
        )
    app.add_middleware(
        LocalGuard,
        token=token,
        allowed_hosts=allowed_hosts,
        auth_token=server_cfg.auth_token,
    )

    app.include_router(build_api_router(ctx), prefix="/api")
    app.include_router(build_ws_router(ctx))

    # Static files at /. index.html is the chat UI; it's served here rather
    # than by StaticFiles so it can carry the token.
    index = static_dir / "index.html"
    if index.exists():

        @app.get("/", include_in_schema=False)
        @app.get("/index.html", include_in_schema=False)
        async def index_page() -> HTMLResponse:
            html = render_index(index.read_text(encoding="utf-8"), token)
            return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    if static_dir.exists():
        app.mount("/", RevalidatingStaticFiles(directory=static_dir, html=True), name="static")

    return app
