"""Hybrid encryption of a JSON report to an RSA public key (reporting only).

The cover-fill report lists book titles, so it is personal data. The repository and the
report endpoint are public, so the report is only ever stored and served encrypted:

* a fresh random 256-bit AES key and 96-bit nonce per report;
* the JSON is sealed with AES-256-GCM (authenticated; the associated data binds the format);
* the AES key is wrapped with RSA-OAEP (SHA-256, MGF1-SHA-256) to the reporting public key.

Only the holder of the matching private key (kept off the server) can read it. The envelope
carries the SHA-256 fingerprint of the public key so the reader can tell which key was used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVELOPE_VERSION = 1
ALGORITHM = "RSA-OAEP-256+A256GCM"
AAD = b"shelfie-cover-report-v1"
MIN_RSA_BITS = 2048


def load_public_key(pem: bytes) -> rsa.RSAPublicKey:
    key = serialization.load_pem_public_key(pem)
    if not isinstance(key, rsa.RSAPublicKey):
        raise ValueError("the report key must be an RSA public key")
    if key.key_size < MIN_RSA_BITS:
        raise ValueError(f"the report key must be at least {MIN_RSA_BITS} bits")
    return key


def key_fingerprint(key: rsa.RSAPublicKey) -> str:
    der = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(der).hexdigest()


def _oaep() -> padding.OAEP:
    return padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None
    )


def encrypt_json(payload: Any, key: rsa.RSAPublicKey) -> dict[str, Any]:
    """Encrypt ``payload`` (JSON-serialisable) and return the envelope dict."""
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    aes_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext, AAD)
    wrapped = key.encrypt(aes_key, _oaep())
    b64 = base64.b64encode
    return {
        "version": ENVELOPE_VERSION,
        "alg": ALGORITHM,
        "key_sha256": key_fingerprint(key),
        "encrypted_key": b64(wrapped).decode("ascii"),
        "nonce": b64(nonce).decode("ascii"),
        "ciphertext": b64(ciphertext).decode("ascii"),
    }


def decrypt_json(envelope: dict[str, Any], private_key: rsa.RSAPrivateKey) -> Any:
    """Inverse of :func:`encrypt_json` (used by tests; the reader script has its own copy)."""
    if envelope.get("alg") != ALGORITHM:
        raise ValueError("unsupported report algorithm")
    b64d = base64.b64decode
    aes_key = private_key.decrypt(b64d(envelope["encrypted_key"]), _oaep())
    plaintext = AESGCM(aes_key).decrypt(b64d(envelope["nonce"]), b64d(envelope["ciphertext"]), AAD)
    return json.loads(plaintext.decode("utf-8"))
