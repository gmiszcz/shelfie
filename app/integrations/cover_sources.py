"""Find a verified cover image for ONE book from trustworthy, book-specific sources.

Used by the production cover-fill job (:mod:`app.services.cover_fill`). Every source is keyed
to the specific book, and a candidate is accepted only in two cases:

* **ISBN/ID-exact.** The source is addressed by the book's own ISBN or Google volume id, or the
  source's record carries the same ISBN. This is the edition the person owns.
* **Exact title + author (+ volume).** The candidate's full title (title + subtitle, normalised)
  equals the book's, the first author's surname matches, and the language agrees. The caller
  turns this mode off for books whose volume cannot be confirmed by title alone (a title that
  is just the series name, or two books in the library with the same title and author).

Sources, in order (ISBN-exact first, so the owned Polish edition wins):

1. Google Books API by ISBN (the item must list that ISBN), then the book's own volume id.
2. Open Library covers by ISBN (``?default=false``: 404 instead of a placeholder).
3. taniaksiazka.pl CDN by ISBN-13. The shop stores covers at
   ``cf-tk.statiki.pl/images/large-x2/<MD5(isbn)[:3]>/<isbn13>.webp`` (verified against the
   shop's own product data), so the file is ISBN-exact by construction and no search page is
   needed. The shop's ``robots.txt`` disallows ``/Szukaj/*``, so its search is never used.
4. lubimyczytac.pl: one search by title + author, then up to three book pages whose
   ``books:isbn`` meta must equal the book's ISBN (ISBN-exact), or, in title mode, whose
   ``og:title`` must equal the exact title and author. ``robots.txt`` is checked first.
5. Title mode: Google Books (restricted to the book's language), Open Library search (language
   must agree).

Every image is downloaded and verified: HTTP 200, JPEG/PNG/WebP magic bytes, between 2 KB and
5 MB, at least 100x140 px and a book-like aspect ratio. That rejects Google's 128x170 "image not
available" PNG, the shops' 404 placeholders and tracking pixels.

Requests are spaced per host and back off on 429/503 (honouring ``Retry-After``). A host that
keeps refusing is marked unavailable for the session; the caller then retries that book later
instead of recording it as "not found".
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import struct
import threading
import time
import unicodedata
import urllib.robotparser
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import partial
from typing import Any
from urllib.parse import quote, urlparse

import httpx

logger = logging.getLogger(__name__)

MIN_IMAGE_BYTES = 2 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MIN_WIDTH = 100
MIN_HEIGHT = 140
# height / width of a book cover. Wide banners and thin strips are not covers.
MIN_ASPECT = 1.0
MAX_ASPECT = 2.2

GOOGLE_API = "https://www.googleapis.com/books/v1/volumes"
OPENLIBRARY_SEARCH = "https://openlibrary.org/search.json"
OPENLIBRARY_ISBN_COVER = "https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"
OPENLIBRARY_ID_COVER = "https://covers.openlibrary.org/b/id/{cover_id}-L.jpg?default=false"
TANIAKSIAZKA_COVER = "https://cf-tk.statiki.pl/images/large-x2/{folder}/{isbn}.webp"
LUBIMYCZYTAC = "https://lubimyczytac.pl"

USER_AGENT = (
    "Mozilla/5.0 (compatible; ShelfieCovers/1.0; +https://mybooks.fly.dev) "
    "personal-library cover lookup"
)

# Minimum spacing between two requests to the same host, in seconds.
HOST_SPACING_S: dict[str, float] = {
    "www.googleapis.com": 1.0,
    "books.google.com": 0.5,
    "openlibrary.org": 1.0,
    "covers.openlibrary.org": 1.0,
    "archive.org": 1.0,
    "cf-tk.statiki.pl": 1.0,
    "lubimyczytac.pl": 5.0,
    "s.lubimyczytac.pl": 1.0,
}
DEFAULT_SPACING_S = 1.0
MAX_RETRY_AFTER_S = 120.0
MAX_RETRIES = 3
# After this many consecutive refusals (429/503/network) a host is skipped for the session.
HOST_FAILURE_LIMIT = 3

_LANG3 = {
    "pl": "pol",
    "en": "eng",
    "de": "ger",
    "fr": "fre",
    "ru": "rus",
    "uk": "ukr",
    "es": "spa",
    "it": "ita",
    "cs": "cze",
}


# --- normalisation and matching -----------------------------------------------------------


def norm_text(text: str | None) -> str:
    """Lower-case ASCII words: diacritics folded (``ł`` -> ``l``), punctuation dropped."""
    text = (text or "").replace("ł", "l").replace("Ł", "L")
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", folded.casefold()).split())


def full_title(title: str | None, subtitle: str | None) -> str:
    return norm_text(f"{title or ''} {subtitle or ''}")


def surname(author: str | None) -> str:
    parts = norm_text(author).split()
    return parts[-1] if parts else ""


def author_matches(book_author: str | None, candidate_authors: list[str]) -> bool:
    """The book's first-author surname appears among the candidate's author name tokens.

    A close spelling (ratio >= 0.85, e.g. a transliteration) also counts; very short tokens
    must match exactly.
    """
    want = surname(book_author)
    if not want:
        return False
    tokens = {t for a in candidate_authors for t in norm_text(a).split()}
    if want in tokens:
        return True
    if len(want) < 5:
        return False
    return any(len(t) >= 5 and SequenceMatcher(None, want, t).ratio() >= 0.85 for t in tokens)


def title_matches(book: BookQuery, cand_title: str | None, cand_subtitle: str | None) -> bool:
    """Exact (normalised) full-title equality, title + subtitle on both sides."""
    want = full_title(book.title, book.subtitle)
    if not want:
        return False
    return full_title(cand_title, cand_subtitle) == want


def isbn_digits(value: str | None) -> str:
    return re.sub(r"[^0-9X]", "", (value or "").upper())


def isbn10_to_13(isbn10: str) -> str | None:
    if len(isbn10) != 10:
        return None
    core = "978" + isbn10[:9]
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core))
    return core + str((10 - total % 10) % 10)


def isbn13_to_10(isbn13: str) -> str | None:
    if len(isbn13) != 13 or not isbn13.startswith("978") or not isbn13.isdigit():
        return None
    core = isbn13[3:12]
    total = sum(int(d) * (10 - i) for i, d in enumerate(core))
    check = (11 - total % 11) % 11
    return core + ("X" if check == 10 else str(check))


# --- image verification -------------------------------------------------------------------


def sniff_image(data: bytes) -> str | None:
    """JPEG, PNG or WebP from magic bytes (the types the cover storage accepts)."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def image_size(data: bytes, kind: str) -> tuple[int, int] | None:
    """(width, height) parsed from the header, or ``None`` when it cannot be read."""
    try:
        if kind == "image/png":
            if data[12:16] != b"IHDR":
                return None
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)
        if kind == "image/webp":
            chunk = data[12:16]
            if chunk == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return int(w & 0x3FFF), int(h & 0x3FFF)
            if chunk == b"VP8L":
                b = data[21:25]
                w = 1 + (((b[1] & 0x3F) << 8) | b[0])
                h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
                return w, h
            if chunk == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
            return None
        if kind == "image/jpeg":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if marker == 0xFF:
                    i += 1
                    continue
                seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return int(w), int(h)
                i += 2 + seg_len
            return None
    except (struct.error, IndexError):
        return None
    return None


