"""Production background job: give every cover-less book in ONE user's library a cover.

Runs inside the server process on a daemon thread, started from the app lifespan when
``COVER_FILL_ENABLED=true`` and ``COVER_FILL_EMAIL`` names the account (see
``docs/features/covers.md``). It never blocks startup or the health check: it waits
``COVER_FILL_START_DELAY_S`` first and does all network and file work off the event loop.

Safety rules:

* **One library only.** The e-mail is resolved to a user id in ``auth.sqlite``; only
  ``data/users/<id>/`` is read or written. No other user's folder is opened.
* **Back up first.** Before the first write of a job version the user's SQLite (online backup
  API) and ``books.json`` are copied to ``data/cover-fill/backup-<timestamp>/``.
* **Never overwrite a cover.** The DB write is
  ``UPDATE ... WHERE id = ? AND (cover_url IS NULL OR TRIM(cover_url) = '')``. When the user set
  a cover in the meantime the update matches no row, the downloaded file is deleted and the
  book is recorded as ``skipped_concurrent``. ``books.json`` is likewise only filled when its
  record has no cover.
* **Only ``cover_url`` (and ``updated_at``) change.** Ratings, comparisons and reading data are
  never written; the comparison count is checked before and after.
* **Existing storage.** Covers are stored with :func:`app.services.books.save_cover` in the
  user's ``covers/`` folder and referenced as ``/api/covers/<name>``, like an upload.
* **Resumable.** Progress is saved to ``data/cover-fill/state.json`` after every book. Fly
  stops the idle machine at any moment; the next start continues where it stopped. A write is
  recorded as ``pending_write`` before the DB update and reconciled on the next start.

Outputs: ``status.json`` (aggregate counts only, served in plaintext) and ``report.enc.json``
(titles, authors and reasons, encrypted to the reporting public key, see
:mod:`app.services.report_crypto`).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.integrations import cover_sources
from app.integrations.cover_sources import BookQuery, CoverFinder, LookupResult
from app.services import books_json, report_crypto
from app.services.books import CoverError, save_cover
from app.userdata import UserData
from scripts import _dataio

logger = logging.getLogger(__name__)

# Bump to re-check every book (e.g. after adding a new source). Older state is archived.
JOB_VERSION = 1
# A book whose lookup hit unavailable sources (network errors) is retried on later runs and
# given up after this many attempts.
MAX_ERROR_ATTEMPTS = 4
# While the process stays up and some books wait for a source (quota), look again this often.
RETRY_INTERVAL_S = 30 * 60

STATE_FILE = "state.json"
STATUS_FILE = "status.json"
REPORT_FILE = "report.enc.json"

# Statuses recorded per book id in the state file.
FILLED = "filled"
NOT_FOUND = "not_found"
SKIPPED_CONCURRENT = "skipped_concurrent"
RETRY = "retry"
PENDING_WRITE = "pending_write"
TERMINAL = {FILLED, NOT_FOUND, SKIPPED_CONCURRENT}


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _dataio.atomic_write_json(path, payload)


def _empty(value: Any) -> bool:
    return not (value or "").strip() if isinstance(value, str) or value is None else False


@dataclass(frozen=True)
class BookRow:
    id: int
    title: str
    subtitle: str | None
    authors: tuple[str, ...]
    series: str | None
    language: str | None
    isbn_13: str | None
    isbn_10: str | None
    google_volume_id: str | None
    external_id: str | None
    cover_url: str | None

    @property
    def author(self) -> str:
        return ", ".join(self.authors)

    def identity(self) -> dict[str, Any]:
        return {
            "google_volume_id": self.google_volume_id,
            "isbn_13": self.isbn_13,
            "isbn_10": self.isbn_10,
            "external_id": self.external_id,
            "title": self.title,
            "authors": list(self.authors),
        }


def _read_books(conn: sqlite3.Connection, user_id: int) -> list[BookRow]:
    rows = conn.execute(
        "SELECT id, title, subtitle, authors, series, language, isbn_13, isbn_10, "
        "google_volume_id, external_id, cover_url FROM books WHERE user_id = ? ORDER BY id",
        (user_id,),
    ).fetchall()
    return [
        BookRow(
            id=int(r["id"]),
            title=r["title"] or "",
            subtitle=r["subtitle"],
            authors=cover_sources.parse_authors(r["authors"]),
            series=r["series"],
            language=(r["language"] or None),
            isbn_13=r["isbn_13"],
            isbn_10=r["isbn_10"],
            google_volume_id=r["google_volume_id"],
            external_id=r["external_id"],
            cover_url=r["cover_url"],
        )
        for r in rows
    ]


def title_match_allowed(book: BookRow, all_books: list[BookRow]) -> bool:
    """Whether an exact title+author match identifies THIS book (and volume) unambiguously.

    Not when the title is only the series name with no subtitle (the volume is not in the
    title), not without an author, and not when another book in the library has the same full
    title and first-author surname.
    """
    full = cover_sources.full_title(book.title, book.subtitle)
    if not full or not book.authors:
        return False
    if book.series and cover_sources.norm_text(book.series) == full:
        return False
    sur = cover_sources.surname(book.authors[0])
    twins = [
        b
        for b in all_books
        if b.id != book.id
        and cover_sources.full_title(b.title, b.subtitle) == full
        and b.authors
        and cover_sources.surname(b.authors[0]) == sur
    ]
    return not twins


def to_query(book: BookRow, all_books: list[BookRow]) -> BookQuery:
    return BookQuery(
        title=book.title,
        subtitle=book.subtitle,
        authors=book.authors,
        language=(book.language or "").strip().lower() or None,
        isbn_13=book.isbn_13,
        isbn_10=book.isbn_10,
        google_volume_id=book.google_volume_id,
        allow_title_match=title_match_allowed(book, all_books),
    )


def backup_user_library(user: UserData, job_dir: Path) -> Path:
    """Consistent copy of the user's SQLite and books.json before the first write."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    target = job_dir / f"backup-{stamp}"
    target.mkdir(parents=True, exist_ok=False)
    if user.database_file.is_file():
        src = sqlite3.connect(f"file:{user.database_file}?mode=ro", uri=True, timeout=30)
        try:
            dst = sqlite3.connect(target / user.database_file.name)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
    if user.dataset_file.is_file():
        (target / user.dataset_file.name).write_bytes(user.dataset_file.read_bytes())
    return target


