# API reference

Every HTTP endpoint Shelfie exposes, with parameters and response shapes. All
routes are mounted under `/api` (`app/api/router.py`).

Since the accounts feature (wave 5) **every `/api/*` route needs a valid session cookie**
except four public ones: `GET /api/health`, `POST /api/auth/login`, `POST /api/auth/setup`
and `GET /api/auth/setup/{token}` (plus the read-only `GET /api/auth/config` and the
cover-fill results `GET /api/cover-fill/status|report`, which hold no plaintext personal data, and the secret-transfer routes `/api/secret-transfer/*`, which carry only public keys, signed ciphertext and status). A request without a session gets `401`. Each person's
data (library DB, `books.json`, covers) is a separate folder, resolved per request from the
session; see [auth.md](auth.md).

Every state-changing request (`POST`/`PUT`/`PATCH`/`DELETE`) must also carry the header
`X-Shelfie-Client: web` or it gets `403` (CSRF defence; the frontend adds it to every
request). When an `Origin` header is present it must match the request host.

> Generated from the current route code (`app/api/routes/*.py`) and the Pydantic
> schemas (`app/schemas/*.py`, `app/services/stats.py`). The live, always-current
> contract is FastAPI's own OpenAPI docs at `/docs` when the server is running.

## Conventions

- Dates are `YYYY-MM-DD` strings. List fields (`authors`, `shelves`, …) are JSON
  arrays. `signed` is a boolean.
- Errors return `{ "detail": "…" }` (or a list of validation messages for 422).
- `Book` is the full record; `VolumeSearchResult` is not-yet-saved external
  metadata; `BookInput` (create) / `BookPatch` (update) are the write bodies.
  See [data-pipeline.md](data-pipeline.md) for the full field table.

## Authentication

### `POST /api/auth/login` (public)
**Body:** `{ email, password }`. **Response:** `200` + `{ id, email, display_name, is_admin }`
and a `shelfie_session` cookie (HttpOnly, SameSite=Lax, 30-day sliding, Secure on HTTPS).
**Errors:** `401` "Invalid e-mail or password" (same message for unknown e-mail and wrong
password); `429` with `Retry-After` after more than 5 failed attempts for one e-mail or IP
within 15 minutes.

### `POST /api/auth/logout`
**Response:** `204`, session deleted and cookie cleared.

### `GET /api/auth/me`
**Response:** `{ id, email, display_name, is_admin }`; `401` when not logged in.

### `POST /api/auth/password`
**Body:** `{ current_password, new_password }`. **Response:** `204`; every OTHER session of
the user is revoked. **Errors:** `400` wrong current password; `422` new password shorter
than 10 characters.

### `GET /api/auth/setup/{token}` (public)
**Response:** `{ email, display_name, purpose }` for a valid link; `410` when expired or used.

### `POST /api/auth/setup` (public)
**Body:** `{ token, password }`. **Response:** `200` + `{ user }` and a session cookie (logs
the person in). **Errors:** `410` invalid/expired/used token; `422` weak password.

## Admin (admin session required)

### `GET /api/admin/users`
**Response:** array of `{ id, email, display_name, is_admin, disabled, has_password,
created_at, book_count }`.

### `POST /api/admin/users`
**Body:** `{ email, display_name }`. **Response:** `201` + `{ user, setup_url, expires_at }`;
creates an empty per-user data folder. `setup_url` is `<request-origin>/setup?token=<token>`.
**Errors:** `409` e-mail already exists.

### `PATCH /api/admin/users/{id}`
**Body:** `{ display_name?, disabled?, is_admin? }`. **Response:** the updated admin-user row.
**Errors:** `409` when the change would disable or demote the last active admin; `404` unknown
user.

### `POST /api/admin/users/{id}/setup-link`
**Response:** `{ setup_url, expires_at }` (a password-reset link; invalidates the user's older
unused links). **Errors:** `404` unknown user.

## Health

### `GET /api/health`
Returns `{ "status": "ok" }`.

## Books

### `GET /api/books`
List all books for the user, newest first (`added_at DESC, id DESC`).
**Response:** `Book[]`.

### `POST /api/books`
Add a book (from a search hit, the dataset, or manual entry).
**Body:** `BookInput` (only `title` is required; `metadata_source` defaults to
`manual`, set to `search` by the frontend when adding a hit).
**Response:** `201` + `Book`. If the book sets `stars`, ratings are recomputed and
the returned book includes the fresh `display_score`.
**Errors:** `409` "Book already in library" when `google_volume_id` already exists.

### `GET /api/books/{book_id}`
**Response:** `Book`. **Errors:** `404` "Book not found".

