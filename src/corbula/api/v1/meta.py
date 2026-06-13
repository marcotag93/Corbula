"""App metadata (name + version) for the About dialog."""

from __future__ import annotations

from fastapi import APIRouter

from ... import __version__
from ..schemas import AppInfoOut

router = APIRouter(tags=["meta"])


@router.get("/meta", response_model=AppInfoOut)
async def app_info() -> AppInfoOut:
    return AppInfoOut(name="Corbula", version=__version__)


@router.get("/meta/health")
async def health() -> dict[str, str]:
    """Readiness probe the launcher polls before showing the window."""
    return {"status": "ok"}
