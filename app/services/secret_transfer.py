"""One-time, signed and encrypted hand-over of one Fly secret (protocol and crypto only).

Used to set ``AWS_BEARER_TOKEN_BEDROCK`` on the Fly app without the value ever reaching the
public repository, a public endpoint, GitHub logs or a process argument. See
``docs/features/secret-transfer.md`` for the whole flow. The roles:

* **Recipient** — the GitHub deploy job. It generates a fresh RSA key in memory for one run
  and passes only the public key to the app (``flyctl deploy --env``). The private key never
  leaves that process, so nothing on the server can decrypt the secret.
* **Sender** — Patryk's machine. It encrypts the value to the recipient key and signs the
  result with the reporting private key; the matching public key ships with the app.
* **Relay** — the app. It accepts one signed payload per armed transfer and serves it back,
  still encrypted, to the recipient. It never sees the plaintext.

Payload (canonical JSON, signed as raw bytes with RSA-PSS-SHA256)::

    {"v": 1, "purpose": PURPOSE, "app": "mybooks", "secret_name": "AWS_BEARER_TOKEN_BEDROCK",
     "transfer_id": "...", "recipient_key_sha256": "...", "jti": "<random>",
     "iat": <unix>, "exp": <unix>, "envelope": {...}}

The envelope is RSA-OAEP-SHA256 wrapping an AES-256-GCM key; the GCM associated data binds the
ciphertext to the purpose, transfer id and jti. ``exp`` is at most :data:`MAX_LIFETIME_S` after
``iat``; the transfer id is unique per workflow run, so a payload cannot be replayed into a
later transfer.

This module has no app imports, so the deploy job can use it with only ``cryptography``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = 1
PURPOSE = "shelfie-fly-secret-transfer"
ALGORITHM = "RSA-OAEP-256+A256GCM"
SIGNATURE_ALGORITHM = "RSA-PSS-SHA256"
#: The only secret this mechanism may set. The recipient refuses any other name.
ALLOWED_SECRETS = frozenset({"AWS_BEARER_TOKEN_BEDROCK"})
RECIPIENT_KEY_BITS = 3072
MIN_SIGNER_BITS = 2048
#: A signed payload is valid for at most this long after it was made.
MAX_LIFETIME_S = 15 * 60
#: Tolerated clock skew between sender, app and runner.
CLOCK_SKEW_S = 120
#: Upper bound for an upload (the real payload is about 2 KB).
MAX_BODY_BYTES = 16 * 1024
TRANSFER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: Bedrock API keys are base64-like; this also keeps ``#``, quotes, spaces and newlines out
#: of the ``flyctl secrets import`` input and the ``::add-mask::`` line.
SECRET_VALUE_RE = re.compile(r"^[A-Za-z0-9+/=._:&-]{20,8192}$")


class TransferError(ValueError):
    """A payload failed a check. The message never contains secret material."""


@dataclass(frozen=True)
class VerifiedPayload:
    raw: bytes
    signature: bytes
    claims: dict[str, Any]

    @property
    def jti(self) -> str:
        return str(self.claims["jti"])

    @property
    def transfer_id(self) -> str:
        return str(self.claims["transfer_id"])


# --- keys -------------------------------------------------------------------------------


def generate_recipient_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=RECIPIENT_KEY_BITS)


def public_key_to_b64(key: rsa.RSAPublicKey) -> str:
    """Single-line base64 DER (SubjectPublicKeyInfo); fits a ``--env NAME=VALUE``."""
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode("ascii")


def public_key_from_b64(value: str, *, min_bits: int = RECIPIENT_KEY_BITS) -> rsa.RSAPublicKey:
    try:
        key = serialization.load_der_public_key(base64.b64decode(value, validate=True))
    except (ValueError, binascii.Error) as exc:
        raise TransferError("recipient public key is not valid base64 DER") from exc
    return _require_rsa(key, min_bits)


def load_signer_public_key(pem: bytes) -> rsa.RSAPublicKey:
    return _require_rsa(serialization.load_pem_public_key(pem), MIN_SIGNER_BITS)


def _require_rsa(key: object, min_bits: int) -> rsa.RSAPublicKey:
    if not isinstance(key, rsa.RSAPublicKey):
        raise TransferError("expected an RSA public key")
    if key.key_size < min_bits:
        raise TransferError(f"RSA key must be at least {min_bits} bits")
    return key


def fingerprint(key: rsa.RSAPublicKey) -> str:
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).hexdigest()


# --- encryption -------------------------------------------------------------------------


def _oaep() -> padding.OAEP:
    return padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None
    )


def _pss() -> padding.PSS:
    return padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


def aad_for(transfer_id: str, jti: str) -> bytes:
    return f"{PURPOSE}|v{VERSION}|{transfer_id}|{jti}".encode("ascii")


def seal(plaintext: bytes, recipient: rsa.RSAPublicKey, aad: bytes) -> dict[str, str]:
    aes_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    b64 = base64.b64encode
    return {
        "alg": ALGORITHM,
        "encrypted_key": b64(recipient.encrypt(aes_key, _oaep())).decode("ascii"),
        "nonce": b64(nonce).decode("ascii"),
        "ciphertext": b64(AESGCM(aes_key).encrypt(nonce, plaintext, aad)).decode("ascii"),
    }


def unseal(envelope: dict[str, Any], private_key: rsa.RSAPrivateKey, aad: bytes) -> bytes:
    if not isinstance(envelope, dict) or envelope.get("alg") != ALGORITHM:
        raise TransferError("unsupported envelope")
    try:
        b64d = base64.b64decode
        aes_key = private_key.decrypt(b64d(envelope["encrypted_key"], validate=True), _oaep())
        nonce = b64d(envelope["nonce"], validate=True)
        return AESGCM(aes_key).decrypt(nonce, b64d(envelope["ciphertext"], validate=True), aad)
    except (KeyError, TypeError, ValueError, binascii.Error, InvalidTag) as exc:
        raise TransferError("the envelope could not be decrypted") from exc


# --- sender -----------------------------------------------------------------------------


def canonical_json(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def build_upload(
    *,
    secret_name: str,
    secret_value: str,
    app: str,
    transfer_id: str,
    recipient: rsa.RSAPublicKey,
    signer: rsa.RSAPrivateKey,
    lifetime_s: int = 10 * 60,
    now: int | None = None,
) -> dict[str, str]:
    """Encrypt and sign; returns the upload body ``{"payload": b64, "signature": b64}``."""
    if secret_name not in ALLOWED_SECRETS:
        raise TransferError("secret name not allowed")
    if not SECRET_VALUE_RE.fullmatch(secret_value):
        raise TransferError("secret value has an unexpected format")
    if not TRANSFER_ID_RE.fullmatch(transfer_id):
        raise TransferError("invalid transfer id")
    issued = int(time.time()) if now is None else now
    jti = secrets.token_hex(16)
    plaintext = canonical_json({"name": secret_name, "value": secret_value})
    claims = {
        "v": VERSION,
        "purpose": PURPOSE,
        "app": app,
        "secret_name": secret_name,
        "transfer_id": transfer_id,
        "recipient_key_sha256": fingerprint(recipient),
        "jti": jti,
        "iat": issued,
        "exp": issued + min(lifetime_s, MAX_LIFETIME_S),
        "envelope": seal(plaintext, recipient, aad_for(transfer_id, jti)),
    }
    raw = canonical_json(claims)
    signature = signer.sign(raw, _pss(), hashes.SHA256())
    return {
        "payload": base64.b64encode(raw).decode("ascii"),
        "signature": base64.b64encode(signature).decode("ascii"),
        "signature_alg": SIGNATURE_ALGORITHM,
    }


# --- relay and recipient ----------------------------------------------------------------


def verify_upload(
    body: Any,
    *,
    signer: rsa.RSAPublicKey,
    app: str,
    transfer_id: str,
    recipient_key_sha256: str,
    now: int | None = None,
) -> VerifiedPayload:
    """Check the signature first, then every claim. Raises :class:`TransferError`."""
    if not isinstance(body, dict):
        raise TransferError("body must be a JSON object")
    payload_b64, signature_b64 = body.get("payload"), body.get("signature")
    if not isinstance(payload_b64, str) or not isinstance(signature_b64, str):
        raise TransferError("payload and signature are required")
    if body.get("signature_alg", SIGNATURE_ALGORITHM) != SIGNATURE_ALGORITHM:
        raise TransferError("unsupported signature algorithm")
    try:
        raw = base64.b64decode(payload_b64, validate=True)
        signature = base64.b64decode(signature_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise TransferError("payload and signature must be base64") from exc
    if len(raw) > MAX_BODY_BYTES:
        raise TransferError("payload too large")
    try:
        signer.verify(signature, raw, _pss(), hashes.SHA256())
    except InvalidSignature as exc:
        raise TransferError("bad signature") from exc

    try:
        claims = json.loads(raw)
    except ValueError as exc:
        raise TransferError("payload is not JSON") from exc
    if not isinstance(claims, dict):
        raise TransferError("payload must be a JSON object")
    expected = {
        "v": VERSION,
        "purpose": PURPOSE,
        "app": app,
        "transfer_id": transfer_id,
        "recipient_key_sha256": recipient_key_sha256,
    }
    for field, value in expected.items():
        if claims.get(field) != value:
            raise TransferError(f"{field} does not match")
    if claims.get("secret_name") not in ALLOWED_SECRETS:
        raise TransferError("secret name not allowed")
    jti, iat, exp = claims.get("jti"), claims.get("iat"), claims.get("exp")
    if not isinstance(jti, str) or not re.fullmatch(r"[0-9a-f]{32}", jti):
        raise TransferError("invalid jti")
    if not isinstance(iat, int) or not isinstance(exp, int):
        raise TransferError("iat and exp must be integers")
    current = int(time.time()) if now is None else now
    if iat > current + CLOCK_SKEW_S:
        raise TransferError("payload issued in the future")
    if exp <= iat or exp - iat > MAX_LIFETIME_S:
        raise TransferError("invalid lifetime")
    if current >= exp:
        raise TransferError("payload expired")
    if not isinstance(claims.get("envelope"), dict):
        raise TransferError("missing envelope")
    return VerifiedPayload(raw=raw, signature=signature, claims=claims)


def open_payload(payload: VerifiedPayload, private_key: rsa.RSAPrivateKey) -> tuple[str, str]:
    """Decrypt a verified payload; returns ``(secret_name, value)``."""
    aad = aad_for(payload.transfer_id, payload.jti)
    plaintext = unseal(payload.claims["envelope"], private_key, aad)
    try:
        inner = json.loads(plaintext)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TransferError("decrypted content is not JSON") from exc
    if not isinstance(inner, dict):
        raise TransferError("decrypted content must be an object")
    name, value = inner.get("name"), inner.get("value")
    if name != payload.claims["secret_name"] or name not in ALLOWED_SECRETS:
        raise TransferError("secret name mismatch")
    if not isinstance(value, str) or not SECRET_VALUE_RE.fullmatch(value):
        raise TransferError("secret value has an unexpected format")
    return name, value
