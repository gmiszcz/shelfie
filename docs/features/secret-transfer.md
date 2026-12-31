# One-time secret transfer (`AWS_BEARER_TOKEN_BEDROCK` on Fly)

Sets a real Fly secret on `mybooks` from a machine that has neither a Fly token for the app
nor write access to GitHub secrets. The only party that can set Fly secrets is the `deploy`
job (its `FLY_API_TOKEN`), so the value is handed to that job, encrypted, through the app.

Code: `app/services/secret_transfer.py` (protocol), `app/services/secret_relay.py` (server),
`app/api/routes/secret_transfer.py` (endpoints), `scripts/secret_transfer_deploy.py` (deploy
job). Tests: `tests/test_secret_transfer.py`.

## Flow

```
deploy job (main only)                 mybooks app (relay)                  Patryk's machine
------------------------               -------------------                  ----------------
RSA-3072 key in memory (this run)
flyctl deploy --env SECRET_TRANSFER_ID/_PUBKEY/_EXPIRES  ->  armed
prints transfer id + key SHA-256                      GET recipient-key  <-  upload script
                                                      POST payload       <-  encrypt to job key,
                                                        verify signature,    sign with the
                                                        store once (0600)    reporting key
poll GET payload (still encrypted)  <-
verify signature + claims, decrypt
::add-mask::, flyctl secrets import (stdin)
  AWS_BEARER_TOKEN_BEDROCK=...
  SECRET_TRANSFER_APPLIED=<id>   ->  restart: disarmed, payloads deleted,
                                     one Bedrock Converse call (maxTokens 1)
poll GET status -> ok / failed   <-  records ok/failed + error class only
```

```mermaid
sequenceDiagram
  participant J as deploy job (main)
  participant A as mybooks app
  participant P as upload script (local)
  J->>J: RSA-3072 key in memory
  J->>A: flyctl deploy --env SECRET_TRANSFER_* (arm)
  P->>A: GET recipient-key
  P->>A: POST payload (encrypted + signed)
  A->>A: verify signature and claims, store once (0600)
  J->>A: GET payload (still encrypted)
  J->>J: verify, decrypt, ::add-mask::
  J->>A: flyctl secrets import (stdin), restart
  A->>A: delete payloads, one Bedrock call
  J->>A: GET status: ok / failed
```

- `SECRET_TRANSFER_REQUEST` in `.github/workflows/ci.yml` turns it on. While that request is
  not applied and verified (`/api/secret-transfer/status`), every deploy arms a transfer and
  waits up to 10 minutes. Empty means plain deploy. A new value rotates again.
- No upload within 10 minutes: the step fails with a clear error. The app is already deployed
  and serving; no secret changed. Retry with "Re-run jobs" (new key and transfer id).

## Security properties

- **No decryption key on the server.** The private key exists only in the deploy step's
  process and disappears with the runner. The app stores and serves ciphertext only, so the
  public `GET /api/secret-transfer/payload` exposes nothing usable.
- **Authenticity.** Uploads must be signed (RSA-PSS-SHA256) by the reporting private key
  (`app/resources/cover_report_public.pem` is its public half; the private key stays on
  Patryk's machine). The app checks this before storing; the deploy job checks it again
  against the key in its own checkout of `main`.
- **Replay.** The payload carries `purpose`, `app`, `secret_name`, `transfer_id` (request +
  run id + attempt), the recipient key fingerprint, a random `jti`, `iat` and `exp` (at most
  15 minutes). The app stores one payload per transfer (atomic create, 409 for a second one).
  The AES-GCM associated data binds the ciphertext to `transfer_id` and `jti`.
- **Scope.** Only `AWS_BEARER_TOKEN_BEDROCK` can be set. The value must match
  `[A-Za-z0-9+/=._:&-]{20,8192}`, so it cannot inject extra `NAME=VALUE` lines.
- **No plaintext in logs or argv.** The job masks the value with `::add-mask::` (and refuses to
  decrypt outside GitHub Actions) and sends it to `flyctl secrets import` on stdin. The upload
  script reads it from the environment and never prints it.
- **Trust in the served public key.** Whoever controls the `mybooks` machine could serve a
  different key. That party could read the secret from the process environment anyway once it
  is set. The upload script can still pin the key with `--expect-fingerprint`, using the
  value from the job log.
- **Workflow scope.** The job runs only for a push to `main`. The GitHub environment
  `production` has no branch policy, so anyone with write access could run a modified workflow
  from another branch with `FLY_API_TOKEN`. That gap already existed and only a repository
  admin can close it, by limiting the environment to `main`.

## Why not Fly SSH or Machines exec

An app-scoped deploy token (`fly tokens create deploy`) manages the app's machines and
secrets. Fly also issues separate `ssh` and `machine-exec` tokens, so whether the existing
token is allowed to `fly ssh console` or exec depends on how it was minted, and that cannot
be checked from here. The design above needs only `flyctl deploy --env` and
`flyctl secrets import`, which every deploy token can do.

## Endpoints (public, `Cache-Control: no-store`)

| Route | Returns |
|---|---|
| `GET /api/secret-transfer/status` | `armed`, `transfer_id`, `expires_at`, `recipient_key_sha256`, `payload_received`, `applied_transfer_id`, `bedrock_check` (`ok`, `error` class, `checked_at`) |
| `GET /api/secret-transfer/recipient-key` | job public key (base64 DER), fingerprints, expiry; 404 unless armed |
| `POST /api/secret-transfer/payload` | `{payload, signature}`; needs `X-Shelfie-Client: web`; 201, 400 (failed check), 404 (not armed), 409 (already received), 413 (over 16 KB) |
| `GET /api/secret-transfer/payload` | the stored signed, encrypted payload; 404 if none |