@dataclass(frozen=True)
class VerifiedImage:
    data: bytes
    content_type: str
    width: int
    height: int

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def check_image_bytes(data: bytes) -> VerifiedImage | None:
    """Return the image when ``data`` is a plausible real cover, else ``None``."""
    if not (MIN_IMAGE_BYTES <= len(data) <= MAX_IMAGE_BYTES):
        return None
    kind = sniff_image(data)
    if kind is None:
        return None
    size = image_size(data, kind)
    if size is None:
        return None
    w, h = size
    if w < MIN_WIDTH or h < MIN_HEIGHT:
        return None
    if not (MIN_ASPECT <= h / w <= MAX_ASPECT):
        return None
    return VerifiedImage(data=data, content_type=kind, width=w, height=h)


# --- data shapes --------------------------------------------------------------------------


@dataclass(frozen=True)
class BookQuery:
    """The identity fields of one book (read from the user's SQLite)."""

    title: str
    subtitle: str | None = None
    authors: tuple[str, ...] = ()
    language: str | None = None
    isbn_13: str | None = None
    isbn_10: str | None = None
    google_volume_id: str | None = None
    # False when the volume cannot be confirmed by title (see module docstring).
    allow_title_match: bool = True

    @property
    def first_author(self) -> str | None:
        return self.authors[0] if self.authors else None

    def isbns(self) -> tuple[str | None, str | None]:
        """(isbn13, isbn10), each derived from the other when only one is stored."""
        i13 = isbn_digits(self.isbn_13) or None
        i10 = isbn_digits(self.isbn_10) or None
        if i13 and len(i13) != 13:
            i13 = None
        if i10 and len(i10) != 10:
            i10 = None
        if i13 is None and i10:
            i13 = isbn10_to_13(i10)
        if i10 is None and i13:
            i10 = isbn13_to_10(i13)
        return i13, i10


