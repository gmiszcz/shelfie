"""Deploy to Fly and, when requested, receive one secret and set it on the app (CI only).

Run by the ``deploy`` job of ``.github/workflows/ci.yml`` on a push to ``main``. Flow
(details in ``docs/features/secret-transfer.md``):

1. With no ``SECRET_TRANSFER_REQUEST``, or when ``/api/secret-transfer/status`` shows that
   request already applied and verified, it runs a plain ``flyctl deploy`` and stops.
2. Otherwise it creates an RSA key in memory for this run only, deploys with the public key
   in ``--env SECRET_TRANSFER_*`` (arming the app) and prints the transfer id and key
   fingerprint.
3. It polls the app for the signed, encrypted payload for up to ``--wait`` seconds. If none
   arrives it fails with a clear message; the app is already deployed and keeps running.
4. It checks the signature (key from this checkout) and every claim, decrypts, masks the value
   in the GitHub log, and pipes ``NAME=value`` plus ``SECRET_TRANSFER_APPLIED=<id>`` to
   ``flyctl secrets import`` on stdin (never as an argument). Fly restarts the machine.
5. It waits for the app's Bedrock check and reports only ok/failed.

The private key exists only in this process. The value is never printed except inside the
``::add-mask::`` command, which the runner consumes, so this refuses to decrypt outside
GitHub Actions.
"""

from __future__ import annotations

import argparse
import os
import subprocess  # nosec B404 - runs flyctl with fixed arguments
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx

from app.services import secret_transfer as st

Runner = Callable[[Sequence[str], str | None], int]
POLL_S = 10.0


def log(msg: str) -> None:
    print(msg, flush=True)


def gh_error(msg: str) -> None:
    print(f"::error title=Secret transfer::{msg}", flush=True)


def default_runner(cmd: Sequence[str], stdin: str | None) -> int:
    # Fixed argv (no shell); the secret only ever travels on stdin.
    proc = subprocess.run(list(cmd), input=stdin, text=True, check=False)  # nosec B603
    return proc.returncode


