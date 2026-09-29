"""FastAPI app factory and lifecycle."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from ..context import Context
from .routes_api import build_api_router
from .routes_ws import build_ws_router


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

    app.include_router(build_api_router(ctx), prefix="/api")
    app.include_router(build_ws_router(ctx))

    # Static files at /. index.html is the chat UI.
    if static_dir.exists():
        app.mount("/", RevalidatingStaticFiles(directory=static_dir, html=True), name="static")

    return app
