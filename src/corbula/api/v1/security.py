"""App passcode / auto-lock endpoints (local desktop lock)."""

from __future__ import annotations

import logging
import math

from fastapi import APIRouter, Depends, HTTPException, Response, status

from ...config import TelegramCredentials
from ...mount.service import MountService
from ...services.security_service import PasscodeThrottledError, SecurityService
from ...services.update_service import UpdateService
from ...telegram.auth import AuthService, AuthState
from ..dependencies import (
    get_auth_service,
    get_mount_service,
    get_security_service,
    get_update_service,
    require_unlocked,
)
from ..schemas import (
    LockTimeoutIn,
    PasscodeDisableIn,
    PasscodeSetIn,
    PasscodeVerifyIn,
    PasscodeVerifyOut,
    SecurityStatusOut,
)
from . import media as media_router

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/security", tags=["security"])


def _throttled_error(exc: PasscodeThrottledError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts; try again later",
        headers={"Retry-After": str(math.ceil(exc.retry_after_seconds))},
    )


@router.get("/status", response_model=SecurityStatusOut)
async def get_status(
    service: SecurityService = Depends(get_security_service),
) -> SecurityStatusOut:
    status_ = await service.get_status()
    return SecurityStatusOut(
        passcode_set=status_.passcode_set,
        lock_timeout_minutes=status_.lock_timeout_minutes,
    )


@router.post("/passcode", status_code=status.HTTP_204_NO_CONTENT)
async def set_passcode(
    payload: PasscodeSetIn,
    service: SecurityService = Depends(get_security_service),
) -> Response:
    try:
        await service.set_passcode(payload.passcode, payload.current)
    except PasscodeThrottledError as exc:
        raise _throttled_error(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/passcode/verify", response_model=PasscodeVerifyOut)
async def verify_passcode(
    payload: PasscodeVerifyIn,
    service: SecurityService = Depends(get_security_service),
) -> PasscodeVerifyOut:
    try:
        ok = await service.verify_passcode(payload.passcode)
    except PasscodeThrottledError as exc:
        raise _throttled_error(exc) from exc
    return PasscodeVerifyOut(ok=ok)


@router.post("/lock", status_code=status.HTTP_204_NO_CONTENT)
async def lock_app(
    service: SecurityService = Depends(get_security_service),
    mount_service: MountService = Depends(get_mount_service),
    updates: UpdateService = Depends(get_update_service),
) -> Response:
    """Lock the session server-side, stop active streams, and unmount any drive."""
    service.lock()
    try:
        await media_router.shutdown_streams()
    except Exception:
        logger.exception("Failed to shut down media streams on lock")
    try:
        await mount_service.unmount()
    except Exception:
        logger.exception("Failed to unmount drive on lock")
    try:
        await updates.cancel_install()
    except Exception:
        logger.exception("Failed to cancel pending update on lock")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/passcode/disable", status_code=status.HTTP_204_NO_CONTENT)
async def disable_passcode(
    payload: PasscodeDisableIn,
    service: SecurityService = Depends(get_security_service),
) -> Response:
    try:
        await service.disable_passcode(payload.current)
    except PasscodeThrottledError as exc:
        raise _throttled_error(exc) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_security(
    service: SecurityService = Depends(get_security_service),
    auth: AuthService = Depends(get_auth_service),
) -> Response:
    """Clear a leftover passcode only when the Telegram session is signed out."""
    try:
        auth_state = await auth.status()
    except RuntimeError:
        if TelegramCredentials.load() is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot verify sign-out state",
            ) from None
        auth_state = AuthState.LOGGED_OUT
    if auth_state == AuthState.LOGGED_IN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot reset security while signed in",
        )
    await service.reset()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/lock-timeout",
    response_model=SecurityStatusOut,
    dependencies=[Depends(require_unlocked)],
)
async def set_lock_timeout(
    payload: LockTimeoutIn,
    service: SecurityService = Depends(get_security_service),
) -> SecurityStatusOut:
    try:
        status_ = await service.set_lock_timeout(payload.minutes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return SecurityStatusOut(
        passcode_set=status_.passcode_set,
        lock_timeout_minutes=status_.lock_timeout_minutes,
    )
