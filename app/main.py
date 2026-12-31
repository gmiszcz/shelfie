"""FastAPI application: lifespan, CORS, routing, static frontend mount."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope

from app import __version__
from app.api.middleware import CsrfMiddleware
from app.api.router import api_router
from app.authdb import init_auth_db
from app.config import Settings, get_settings
from app.logging_config import configure_logging
from app.services import cover_fill, secret_relay


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    # Only the shared auth database is created at startup. Each user's library DB is
    # created on first access (see app.api.deps.current_user). There is no global library.
    settings.data_path.mkdir(parents=True, exist_ok=True)
    await init_auth_db(settings.auth_database_file)
    # Production cover-fill job (off unless COVER_FILL_ENABLED): a daemon thread that starts
    # after a delay, so it never delays startup or the health check.
    runner = cover_fill.start_background(settings)
    # One-time secret hand-over: drop stale payloads; after an applied transfer, check
    # Bedrock once in the background (docs/features/secret-transfer.md).
    secret_relay.on_startup(settings)
    try:
        yield
    finally:
        if runner is not None:
            await asyncio.to_thread(runner.stop, 2.0)


class SpaStaticFiles(StaticFiles):
    """Static files with a single-page-app fallback.

    A client-side route such as ``/setup?token=...`` has no file on disk; serve
    ``index.html`` so a reload or a pasted link opens the app. ``/api/*`` and real
    asset paths (with a file extension) still 404 normally.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404 or path.startswith("api") or "." in path.rsplit("/", 1)[-1]:
                raise
            response = await super().get_response("index.html", scope)
        return _with_cache_headers(path, response)


#: Vite puts a content hash in every file name under assets/, so a new build never reuses a name.
_IMMUTABLE = "public, max-age=31536000, immutable"


def _with_cache_headers(path: str, response: Response) -> Response:
    """Cache hashed assets for a year; make the HTML shell revalidate on every load.

    Without a Cache-Control header a browser (an iPhone home-screen app above all) may keep
    an old ``index.html`` that still points at the previous build, so after a deploy it runs
    old code against the new API. ``no-cache`` means "ask first": an unchanged page costs a
    304 thanks to the ETag.
    """
    path = path.replace("\\", "/")  # StaticFiles normalises with os.path (backslashes on Windows)
    if path.startswith("assets/"):
        response.headers["Cache-Control"] = _IMMUTABLE
    elif response.media_type == "text/html" or path in ("", "index.html"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def _export_bedrock_token(settings: Settings) -> None:
    """Expose the Bedrock API key from .env to boto3, which reads it from the process env.

    pydantic-settings loads .env into Settings only, not os.environ, so without this every
    Bedrock client would fall back to SSO. An env var already set wins.
    """
    token = settings.aws_bearer_token_bedrock
    if token and token.get_secret_value().strip():
        os.environ.setdefault("AWS_BEARER_TOKEN_BEDROCK", token.get_secret_value().strip())


def create_app() -> FastAPI:
    settings = get_settings()
    _export_bedrock_token(settings)
    app = FastAPI(title="Shelfie", version=__version__, lifespan=lifespan)

    app.add_middleware(CsrfMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_router)

    # In production the built frontend is served from static_dir. In dev it may not
    # exist yet (Vite serves it on :5173), so mount only when present.
    static_path = settings.static_path
    if static_path.is_dir():
        app.mount("/", SpaStaticFiles(directory=str(static_path), html=True), name="static")

    return app


app = create_app()
