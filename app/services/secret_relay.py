"""Server side of the one-time secret hand-over: arm, accept one upload, relay, verify.

The app is only a relay. It holds no private key and never sees the plaintext: it stores the
signed, encrypted payload on the volume and serves it back to the deploy job, which alone can
decrypt it. See ``app/services/secret_transfer.py`` for the protocol and
``docs/features/secret-transfer.md`` for the flow.

States (derived from the environment the deploy job sets, plus files under
``data/secret-transfer/``):

* **armed** — ``SECRET_TRANSFER_ID``/``_PUBKEY``/``_EXPIRES`` are set, the expiry is in the
  future and ``SECRET_TRANSFER_APPLIED`` is not this id. Exactly one valid upload is accepted.
* **applied** — the deploy job set the secret together with
  ``SECRET_TRANSFER_APPLIED=<id>``. On boot the app deletes every stored payload and makes one
  minimal Bedrock request; only ``ok``/``failed`` and an error class are recorded.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import Settings
from app.services import secret_transfer as st

logger = logging.getLogger(__name__)

PAYLOAD_PREFIX = "payload-"
CHECK_FILE = "bedrock-check.json"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_upload_lock = threading.Lock()


class NotArmed(Exception):
    pass


class AlreadyReceived(Exception):
    pass


@dataclass(frozen=True)
class Armed:
    transfer_id: str
    recipient: rsa.RSAPublicKey
    recipient_sha256: str
    expires_at: int


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def current_armed(settings: Settings, now: float | None = None) -> Armed | None:
    tid, pub, exp = (
        settings.secret_transfer_id,
        settings.secret_transfer_pubkey,
        settings.secret_transfer_expires,
    )
    if not tid or not pub or exp is None:
        return None
    if not st.TRANSFER_ID_RE.fullmatch(tid) or settings.secret_transfer_applied == tid:
        return None
    if (time.time() if now is None else now) >= exp:
        return None
    try:
        key = st.public_key_from_b64(pub)
    except st.TransferError:
        logger.warning("secret transfer: SECRET_TRANSFER_PUBKEY is not a valid RSA key")
        return None
    return Armed(tid, key, st.fingerprint(key), exp)


def _dir(settings: Settings) -> Path:
    return settings.secret_transfer_path


def _payload_file(settings: Settings, transfer_id: str) -> Path:
    return _dir(settings) / f"{PAYLOAD_PREFIX}{_SAFE_NAME.sub('_', transfer_id)}.json"


def _signer(settings: Settings) -> rsa.RSAPublicKey:
    return st.load_signer_public_key(settings.secret_transfer_signer_key_file.read_bytes())


def _write_private(path: Path, data: bytes) -> None:
    """Create ``path`` with mode 0600; fail if it exists (atomic one-shot via link)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp, path)  # raises FileExistsError if a payload is already stored
    finally:
        tmp.unlink(missing_ok=True)


def accept_upload(settings: Settings, body: Any, now: float | None = None) -> dict[str, Any]:
    """Verify and store one upload for the armed transfer. Raises on any problem."""
    armed = current_armed(settings, now)
    if armed is None:
        raise NotArmed
    verified = st.verify_upload(
        body,
        signer=_signer(settings),
        app=settings.secret_transfer_app,
        transfer_id=armed.transfer_id,
        recipient_key_sha256=armed.recipient_sha256,
        now=None if now is None else int(now),
    )
    stored = {
        "transfer_id": armed.transfer_id,
        "jti": verified.jti,
        "received_at": _iso(time.time() if now is None else now),
        "payload": body["payload"],
        "signature": body["signature"],
        "signature_alg": st.SIGNATURE_ALGORITHM,
    }
    target = _payload_file(settings, armed.transfer_id)
    with _upload_lock:
        try:
            _write_private(target, json.dumps(stored).encode("utf-8"))
        except FileExistsError as exc:
            raise AlreadyReceived from exc
    logger.info("secret transfer %s: signed payload accepted", armed.transfer_id)
    return {"transfer_id": armed.transfer_id, "jti": verified.jti, "stored": True}


def read_payload(settings: Settings, now: float | None = None) -> dict[str, Any] | None:
    """The stored (still encrypted and signed) payload of the armed transfer, if any."""
    armed = current_armed(settings, now)
    if armed is None:
        return None
    try:
        data: dict[str, Any] = json.loads(_payload_file(settings, armed.transfer_id).read_text())
    except (OSError, ValueError):
        return None
    return data