def _connect(db_file: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _count_comparisons(conn: sqlite3.Connection, user_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) FROM comparisons WHERE user_id = ?", (user_id,)).fetchone()
    return int(row[0]) if row else 0


class CoverFillJob:
    """One pass over the user's library. Re-entrant across process restarts via the state file."""

    def __init__(
        self,
        user: UserData,
        job_dir: Path,
        public_key_pem: bytes,
        finder_factory: Callable[[Callable[[], bool]], CoverFinder],
        *,
        google_daily_calls: int,
        stop: threading.Event | None = None,
        db_user_id: int = _dataio.SINGLE_USER_ID,
    ) -> None:
        self.user = user
        self.job_dir = job_dir
        self.public_key = report_crypto.load_public_key(public_key_pem)
        self.finder_factory = finder_factory
        self.google_daily_calls = google_daily_calls
        self.stop = stop or threading.Event()
        # Inside each per-user SQLite the rows keep the constant user id (see auth.md).
        self.db_user_id = db_user_id
        self.state: dict[str, Any] = {}

    # -- state -----------------------------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.job_dir / STATE_FILE

    def load_state(self) -> None:
        state: dict[str, Any] | None = None
        if self.state_file.is_file():
            try:
                state = json.loads(self.state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = None
        if (
            not isinstance(state, dict)
            or state.get("job_version") != JOB_VERSION
            or state.get("user_id") != self.user.user_id
        ):
            if self.state_file.is_file():
                archived = self.job_dir / f"state-archived-{int(time.time())}.json"
                self.state_file.replace(archived)
            state = {
                "job_version": JOB_VERSION,
                "user_id": self.user.user_id,
                "created_at": _now(),
                "baseline": None,
                "backup": None,
                "books": {},
                "google_calls": {"date": _today(), "count": 0},
                "comparisons_changed": False,
            }
        self.state = state

    def save_state(self) -> None:
        self.state["updated_at"] = _now()
        _atomic_write(self.state_file, self.state)

    def _entry(self, book_id: int) -> dict[str, Any] | None:
        entry = self.state["books"].get(str(book_id))
        return entry if isinstance(entry, dict) else None

    def _set_entry(self, book: BookRow, **fields: Any) -> None:
        entry = self._entry(book.id) or {}
        entry.pop("wait", None)
        entry.update(fields)
        entry["title"] = book.title
        entry["author"] = book.author
        entry["at"] = _now()
        self.state["books"][str(book.id)] = entry
        self.save_state()

    def google_budget(self) -> bool:
        """Count one Google Books API call against the daily budget; False when used up."""
        calls = self.state.setdefault("google_calls", {"date": _today(), "count": 0})
        if calls.get("date") != _today():
            calls["date"], calls["count"] = _today(), 0
        if calls["count"] >= self.google_daily_calls:
            return False
        calls["count"] += 1
        return True

    # -- the books.json mirror ---------------------------------------------------------------

    def mirror_json(self, book: BookRow, cover_url: str) -> bool:
        """Fill the record's empty ``cover_url`` in books.json. Never overwrites."""
        path = self.user.dataset_file
        if not path.is_file():
            return False
        try:
            payload = _dataio.load_dataset(path)
        except (OSError, ValueError):
            logger.warning("cover fill: books.json unreadable; DB updated, JSON left unchanged")
            return False
        record = books_json._match_record(payload["books"], book.identity())
        if record is None:
            return False
        if not _empty(record.get("cover_url")):
            return record.get("cover_url") == cover_url
        record["cover_url"] = cover_url
        _dataio.atomic_write_json(path, payload)
        return True

    # -- writes ------------------------------------------------------------------------------

    def _remove_cover_file(self, cover_url: str) -> None:
        name = cover_url.rsplit("/", 1)[-1]
        path = self.user.covers_dir / name
        if path.parent == self.user.covers_dir and path.is_file():
            path.unlink()

    def write_cover(self, conn: sqlite3.Connection, book: BookRow, found: LookupResult) -> None:
        assert found.image is not None  # nosec B101 - caller checked found
        if not self.state.get("backup"):
            self.state["backup"] = str(backup_user_library(self.user, self.job_dir))
            self.save_state()
        try:
            name = save_cover(self.user.covers_dir, found.image.data)
        except CoverError:
            self._set_entry(book, status=NOT_FOUND, reason="cover image rejected by storage")
            return
        cover_url = f"/api/covers/{name}"
        self._set_entry(
            book,
            status=PENDING_WRITE,
            url=cover_url,
            source=found.source,
            match=found.match,
            sha256=found.image.sha256,
        )
        cur = conn.execute(
            "UPDATE books SET cover_url = ?, updated_at = datetime('now') "
            "WHERE user_id = ? AND id = ? AND (cover_url IS NULL OR TRIM(cover_url) = '')",
            (cover_url, self.db_user_id, book.id),
        )
        conn.commit()
        if cur.rowcount != 1:
            self._remove_cover_file(cover_url)
            self._set_entry(book, status=SKIPPED_CONCURRENT, reason="a cover was set meanwhile")
            return
        json_ok = self.mirror_json(book, cover_url)
        self._set_entry(book, status=FILLED, json_synced=json_ok)

    def reconcile_pending(self, conn: sqlite3.Connection, books: dict[int, BookRow]) -> None:
        """Finish writes interrupted by a stop between the intent record and the JSON mirror."""
        for key, entry in list(self.state["books"].items()):
            if not isinstance(entry, dict) or entry.get("status") != PENDING_WRITE:
                continue
            url = entry.get("url") or ""
            book = books.get(int(key))
            if book is None:  # the book was deleted
                self._remove_cover_file(url)
                del self.state["books"][key]
                self.save_state()
                continue
            if book.cover_url == url:
                self._set_entry(book, status=FILLED, json_synced=self.mirror_json(book, url))
            elif _empty(book.cover_url):
                self._remove_cover_file(url)
                self._set_entry(book, status=RETRY, reason="interrupted before the write")
            else:
                self._remove_cover_file(url)
                self._set_entry(book, status=SKIPPED_CONCURRENT, reason="a cover was set meanwhile")

    # -- one book ----------------------------------------------------------------------------

    def _google_spent_today(self) -> bool:
        calls = self.state.get("google_calls") or {}
        return calls.get("date") == _today() and calls.get("count", 0) >= self.google_daily_calls

    def _needs_work(self, book: BookRow, *, runnable_now: bool = False) -> bool:
        """Whether the book still needs a lookup (now, when ``runnable_now``)."""
        if not _empty(book.cover_url):
            return False
        entry = self._entry(book.id)
        if entry is None:
            return True
        if entry.get("status") != RETRY:
            return False
        # A book waiting for the Google quota is not retried while the quota is still spent.
        return not (runnable_now and entry.get("wait") == "google" and self._google_spent_today())

    def process(
        self, conn: sqlite3.Connection, finder: CoverFinder, book: BookRow, all_books: list[BookRow]
    ) -> bool:
        """Look up and store one cover. Returns False when the job must stop."""
        found = finder.find(to_query(book, all_books))
        if found.aborted:
            return False
        if found.found:
            assert found.image is not None  # nosec B101
            used = {
                e.get("sha256")
                for k, e in self.state["books"].items()
                if isinstance(e, dict) and e.get("status") == FILLED and k != str(book.id)
            }
            if found.image.sha256 in used:
                # The same bytes already went to another book: likely a generic image.
                self._set_entry(
                    book, status=NOT_FOUND, reason="only a duplicate/generic image was found"
                )
                return True
            self.write_cover(conn, book, found)
            return True
        entry = self._entry(book.id) or {}
        attempts = int(entry.get("attempts", 0))
        errors = {k for k, v in found.unavailable.items() if v == "error"}
        if "budget" in found.unavailable.values():
            # Google refused (quota) or our daily budget is spent: no more Google calls today.
            self.state["google_calls"] = {"date": _today(), "count": self.google_daily_calls}
        if found.unavailable:
            if not errors:
                # Only the Google quota/budget was missing: try again later, no attempt spent.
                self._set_entry(
                    book, status=RETRY, wait="google", reason="waiting for Google Books quota"
                )
                return True
            attempts += 1
            if attempts < MAX_ERROR_ATTEMPTS:
                self._set_entry(
                    book,
                    status=RETRY,
                    attempts=attempts,
                    reason="source unavailable: " + ", ".join(sorted(found.unavailable)),
                )
                return True
        reason = (
            "no confident match in " + ", ".join(found.tried)
            if found.tried
            else ("no ISBN, volume id or unambiguous title+author to search by")
        )
        if found.unavailable:
            reason += " (unavailable: " + ", ".join(sorted(found.unavailable)) + ")"
        self._set_entry(book, status=NOT_FOUND, attempts=attempts, reason=reason)
        return True

    # -- outputs -----------------------------------------------------------------------------

    def summary(self, books: list[BookRow]) -> tuple[dict[str, Any], dict[str, Any]]:
        """(plaintext aggregate status, detailed report payload)."""
        entries = {int(k): v for k, v in self.state["books"].items() if isinstance(v, dict)}
        missing_now = [b for b in books if _empty(b.cover_url)]
        statuses = Counter(e.get("status") for e in entries.values())
        sources = Counter(e.get("source") for e in entries.values() if e.get("status") == FILLED)
        pending = sum(
            1 for b in missing_now if (entries.get(b.id) or {}).get("status") not in TERMINAL
        )
        baseline = self.state.get("baseline") or {}
        status = {
            "job_version": JOB_VERSION,
            "state": self.state.get("run_state", "running"),
            "updated_at": _now(),
            "total_books": len(books),
            "missing_before": baseline.get("missing"),
            "measured_before_at": baseline.get("at"),
            "filled": statuses.get(FILLED, 0),
            "remaining": len(missing_now),
            "not_found": sum(
                1 for b in missing_now if (entries.get(b.id) or {}).get("status") == NOT_FOUND
            ),
            "pending": pending,
            "skipped_concurrent": statuses.get(SKIPPED_CONCURRENT, 0),
            "json_not_synced": sum(
                1
                for e in entries.values()
                if e.get("status") == FILLED and not e.get("json_synced")
            ),
            "filled_by_source": dict(sorted(sources.items())),
            "backup_taken": bool(self.state.get("backup")),
            "comparisons_unchanged": not self.state.get("comparisons_changed"),
        }
        remaining = []
        for b in missing_now:
            entry = entries.get(b.id) or {}
            reason = entry.get("reason") or "not checked yet"
            remaining.append({"id": b.id, "title": b.title, "author": b.author, "reason": reason})
        filled = [
            {
                "id": k,
                "title": e.get("title"),
                "author": e.get("author"),
                "source": e.get("source"),
                "match": e.get("match"),
            }
            for k, e in sorted(entries.items())
            if e.get("status") == FILLED
        ]
        skipped = [
            {"id": k, "title": e.get("title"), "author": e.get("author")}
            for k, e in sorted(entries.items())
            if e.get("status") == SKIPPED_CONCURRENT
        ]
        report = {
            "generated_at": status["updated_at"],
            "user_id": self.user.user_id,
            "counts": status,
            "remaining": remaining,
            "filled": filled,
            "skipped_concurrent": skipped,
        }
        return status, report

    def publish(self, books: list[BookRow]) -> None:
        status, report = self.summary(books)
        _atomic_write(self.job_dir / STATUS_FILE, status)
        envelope = report_crypto.encrypt_json(report, self.public_key)
        envelope["generated_at"] = status["updated_at"]
        _atomic_write(self.job_dir / REPORT_FILE, envelope)

    # -- the pass ----------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        """One pass. Returns the aggregate status."""
        self.job_dir.mkdir(parents=True, exist_ok=True)
        self.load_state()
        conn = _connect(self.user.database_file)
        try:
            books = _read_books(conn, self.db_user_id)
            if self.state.get("baseline") is None:
                self.state["baseline"] = {
                    "at": _now(),
                    "total": len(books),
                    "missing": sum(1 for b in books if _empty(b.cover_url)),
                }
                self.save_state()
            self.reconcile_pending(conn, {b.id: b for b in books})
            books = _read_books(conn, self.db_user_id)
            self.state["run_state"] = "running"
            self.publish(books)

            comparisons_before = _count_comparisons(conn, self.db_user_id)
            todo = [b for b in books if self._needs_work(b, runnable_now=True)]
            # New books first, retries last (they mostly wait for a quota).
            todo.sort(key=lambda b: (self._entry(b.id) is not None, b.id))
            stopped = False
            if todo:
                with self._finder() as finder:
                    for book in todo:
                        if self.stop.is_set():
                            stopped = True
                            break
                        # Re-read: the user may have set a cover while we were busy.
                        fresh = conn.execute(
                            "SELECT cover_url FROM books WHERE user_id = ? AND id = ?",
                            (self.db_user_id, book.id),
                        ).fetchone()
                        if fresh is None or not _empty(fresh["cover_url"]):
                            continue
                        if not self.process(conn, finder, book, books):
                            stopped = True
                            break
                        self.publish(_read_books(conn, self.db_user_id))
            if _count_comparisons(conn, self.db_user_id) != comparisons_before:
                # Never caused by this job (it does not write comparisons); recorded for review.
                self.state["comparisons_changed"] = True
            books = _read_books(conn, self.db_user_id)
            pending = [b for b in books if self._needs_work(b)]
            if stopped:
                self.state["run_state"] = "paused"
            elif pending:
                self.state["run_state"] = "waiting_for_sources"
            else:
                self.state["run_state"] = "done"
            self.save_state()
            self.publish(books)
            status, _ = self.summary(books)
            return status
        finally:
            conn.close()

    def _finder(self) -> _FinderContext:
        return _FinderContext(self.finder_factory, self.google_budget)


class _FinderContext:
    def __init__(
        self,
        factory: Callable[[Callable[[], bool]], CoverFinder],
        budget: Callable[[], bool],
    ) -> None:
        self._factory = factory
        self._budget = budget

    def __enter__(self) -> CoverFinder:
        self._finder = self._factory(self._budget)
        return self._finder

    def __exit__(self, *exc: object) -> None:
        close = getattr(self._finder, "close", None)
        if callable(close):
            close()


# --- wiring into the server -------------------------------------------------------------------


def resolve_user_id(auth_db: Path, email: str) -> int | None:
    """The id of the active account with ``email`` (read-only lookup in auth.sqlite)."""
    if not auth_db.is_file():
        return None
    conn = sqlite3.connect(f"file:{auth_db}?mode=ro", uri=True, timeout=30)
    try:
        row = conn.execute(
            "SELECT id FROM users WHERE email = ? AND disabled = 0", (email.strip().lower(),)
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row else None


def job_dir(settings: Settings) -> Path:
    return settings.cover_fill_path


def read_public_status(settings: Settings) -> dict[str, Any] | None:
    path = job_dir(settings) / STATUS_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_encrypted_report(settings: Settings) -> dict[str, Any] | None:
    path = job_dir(settings) / REPORT_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class _HttpFinder(CoverFinder):
    def __init__(
        self, settings: Settings, budget: Callable[[], bool], stop: threading.Event
    ) -> None:
        self._own_client = httpx.Client(
            timeout=httpx.Timeout(15.0, connect=10.0),
            headers={"User-Agent": cover_sources.USER_AGENT, "Accept-Language": "pl,en;q=0.8"},
        )
        super().__init__(
            self._own_client,
            google_api_key=settings.google_books_api_key,
            google_budget=budget,
            stop=stop,
        )

    def close(self) -> None:
        self._own_client.close()


class CoverFillRunner:
    """Owns the daemon thread. ``stop()`` is called from the lifespan shutdown."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._main, name="cover-fill", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self.stop_event.set()
        self.thread.join(timeout)

    def _write_error(self, message: str) -> None:
        _atomic_write(
            job_dir(self.settings) / STATUS_FILE,
            {"job_version": JOB_VERSION, "state": "error", "error": message, "updated_at": _now()},
        )

    def _main(self) -> None:
        settings = self.settings
        if self.stop_event.wait(settings.cover_fill_start_delay_s):
            return
        try:
            email = settings.cover_fill_email or ""
            user_id = resolve_user_id(settings.auth_database_file, email)
            if user_id is None:
                logger.warning("cover fill: target account not found; job not started")
                self._write_error("target account not found")
                return
            user = UserData.for_user(settings.data_path, user_id)
            if not user.database_file.is_file():
                self._write_error("target library not found")
                return
            pem = settings.cover_report_public_key_file.read_bytes()
            while not self.stop_event.is_set():
                job = CoverFillJob(
                    user,
                    job_dir(settings),
                    pem,
                    lambda budget: _HttpFinder(settings, budget, self.stop_event),
                    google_daily_calls=settings.cover_fill_google_daily_calls,
                    stop=self.stop_event,
                )
                status = job.run()
                logger.info(
                    "cover fill: state=%s filled=%s remaining=%s pending=%s",
                    status["state"],
                    status["filled"],
                    status["remaining"],
                    status["pending"],
                )
                if status["state"] != "waiting_for_sources":
                    return
                if self.stop_event.wait(RETRY_INTERVAL_S):
                    return
        except Exception as exc:  # never take the server down
            logger.error("cover fill job failed: %s", type(exc).__name__)
            try:
                self._write_error(type(exc).__name__)
            except OSError:
                pass


def start_background(settings: Settings) -> CoverFillRunner | None:
    """Start the job thread when enabled. Returns the runner (or None when disabled)."""
    if not settings.cover_fill_enabled or not (settings.cover_fill_email or "").strip():
        return None
    # httpx logs every request URL at INFO. The job's URLs carry book titles and ISBNs from the
    # library, so keep them out of the server log (warnings and errors still show).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    runner = CoverFillRunner(settings)
    runner.start()
    return runner
