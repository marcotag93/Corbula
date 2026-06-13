"""App passcode / auto-lock endpoints (local desktop lock)."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, HTTPException, Response, status

from ...services.security_service import PasscodeThrottledError, SecurityService
from ..dependencies import get_security_service
from ..schemas import (
    LockTimeoutIn,
    PasscodeDisableIn,
    PasscodeSetIn,
    PasscodeVerifyIn,
    PasscodeVerifyOut,
    SecurityStatusOut,
)

router = APIRouter(prefix="/security", tags=["security"])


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
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts; try again later",
            headers={"Retry-After": str(math.ceil(exc.retry_after_seconds))},
        ) from exc
    return PasscodeVerifyOut(ok=ok)


@router.post("/lock", status_code=status.HTTP_204_NO_CONTENT)
async def lock_app(
    service: SecurityService = Depends(get_security_service),
) -> Response:
    """Lock the session server-side so gated routes start rejecting requests."""
    service.lock()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/passcode/disable", status_code=status.HTTP_204_NO_CONTENT)
async def disable_passcode(
    payload: PasscodeDisableIn,
    service: SecurityService = Depends(get_security_service),
) -> Response:
    try:
        await service.disable_passcode(payload.current)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_security(
    service: SecurityService = Depends(get_security_service),
) -> Response:
    """Clear the passcode + auto-lock outright. Used when the app is signed out —
    the passcode only guards a signed-in session, so it must not outlive one."""
    await service.reset()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/lock-timeout", response_model=SecurityStatusOut)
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