def recipient_info(settings: Settings, now: float | None = None) -> dict[str, Any] | None:
    armed = current_armed(settings, now)
    if armed is None:
        return None
    return {
        "transfer_id": armed.transfer_id,
        "app": settings.secret_transfer_app,
        "allowed_secrets": sorted(st.ALLOWED_SECRETS),
        "recipient_key": st.public_key_to_b64(armed.recipient),
        "recipient_key_sha256": armed.recipient_sha256,
        "expires_at": armed.expires_at,
        "signer_key_sha256": st.fingerprint(_signer(settings)),
        "max_lifetime_s": st.MAX_LIFETIME_S,
    }


def _read_check(settings: Settings) -> dict[str, Any] | None:
    try:
        data: dict[str, Any] = json.loads((_dir(settings) / CHECK_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data


def public_status(settings: Settings, now: float | None = None) -> dict[str, Any]:
    armed = current_armed(settings, now)
    return {
        "armed": armed is not None,
        "transfer_id": armed.transfer_id if armed else None,
        "expires_at": armed.expires_at if armed else None,
        "recipient_key_sha256": armed.recipient_sha256 if armed else None,
        "payload_received": bool(armed and _payload_file(settings, armed.transfer_id).exists()),
        "applied_transfer_id": settings.secret_transfer_applied,
        "bedrock_check": _read_check(settings),
    }


def cleanup(settings: Settings, now: float | None = None) -> int:
    """Delete every stored payload except the one of a still-armed transfer."""
    folder = _dir(settings)
    if not folder.is_dir():
        return 0
    armed = current_armed(settings, now)
    keep = _payload_file(settings, armed.transfer_id) if armed else None
    removed = 0
    for path in folder.iterdir():
        if path.name.startswith((PAYLOAD_PREFIX, f".{PAYLOAD_PREFIX}")) and path != keep:
            path.unlink(missing_ok=True)
            removed += 1
    if removed:
        logger.info("secret transfer: removed %d stored payload file(s)", removed)
    return removed


def bedrock_ping(settings: Settings) -> None:
    """One minimal real Bedrock request (1 output token). Raises on failure."""
    import boto3  # type: ignore[import-untyped]  # boto3 ships no type stubs

    client = boto3.client("bedrock-runtime", region_name=settings.aws_region)
    client.converse(
        modelId=settings.bedrock_model_id,
        messages=[{"role": "user", "content": [{"text": "ping"}]}],
        inferenceConfig={"maxTokens": 1},
    )


def _error_kind(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    return f"{type(exc).__name__}:{code}" if isinstance(code, str) else type(exc).__name__


def run_bedrock_check(settings: Settings, ping: Any = None) -> dict[str, Any] | None:
    """After an applied transfer, check Bedrock and record only ok/failed.

    A success is final for that transfer id; a failure is retried on the next boot.
    """
    applied = settings.secret_transfer_applied
    if not applied:
        return None
    previous = _read_check(settings)
    if previous and previous.get("transfer_id") == applied and previous.get("ok") is True:
        return previous
    result: dict[str, Any] = {"transfer_id": applied, "checked_at": _iso(time.time())}
    if not os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "").strip():
        result.update(ok=False, error="AWS_BEARER_TOKEN_BEDROCK not set")
    else:
        try:
            (ping or bedrock_ping)(settings)
            result.update(ok=True, error=None)
        except Exception as exc:  # noqa: BLE001 - only the class is recorded
            result.update(ok=False, error=_error_kind(exc))
    folder = _dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{CHECK_FILE}.tmp"
    tmp.write_text(json.dumps(result))
    tmp.replace(folder / CHECK_FILE)
    logger.info("secret transfer %s: Bedrock check %s", applied, "ok" if result["ok"] else "failed")
    return result


def on_startup(settings: Settings) -> threading.Thread | None:
    """Clean up stale payloads; after an applied transfer run the check off the request path."""
    try:
        cleanup(settings)
    except OSError:
        logger.warning("secret transfer: cleanup failed", exc_info=True)
    if not settings.secret_transfer_applied:
        return None

    def _run() -> None:
        try:
            run_bedrock_check(settings)
        except Exception:  # noqa: BLE001 - never take the server down
            logger.warning("secret transfer: Bedrock check could not run", exc_info=True)

    thread = threading.Thread(target=_run, name="secret-transfer-check", daemon=True)
    thread.start()
    return thread