@dataclass
class LookupResult:
    image: VerifiedImage | None = None
    source: str | None = None
    match: str | None = None  # "isbn" | "volume_id" | "title_author"
    tried: list[str] = field(default_factory=list)
    # Sources that could not be asked (rate limit, quota, network). Their kind:
    # "budget" (Google daily budget/quota, retry tomorrow) or "error".
    unavailable: dict[str, str] = field(default_factory=dict)
    aborted: bool = False

    @property
    def found(self) -> bool:
        return self.image is not None


class _Stop(Exception):
    """Raised inside a lookup when the job is asked to stop."""


class _Unavailable(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


# --- the finder ---------------------------------------------------------------------------


class CoverFinder:
    """Looks up and verifies covers. Synchronous; the job runs it in a worker thread.

    ``google_budget`` is called before every Google Books API call and must return ``False``
    when the daily budget is used up. ``sleep`` waits and returns ``True`` when the job must
    stop (a ``threading.Event.wait``); tests inject a no-op.
    """

    def __init__(
        self,
        client: httpx.Client,
        *,
        google_api_key: str | None,
        google_budget: Callable[[], bool] = lambda: True,
        stop: threading.Event | None = None,
        sleep: Callable[[float], bool] | None = None,
        spacing: dict[str, float] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._key = google_api_key
        self._google_budget = google_budget
        self._stop = stop or threading.Event()
        self._sleep = sleep or self._stop.wait
        self._spacing = HOST_SPACING_S if spacing is None else spacing
        self._monotonic = monotonic
        self._last: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._dead_hosts: set[str] = set()
        self._google_exhausted = False
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # -- HTTP ------------------------------------------------------------------------------

    def _wait(self, seconds: float) -> None:
        if seconds > 0 and self._sleep(seconds):
            raise _Stop
        if self._stop.is_set():
            raise _Stop

    def _get(self, url: str, **kwargs: Any) -> httpx.Response | None:
        """GET with per-host spacing and 429/503 backoff.

        Returns the response (any status except a final 429/503), or raises
        :class:`_Unavailable` when the host keeps refusing or the network fails.
        """
        host = urlparse(url).hostname or ""
        if host in self._dead_hosts:
            raise _Unavailable("error")
        for attempt in range(MAX_RETRIES):
            gap = self._spacing.get(host, DEFAULT_SPACING_S) - (
                self._monotonic() - self._last.get(host, -1e9)
            )
            self._wait(gap)
            try:
                resp = self._client.get(url, **kwargs)
            except httpx.HTTPError:
                self._last[host] = self._monotonic()
                self._note_failure(host)
                raise _Unavailable("error") from None
            self._last[host] = self._monotonic()
            if resp.status_code in (429, 503):
                retry_after = (resp.headers.get("Retry-After") or "").strip()
                delay = float(retry_after) if retry_after.isdigit() else 2.0 * (2**attempt)
                if delay > MAX_RETRY_AFTER_S:
                    break
                self._wait(delay)
                continue
            self._failures[host] = 0
            return resp
        self._note_failure(host)
        raise _Unavailable("budget" if host == "www.googleapis.com" else "error")

    def _note_failure(self, host: str) -> None:
        self._failures[host] = self._failures.get(host, 0) + 1
        if self._failures[host] >= HOST_FAILURE_LIMIT:
            self._dead_hosts.add(host)
            logger.warning("cover lookup: %s refused repeatedly; skipped this session", host)

    def _google_json(self, url: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if self._google_exhausted or not self._google_budget():
            self._google_exhausted = True
            raise _Unavailable("budget")
        # The key goes in a header, not the query string, so it never appears in logged URLs.
        headers = {"X-Goog-Api-Key": self._key} if self._key else {}
        try:
            resp = self._get(url, params=params, headers=headers)
        except _Unavailable as exc:
            if exc.kind == "budget":
                self._google_exhausted = True
            raise
        if resp is None:
            return None
        if resp.status_code == 403 and "quota" in resp.text.lower():
            self._google_exhausted = True
            raise _Unavailable("budget")
        if resp.status_code != 200:
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def fetch_image(self, url: str, headers: dict[str, str] | None = None) -> VerifiedImage | None:
        resp = self._get(url, headers=headers or {}, follow_redirects=True)
        if resp is None or resp.status_code != 200:
            return None
        return check_image_bytes(resp.content)

    def _allowed_by_robots(self, base: str, url: str) -> bool:
        if base not in self._robots:
            parser: urllib.robotparser.RobotFileParser | None = None
            try:
                resp = self._get(f"{base}/robots.txt")
                if resp is not None and resp.status_code == 200:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(resp.text.splitlines())
                elif resp is not None and 400 <= resp.status_code < 500:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse([])
            except _Unavailable:
                parser = None
            self._robots[base] = parser
        parser = self._robots[base]
        return parser is not None and parser.can_fetch(USER_AGENT, url)

    # -- Google Books ----------------------------------------------------------------------

    @staticmethod
    def _google_image_url(info: dict[str, Any]) -> str | None:
        links = info.get("imageLinks") or {}
        for key in ("extraLarge", "large", "medium", "small", "thumbnail", "smallThumbnail"):
            url = links.get(key)
            if isinstance(url, str) and url:
                url = url.replace("http://", "https://")
                url = re.sub(r"&?edge=curl", "", url)
                if "zoom=" in url and "fife=" not in url:
                    url += "&fife=w800"
                return url
        return None

    def google_by_isbn(self, isbn: str, accepted: set[str]) -> VerifiedImage | None:
        """Search ``isbn:<isbn>``; only an item that lists one of ``accepted`` ISBNs counts."""
        payload = self._google_json(GOOGLE_API, {"q": f"isbn:{isbn}", "maxResults": 10})
        for item in (payload or {}).get("items", []) or []:
            info = item.get("volumeInfo") or {}
            ids = {isbn_digits(i.get("identifier")) for i in info.get("industryIdentifiers", [])}
            if not ids & accepted:
                continue
            url = self._google_image_url(info)
            if url:
                img = self.fetch_image(url)
                if img:
                    return img
        return None

    def google_by_volume_id(self, volume_id: str) -> VerifiedImage | None:
        payload = self._google_json(f"{GOOGLE_API}/{quote(volume_id, safe='')}", {})
        if not payload or payload.get("id") != volume_id:
            return None
        url = self._google_image_url(payload.get("volumeInfo") or {})
        return self.fetch_image(url) if url else None

    def google_by_title(self, book: BookQuery) -> VerifiedImage | None:
        query = f'intitle:"{book.title}"'
        if book.first_author:
            query += f' inauthor:"{surname(book.first_author) or book.first_author}"'
        params: dict[str, Any] = {"q": query, "maxResults": 20, "printType": "books"}
        if book.language:
            params["langRestrict"] = book.language
        payload = self._google_json(GOOGLE_API, params)
        for item in (payload or {}).get("items", []) or []:
            info = item.get("volumeInfo") or {}
            if book.language and info.get("language") and info["language"] != book.language:
                continue
            if not title_matches(book, info.get("title"), info.get("subtitle")):
                continue
            if not author_matches(book.first_author, list(info.get("authors") or [])):
                continue
            url = self._google_image_url(info)
            if url:
                img = self.fetch_image(url)
                if img:
                    return img
        return None

    # -- Open Library ----------------------------------------------------------------------

    def openlibrary_by_isbn(self, isbn: str) -> VerifiedImage | None:
        return self.fetch_image(OPENLIBRARY_ISBN_COVER.format(isbn=isbn))

    def openlibrary_by_title(self, book: BookQuery) -> VerifiedImage | None:
        params: dict[str, Any] = {
            "title": book.title,
            "fields": "title,subtitle,author_name,language,cover_i",
            "limit": 10,
        }
        if book.first_author:
            params["author"] = surname(book.first_author)
        resp = self._get(OPENLIBRARY_SEARCH, params=params)
        if resp is None or resp.status_code != 200:
            return None
        try:
            docs = resp.json().get("docs", [])
        except ValueError:
            return None
        lang3 = _LANG3.get((book.language or "").lower())
        for doc in docs:
            if not doc.get("cover_i"):
                continue
            if lang3 and lang3 not in (doc.get("language") or []):
                continue
            if not title_matches(book, doc.get("title"), doc.get("subtitle")):
                continue
            if not author_matches(book.first_author, list(doc.get("author_name") or [])):
                continue
            img = self.fetch_image(OPENLIBRARY_ID_COVER.format(cover_id=int(doc["cover_i"])))
            if img:
                return img
        return None

    # -- taniaksiazka.pl -------------------------------------------------------------------

    @staticmethod
    def taniaksiazka_url(isbn13: str) -> str:
        folder = hashlib.md5(isbn13.encode(), usedforsecurity=False).hexdigest()[:3].upper()
        return TANIAKSIAZKA_COVER.format(folder=folder, isbn=isbn13)

    def taniaksiazka_by_isbn(self, isbn13: str) -> VerifiedImage | None:
        return self.fetch_image(self.taniaksiazka_url(isbn13))

    # -- lubimyczytac.pl -------------------------------------------------------------------

    _LC_CARD = re.compile(
        r'class="book-card__title"\s+title="([^"]*)"\s+href="(/ksiazka/\d+/[^"]+)"'
        r'.*?class="book-card__author"[^>]*>(.*?)</div>',
        re.S,
    )
    _META = re.compile(r'<meta\s+property="([^"]+)"\s+content="([^"]*)"\s*/?>')

    def _lubimyczytac_cards(self, book: BookQuery) -> list[tuple[str, str, str]]:
        phrase = f"{book.title} {surname(book.first_author)}".strip()
        url = f"{LUBIMYCZYTAC}/szukaj/ksiazki?phrase={quote(phrase)}"
        if not self._allowed_by_robots(LUBIMYCZYTAC, url):
            return []
        resp = self._get(url, follow_redirects=True)
        if resp is None or resp.status_code != 200:
            return []
        cards = []
        for title, href, author_html in self._LC_CARD.findall(resp.text):
            author = html.unescape(re.sub(r"<[^>]+>", " ", author_html))
            cards.append((html.unescape(title), href, " ".join(author.split())))
        return cards

    def _lubimyczytac_page(self, href: str) -> dict[str, list[str]]:
        url = f"{LUBIMYCZYTAC}{href}"
        if not self._allowed_by_robots(LUBIMYCZYTAC, url):
            return {}
        resp = self._get(url, follow_redirects=True)
        if resp is None or resp.status_code != 200:
            return {}
        meta: dict[str, list[str]] = {}
        for prop, content in self._META.findall(resp.text):
            meta.setdefault(prop, []).append(html.unescape(content))
        return meta

    def lubimyczytac(self, book: BookQuery, isbns: set[str]) -> tuple[VerifiedImage, str] | None:
        """ISBN-exact, then (title mode) exact title+author. Returns (image, match kind)."""
        want_main = norm_text(book.title)
        if not want_main:
            return None
        cards = [
            c
            for c in self._lubimyczytac_cards(book)
            if norm_text(c[0]).startswith(want_main) and author_matches(book.first_author, [c[2]])
        ][:3]
        title_hit: tuple[VerifiedImage, str] | None = None
        for _title, href, _author in cards:
            meta = self._lubimyczytac_page(href)
            image_url = (meta.get("og:image") or [""])[0]
            if not image_url.startswith("https://s.lubimyczytac.pl/upload/books/"):
                continue
            page_isbns = {isbn_digits(v) for v in meta.get("books:isbn", [])}
            if isbns & page_isbns:
                img = self.fetch_image(image_url)
                if img:
                    return img, "isbn"
                continue
            if title_hit is None and book.allow_title_match:
                og_title = (meta.get("og:title") or [""])[0]
                page_title, _, page_author = og_title.rpartition(" | ")
                authors = meta.get("books:author", []) + [page_author]
                if title_matches(book, page_title, None) and author_matches(
                    book.first_author, authors
                ):
                    img = self.fetch_image(image_url)
                    if img:
                        title_hit = (img, "title_author")
        return title_hit

    # -- orchestration ---------------------------------------------------------------------

    def find(self, book: BookQuery) -> LookupResult:
        """Try every source in order and return the first verified cover."""
        result = LookupResult()
        isbn13, isbn10 = book.isbns()
        isbns = {i for i in (isbn13, isbn10) if i}

        def attempt(name: str, fn: Callable[[], VerifiedImage | None], match: str) -> bool:
            result.tried.append(name)
            try:
                img = fn()
            except _Unavailable as exc:
                result.unavailable[name] = exc.kind
                return False
            if img is None:
                return False
            result.image, result.source, result.match = img, name, match
            return True

        steps: list[tuple[str, Callable[[], VerifiedImage | None], str]] = []
        first_isbn = isbn13 or isbn10
        if first_isbn:
            steps.append(("google_isbn", lambda: self.google_by_isbn(first_isbn, isbns), "isbn"))
        volume_id = (book.google_volume_id or "").strip()
        if volume_id:
            steps.append(
                ("google_volume_id", lambda: self.google_by_volume_id(volume_id), "volume_id")
            )
        for isbn in (isbn13, isbn10):
            if isbn:
                steps.append(("openlibrary_isbn", partial(self.openlibrary_by_isbn, isbn), "isbn"))
        if isbn13:
            steps.append(("taniaksiazka_isbn", lambda: self.taniaksiazka_by_isbn(isbn13), "isbn"))

        try:
            for name, fn, match in steps:
                if attempt(name, fn, match):
                    return result

            # lubimyczytac covers both the ISBN check and (title mode) exact title+author.
            if book.first_author and (isbns or book.allow_title_match):
                result.tried.append("lubimyczytac")
                try:
                    hit = self.lubimyczytac(book, isbns)
                except _Unavailable as exc:
                    result.unavailable["lubimyczytac"] = exc.kind
                    hit = None
                if hit is not None:
                    result.image, result.match = hit
                    result.source = f"lubimyczytac_{hit[1]}"
                    return result

            if book.allow_title_match and book.first_author and book.title.strip():
                if attempt("google_title", lambda: self.google_by_title(book), "title_author"):
                    return result
                if attempt(
                    "openlibrary_title", lambda: self.openlibrary_by_title(book), "title_author"
                ):
                    return result
        except _Stop:
            result.aborted = True
        return result


def parse_authors(value: Any) -> tuple[str, ...]:
    """Authors from the DB column (a JSON array string) or a list."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value]
    if not isinstance(value, list):
        return ()
    return tuple(str(a).strip() for a in value if str(a).strip())
