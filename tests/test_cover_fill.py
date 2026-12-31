"""Tests for the production cover-fill job, its sources and its public endpoints.

No test touches the network: sources are exercised through ``httpx.MockTransport`` and the job
through a fake finder.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import struct
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

from app.config import get_settings
from app.db import init_db
from app.integrations import cover_sources
from app.integrations.cover_sources import (
    BookQuery,
    CoverFinder,
    LookupResult,
    check_image_bytes,
)
from app.services import cover_fill, report_crypto
from app.userdata import UserData

# --- image fixtures ---------------------------------------------------------------------------


def jpeg(width: int = 400, height: int = 600, pad: int = 4096, seed: int = 0) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + bytes([seed % 256]) * pad + b"\xff\xd9"


def png(width: int, height: int, pad: int = 4096) -> bytes:
    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00" * pad


def test_image_check_accepts_real_cover_and_rejects_placeholders() -> None:
    assert check_image_bytes(jpeg()) is not None
    # Google's "image not available" PNG is 128x170 and ~1.3 KB.
    assert check_image_bytes(png(128, 170, pad=1200)) is None
    assert check_image_bytes(png(60, 90)) is None  # too small in pixels
    assert check_image_bytes(png(800, 300)) is None  # banner, not a cover
    assert check_image_bytes(b"GIF89a" + b"\x00" * 5000) is None
    assert check_image_bytes(b"<html>" + b" " * 5000) is None
    assert check_image_bytes(jpeg(pad=10)) is None  # under 2 KB


def test_isbn_conversions() -> None:
    assert cover_sources.isbn10_to_13("0140328726") == "9780140328721"
    assert cover_sources.isbn13_to_10("9780140328721") == "0140328726"
    assert BookQuery(title="x", isbn_10="0-14-032872-6").isbns() == ("9780140328721", "0140328726")


def test_title_and_author_matching_is_exact() -> None:
    book = BookQuery(title="Droga Szamana", subtitle="Nowy początek", authors=("W. Machanienko",))
    assert cover_sources.title_matches(book, "Droga szamana: nowy początek", None)
    assert cover_sources.title_matches(book, "Droga Szamana", "Nowy Poczatek")
    assert not cover_sources.title_matches(book, "Droga Szamana", None)
    assert not cover_sources.title_matches(book, "Droga Szamana", "Etap 6: Nowy początek")
    assert cover_sources.author_matches("Wasilij Machanienko", ["Vasily Mahanenko"])
    assert cover_sources.author_matches("Jan Łoziński", ["Jan Lozinski"])
    assert not cover_sources.author_matches("Jan Kowalski", ["Adam Nowak"])


def _row(i: int, title: str, author: str, **kw: Any) -> cover_fill.BookRow:
    base: dict[str, Any] = {
        "subtitle": None,
        "series": None,
        "language": "pl",
        "isbn_13": None,
        "isbn_10": None,
        "google_volume_id": None,
        "external_id": None,
        "cover_url": None,
    }
    base.update(kw)
    return cover_fill.BookRow(id=i, title=title, authors=(author,), **base)


def test_title_mode_disabled_when_volume_cannot_be_confirmed() -> None:
    a = _row(1, "Dar anomalii", "Zbroszczyk", series="Dar anomalii")
    b = _row(2, "Wiedźmin", "Sapkowski")
    c = _row(3, "Wiedźmin", "Sapkowski")
    d = _row(4, "Krew elfów", "Sapkowski", series="Wiedźmin")
    books = [a, b, c, d]
    assert not cover_fill.title_match_allowed(a, books)  # title is only the series name
    assert not cover_fill.title_match_allowed(b, books)  # twin in the library
    assert cover_fill.title_match_allowed(d, books)


# --- sources (mock transport) ------------------------------------------------------------------


def _finder(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> CoverFinder:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return CoverFinder(client, google_api_key="k", sleep=lambda _s: False, spacing={}, **kw)


def test_google_isbn_requires_the_same_isbn_on_the_item() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.googleapis.com":
            assert "key" not in req.url.params  # the key travels in a header only
            assert req.headers["X-Goog-Api-Key"] == "k"
            item = {
                "volumeInfo": {
                    "industryIdentifiers": [{"type": "ISBN_13", "identifier": "9780000000002"}],
                    "imageLinks": {"thumbnail": "http://books.google.com/x?id=1&zoom=1"},
                }
            }
            return httpx.Response(200, json={"items": [item]})
        return httpx.Response(200, content=jpeg())

    finder = _finder(handler)
    assert finder.google_by_isbn("9788368053357", {"9788368053357"}) is None
    assert finder.google_by_isbn("9780000000002", {"9780000000002"}) is not None


def test_taniaksiazka_url_is_isbn_exact() -> None:
    # Folder = first 3 hex chars of MD5(isbn13), upper-case (checked against the shop's data).
    assert CoverFinder.taniaksiazka_url("9788368053357").endswith("/E5E/9788368053357.webp")


def test_shop_404_placeholder_is_rejected() -> None:
    finder = _finder(lambda req: httpx.Response(404, content=jpeg()))
    assert finder.taniaksiazka_by_isbn("9788368053357") is None


LC_SEARCH = """
<a class="book-card__title" title="Nowy początek" href="/ksiazka/1/nowy-poczatek"> x</a>
<div class="book-card__author"><a href="/autor/1">Jan Kowalski</a></div>
"""


def _lc_page(isbn: str, title: str = "Nowy początek | Jan Kowalski") -> str:
    return (
        f'<meta property="og:title" content="{title}" />'
        f'<meta property="books:isbn" content="{isbn}" />'
        '<meta property="og:image" content="https://s.lubimyczytac.pl/upload/books/1/1/1.jpg" />'
    )


def _lc_handler(isbn: str, robots: str = "User-agent: *\nDisallow: /api\n") -> Any:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        if req.url.path.startswith("/szukaj"):
            return httpx.Response(200, text=LC_SEARCH)
        if req.url.path.startswith("/ksiazka/"):
            return httpx.Response(200, text=_lc_page(isbn))
        return httpx.Response(200, content=jpeg())

    return handler


def test_lubimyczytac_isbn_exact_and_title_mode() -> None:
    book = BookQuery(title="Nowy początek", authors=("Jan Kowalski",), isbn_13="9788300000001")
    hit = _finder(_lc_handler("9788300000001")).lubimyczytac(book, {"9788300000001"})
    assert hit is not None and hit[1] == "isbn"
    # Different ISBN: only accepted as an exact title+author match, and only in title mode.
    hit = _finder(_lc_handler("9788399999999")).lubimyczytac(book, {"9788300000001"})
    assert hit is not None and hit[1] == "title_author"
    strict = BookQuery(
        title="Nowy początek",
        authors=("Jan Kowalski",),
        isbn_13="9788300000001",
        allow_title_match=False,
    )
    assert _finder(_lc_handler("9788399999999")).lubimyczytac(strict, {"9788300000001"}) is None


def test_lubimyczytac_respects_robots() -> None:
    book = BookQuery(title="Nowy początek", authors=("Jan Kowalski",), isbn_13="9788300000001")
    handler = _lc_handler("9788300000001", robots="User-agent: *\nDisallow: /szukaj\n")
    assert _finder(handler).lubimyczytac(book, {"9788300000001"}) is None


def test_rate_limited_google_is_reported_as_budget_not_a_miss() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "www.googleapis.com":
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(404)

    book = BookQuery(title="T", authors=("A B",), isbn_13="9788300000001", allow_title_match=False)
    result = _finder(handler).find(book)
    assert not result.found
    assert result.unavailable == {"google_isbn": "budget"}


# --- the job ------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


BOOKS = [
    # id, title, isbn13, cover, stars
    (1, "Ma okładkę", "9788300000011", "https://example.test/keep.jpg", 4.5),
    (2, "Znajdzie się", "9788300000028", None, 3.0),
    (3, "Nie ma nigdzie", "9788300000035", "", None),
    (4, "Też się znajdzie", "9788300000042", None, None),
]


def _seed(user: UserData) -> None:
    user.ensure_dirs()
    asyncio.run(init_db(user.database_file))
    conn = sqlite3.connect(user.database_file)
    for book_id, title, isbn, cover, stars in BOOKS:
        conn.execute(
            "INSERT INTO books (id, user_id, title, authors, isbn_13, cover_url, stars, status, "
            "language) VALUES (?, 1, ?, ?, ?, ?, ?, 'read', 'pl')",
            (book_id, title, json.dumps(["Jan Kowalski"]), isbn, cover, stars),
        )
    conn.execute(
        "INSERT INTO comparisons (user_id, session_id, book_left_id, book_right_id, winner) "
        "VALUES (1, 's', 1, 2, 'left')"
    )
    conn.commit()
    conn.close()
    records = [
        {"isbn_13": isbn, "title": title, "authors": ["Jan Kowalski"], "cover_url": cover}
        for _id, title, isbn, cover, _stars in BOOKS
    ]
    user.dataset_file.write_text(json.dumps({"books": records}), encoding="utf-8")


class FakeFinder(CoverFinder):
    """Finds a cover for the ISBNs in ``found`` and nothing for the rest."""

    def __init__(
        self,
        found: dict[str, bytes],
        *,
        unavailable: dict[str, dict[str, str]] | None = None,
        on_find: Callable[[BookQuery], None] | None = None,
    ) -> None:
        super().__init__(
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
            google_api_key=None,
        )
        self.found = found
        self.unavailable_map = unavailable or {}
        self.on_find = on_find
        self.calls: list[str] = []

    def find(self, book: BookQuery) -> LookupResult:
        isbn = book.isbn_13 or ""
        self.calls.append(isbn)
        if self.on_find:
            self.on_find(book)
        res = LookupResult(tried=["fake"], unavailable=dict(self.unavailable_map.get(isbn, {})))
        if isbn in self.found:
            res.image = check_image_bytes(self.found[isbn])
            res.source, res.match = "fake_isbn", "isbn"
        return res


def _job(
    user: UserData, job_dir: Path, key: rsa.RSAPrivateKey, finder: FakeFinder, **kw: Any
) -> cover_fill.CoverFillJob:
    return cover_fill.CoverFillJob(
        user, job_dir, _pem(key), lambda _budget: finder, google_daily_calls=10, **kw
    )


def _db(user: UserData) -> dict[int, dict[str, Any]]:
    conn = sqlite3.connect(user.database_file)
    conn.row_factory = sqlite3.Row
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM books")}
    conn.close()
    return rows


def test_job_fills_only_missing_covers_and_keeps_stores_consistent(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey
) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    other = UserData.for_user(tmp_path / "data", 2)
    _seed(user)
    _seed(other)
    other_before = other.database_file.read_bytes()
    job_dir = tmp_path / "data" / "cover-fill"
    finder = FakeFinder({"9788300000028": jpeg(seed=1), "9788300000042": jpeg(seed=2)})

    status = _job(user, job_dir, rsa_key, finder).run()

    rows = _db(user)
    assert rows[1]["cover_url"] == "https://example.test/keep.jpg"  # never overwritten
    assert rows[2]["cover_url"].startswith("/api/covers/")
    assert rows[4]["cover_url"].startswith("/api/covers/")
    assert rows[3]["cover_url"] == ""
    assert rows[2]["stars"] == 3.0 and rows[1]["stars"] == 4.5  # reading data untouched
    assert (user.covers_dir / rows[2]["cover_url"].rsplit("/", 1)[1]).is_file()
    conn = sqlite3.connect(user.database_file)
    assert conn.execute("SELECT COUNT(*) FROM comparisons").fetchone()[0] == 1
    conn.close()
    # books.json mirrors the DB.
    records = {r["isbn_13"]: r for r in json.loads(user.dataset_file.read_text())["books"]}
    assert records["9788300000028"]["cover_url"] == rows[2]["cover_url"]
    assert records["9788300000011"]["cover_url"] == "https://example.test/keep.jpg"
    assert records["9788300000035"]["cover_url"] == ""
    # Other users' libraries are not opened.
    assert other.database_file.read_bytes() == other_before
    assert finder.calls == ["9788300000028", "9788300000035", "9788300000042"]
    # Backup before the first write.
    backups = list(job_dir.glob("backup-*"))
    assert len(backups) == 1 and (backups[0] / "shelfie.sqlite").is_file()
    # Aggregate counts.
    assert status["state"] == "done"
    assert (status["total_books"], status["missing_before"], status["filled"]) == (4, 3, 2)
    assert (status["remaining"], status["not_found"], status["pending"]) == (1, 1, 0)
    assert status["comparisons_unchanged"] is True
    # The plaintext status carries no titles; the encrypted report does.
    public = (job_dir / cover_fill.STATUS_FILE).read_text(encoding="utf-8")
    assert "okładk" not in public and "Nie ma" not in public
    envelope = json.loads((job_dir / cover_fill.REPORT_FILE).read_text(encoding="utf-8"))
    assert "Nie ma" not in json.dumps(envelope)
    report = report_crypto.decrypt_json(envelope, rsa_key)
    assert [r["title"] for r in report["remaining"]] == ["Nie ma nigdzie"]
    assert report["remaining"][0]["author"] == "Jan Kowalski"
    assert "no confident match" in report["remaining"][0]["reason"]
    assert {f["title"] for f in report["filled"]} == {"Znajdzie się", "Też się znajdzie"}

    # A second pass does no lookups at all.
    again = FakeFinder({})
    _job(user, job_dir, rsa_key, again).run()
    assert again.calls == []


def test_concurrent_user_cover_is_never_overwritten(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey
) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)

    def user_sets_cover(book: BookQuery) -> None:
        if book.isbn_13 == "9788300000028":
            conn = sqlite3.connect(user.database_file)
            conn.execute("UPDATE books SET cover_url = '/api/covers/mine.jpg' WHERE id = 2")
            conn.commit()
            conn.close()

    finder = FakeFinder({"9788300000028": jpeg(seed=1)}, on_find=user_sets_cover)
    status = _job(user, tmp_path / "job", rsa_key, finder).run()
    assert _db(user)[2]["cover_url"] == "/api/covers/mine.jpg"
    assert status["skipped_concurrent"] == 1
    assert list(user.covers_dir.iterdir()) == []  # the downloaded file was removed


def test_job_resumes_after_a_stop(tmp_path: Path, rsa_key: rsa.RSAPrivateKey) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)
    stop = threading.Event()
    finder = FakeFinder({"9788300000028": jpeg(seed=1)}, on_find=lambda _b: stop.set())
    status = _job(user, tmp_path / "job", rsa_key, finder, stop=stop).run()
    assert status["state"] == "paused"
    assert finder.calls == ["9788300000028"]
    assert status["filled"] == 1 and status["pending"] == 2

    resumed = FakeFinder({"9788300000042": jpeg(seed=2)})
    status = _job(user, tmp_path / "job", rsa_key, resumed).run()
    assert resumed.calls == ["9788300000035", "9788300000042"]
    assert status["state"] == "done" and status["filled"] == 2


def test_interrupted_write_is_reconciled(tmp_path: Path, rsa_key: rsa.RSAPrivateKey) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)
    job_dir = tmp_path / "job"
    job = _job(user, job_dir, rsa_key, FakeFinder({}))
    job.job_dir.mkdir(parents=True)
    job.load_state()
    # Simulate a stop right after the DB update, before books.json and the state were updated.
    job.state["books"]["2"] = {"status": cover_fill.PENDING_WRITE, "url": "/api/covers/x.jpg"}
    job.state["baseline"] = {"at": "t", "total": 4, "missing": 3}
    job.save_state()
    conn = sqlite3.connect(user.database_file)
    conn.execute("UPDATE books SET cover_url = '/api/covers/x.jpg' WHERE id = 2")
    conn.commit()
    conn.close()

    _job(user, job_dir, rsa_key, FakeFinder({})).run()
    state = json.loads((job_dir / cover_fill.STATE_FILE).read_text(encoding="utf-8"))
    assert state["books"]["2"]["status"] == cover_fill.FILLED
    records = {r["isbn_13"]: r for r in json.loads(user.dataset_file.read_text())["books"]}
    assert records["9788300000028"]["cover_url"] == "/api/covers/x.jpg"


def test_quota_wait_is_retried_later_not_reported_missing(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey
) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)
    waiting = {"google_isbn": "budget"}
    finder = FakeFinder({}, unavailable={i: waiting for _n, _t, i, _c, _s in BOOKS})
    status = _job(user, tmp_path / "job", rsa_key, finder).run()
    assert status["state"] == "waiting_for_sources"
    assert status["not_found"] == 0 and status["pending"] == 3
    # Same day, quota still spent: no new lookups.
    again = FakeFinder({})
    _job(user, tmp_path / "job", rsa_key, again).run()
    assert again.calls == []


def test_network_errors_give_up_after_max_attempts(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey
) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)
    errors = {i: {"lubimyczytac": "error"} for _n, _t, i, _c, _s in BOOKS}
    for _ in range(cover_fill.MAX_ERROR_ATTEMPTS):
        status = _job(user, tmp_path / "job", rsa_key, FakeFinder({}, unavailable=errors)).run()
    assert status["state"] == "done"
    assert status["not_found"] == 3


def test_duplicate_image_bytes_are_not_reused(tmp_path: Path, rsa_key: rsa.RSAPrivateKey) -> None:
    user = UserData.for_user(tmp_path / "data", 1)
    _seed(user)
    same = jpeg(seed=7)
    finder = FakeFinder({"9788300000028": same, "9788300000042": same})
    status = _job(user, tmp_path / "job", rsa_key, finder).run()
    assert status["filled"] == 1 and status["not_found"] == 2


def test_report_key_must_be_rsa_2048(tmp_path: Path) -> None:
    small = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    with pytest.raises(ValueError):
        report_crypto.load_public_key(_pem(small))


def test_repo_report_key_is_a_public_key() -> None:
    pem = get_settings().cover_report_public_key_file.read_bytes()
    assert b"PRIVATE" not in pem
    report_crypto.load_public_key(pem)


def test_resolve_user_id_by_email(tmp_path: Path) -> None:
    auth = tmp_path / "auth.sqlite"
    conn = sqlite3.connect(auth)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, disabled INTEGER)")
    conn.execute("INSERT INTO users VALUES (1, 'owner@example.com', 0), (2, 'off@example.com', 1)")
    conn.commit()
    conn.close()
    assert cover_fill.resolve_user_id(auth, " Owner@Example.com ") == 1
    assert cover_fill.resolve_user_id(auth, "off@example.com") is None
    assert cover_fill.resolve_user_id(auth, "nobody@example.com") is None


def test_disabled_job_does_not_start() -> None:
    settings = get_settings()
    assert settings.cover_fill_enabled is False
    assert cover_fill.start_background(settings) is None


# --- endpoints ----------------------------------------------------------------------------------


@pytest.fixture
def job_settings(tmp_path: Path) -> Any:
    settings = get_settings()
    original = settings.cover_fill_dir
    settings.cover_fill_dir = str(tmp_path / "cover-fill")
    yield settings
    settings.cover_fill_dir = original


def test_endpoints_are_public_and_read_only(
    auth_client: TestClient, job_settings: Any, rsa_key: rsa.RSAPrivateKey
) -> None:
    auth_client.cookies.clear()
    assert auth_client.get("/api/cover-fill/status").json()["state"] == "not_started"
    assert auth_client.get("/api/cover-fill/report").status_code == 404

    job_dir = job_settings.cover_fill_path
    job_dir.mkdir(parents=True)
    (job_dir / cover_fill.STATUS_FILE).write_text(
        json.dumps({"state": "done", "filled": 2}), encoding="utf-8"
    )
    envelope = report_crypto.encrypt_json({"remaining": []}, rsa_key.public_key())
    (job_dir / cover_fill.REPORT_FILE).write_text(json.dumps(envelope), encoding="utf-8")

    resp = auth_client.get("/api/cover-fill/status")
    assert resp.status_code == 200 and resp.json() == {"state": "done", "filled": 2}
    assert resp.headers["cache-control"] == "no-store"
    report = auth_client.get("/api/cover-fill/report").json()
    assert report_crypto.decrypt_json(report, rsa_key) == {"remaining": []}
    # No write methods.
    web = {"X-Shelfie-Client": "web"}
    assert auth_client.post("/api/cover-fill/status", headers=web).status_code == 405


def test_runner_thread_runs_the_job_for_the_configured_account(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    user = UserData.for_user(data, 1)
    _seed(user)
    auth = data / "auth.sqlite"
    conn = sqlite3.connect(auth)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, disabled INTEGER)")
    conn.execute("INSERT INTO users VALUES (1, 'owner@example.com', 0)")
    conn.commit()
    conn.close()
    key_file = tmp_path / "pub.pem"
    key_file.write_bytes(_pem(rsa_key))

    settings = get_settings().model_copy(
        update={
            "cover_fill_enabled": True,
            "cover_fill_email": "owner@example.com",
            "cover_fill_start_delay_s": 0.0,
            "cover_fill_dir": str(tmp_path / "job"),
            "cover_report_public_key_path": str(key_file),
            "data_dir": str(data),
            "auth_db_path": str(auth),
        }
    )
    finder = FakeFinder({"9788300000028": jpeg(seed=1)})
    monkeypatch.setattr(cover_fill, "_HttpFinder", lambda _s, _b, _stop: finder)
    runner = cover_fill.start_background(settings)
    assert runner is not None
    runner.thread.join(10)
    assert not runner.thread.is_alive()
    status = cover_fill.read_public_status(settings)
    assert status is not None and status["state"] == "done" and status["filled"] == 1
    runner.stop()
