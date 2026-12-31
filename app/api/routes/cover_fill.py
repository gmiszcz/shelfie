"""Read-only, public results of the production cover-fill job.

``GET /api/cover-fill/status`` returns aggregate counts only (no titles, no ids).
``GET /api/cover-fill/report`` returns the detailed report encrypted to the reporting RSA key
(see ``app/services/report_crypto.py``); only the private-key holder can read it.

Both are plain file reads of what the job wrote. They take no input, write nothing and need no
session, so they work while nobody can log in; each request also wakes the Fly machine, which
lets the job continue.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Response, status

from app.api.deps import AppSettings
from app.services import cover_fill

router = APIRouter(prefix="/cover-fill", tags=["cover-fill"])

_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/status")
async def cover_fill_status(settings: AppSettings, response: Response) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    data = cover_fill.read_public_status(settings)
    if data is None:
        return {"state": "not_started", "enabled": settings.cover_fill_enabled}
    return data


@router.get("/report")
async def cover_fill_report(settings: AppSettings, response: Response) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    data = cover_fill.read_encrypted_report(settings)
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No report yet")
    return data
