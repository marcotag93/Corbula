"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import math
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .api.dependencies import (
    get_download_service,
    get_mount_service,
    get_sync_service,
    get_thumbnail_cache,
    get_update_service,
    get_upload_service,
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
from .api.v1 import tags as tags_router
from .api.v1 import thumbs as thumbs_router
from .api.v1 import updates as updates_router
from .config import get_settings
from .db.session import get_database
from .logging_setup import configure_logging
from .mount.service import set_app_loop
from .telegram.client import FloodWaitError, get_client_manager

UI_DIR = Path(__file__).parent / "ui"
logger = logging.getLogger(__name__)

_DEFAULT_BODY_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB ceiling for JSON/control bodies
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CSRF_HEADER = "x-corbula-token"

### Security ###
# Defence-in-depth on the (privileged) webview document. All fonts and assets
# are self-hosted, so every fetch directive stays `'self'`. `'unsafe-inline'`
# remains on `style-src` only (DOM-applied styles), never on `script-src`.
# `'unsafe-eval'` is required by the pywebview native bridge, which builds
# `window.pywebview.api` via `new Function`. Set on the document/static
# responses only, so the streaming media routes are untouched.
_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline'",
        "font-src 'self'",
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


def _is_upload_path(path: str) -> bool:
    return path.startswith("/api/v1/folders/") and path.endswith("/upload")


class _CsrfMiddleware:
    """Block cross-origin / forged mutations to the local loopback API.

    Safe methods (including ``GET /api/v1/media/*`` for VLC) pass through
    untouched. State-changing methods must satisfy same-origin fetch metadata /
    ``Origin`` checks and present the per-process ``X-Corbula-Token``.
    """

    def __init__(self, app: ASGIApp, *, allowed_origins: frozenset[str], token: str) -> None:
        self.app = app
        self._allowed_origins = allowed_origins
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method", "GET") not in _UNSAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        sec_fetch_site = headers.get("sec-fetch-site")
        if sec_fetch_site is not None and sec_fetch_site.strip().lower() != "same-origin":
            await PlainTextResponse("Cross-site request blocked", status_code=403)(
                scope, receive, send
            )
            return

        origin = headers.get("origin")
        if origin is not None and origin not in self._allowed_origins:
            await PlainTextResponse("Origin not allowed", status_code=403)(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if path.startswith("/api/"):
            provided = headers.get(_CSRF_HEADER, "")
            if not provided or not hmac.compare_digest(provided, self._token):
                await PlainTextResponse("Missing or invalid CSRF token", status_code=403)(
                    scope, receive, send
                )
                return

        await self.app(scope, receive, send)


class _MaxBodySizeMiddleware:
    """Reject oversized request bodies before they fill the upload spool.

    Applies ``upload_max_bytes`` only on multipart folder upload routes and a
    tighter cap (``default_max_bytes``) on JSON/control routes. Handles both
    ``Content-Length`` prechecks and chunked streams with a clean 413 response.
    Only request bodies are inspected; GET media streaming is untouched.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        upload_max_bytes: int,
        default_max_bytes: int = _DEFAULT_BODY_MAX_BYTES,
    ) -> None:
        self.app = app
        self.upload_max_bytes = upload_max_bytes
        self.default_max_bytes = default_max_bytes

    def _cap_for_path(self, path: str) -> int:
        if _is_upload_path(path):
            return self.upload_max_bytes
        return min(self.default_max_bytes, self.upload_max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cap = self._cap_for_path(str(scope.get("path", "")))
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > cap:
            await PlainTextResponse("Request body too large", status_code=413)(scope, receive, send)
            return

        received = 0
        exceeded = False
        response_started = False

        async def capped_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    exceeded = True
                    raise RequestBodyTooLargeError
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if exceeded:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, guarded_send)
        except RequestBodyTooLargeError:
            exceeded = True

        if exceeded and not response_started:
            await PlainTextResponse("Request body too large", status_code=413)(scope, receive, send)


class _RevalidatingStaticFiles(StaticFiles):
    """Serve UI assets with cache + security headers and live CSRF meta token.

    ``index.html`` is served with ``Cache-Control: no-store`` and an injected
    per-process ``<meta name="corbula-token">`` tag so restarts never leave the
    webview holding a stale token. Static JS/CSS/font assets keep ``no-cache``
    for conditional 304 revalidation.
    """

    def __init__(self, *, csrf_token: str, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._csrf_token = csrf_token

    async def get_response(self, path: str, scope: Scope) -> Response:
        if (
            scope.get("method") in ("GET", "HEAD")
            and path in ("", ".", "index.html")
            and self.directory is not None
        ):
            index_path = Path(self.directory) / "index.html"
            if index_path.is_file():
                html = index_path.read_text(encoding="utf-8")
                meta = f'    <meta name="corbula-token" content="{self._csrf_token}" />\n'
                if "<head>" in html:
                    html = html.replace("<head>", f"<head>\n{meta}", 1)
                body = html.encode("utf-8")
                is_head = scope.get("method") == "HEAD"
                response = Response(
                    content=b"" if is_head else body,
                    media_type="text/html; charset=utf-8",
                    headers={"Content-Length": str(len(body))},
                )
                response.headers["Cache-Control"] = "no-store"
                for key, value in _SECURITY_HEADERS.items():
                    response.headers.setdefault(key, value)
                return response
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
    await get_update_service().startup_sweep()
    set_app_loop(asyncio.get_running_loop())
    try:
        yield
    finally:
        # Isolate each teardown step so an error never skips unmounting the drive.
        try:
            await media_router.shutdown_streams()
        except Exception:
            logger.exception("Failed to shut down media streams")
        try:
            await get_update_service().shutdown()
        except Exception:
            logger.exception("Failed to shut down update service during shutdown")
        try:
            await get_download_service().shutdown()
        except Exception:
            logger.exception("Failed to shut down downloads during shutdown")
        try:
            await get_upload_service().shutdown()
        except Exception:
            logger.exception("Failed to shut down uploads during shutdown")
        try:
            await get_mount_service().unmount()
        except Exception:
            logger.exception("Failed to unmount drive during shutdown")
            with contextlib.suppress(Exception):
                get_update_service().discard_pending()
        try:
            await get_sync_service().flush()
        except Exception:
            logger.exception("Failed to flush pending sync ops during shutdown")
        try:
            await get_client_manager().disconnect()
        except Exception:
            logger.exception("Failed to disconnect Telegram client during shutdown")
        try:
            await db.dispose()
        except Exception:
            logger.exception("Failed to dispose database during shutdown")


def create_app(port: int | None = None) -> FastAPI:
    settings = get_settings()
    effective_port = settings.port if port is None else port
    csrf_token = secrets.token_urlsafe(32)
    host_origin = f"[{settings.host}]" if ":" in settings.host else settings.host
    allowed_origin = f"http://{host_origin}:{effective_port}"
    allowed_hosts = [settings.host, "localhost"]
    if ":" in settings.host:
        allowed_hosts.append(f"[{settings.host}]")

    app = FastAPI(
        title="Corbula",
        version=__version__,
        lifespan=_lifespan,
        docs_url="/api/docs" if settings.debug else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.debug else None,
    )
    app.state.csrf_token = csrf_token

    @app.exception_handler(FloodWaitError)
    async def _flood_wait_handler(_request: Request, exc: FloodWaitError) -> JSONResponse:
        retry_after = max(1, math.ceil(getattr(exc, "seconds", 1)))
        return JSONResponse(
            status_code=429,
            content={"detail": f"Telegram rate limit — retry in {retry_after}s"},
            headers={"Retry-After": str(retry_after)},
        )

    # Starlette executes middlewares LIFO (last added runs outermost):
    # TrustedHost -> CORS -> CSRF -> MaxBodySize -> routers.
    app.add_middleware(
        _MaxBodySizeMiddleware,
        upload_max_bytes=settings.max_upload_bytes,
    )
    app.add_middleware(
        _CsrfMiddleware,
        allowed_origins=frozenset({allowed_origin}),
        token=csrf_token,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[allowed_origin],
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
        allow_headers=["Content-Type", "X-Corbula-Token"],
        allow_credentials=False,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)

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
    app.include_router(settings_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(tags_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(updates_router.router, prefix=api_prefix, dependencies=locked)
    app.include_router(security_router.router, prefix=api_prefix)
    app.include_router(mount_router.router, prefix=api_prefix)

    if UI_DIR.is_dir():
        app.mount(
            "/",
            _RevalidatingStaticFiles(csrf_token=csrf_token, directory=str(UI_DIR), html=True),
            name="ui",
        )

    return app
