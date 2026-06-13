"""Authentication endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from ...config import TelegramCredentials
from ...services.security_service import SecurityService
from ...telegram.auth import AuthError, AuthService
from ..dependencies import get_auth_service, get_security_service
from ..schemas import (
    AuthStatusOut,
    CredentialsIn,
    StartAuthIn,
    SubmitCodeIn,
    SubmitPasswordIn,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/status", response_model=AuthStatusOut)
async def status_(service: AuthService = Depends(get_auth_service)) -> AuthStatusOut:
    state = await service.status()
    return AuthStatusOut(state=state.value)


@router.post("/credentials", status_code=status.HTTP_204_NO_CONTENT)
async def set_credentials(payload: CredentialsIn) -> None:
    TelegramCredentials.store(payload.api_id, payload.api_hash)


@router.post("/start", response_model=AuthStatusOut)
async def start(
    payload: StartAuthIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.start(payload.phone)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post("/code", response_model=AuthStatusOut)
async def code(
    payload: SubmitCodeIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.submit_code(payload.code)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post("/password", response_model=AuthStatusOut)
async def password(
    payload: SubmitPasswordIn, service: AuthService = Depends(get_auth_service)
) -> AuthStatusOut:
    try:
        state = await service.submit_password(payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthStatusOut(state=state.value)


@router.post("/logout", response_model=AuthStatusOut)
async def logout(
    service: AuthService = Depends(get_auth_service),
    security: SecurityService = Depends(get_security_service),
) -> AuthStatusOut:
    state = await service.logout()
    # The local passcode only guards a signed-in session — clear it on logout.
    await security.reset()
    return AuthStatusOut(state=state.value)