### `PATCH /api/books/{book_id}`
Partial update — only the fields sent are changed.
**Body:** `BookPatch` (any `BookInput` field except `external_id` / `metadata_source`).
**Response:** `Book`. If `stars` is in the patch, ratings are recomputed first.
**Errors:** `404` "Book not found".

### `DELETE /api/books/{book_id}`
**Response:** `204` (no content). **Errors:** `404` "Book not found".

## Search

### `GET /api/search`
Search external catalogues (Google Books, with OpenLibrary fallback). See
[library-and-search.md](library-and-search.md).

| Param | Type | Required | Meaning |
|---|---|---|---|
| `q` | str | yes | Free text or qualifier (`isbn:`, `intitle:`, `inauthor:`), min length 1 |
| `lang` | str | no | ISO-639-1 2-letter language filter |

**Response:** `SearchResponse` = `{ total_items: int, items: VolumeSearchResult[] }`.
**Errors:** `429` (Google rate limit, hint to set `GOOGLE_BOOKS_API_KEY`), `502`
(Google Books request failed).

## Covers

### `POST /api/covers`
Upload a cover image (multipart `file`).
**Validation:** ≤ 5 MB; JPEG/PNG/WebP by magic bytes.
**Response:** `201` + `{ "url": "/api/covers/<name>" }`.
**Errors:** `422` with the reason (empty, too large, unsupported type).

### `GET /api/covers/{name}`
Serve a stored cover. `name` must match `^[0-9a-f]{32}\.(jpg|png|webp)$`.
**Response:** the image file with a long immutable cache header.
**Errors:** `404` for a bad name or a missing file.

