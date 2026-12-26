"""Authentication endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status

from ...config import TelegramCredentials
from ...mount.service import MountService
from ...services.browse_service import BrowseService
from ...services.download_service import DownloadService
from ...services.picker_tokens import upload_tokens
from ...services.security_service import SecurityService
from ...services.storage_service import StorageService
from ...services.sync_service import SyncService
from ...services.update_service import UpdateService
from ...services.upload_service import UploadService
from ...telegram.auth import AuthError, AuthRateLimitError, AuthService, AuthState
from ...telegram.readers import TelegramReader
from ..dependencies import (
    get_auth_service,
    get_browse_service,
    get_download_service,
    get_mount_service,
    get_reader,
    get_security_service,
    get_storage_service,
    get_sync_service,
    get_update_service,
    get_upload_service,
    require_unlocked,
)
from ..schemas import (
    AuthStatusOut,
    CredentialsIn,
    StartAuthIn,
    SubmitCodeIn,
    SubmitPasswordIn,
)
from . import media as media_router

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/status", response_model=AuthStatusOut)
async def status_(service: AuthService = Depends(get_auth_service)) -> AuthStatusOut:
    state = await service.status()
    return AuthStatusOut(state=state.value)


@router.post("/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def set_credentials(
    payload: CredentialsIn,
    auth: AuthService = Depends(get_auth_service),
    security: SecurityService = Depends(get_security_service),
) -> None:
    if await security.is_locked():
        try:
            auth_state = await auth.status()
        except (RuntimeError, OSError, TimeoutError):
            if TelegramCredentials.load() is not None:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED, detail="App is locked"
                ) from None
            auth_state = AuthState.LOGGED_OUT
        if auth_state == AuthState.LOGGED_IN:
            raise HTTPException(status_code=status.HTTP_423_LOCKED, detail="App is locked")
    TelegramCredentials.store(payload.api_id, payload.api_hash)


def _rate_limit_http(exc: AuthRateLimitError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=str(exc),
        headers={"Retry-After": str(exc.retry_after)},
    )


@router.post("/start", response_model=AuthStatusOut)
async def start(
    payload: StartAuthIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.start(payload.phone)
    except AuthRateLimitError as exc:
        raise _rate_limit_http(exc) from exc
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post("/code", response_model=AuthStatusOut)
async def code(
    payload: SubmitCodeIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.submit_code(payload.code)
    except AuthRateLimitError as exc:
        raise _rate_limit_http(exc) from exc
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post("/password", response_model=AuthStatusOut)
async def password(
    payload: SubmitPasswordIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.submit_password(payload.password)
    except AuthRateLimitError as exc:
        raise _rate_limit_http(exc) from exc
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post(
    "/logout",
    response_model=AuthStatusOut,
    dependencies=[Depends(require_unlocked)],
)
async def logout(
    service: AuthService = Depends(get_auth_service),
    security: SecurityService = Depends(get_security_service),
    mount_service: MountService = Depends(get_mount_service),
    downloads: DownloadService = Depends(get_download_service),
    reader: TelegramReader = Depends(get_reader),
    browse: BrowseService = Depends(get_browse_service),
    storage: StorageService = Depends(get_storage_service),
    sync: SyncService = Depends(get_sync_service),
    upload: UploadService = Depends(get_upload_service),
    updates: UpdateService = Depends(get_update_service),
) -> AuthStatusOut:
    try:
        await sync.cancel_scheduled()
    except Exception:
        logger.exception("Failed to cancel scheduled sync during logout")
    clear_sync_secrets = getattr(sync, "clear_secrets", None)
    if callable(clear_sync_secrets):
        try:
            clear_sync_secrets()
        except Exception:
            logger.exception("Failed to clear sync secrets during logout")
    try:
        await upload.cancel_all()
    except Exception:
        logger.exception("Failed to cancel uploads during logout")
    try:
        await mount_service.unmount()
    except Exception:
        logger.exception("Failed to unmount drive during logout")
    try:
        await media_router.shutdown_streams()
    except Exception:
        logger.exception("Failed to shut down media streams during logout")
    try:
        await downloads.cancel_all()
    except Exception:
        logger.exception("Failed to cancel downloads during logout")
    try:
        await updates.cancel_install()
    except Exception:
        logger.exception("Failed to cancel pending update during logout")
    state = await service.logout()
    reader.clear_cache()
    clear_l2 = getattr(reader, "clear_persistent_cache", None)
    if callable(clear_l2):
        try:
            await clear_l2()
        except Exception:
            logger.exception("Failed to clear persistent message cache during logout")
    browse.clear_cache()
    storage.invalidate()
    upload.clear_cache()
    upload_tokens.clear()
    # The local passcode only guards a signed-in session — clear it on logout.
    await security.reset()
    return AuthStatusOut(state=state.value)
