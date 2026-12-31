"""Public endpoints of the one-time secret hand-over (see docs/features/secret-transfer.md).

None of them returns or accepts plaintext. ``recipient-key`` and ``payload`` answer 404 unless
the deploy job has armed a transfer; ``POST payload`` stores an upload only after the
signature and every claim check out, and only once per transfer.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.api.deps import AppSettings
from app.services import secret_relay
from app.services import secret_transfer as st

router = APIRouter(prefix="/secret-transfer", tags=["secret-transfer"])

_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/status")
async def transfer_status(settings: AppSettings, response: Response) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    return secret_relay.public_status(settings)


@router.get("/recipient-key")
async def recipient_key(settings: AppSettings, response: Response) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    info = secret_relay.recipient_info(settings)
    if info is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No transfer armed")
    return info


@router.get("/payload")
async def stored_payload(settings: AppSettings, response: Response) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    data = secret_relay.read_payload(settings)
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No payload")
    return data


@router.post("/payload", status_code=status.HTTP_201_CREATED)
async def upload_payload(
    request: Request, settings: AppSettings, response: Response
) -> dict[str, Any]:
    response.headers.update(_NO_STORE)
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > st.MAX_BODY_BYTES):
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Too large")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > st.MAX_BODY_BYTES:
            raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail="Too large")
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON") from exc
    try:
        return secret_relay.accept_upload(settings, body)
    except secret_relay.NotArmed as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No transfer armed"
        ) from exc
    except secret_relay.AlreadyReceived as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A payload was already received"
        ) from exc
    except st.TransferError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