def summary(lines: Sequence[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def get_json(client: httpx.Client, url: str) -> dict[str, Any] | None:
    try:
        resp = client.get(url, headers={"Cache-Control": "no-cache"})
    except httpx.HTTPError as exc:
        log(f"  GET {url}: {type(exc).__name__}")
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def already_done(status: dict[str, Any] | None, request: str) -> bool:
    if not status:
        return False
    applied = status.get("applied_transfer_id") or ""
    check = status.get("bedrock_check") or {}
    return (
        isinstance(applied, str)
        and applied.startswith(f"{request}.")
        and check.get("transfer_id") == applied
        and check.get("ok") is True
    )


def deploy_cmd(app: str, image: str, env: dict[str, str]) -> list[str]:
    cmd = ["flyctl", "deploy", "--app", app, "--image", image, "--ha=false", "--yes"]
    for name, value in env.items():
        cmd += ["--env", f"{name}={value}"]
    return cmd


def main(
    argv: Sequence[str] | None = None,
    *,
    client: httpx.Client | None = None,
    runner: Runner = default_runner,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> int:
    p = argparse.ArgumentParser(description="Fly deploy with an optional one-time secret transfer")
    p.add_argument("--app", required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--request", default=os.environ.get("SECRET_TRANSFER_REQUEST", ""))
    p.add_argument("--wait", type=int, default=600, help="seconds to wait for the upload")
    p.add_argument("--check-wait", type=int, default=300, help="seconds to wait for the check")
    p.add_argument("--signer", type=Path, default=Path("app/resources/cover_report_public.pem"))
    args = p.parse_args(argv)
    base = args.base_url.rstrip("/")
    if not base.startswith("https://"):
        gh_error("--base-url must be https")
        return 2
    request = args.request.strip()
    http = client or httpx.Client(timeout=20.0, follow_redirects=False)

    if not request:
        log("No SECRET_TRANSFER_REQUEST: plain deploy.")
        return runner(deploy_cmd(args.app, args.image, {}), None)
    if not st.TRANSFER_ID_RE.fullmatch(request) or len(request) > 64:
        gh_error("SECRET_TRANSFER_REQUEST has an invalid format")
        return 2
    if already_done(get_json(http, f"{base}/api/secret-transfer/status"), request):
        log(f"Secret transfer '{request}' is already applied and verified: plain deploy.")
        return runner(deploy_cmd(args.app, args.image, {}), None)

    if os.environ.get("GITHUB_ACTIONS") != "true":
        gh_error("refusing to receive a secret outside GitHub Actions (log masking)")
        return 2
    signer = st.load_signer_public_key(args.signer.read_bytes())
    run_id = os.environ.get("GITHUB_RUN_ID", "0")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    transfer_id = f"{request}.{run_id}.{attempt}"
    key = st.generate_recipient_key()
    fp = st.fingerprint(key.public_key())
    expires = int(clock()) + args.wait + 60
    env = {
        "SECRET_TRANSFER_ID": transfer_id,
        "SECRET_TRANSFER_PUBKEY": st.public_key_to_b64(key.public_key()),
        "SECRET_TRANSFER_EXPIRES": str(expires),
    }
    rc = runner(deploy_cmd(args.app, args.image, env), None)
    if rc != 0:
        gh_error(f"flyctl deploy failed (exit {rc}); no transfer was armed")
        return rc

    info = [
        "### Secret transfer armed",
        f"- transfer id: `{transfer_id}`",
        f"- recipient key SHA-256: `{fp}`",
        f"- waiting up to {args.wait // 60} min for the upload",
        "- run locally: `bedrock_transfer_upload.py --expect-fingerprint <the SHA-256 above>`",
    ]
    for line in info:
        log(line)
    summary(info)

    deadline = clock() + args.wait
    stored: dict[str, Any] | None = None
    seen_armed = False
    while clock() < deadline:
        status = get_json(http, f"{base}/api/secret-transfer/status") or {}
        if status.get("transfer_id") == transfer_id:
            seen_armed = True
            if status.get("recipient_key_sha256") != fp:
                gh_error("the app advertises a different recipient key; aborting")
                return 1
            if status.get("payload_received"):
                stored = get_json(http, f"{base}/api/secret-transfer/payload")
                if stored:
                    break
        sleep(POLL_S)
    if stored is None:
        where = "the app never reported this transfer as armed" if not seen_armed else ""
        gh_error(
            f"no payload was uploaded within {args.wait // 60} min {where}".rstrip()
            + ". The app is deployed and running; no secret was changed. Retry with "
            "'Re-run jobs' on this workflow run (a new key and transfer id are made)."
        )
        summary(["**No payload received. Nothing changed. Re-run the job to retry.**"])
        return 1

    try:
        verified = st.verify_upload(
            stored,
            signer=signer,
            app=args.app,
            transfer_id=transfer_id,
            recipient_key_sha256=fp,
            now=int(clock()),
        )
        name, value = st.open_payload(verified, key)
    except st.TransferError as exc:
        gh_error(f"payload rejected: {exc}")
        return 1
    # The runner swallows this line and masks the value in every later log line.
    print(f"::add-mask::{value}", flush=True)
    log(f"Payload {verified.jti} verified and decrypted; setting {name} on {args.app}.")
    stdin = f"{name}={value}\nSECRET_TRANSFER_APPLIED={transfer_id}\n"
    del value
    rc = runner(["flyctl", "secrets", "import", "--app", args.app], stdin)
    del stdin
    if rc != 0:
        gh_error(f"flyctl secrets import failed (exit {rc})")
        return rc
    log(f"{name} set on {args.app}. Waiting for the in-app Bedrock check.")

    check_deadline = clock() + args.check_wait
    while clock() < check_deadline:
        status = get_json(http, f"{base}/api/secret-transfer/status") or {}
        check = status.get("bedrock_check") or {}
        if (
            status.get("applied_transfer_id") == transfer_id
            and check.get("transfer_id") == transfer_id
        ):
            ok = check.get("ok") is True
            result = "ok" if ok else f"failed ({check.get('error')})"
            log(f"Bedrock check from production: {result}")
            summary([f"**{name} set on {args.app}. Bedrock check from production: {result}**"])
            if not ok:
                gh_error(f"secret set, but the Bedrock check failed: {check.get('error')}")
            return 0 if ok else 1
        sleep(POLL_S)
    gh_error("secret set, but the Bedrock check result did not appear in time")
    return 1


if __name__ == "__main__":
    sys.exit(main())
