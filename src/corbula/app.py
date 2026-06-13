"""FastAPI application factory."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .api.dependencies import (
    get_mount_service,
    get_thumbnail_cache,
    require_unlocked,
)
from .api.v1 import auth as auth_router
from .api.v1 import chats as chats_router
from .api.v1 import downloads as downloads_router
from .api.v1 import folders as folders_router
from .api.v1 import media as media_router
from .api.v1 import meta as meta_router
from .api.v1 import mount as mount_router
from .api.v1 import security as security_router
from .api.v1 import settings as settings_router
from .api.v1 import sync as sync_router
from .api.v1 import thumbs as thumbs_router
from .config import get_settings
from .db.session import get_database
from .logging_setup import configure_logging
from .mount.service import set_app_loop
from .telegram.client import get_client_manager

UI_DIR = Path(__file__).parent / "ui"

### Security ###
# Defence-in-depth on the (privileged) webview document. `script-src 'self'`
# blocks injected inline/remote script, and `connect-src 'self'` stops any
# injected code exfiltrating to a foreign origin — the two protections that hold
# even on a single-origin loopback app. Google Fonts is the only remote resource
# (style + font), so it is allowlisted; `'unsafe-inline'` stays on `style-src`
# only (DOM-applied styles), never on `script-src`. `'unsafe-eval'` is required
# by the pywebview native bridge, which builds `window.pywebview.api` via
# `new Function` (newer WebKitGTK enforces this CSP, unlike the bundled build);
# it permits eval only for already-allowed same-origin scripts and does not
# re-enable inline or remote script. Set on the document/static responses only,
# so the streaming media routes are untouched.
_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
        "font-src 'self' https://fonts.gstatic.com",
        "img-src 'self' data:",
        "media-src 'self'",
        "connect-src 'self'",
        "frame-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)
_SECURITY_HEADERS = {
    "Content-Security-Policy": _CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class RequestBodyTooLargeError(Exception):
    """Raised when a request body streams past the configured ceiling."""


class _MaxBodySizeMiddleware:
    """Reject oversized request bodies before they fill the upload spool.

    FastAPI reads the multipart form before the upload route runs, and
    Starlette's ``max_part_size`` does not bound *file* parts (they spool to
    disk), so a malformed/huge upload could fill the temp dir before the
    service-level size guard fires. This trusts a present ``Content-Length`` and,
    as a fallback for chunked bodies, counts the streamed bytes — returning 413
    once the cap is crossed. Only request bodies are inspected; the GET media
    streaming path carries none, so it is untouched. A present ``Content-Length``
    (every real upload client sets one) yields a clean 413; the chunked fallback
    raises mid-stream, which FastAPI's body-parser maps to 400 — still a reject
    before the spool fills.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
            await PlainTextResponse("Request body too large", status_code=413)(scope, receive, send)
            return

        received = 0

        async def capped_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RequestBodyTooLargeError
            return message

        await self.app(scope, capped_receive, send)


async def _body_too_large_handler(_: Request, __: Exception) -> Response:
    return PlainTextResponse("Request body too large", status_code=413)


class _RevalidatingStaticFiles(StaticFiles):
    """Serve UI assets with ``Cache-Control: no-cache`` + security headers.

    Without the cache header Starlette sends none, so the webview heuristically
    caches the ES modules and — under the persistent storage profile — keeps
    serving stale JS across restarts. ``no-cache`` forces a conditional
    revalidation (304 when unchanged), so edited modules always load. The CSP +
    hardening headers ride on the document (and assets) so the browser enforces
    them on the page without ever touching the ``/api`` streaming responses.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        for key, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    db = get_database()
    await db.create_all()
    await get_thumbnail_cache().startup_sweep()
    set_app_loop(asyncio.get_running_loop())
    try:
        yield
    finally:
        # Cancel any in-flight media streams so their ffmpeg/download tasks don't
        # leak as "Task was destroyed but it is pending" on shutdown.
        await media_router.shutdown_streams()
        # Always drop a live volume so a stopped app never leaves an orphaned drive.
        await get_mount_service().unmount()
        await get_client_manager().disconnect()
        await db.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Corbula",
        version=__version__,
        lifespan=_lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(_MaxBodySizeMiddleware, max_bytes=settings.max_upload_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[settings.host, "localhost"])
    app.add_exception_handler(RequestBodyTooLargeError, _body_too_large_handler)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://{settings.host}:{settings.port}"],
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )

    # Routes that expose Telegram data or mutate state are gated behind the app
    # lock
    locked = [Depends(require_unlocked)]
    api_prefix = "/api/v1"
    app.include_router(meta_router.router, prefix=api_prefix)
    app.include_router(auth_router.router, prefix=api_prefix)
    app.include_router(chats_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(folders_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(thumbs_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(media_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(downloads_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(sync_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(settings_router.router, prefix=api_prefix)
    app.include_router(security_router.router, prefix=api_prefix)
    app.include_router(mount_router.router, prefix=api_prefix)

    if UI_DIR.is_dir():
        app.mount("/", _RevalidatingStaticFiles(directory=str(UI_DIR), html=True), name="ui")

    return app
