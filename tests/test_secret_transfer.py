"""One-time secret hand-over: protocol, relay endpoints, Bedrock check and the deploy script.

Everything is offline: test RSA keys, a fake flyctl runner, an httpx MockTransport that
forwards to the app's own TestClient, and a fake Bedrock ping.
"""

from __future__ import annotations

import base64
import json
import stat
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.services import secret_relay
from app.services import secret_transfer as st
from scripts import secret_transfer_deploy as deploy

SECRET = "ABSKQmVkcm9ja0FQSUtleS10ZXN0LXZhbHVlLW5vdC1yZWFs" + "x" * 40
WEB = {"X-Shelfie-Client": "web"}


@pytest.fixture(scope="module")
def signer_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def recipient_key() -> rsa.RSAPrivateKey:
    return st.generate_recipient_key()


@pytest.fixture
def signer_pem(tmp_path: Path, signer_key: rsa.RSAPrivateKey) -> Path:
    path = tmp_path / "signer.pem"
    path.write_bytes(
        signer_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return path


@pytest.fixture
def relay_settings(
    tmp_path: Path, signer_pem: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Settings]:
    """The cached Settings with the transfer fields pointed at temp paths (restored after)."""
    settings = get_settings()
    for name, value in {
        "secret_transfer_dir": str(tmp_path / "secret-transfer"),
        "secret_transfer_signer_key_path": str(signer_pem),
        "secret_transfer_id": None,
        "secret_transfer_pubkey": None,
        "secret_transfer_expires": None,
        "secret_transfer_applied": None,
        "secret_transfer_app": "mybooks",
    }.items():
        monkeypatch.setattr(settings, name, value)
    yield settings


def arm(settings: Settings, key: rsa.RSAPrivateKey, tid: str = "req.1.1", ttl: int = 600) -> None:
    settings.secret_transfer_id = tid
    settings.secret_transfer_pubkey = st.public_key_to_b64(key.public_key())
    settings.secret_transfer_expires = int(time.time()) + ttl


def upload(
    signer: rsa.RSAPrivateKey, recipient: rsa.RSAPrivateKey, tid: str = "req.1.1", **kw: Any
) -> dict[str, str]:
    return st.build_upload(
        secret_name="AWS_BEARER_TOKEN_BEDROCK",
        secret_value=SECRET,
        app=kw.pop("app", "mybooks"),
        transfer_id=tid,
        recipient=recipient.public_key(),
        signer=signer,
        **kw,
    )


def resign(body: dict[str, str], signer: rsa.RSAPrivateKey, **changes: Any) -> dict[str, str]:
    claims = json.loads(base64.b64decode(body["payload"]))
    claims.update(changes)
    raw = st.canonical_json(claims)
    sig = signer.sign(raw, st._pss(), hashes.SHA256())
    return {
        "payload": base64.b64encode(raw).decode(),
        "signature": base64.b64encode(sig).decode(),
    }


def verify(
    body: dict[str, Any], signer: rsa.RSAPrivateKey, recipient: rsa.RSAPrivateKey, **kw: Any
):
    return st.verify_upload(
        body,
        signer=signer.public_key(),
        app=kw.pop("app", "mybooks"),
        transfer_id=kw.pop("transfer_id", "req.1.1"),
        recipient_key_sha256=kw.pop("fp", st.fingerprint(recipient.public_key())),
        **kw,
    )


# --- protocol -----------------------------------------------------------------------------


def test_round_trip(signer_key: rsa.RSAPrivateKey, recipient_key: rsa.RSAPrivateKey) -> None:
    body = upload(signer_key, recipient_key)
    assert SECRET not in json.dumps(body)
    assert SECRET.encode() not in base64.b64decode(body["payload"])
    verified = verify(body, signer_key, recipient_key)
    assert st.open_payload(verified, recipient_key) == ("AWS_BEARER_TOKEN_BEDROCK", SECRET)
    assert verified.claims["exp"] - verified.claims["iat"] == 600


def test_tampering_and_wrong_keys_are_rejected(
    signer_key: rsa.RSAPrivateKey, recipient_key: rsa.RSAPrivateKey
) -> None:
    body = upload(signer_key, recipient_key)
    raw = bytearray(base64.b64decode(body["payload"]))
    raw[10] ^= 1
    tampered = {**body, "payload": base64.b64encode(bytes(raw)).decode()}
    with pytest.raises(st.TransferError, match="bad signature"):
        verify(tampered, signer_key, recipient_key)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(st.TransferError, match="bad signature"):
        verify(upload(other, recipient_key), signer_key, recipient_key)
    with pytest.raises(st.TransferError, match="transfer_id"):
        verify(body, signer_key, recipient_key, transfer_id="req.2.1")
    with pytest.raises(st.TransferError, match="recipient_key_sha256"):
        verify(body, signer_key, recipient_key, fp="0" * 64)
    with pytest.raises(st.TransferError, match="app"):
        verify(body, signer_key, recipient_key, app="przepisnik")
    with pytest.raises(st.TransferError, match="purpose"):
        verify(resign(body, signer_key, purpose="other"), signer_key, recipient_key)
    with pytest.raises(st.TransferError, match="secret name"):
        verify(resign(body, signer_key, secret_name="FLY_API_TOKEN"), signer_key, recipient_key)
    with pytest.raises(st.TransferError, match="algorithm"):
        verify({**body, "signature_alg": "none"}, signer_key, recipient_key)


def test_expiry_and_lifetime(
    signer_key: rsa.RSAPrivateKey, recipient_key: rsa.RSAPrivateKey
) -> None:
    now = int(time.time())
    body = upload(signer_key, recipient_key, now=now - 700)
    with pytest.raises(st.TransferError, match="expired"):
        verify(body, signer_key, recipient_key)
    with pytest.raises(st.TransferError, match="future"):
        verify(upload(signer_key, recipient_key, now=now + 600), signer_key, recipient_key)
    long = resign(upload(signer_key, recipient_key), signer_key, exp=now + 3600)
    with pytest.raises(st.TransferError, match="lifetime"):
        verify(long, signer_key, recipient_key)
    capped = upload(signer_key, recipient_key, lifetime_s=99999)
    claims = verify(capped, signer_key, recipient_key).claims
    assert claims["exp"] - claims["iat"] == st.MAX_LIFETIME_S


def test_ciphertext_is_bound_to_jti(
    signer_key: rsa.RSAPrivateKey, recipient_key: rsa.RSAPrivateKey
) -> None:
    body = resign(upload(signer_key, recipient_key), signer_key, jti="f" * 32)
    with pytest.raises(st.TransferError, match="decrypted"):
        st.open_payload(verify(body, signer_key, recipient_key), recipient_key)


def test_sender_refuses_bad_input(
    signer_key: rsa.RSAPrivateKey, recipient_key: rsa.RSAPrivateKey
) -> None:
    common: dict[str, Any] = {
        "app": "mybooks",
        "transfer_id": "req.1.1",
        "recipient": recipient_key.public_key(),
        "signer": signer_key,
    }
    with pytest.raises(st.TransferError, match="name"):
        st.build_upload(secret_name="OTHER", secret_value=SECRET, **common)
    for bad in ("short", SECRET + "\n", SECRET + " #x", 'a"' * 20):
        with pytest.raises(st.TransferError, match="format"):
            st.build_upload(secret_name="AWS_BEARER_TOKEN_BEDROCK", secret_value=bad, **common)
    small = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(st.TransferError, match="3072"):
        st.public_key_from_b64(st.public_key_to_b64(small.public_key()))


# --- relay endpoints ----------------------------------------------------------------------


def test_disarmed_endpoints(auth_client: TestClient, relay_settings: Settings) -> None:
    status = auth_client.get("/api/secret-transfer/status").json()
    assert status["armed"] is False and status["bedrock_check"] is None
    assert auth_client.get("/api/secret-transfer/recipient-key").status_code == 404
    assert auth_client.get("/api/secret-transfer/payload").status_code == 404
    resp = auth_client.post("/api/secret-transfer/payload", json={}, headers=WEB)
    assert resp.status_code == 404


def test_upload_once_and_relay(
    auth_client: TestClient,
    relay_settings: Settings,
    signer_key: rsa.RSAPrivateKey,
    recipient_key: rsa.RSAPrivateKey,
) -> None:
    arm(relay_settings, recipient_key)
    info = auth_client.get("/api/secret-transfer/recipient-key").json()
    assert info["recipient_key_sha256"] == st.fingerprint(recipient_key.public_key())
    assert info["signer_key_sha256"] == st.fingerprint(signer_key.public_key())
    recipient = st.public_key_from_b64(info["recipient_key"])
    assert st.fingerprint(recipient) == info["recipient_key_sha256"]

    body = upload(signer_key, recipient_key)
    assert auth_client.post("/api/secret-transfer/payload", json=body).status_code == 403
    resp = auth_client.post("/api/secret-transfer/payload", json=body, headers=WEB)
    assert resp.status_code == 201, resp.text
    again = upload(signer_key, recipient_key)
    resp = auth_client.post("/api/secret-transfer/payload", json=again, headers=WEB)
    assert resp.status_code == 409

    stored_file = next(relay_settings.secret_transfer_path.glob("payload-*.json"))
    assert stat.S_IMODE(stored_file.stat().st_mode) == 0o600
    assert SECRET not in stored_file.read_text()
    assert auth_client.get("/api/secret-transfer/status").json()["payload_received"] is True
    served = auth_client.get("/api/secret-transfer/payload").json()
    verified = verify(served, signer_key, recipient_key)
    assert st.open_payload(verified, recipient_key)[1] == SECRET


def test_upload_rejections(
    auth_client: TestClient,
    relay_settings: Settings,
    signer_key: rsa.RSAPrivateKey,
    recipient_key: rsa.RSAPrivateKey,
) -> None:
    arm(relay_settings, recipient_key)
    url = "/api/secret-transfer/payload"
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    resp = auth_client.post(url, json=upload(other, recipient_key), headers=WEB)
    assert resp.status_code == 400 and "signature" in resp.json()["detail"]
    resp = auth_client.post(url, json=upload(signer_key, recipient_key, tid="req.9.1"), headers=WEB)
    assert resp.status_code == 400
    resp = auth_client.post(url, content=b"x" * (st.MAX_BODY_BYTES + 1), headers=WEB)
    assert resp.status_code == 413
    resp = auth_client.post(url, content=b"not json", headers=WEB)
    assert resp.status_code == 400
    assert not list(relay_settings.secret_transfer_path.glob("payload-*"))
    # An expired arming accepts nothing.
    arm(relay_settings, recipient_key, ttl=-1)
    resp = auth_client.post(url, json=upload(signer_key, recipient_key), headers=WEB)
    assert resp.status_code == 404


def test_applied_disarms_cleans_up_and_checks(
    relay_settings: Settings,
    signer_key: rsa.RSAPrivateKey,
    recipient_key: rsa.RSAPrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arm(relay_settings, recipient_key)
    secret_relay.accept_upload(relay_settings, upload(signer_key, recipient_key))
    relay_settings.secret_transfer_applied = "req.1.1"
    assert secret_relay.current_armed(relay_settings) is None
    assert secret_relay.cleanup(relay_settings) == 1
    assert not list(relay_settings.secret_transfer_path.glob("payload-*"))

    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    missing = secret_relay.run_bedrock_check(relay_settings, ping=lambda _s: None)
    assert missing is not None and missing["ok"] is False

    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", SECRET)

    class Denied(Exception):
        response = {"Error": {"Code": "AccessDeniedException", "Message": "nope"}}

    def deny(_s: Settings) -> None:
        raise Denied("detail that must not be stored")

    failed = secret_relay.run_bedrock_check(relay_settings, ping=deny)
    assert failed is not None
    assert (failed["ok"], failed["error"]) == (False, "Denied:AccessDeniedException")
    calls: list[int] = []
    ok = secret_relay.run_bedrock_check(relay_settings, ping=lambda _s: calls.append(1))
    assert ok is not None and ok["ok"] is True and calls == [1]
    # A success is final: no second Bedrock call for the same transfer.
    secret_relay.run_bedrock_check(relay_settings, ping=lambda _s: calls.append(1))
    assert calls == [1]
    status = secret_relay.public_status(relay_settings)
    assert status["applied_transfer_id"] == "req.1.1"
    assert status["bedrock_check"]["ok"] is True
    assert "detail" not in json.dumps(status)


# --- deploy script ------------------------------------------------------------------------


class FakeFly:
    """Records flyctl calls; ``deploy --env`` arms the relay settings like Fly would."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, cmd: Sequence[str], stdin: str | None) -> int:
        cmd = list(cmd)
        self.calls.append((cmd, stdin))
        if cmd[:2] == ["flyctl", "deploy"]:
            env = dict(v.split("=", 1) for k, v in zip(cmd, cmd[1:], strict=False) if k == "--env")
            self.settings.secret_transfer_id = env.get("SECRET_TRANSFER_ID")
            self.settings.secret_transfer_pubkey = env.get("SECRET_TRANSFER_PUBKEY")
            exp = env.get("SECRET_TRANSFER_EXPIRES")
            self.settings.secret_transfer_expires = int(exp) if exp else None
        if cmd[:3] == ["flyctl", "secrets", "import"]:
            assert stdin is not None
            values = dict(line.split("=", 1) for line in stdin.splitlines())
            self.settings.secret_transfer_applied = values["SECRET_TRANSFER_APPLIED"]
            secret_relay.run_bedrock_check(self.settings, ping=lambda _s: None)
        return 0


def app_transport(auth_client: TestClient, on_poll: Any = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if on_poll is not None:
            on_poll(request)
        resp = auth_client.get(request.url.path)
        return httpx.Response(resp.status_code, content=resp.content)

    return httpx.Client(transport=httpx.MockTransport(handler))


ARGS = ["--app", "mybooks", "--image", "img:1", "--base-url", "https://mybooks.fly.dev"]


def test_deploy_plain_without_request(relay_settings: Settings, auth_client: TestClient) -> None:
    fly = FakeFly(relay_settings)
    rc = deploy.main([*ARGS, "--request", ""], client=app_transport(auth_client), runner=fly)
    assert rc == 0
    assert fly.calls == [(deploy.deploy_cmd("mybooks", "img:1", {}), None)]


def test_deploy_full_transfer(
    relay_settings: Settings,
    auth_client: TestClient,
    signer_key: rsa.RSAPrivateKey,
    signer_pem: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "77")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", SECRET)  # what Fly would inject
    fly = FakeFly(relay_settings)
    uploaded: list[bool] = []

    def sender(_request: httpx.Request) -> None:
        # Plays Patryk's upload script once the app is armed.
        info = secret_relay.recipient_info(relay_settings)
        if info and not uploaded:
            body = st.build_upload(
                secret_name="AWS_BEARER_TOKEN_BEDROCK",
                secret_value=SECRET,
                app="mybooks",
                transfer_id=info["transfer_id"],
                recipient=st.public_key_from_b64(info["recipient_key"]),
                signer=signer_key,
            )
            secret_relay.accept_upload(relay_settings, body)
            uploaded.append(True)

    rc = deploy.main(
        [*ARGS, "--request", "bedrock-1", "--signer", str(signer_pem)],
        client=app_transport(auth_client, sender),
        runner=fly,
        sleep=lambda _s: None,
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    deploy_argv, deploy_stdin = fly.calls[0]
    assert "--env" in deploy_argv and deploy_stdin is None
    import_argv, import_stdin = fly.calls[1]
    assert import_argv == ["flyctl", "secrets", "import", "--app", "mybooks"]
    assert import_stdin == (
        f"AWS_BEARER_TOKEN_BEDROCK={SECRET}\nSECRET_TRANSFER_APPLIED=bedrock-1.77.2\n"
    )
    assert all(SECRET not in " ".join(argv) for argv, _ in fly.calls)
    # The value appears exactly once, in the runner-consumed mask command.
    assert out.count(SECRET) == 1 and f"::add-mask::{SECRET}\n" in out
    assert "Bedrock check from production: ok" in out
    # Next deploy: already done, so plain deploy without waiting.
    fly2 = FakeFly(relay_settings)
    rc = deploy.main(
        [*ARGS, "--request", "bedrock-1"], client=app_transport(auth_client), runner=fly2
    )
    assert rc == 0 and fly2.calls == [(deploy.deploy_cmd("mybooks", "img:1", {}), None)]


def test_deploy_times_out_without_upload(
    relay_settings: Settings,
    auth_client: TestClient,
    signer_pem: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    fly = FakeFly(relay_settings)
    clock = [time.time()]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    rc = deploy.main(
        [*ARGS, "--request", "bedrock-1", "--wait", "60", "--signer", str(signer_pem)],
        client=app_transport(auth_client),
        runner=fly,
        sleep=sleep,
        clock=lambda: clock[0],
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "no payload was uploaded within 1 min." in out and "Re-run" in out
    assert len(fly.calls) == 1  # deployed, no secrets import


def test_deploy_refuses_outside_actions(
    relay_settings: Settings, auth_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fly = FakeFly(relay_settings)
    rc = deploy.main(
        [*ARGS, "--request", "bedrock-1"], client=app_transport(auth_client), runner=fly
    )
    assert rc == 2 and fly.calls == []


def test_already_done_requires_matching_ok_check() -> None:
    ok = {"applied_transfer_id": "r.1.1", "bedrock_check": {"transfer_id": "r.1.1", "ok": True}}
    assert deploy.already_done(ok, "r")
    assert not deploy.already_done(ok, "r2")
    assert not deploy.already_done(
        {**ok, "bedrock_check": {"transfer_id": "r.1.1", "ok": False}}, "r"
    )
    assert not deploy.already_done(None, "r")