### `GET /api/cover-fill/status` (public)
Aggregate counts of the production cover-fill job (no titles, no ids): `state`
(`not_started` | `running` | `paused` | `waiting_for_sources` | `done` | `error`),
`total_books`, `missing_before`, `filled`, `remaining`, `not_found`, `pending`,
`skipped_concurrent`, `filled_by_source`, `backup_taken`, `comparisons_unchanged`.
See [covers.md](covers.md#production-job-cover-fill-on-fly).

### `GET /api/cover-fill/report` (public)
The detailed report (remaining books with title, author and reason; filled books with their
source), encrypted to the reporting RSA key: `{version, alg: "RSA-OAEP-256+A256GCM",
key_sha256, encrypted_key, nonce, ciphertext, generated_at}`. `404` before the first run.

## Statistics

### `GET /api/stats`
Reading statistics over finished books. See [statistics.md](statistics.md).

| Param | Type | Default | Meaning |
|---|---|---|---|
| `date_from` | date? | none | Finished on or after |
| `date_to` | date? | none | Finished on or before |
| `group_by` | enum | `month` | `shelf` / `tag` / `month` / `year` |

**Response:** `StatsResponse`:
```
{
  date_from, date_to, group_by,
  summary: { books, pages, average_stars, first_finished, last_finished },
  buckets: [ { key, books, pages } … ],
  books:  [ Book … ]
}
```
**Errors:** `422` when `date_from > date_to`.

## Ratings

Rating-engine endpoints. The comparison log is the source of truth; see
[../rating-engine-algorithm.md](../rating-engine-algorithm.md) for the algorithm.

### `POST /api/ratings/recompute`
Refit every rated book from its stars and the comparison log, then store scores.
**Response:** `{ rated_books: int, comparisons: int }`.

### `GET /api/ratings/pair`
Suggest the next most informative pair to compare.
| Param | Type | Meaning |
|---|---|---|
| `focus` | int? | Prefer pairs involving this book id |

**Response:** `{ left: Book, right: Book }`, or `204` when fewer than two books
are rated.

### `POST /api/ratings/compare`
Record one pairwise comparison, then recompute.
**Body:** `{ left_id: int, right_id: int, winner: "left"|"right"|"tie", session_id?: str }`.
**Response:** `{ left: Book, right: Book }` (the updated pair).
**Errors:** `422` when a book is unknown, unrated, or compared with itself; `404`
if a book cannot be read back.

## Agent (library assistant)

See [chatbot.md](chatbot.md).

### `POST /api/agui`
One **AG-UI run** of the assistant. **Body:** an AG-UI `RunAgentInput`
(`threadId` = canonical UUID, `runId`, `messages`, `tools` = the browser's screen tools,
`context` = the screen description). The server keeps the conversation per (user, `threadId`)
and reads only the new input (the last user message, or the tool results after it).
**Response:** `text/event-stream` of AG-UI events: `RUN_STARTED` → text / reasoning / tool-call
events → `RUN_FINISHED` (with `pendingToolCallIds` when browser tools must run) | `RUN_ERROR`.
A body that is not a `RunAgentInput`, or a bad `threadId`, is `422` Problem Details.
See [../agent-ag-ui-bedrock.md](../agent-ag-ui-bedrock.md).

### `DELETE /api/agui/threads/{thread_id}`
Forget one conversation ("new chat"). **Response:** `204`.

### `GET /api/transcribe/stream` (WebSocket)
Voice input: send `{action:"start"}`, binary 16 kHz 16-bit mono PCM frames, then `{action:"stop"}`;
receive `{partial|final|error}` transcript frames. Closes with code `4401` when the session cookie
is missing. See [voice-input.md](voice-input.md).

### `POST /api/warmup`
Free one-time warm-up of the mic and agent paths (no Bedrock call, no Transcribe stream).
The app calls it once when it opens. **Response:** `{ timings_ms }` (empty after the first call).
See [warm-up.md](warm-up.md).

## Series & waiting list

See [series-tracking.md](series-tracking.md) for the model and the check flow.

### `GET /api/series`
All series derived from the library, with computed progress. **Response:** `SeriesSummary[]`
(`series_key`, `name`, `author`, `aliases`, `owned_volumes[]`, `missing_volumes[]`,
`owned_count`, `read_count`, `unread_owned_count`, `total_known`, `section`, `watch`,
`next_expected`, `next_expected_pl`, `next_expected_en`, `checking`, `last_checked`,
`notes`, `release_summary`). Each `NextExpected` is `{ title, date, source_url, confidence,
status }` where `status ∈ {released, announced, in_translation, no_news, unknown}`.

### `GET /api/series/{key}`
One series by canonical key **or any alias** (e.g. `Kroniki Mroku` → King's Dark Tidings).
Poll this while `checking` is true to see the researched release land. **Response:**
`SeriesSummary`, or `404`.

### `PATCH /api/series/{key}`
Edit a series. **Body** (all optional, only the fields present are applied):
`{ watch?, display_name?, aliases?: string[], author?, total_volumes?: int, notes? }`.
Setting `watch=true` schedules the web release-research step as a background task and
returns at once with `checking=true` (poll `GET /api/series/{key}`). To rename across all
member books use `/rename`. **Response:** `SeriesSummary`. **Errors:** `404`.

### `POST /api/series/{key}/books`
Add a library book to the series (sets `book.series` + `book.volume`, mirrored to
`books.json`). A brand-new series name as `{key}` is created. **Body:**
`{ book_id: int, volume?: str }`. **Response:** `SeriesSummary`. **Errors:** `404`.

### `DELETE /api/series/{key}/books/{book_id}`
Remove a book from the series (clears its `series`/`volume`). **Response:** `SeriesSummary`.

### `PATCH /api/series/{key}/books/{book_id}`
Change a member book's volume. **Body:** `{ volume?: str }`. **Response:** `SeriesSummary`.

### `POST /api/series/{key}/rename`
Rename the series on every member book; the old name becomes an alias. **Body:**
`{ name: str }`. **Response:** `SeriesSummary`.

### `POST /api/series/{key}/merge`
Merge another series into this one (its books move here, its names become aliases).
**Body:** `{ other_key: str }`. **Response:** `SeriesSummary`.

### `POST /api/series/{key}/refresh`
Re-run the web release-research step for one series (DuckDuckGo + page fetch, disk-cached,
budget 12; **never Google Books**). Schedules it as a background task and returns at once
with `checking=true`. **Response:** `SeriesSummary`.

### `POST /api/series/check`
Re-run web release research for every watched series. **Response:** `{ checked, updated,
series[], notes }`.

### `GET /api/series/alerts`
Notifications. **Response:** `{ count, in_progress: SeriesAlert[], new_volume: SeriesAlert[] }`.

### `GET /api/series/expected`
Waiting-list entries. **Response:** `ExpectedBook[]`.

### `POST /api/series/expected`
Add a not-yet-owned upcoming book. **Body:** `{ title, author?, series_name?, volume?,
expected_date?, source_url?, ... }`. **Response:** `201 ExpectedBook`.

### `DELETE /api/series/expected/{id}`
Remove a waiting-list entry. **Response:** `204`.

## Books (favourite)

The favourite flag uses the existing book update: `PATCH /api/books/{id}` with
`{ "favourite": true | false }`. See [favourites.md](favourites.md).

### `/api/secret-transfer/*` (public)
`GET status`, `GET recipient-key`, `POST payload` (signed and encrypted, once per armed
transfer) and `GET payload`. Plaintext is never accepted or returned. See
[secret-transfer.md](secret-transfer.md#endpoints-public-cache-control-no-store).
