"""Suwayomi-Server as a set of fallback sources for single issues.

Suwayomi runs Tachiyomi/Mihon extensions, some of which read western comics.
Each extension source the user picks becomes its own Pullarr source named
``suwayomi:<source id>``, so priority, cooldowns and blocking work per site.

How this differs from a DDL site, and from what the server suggests:

* A series link is one listing on the site, not a search term. Comic titles
  repeat across relaunches, so the listing is what says which run it is.
* The server's manga and chapter ids are local database ids. A rebuilt server
  hands the same number to another comic, so links and downloads store the
  site's own URLs.
* ``chapterNumber`` is a guess from the entry's name ("Annual 1" becomes 1),
  so names are read here, and only a plain issue label counts as an issue.
* Entries are page images rather than archives. They are read straight through
  the server, without its download queue, and packed into a CBZ in staging.
"""

import asyncio
import json
import re
import time
import unicodedata
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

import httpx

from .. import USER_AGENT
from ..config import config
from ..util import RateLimiter, as_utc, is_released, normalize_title, parse_issue_number, release_title_keys
from .base import DDLSource, IssuePages, SourceRelease, SourceSeries, background_check

PREFIX = "suwayomi:"
LOCAL_SOURCE_ID = "0"
AUTH_MODES = ("none", "basic", "ui_login")
MAX_SOURCES = 50
# The oldest release with the queries used here, and the oldest without known
# security problems (the connection test only warns about that one).
MIN_VERSION = (2, 4, 2366)
SAFE_VERSION = (2, 4, 2373)
# Every list refresh makes Suwayomi scrape the site. Scheduled passes reuse
# its stored list for this long; anything the user starts asks the site.
BACKGROUND_REFRESH_SECONDS = 6 * 3600
# Suwayomi waits up to 65 seconds for FlareSolverr before it gives up itself.
GRAPHQL_TIMEOUT = 90.0
CONNECT_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# Sites list search results alphabetically, and a common title such as Batman
# fills several pages. Runs are looked up by title and year first, which
# usually takes one request; this is for the rest.
SEARCH_PAGES = 3
# Waits before asking again for a page that failed.
PAGE_RETRY_SECONDS = (2, 8, 20)

ABOUT = "query { aboutServer { name version } }"
SOURCES = "query { sources { nodes { id name displayName lang contentWarning } } }"
LOGIN = """mutation ($username: String!, $password: String!) {
  login(input: { username: $username, password: $password }) { accessToken }
}"""
SEARCH = """mutation ($source: LongString!, $query: String, $page: Int!) {
  fetchSourceManga(input: { source: $source, type: SEARCH, query: $query, page: $page }) {
    hasNextPage
    mangas { title url realUrl }
  }
}"""
POPULAR = """mutation ($source: LongString!) {
  fetchSourceManga(input: { source: $source, type: POPULAR, page: 1 }) {
    mangas { title url realUrl }
  }
}"""
FIND_MANGA = """query ($source: LongString!, $url: String!) {
  mangas(condition: { sourceId: $source, url: $url }) { nodes { id title chaptersLastFetchedAt } }
}"""
FETCH_CREDITS = """mutation ($manga: Int!) {
  fetchMangaAndChapters(input: { id: $manga, fetchManga: true, fetchChapters: false }) {
    manga { author artist }
  }
}"""
_CHAPTER_FIELDS = "id url realUrl name sourceOrder uploadDate"
FETCH_CHAPTERS = f"""mutation ($manga: Int!) {{
  fetchMangaAndChapters(input: {{ id: $manga, fetchManga: false, fetchChapters: true }}) {{
    chapters {{ {_CHAPTER_FIELDS} }}
  }}
}}"""
STORED_CHAPTERS = f"""query ($manga: Int!) {{
  chapters(condition: {{ mangaId: $manga }}) {{ nodes {{ {_CHAPTER_FIELDS} }} }}
}}"""
FIND_CHAPTER = f"""query ($manga: Int!, $url: String!) {{
  chapters(condition: {{ mangaId: $manga, url: $url }}) {{ nodes {{ {_CHAPTER_FIELDS} }} }}
}}"""
CHAPTER_POSITION = """query ($chapter: Int!) {
  chapters(condition: { id: $chapter }) { nodes { url sourceOrder } }
}"""
FETCH_PAGES = """mutation ($chapter: Int!) {
  fetchChapterPages(input: { chapterId: $chapter }) { pages chapter { sourceOrder } }
}"""


class SuwayomiError(RuntimeError):
    """Suwayomi or one of its extensions failed. ``public_reason`` follows the
    source's name in the UI. Extension messages can carry signed URLs, so they
    are never shown."""

    public_reason = "failed in Suwayomi"

    def __init__(self, message: str, public_reason: str = "") -> None:
        super().__init__(message)
        if public_reason:
            self.public_reason = public_reason


class SuwayomiAuthError(SuwayomiError):
    public_reason = "is unavailable: Suwayomi rejected the login"


class SuwayomiUnavailable(SuwayomiError, ConnectionError):
    """Worth trying again soon (see util.is_transient_error)."""


class SuwayomiDown(SuwayomiUnavailable):
    """The server itself does not answer, so no source behind it can."""

    public_reason = "is unavailable: Suwayomi could not be reached"


class SuwayomiNotStarted(SuwayomiDown):
    """Nothing answers at the default address: the optional container was not
    started, which the user may have chosen."""


class SuwayomiBlocked(SuwayomiUnavailable):
    """Cloudflare's browser check. Some sites always show it, others only
    after many requests, so the source pauses like one that is down."""

    public_reason = ("is blocked by Cloudflare. If that doesn't pass, the site needs FlareSolverr "
                     "set up in Suwayomi")


class FlareSolverrFailed(SuwayomiBlocked):
    """Suwayomi handed Cloudflare's check to FlareSolverr, without success."""

    public_reason = ("is blocked by Cloudflare, and FlareSolverr did not get past it. "
                     "Check that FlareSolverr runs and that Suwayomi can reach it")


class SuwayomiPageError(SuwayomiError):
    """One page could not be loaded. Suwayomi doesn't say why."""


_HTTP_STATUS = re.compile(r"\bHTTP(?: error)?\s*:?\s*(\d{3})\b", re.I)
_TIMEOUT = re.compile(r"time[d ]*\s*out|timeout|unable to resolve host|failed to connect|connection reset", re.I)


def _extension_error(message: str, trace: str = "") -> SuwayomiError:
    if "resolveWithFlareSolver" in trace:
        # the message is FlareSolverr's failure, though it reads like the site's
        return FlareSolverrFailed("FlareSolverr did not get past Cloudflare")
    if "cloudflare" in message.lower():
        return SuwayomiBlocked("the site is blocked by Cloudflare")
    # Fixed texts only: the extension's own message can contain private URLs.
    if "android.content.res.Resources.getConfiguration()" in message:
        return SuwayomiError("Android resources unavailable",
                             "needs a part of Android that Suwayomi lacks. Check for server and extension updates")
    if "couldn't read the site's key" in message.lower():
        return SuwayomiError("the extension could not read the site's key",
                             "could not read the site's key in Suwayomi. Retry later or update its extension")
    status = _HTTP_STATUS.search(message)
    if status:
        code = int(status[1])
        kind = SuwayomiUnavailable if code in (408, 429) or code >= 500 else SuwayomiError
        return kind(f"the site answered with HTTP {code}", f"answered Suwayomi with HTTP {code}")
    if _TIMEOUT.search(message):
        return SuwayomiUnavailable("the site could not be reached",
                                   "could not be reached by Suwayomi")
    return SuwayomiError("the extension failed; see Suwayomi's log",
                         "failed in its Suwayomi extension")


def validate_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        valid = (
            url == url.strip() and parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            and parsed.port != 0 and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Suwayomi URL must be an http(s) address without credentials or a query")


@dataclass(frozen=True)
class Connection:
    url: str
    auth: str = "none"
    username: str = ""
    password: str = field(default="", repr=False)
    # The address from the environment instead of one the user saved.
    default: bool = False


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text.strip(), re.I)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def version_warning(version: str) -> str:
    parsed = parse_version(version)
    if parsed is not None and parsed < SAFE_VERSION:
        return (f"Suwayomi {version} has known security problems; "
                f"update it to v{'.'.join(map(str, SAFE_VERSION))} or newer")
    return ""


def _login_rejected(response: httpx.Response) -> bool:
    # basic authentication answers 404 with a challenge instead of 401
    return response.status_code == 401 or "www-authenticate" in response.headers


class SuwayomiClient:
    """GraphQL and page requests to one server. Redirects are refused, so
    credentials only ever go to the configured address."""

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.base = connection.url.rstrip("/")
        self._token = ""

    def _basic(self) -> httpx.BasicAuth | None:
        c = self.connection
        return httpx.BasicAuth(c.username, c.password) if c.auth == "basic" else None

    async def _headers(self, rejected: str = "") -> dict[str, str]:
        """Bearer header for ui_login; logs in again once a token is rejected.
        Access tokens live for minutes, so refresh tokens aren't worth keeping."""
        if self.connection.auth != "ui_login":
            return {}
        if not self._token or self._token == rejected:
            body = await self._post(LOGIN, {
                "username": self.connection.username, "password": self.connection.password,
            }, {})
            token = ((body.get("data") or {}).get("login") or {}).get("accessToken")
            if not token:
                raise SuwayomiAuthError("Suwayomi rejected the username or password")
            self._token = token
        return {"Authorization": f"Bearer {self._token}"}

    async def _post(self, query: str, variables: dict, headers: dict[str, str]) -> dict:
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(GRAPHQL_TIMEOUT, connect=CONNECT_TIMEOUT), trust_env=False, follow_redirects=False,
                headers={"User-Agent": USER_AGENT}, auth=self._basic(),
            ) as client:
                response = await client.post(
                    f"{self.base}/api/graphql", json={"query": query, "variables": variables},
                    headers=headers,
                )
        except (httpx.ReadTimeout, httpx.WriteTimeout):
            raise SuwayomiUnavailable("Suwayomi timed out", "timed out in Suwayomi") from None
        except httpx.HTTPError:
            kind = SuwayomiNotStarted if self.connection.default else SuwayomiDown
            raise kind("Cannot reach Suwayomi") from None
        if _login_rejected(response):
            return {"unauthorized": True}
        if response.status_code >= 500:
            raise SuwayomiUnavailable(f"Suwayomi answered with HTTP {response.status_code}")
        if response.status_code != 200:
            raise SuwayomiError(f"Suwayomi answered with HTTP {response.status_code}; check its URL")
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise SuwayomiError("Suwayomi's response is too large")
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise SuwayomiError("That address did not return a Suwayomi API response")
        return body

    @staticmethod
    def _error(body: dict) -> str:
        errors = body.get("errors") or []
        first = errors[0] if errors and isinstance(errors[0], dict) else {}
        # the rest of the message is a stack trace
        lines = str(first.get("message") or "").strip().splitlines()
        return lines[0].strip() if lines else ("error" if errors else "")

    def _unauthorized(self, body: dict) -> bool:
        # ui_login reports a missing or expired token as an error in a 200
        return bool(body.get("unauthorized")) or self._error(body).endswith(": Unauthorized")

    async def query(self, document: str, /, **variables) -> dict:
        headers = await self._headers()
        body = await self._post(document, variables, headers)
        if self._unauthorized(body) and self.connection.auth == "ui_login":
            headers = await self._headers(rejected=headers["Authorization"].removeprefix("Bearer "))
            body = await self._post(document, variables, headers)
        if self._unauthorized(body):
            raise SuwayomiAuthError("Suwayomi rejected the login")
        # a failed refresh returns the stored chapters next to its error;
        # those are not an answer from the site
        if message := self._error(body):
            raise _extension_error(message, str(body["errors"]))
        data = body.get("data")
        if not isinstance(data, dict):
            raise SuwayomiError("Suwayomi returned an unexpected response")
        return data

    async def get_image(self, url: str) -> bytes:
        if not url.startswith(self.base + "/"):
            raise ValueError("Suwayomi page is not on the configured server")
        headers = await self._headers()
        try:
            async with httpx.AsyncClient(
                timeout=GRAPHQL_TIMEOUT, trust_env=False, follow_redirects=False,
                headers={"User-Agent": USER_AGENT}, auth=self._basic(),
            ) as client:
                response = await client.get(url, headers=headers)
                if _login_rejected(response) and headers:
                    headers = await self._headers(rejected=headers["Authorization"].removeprefix("Bearer "))
                    response = await client.get(url, headers=headers)
        except httpx.HTTPError:
            raise SuwayomiUnavailable("Suwayomi stopped answering during the download") from None
        if _login_rejected(response):
            raise SuwayomiAuthError("Suwayomi rejected the login")
        if not response.is_success:
            raise SuwayomiPageError(f"Suwayomi could not load a page (HTTP {response.status_code})")
        if not response.content:
            # XOXO answers this way for images that are gone
            raise SuwayomiPageError("Suwayomi sent an empty page")
        return response.content

    async def server_version(self) -> str:
        """The server's version, once its version and the login both check out."""
        version = str(((await self.query(ABOUT)).get("aboutServer") or {}).get("version") or "")
        parsed = parse_version(version)
        if parsed is None or parsed < MIN_VERSION:
            raise SuwayomiError(
                f"Suwayomi {version or '(unknown version)'} is too old; "
                f"v{'.'.join(map(str, MIN_VERSION))} or newer is required"
            )
        return version

    async def list_sources(self) -> list[dict]:
        # needs a login, unlike the version query
        nodes = ((await self.query(SOURCES)).get("sources") or {}).get("nodes") or []
        return [n for n in nodes if str(n.get("id")) != LOCAL_SOURCE_ID]


# ----------------------------------------------------------- site labels

_LISTING_YEAR = re.compile(r"\s*\(((?:19|20)\d{2})[^)]*\)\s*$")
_ISSUE = re.compile(r"(?:issue\s*)?#?\s*(\d+(?:\.[a-z0-9]+)?)", re.I)
_TRADE = re.compile(r"#?tpb\s*#?(\d+)(?![\d.])(?!.*\bpart\b)\s*[-–—:]?\s*(.*)", re.I)
# The run a site names again in front of an entry: "(2024-) #19"
_RUN_PREFIX = re.compile(r"\(((?:19|20)\d{2})[^)]*\)\s*(?=\S)")
_WHOLE_BOOK = {"full", "one shot", "oneshot", "one-shot"}


# Evidence that a listing without the run's exact year is that run. Metadata may only know an
# issue's cover date, about two months after it came out.
DATE_TOLERANCE = timedelta(days=75)
MIN_SAME_DATES = 3
MAX_SAME_DAY = 3
# Sites lack an issue here and there.
MIN_ISSUES_LISTED = 0.8


def split_listing(title: str) -> tuple[str, int | None]:
    """A listing's name and the year its run started: "Batman (2016-)"."""
    match = _LISTING_YEAR.search(title)
    return (title[:match.start()].strip(), int(match[1])) if match else (title.strip(), None)


def entry_label(name: str, year: int | None, label: str) -> str:
    """An entry's label without the listing repeated in front of it, which
    sites do for their newest issues: "Superman (2023-) #36" is "#36"."""
    rest = label.strip()
    if rest.lower().startswith(name.lower() + " "):
        rest = rest[len(name):].strip()
    run = _RUN_PREFIX.match(rest)
    if run is None:
        return rest if rest.startswith("#") else label
    # another run's year means the entry is not this listing's issue
    return rest[run.end():] if year is None or abs(int(run[1]) - year) <= 1 else label


def release_title(name: str, label: str) -> str:
    """An entry as Pullarr writes release titles. Only a plain issue label may
    read as a number: "1 Noir Edition" and "Annual 1" are not issue 1."""
    label = re.sub(r"\s+", " ", label.replace("_", " ")).strip()
    if issue := _ISSUE.fullmatch(label):
        return f"{name} #{issue[1]}"
    if label.lower() in _WHOLE_BOOK or not label:
        return name
    if trade := _TRADE.fullmatch(label):
        return f"{name} Vol. {trade[1]} (TPB)" + (f" - {trade[2]}" if trade[2] else "")
    return f"{name} {label.lstrip('#').strip()}"


def _released_together(entries: list[tuple[float, datetime]], series) -> bool:
    """Whether a listing's issues came out when this series' issues did, given
    as (issue number, date added). Relaunches repeat the numbers, never the
    dates. Many entries on one day are an upload batch and say nothing."""
    released = {i.number: as_utc(i.released_at) for i in series.issues if i.released_at}
    per_day = Counter(added.date() for _, added in entries)
    agree, differ = set(), 0
    for number, added in entries:
        if number not in released or per_day[added.date()] > MAX_SAME_DAY:
            continue
        if abs(added - released[number]) <= DATE_TOLERANCE:
            agree.add(added.date())
        else:
            differ += 1
    return len(agree) >= MIN_SAME_DATES and len(agree) > 2 * differ


def _numbers_fit(entries: list[tuple[float, datetime | None]], series) -> bool:
    """Whether a listing, given as (issue number, date added), can be this
    series: it has most of its released issues, none beyond its last, and none
    from before it came out."""
    released = {i.number: i.released_at and as_utc(i.released_at) for i in series.issues if is_released(i.released_at)}
    listed = {number for number, _ in entries}
    if not released or not listed or max(listed) > max(i.number for i in series.issues):
        return False
    early = any(added and released.get(number) and added < released[number] - DATE_TOLERANCE
                for number, added in entries)
    return not early and len(listed & released.keys()) >= MIN_ISSUES_LISTED * len(released)


def _name_words(name: str) -> set[str]:
    """The words of a name, without accents and initials."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return {word for word in re.findall(r"[a-z]+", plain.replace("'", "")) if len(word) > 1}


def shares_creator(ours: str, credited: str) -> bool:
    """Whether a site credits one of our creators, given one per line."""
    listed = _name_words(credited)
    return any(len(words) > 1 and words <= listed for words in map(_name_words, ours.splitlines()))


def _encode_id(manga_url: str, chapter_url: str) -> str:
    return json.dumps([manga_url, chapter_url], ensure_ascii=False)


def _decode_id(external_id: str) -> tuple[str, str]:
    try:
        manga_url, chapter_url = json.loads(external_id)
    except (TypeError, ValueError):
        raise ValueError("Unknown Suwayomi issue") from None
    if not isinstance(manga_url, str) or not isinstance(chapter_url, str):
        raise ValueError("Unknown Suwayomi issue")
    return manga_url, chapter_url


# ---------------------------------------------------------------- source

class SuwayomiSource(DDLSource):
    complete_listing = True

    def __init__(self, client: SuwayomiClient, source_id: str, label: str, auto_link: bool) -> None:
        self.name = PREFIX + source_id
        self.source_id = source_id
        self._label = label
        self.auto_link = auto_link
        self.server = client
        self._limiter = _site_limiter(source_id)
        self._slow_limiter = _slow_limiter(source_id)
        self._image_limiter = _image_limiter(source_id)

    @property
    def label(self) -> str:
        return self._label

    def link_titles(self, link) -> list[str]:
        return [split_listing(link.external_title)[0]]

    async def _pace(self) -> None:
        """Wait for this request's turn. Linking a library or checking all of
        it asks for hundreds of pages, and sites block that at reading speed."""
        if background_check.get():
            await self._slow_limiter.acquire()
        await self._limiter.acquire()

    async def _search_pages(self, query: str) -> AsyncIterator[dict[str, SourceSeries]]:
        """Everything found so far, by address, after each page of results."""
        found: dict[str, SourceSeries] = {}
        for page in range(1, SEARCH_PAGES + 1):
            await self._pace()
            result = (await self.server.query(
                SEARCH, source=self.source_id, query=query, page=page)).get("fetchSourceManga") or {}
            before = len(found)
            for listing in self._listings(result.get("mangas") or []):
                found.setdefault(listing.external_id, listing)
            yield found
            if not result.get("hasNextPage") or len(found) == before:
                break

    async def popular_series(self) -> list[SourceSeries]:
        await self._pace()
        data = await self.server.query(POPULAR, source=self.source_id)
        return self._listings((data.get("fetchSourceManga") or {}).get("mangas") or [])

    def _listings(self, mangas: list[dict]) -> list[SourceSeries]:
        return [
            SourceSeries(self.name, str(m["url"]), _title(m), url=_web_url(m))
            for m in mangas if m.get("url") and _title(m)
        ]

    async def search_series(self, query: str) -> list[SourceSeries]:
        found: dict[str, SourceSeries] = {}
        async for found in self._search_pages(query):
            pass
        wanted = release_title_keys(split_listing(query)[0])
        # Stable: the site's own order within exact and other matches.
        return sorted(found.values(), key=lambda s: not release_title_keys(split_listing(s.title)[0]) & wanted)

    async def suggest_series(self, query: str, series) -> list[SourceSeries]:
        found = {}
        if series.year and normalize_title(query) in release_title_keys(series.title):
            found = {s.external_id: s for s in await self.search_series(f"{_bare(query)} {series.year}")}
        for s in await self.search_series(query):
            found.setdefault(s.external_id, s)
        return list(found.values())

    async def find_series(self, titles: list[str], series, *, unattended: bool = False) -> SourceSeries | None:
        """The listing for this run, or None if that's unclear."""
        wanted = release_title_keys(*titles)
        named = [t for t in titles[:4] if normalize_title(t)]
        queries = [f"{_bare(t)} {series.year}" for t in named[:1] if series.year]
        queries += [query for t in named for query in (t, _bare(t))]
        token = background_check.set(unattended or background_check.get())
        try:
            found: dict[str, SourceSeries] = {}
            for query in dict.fromkeys(queries):
                match = None
                async for page in self._search_pages(query):
                    found.update(page)
                    match = self.match_run(list(found.values()), wanted, series)
                    if match and split_listing(match.title)[1] == series.year:
                        return match
                # Relaunches can be a year apart, so with no exact year on any
                # page the neighbouring one needs more evidence.
                if match and (not unattended or await self._evidence(match, series)):
                    return match
            same = [s for s in found.values() if release_title_keys(split_listing(s.title)[0]) & wanted]
            undated = [s for s in same if split_listing(s.title)[1] is None]
            evidence = [(await self._evidence(s, series), s) for s in undated[:3]]
            for kind in ("dates", "creators"):
                if proven := [s for found_kind, s in evidence if found_kind == kind]:
                    # two runs by one creator can both seem to fit
                    return proven[0] if kind == "dates" or len(proven) == 1 else None
        finally:
            background_check.reset(token)
        # One that shares its title with others could be any run, and alone it
        # is still only a guess.
        return undated[0] if not unattended and len(same) == 1 and undated else None

    @staticmethod
    def match_run(candidates: list[SourceSeries], wanted: set[str], series) -> SourceSeries | None:
        """The listing with this title whose year is nearest the run's start."""
        if series.year is None:
            return None
        near = [
            (abs(year - series.year), c)
            for (name, year), c in ((split_listing(c.title), c) for c in candidates)
            if year is not None and abs(year - series.year) <= 1 and release_title_keys(name) & wanted
        ]
        best = min((distance for distance, _ in near), default=None)
        nearest = [c for distance, c in near if distance == best]
        return nearest[0] if len(nearest) == 1 else None

    async def _manga(self, url: str) -> dict:
        nodes = ((await self.server.query(FIND_MANGA, source=self.source_id, url=url))
                 .get("mangas") or {}).get("nodes") or []
        if not nodes:
            raise SuwayomiError(
                f"Suwayomi no longer knows this series; link {self.label} again",
                "has a series Suwayomi no longer knows; link it again",
            )
        return nodes[0]

    async def _entries(self, external_id: str) -> tuple[str, int | None, list[dict]]:
        """A listing's name, year and entries, oldest first."""
        manga = await self._manga(external_id)
        if background_check.get() and _is_recent(manga.get("chaptersLastFetchedAt")):
            data = await self.server.query(STORED_CHAPTERS, manga=manga["id"])
            items = (data.get("chapters") or {}).get("nodes") or []
        else:
            await self._pace()
            data = await self.server.query(FETCH_CHAPTERS, manga=manga["id"])
            items = (data.get("fetchMangaAndChapters") or {}).get("chapters") or []
        name, year = split_listing(_title(manga))
        items = [{**i, "name": entry_label(name, year, _text(i.get("name")))} for i in items if i.get("url")]
        return name, year, sorted(items, key=lambda i: int(i.get("sourceOrder") or 0))

    async def _evidence(self, listing: SourceSeries, series) -> str:
        """What shows that a listing without the run's exact year is that run:
        "dates", as its issues were added when this series' issues came out,
        "creators", as it has this series' issues by one of its creators, or
        "". Sites often add a finished run in one go, so its dates say nothing."""
        name, _, items = await self._entries(listing.external_id)
        entries = []
        for item in items:
            title = release_title(name, item["name"])
            number = parse_issue_number(title[len(name):]) if title.startswith(f"{name} #") else None
            added = _timestamp(item.get("uploadDate"))
            if number is not None:
                entries.append((number, added))
        if _released_together([(number, added) for number, added in entries if added], series):
            return "dates"
        if series.creators and _numbers_fit(entries, series):
            manga = await self._manga(listing.external_id)
            await self._pace()
            data = await self.server.query(FETCH_CREDITS, manga=manga["id"])
            credits = (data.get("fetchMangaAndChapters") or {}).get("manga") or {}
            if shares_creator(series.creators, f"{credits.get('author') or ''} {credits.get('artist') or ''}"):
                return "creators"
        return ""

    async def list_releases(self, external_id: str) -> list[SourceRelease]:
        name, year, items = await self._entries(external_id)
        releases = []
        for item in items:
            title = release_title(name, item["name"])
            numbered = title.startswith(f"{name} #")
            trade = re.match(r" Vol\. (\d+) \(TPB\)", title[len(name):])
            releases.append(SourceRelease(
                source_name=self.name, external_id=_encode_id(external_id, str(item["url"])),
                # The tag tells relaunches apart for the reader. It is not the
                # issue's year, which the site doesn't say.
                title=title + (f" [{year} series]" if year else ""),
                url=_web_url(item),
                issue_number=parse_issue_number(title[len(name):]) if numbered else None,
                volume_number=int(trade[1]) if trade else None,
                # a complete book came out in its listing's year
                year=year if title == name else None,
            ))
        return releases

    async def search_releases(self, query: str) -> list[SourceRelease]:
        """Everything in the listings with exactly this title, across runs."""
        name, year = split_listing(re.sub(r"\s((?:19|20)\d{2})$", r" (\1)", query.strip()))
        listings = []
        for s in await self.search_series(f"{name} {year}" if year else name):
            listed, start = split_listing(s.title)
            # a year can also be part of the title: Blade Runner 2029
            if (normalize_title(listed) == normalize_title(query)
                    or normalize_title(listed) == normalize_title(name) and start in (None, year or start)):
                listings.append(s)
        return [r for s in listings[:4] for r in await self.list_releases(s.external_id)]

    async def resolve_downloads(self, release_external_id: str) -> list[list[str]]:
        raise NotImplementedError("Suwayomi serves pages, not files")

    async def open_pages(self, release_external_id: str) -> IssuePages:
        manga_url, chapter_url = _decode_id(release_external_id)
        manga = await self._manga(manga_url)
        nodes = ((await self.server.query(FIND_CHAPTER, manga=manga["id"], url=chapter_url))
                 .get("chapters") or {}).get("nodes") or []
        if not nodes:
            raise SuwayomiError(f"{self.label} no longer lists this issue")
        chapter = nodes[0]
        await self._pace()
        result = (await self.server.query(FETCH_PAGES, chapter=chapter["id"])).get("fetchChapterPages") or {}
        position = (result.get("chapter") or {}).get("sourceOrder")
        urls = [urljoin(self.server.base + "/", self._page_path(p)) for p in result.get("pages") or []]
        if not urls:
            raise SuwayomiError(f"{self.label} has no pages for this issue")

        async def fetch(url: str) -> bytes:
            # An issue that fails from its first page is almost always one whose
            # images are gone. Waiting long for each would hold up the queue.
            waits = PAGE_RETRY_SECONDS[:1] if url == urls[0] else PAGE_RETRY_SECONDS
            for wait in (*waits, None):
                await self._image_limiter.acquire()
                try:
                    return await self.server.get_image(url)
                except SuwayomiPageError:
                    # The issue's failure, which must not pause the source.
                    if wait is None:
                        raise SuwayomiPageError(
                            f"{self.label} did not deliver page {urls.index(url) + 1} of {len(urls)}") from None
                    await asyncio.sleep(wait)

        async def verify() -> None:
            # Pages are addressed by the entry's position in the list, so a
            # list refresh during the download could serve another issue.
            found = ((await self.server.query(CHAPTER_POSITION, chapter=chapter["id"]))
                     .get("chapters") or {}).get("nodes") or []
            if not found or found[0].get("url") != chapter_url or found[0].get("sourceOrder") != position:
                raise SuwayomiUnavailable("Suwayomi's issue list changed during the download")

        name, year = split_listing(_title(manga))
        return IssuePages(
            title=release_title(name, entry_label(name, year, _text(chapter.get("name")))), series=name,
            web_url=_web_url(chapter), urls=urls, fetch=fetch, verify=verify,
        )

    @staticmethod
    def _page_path(page: str) -> str:
        # Relative to the server root. Keep a reverse proxy's base path.
        if not isinstance(page, str) or not page.startswith("/api/") or "\\" in page:
            raise ValueError("Suwayomi returned an unexpected page address")
        return page.lstrip("/")


# Some sites pad names with characters that take no space, or send only those.
_INVISIBLE_ENDS = re.compile(r"^[\s\u200b-\u200f\u2060\ufeff]+|[\s\u200b-\u200f\u2060\ufeff]+$")


def _text(value) -> str:
    return _INVISIBLE_ENDS.sub("", str(value or ""))


def _title(manga: dict) -> str:
    """A listing's title. XOXO's becomes "Superman (2023) Comic" once Suwayomi
    has loaded the listing's own page."""
    return re.sub(r"(?<=\S)\s+Comic$", "", _text(manga.get("title")))


def _web_url(item: dict) -> str:
    url = str(item.get("realUrl") or "")
    return url if url.startswith(("http://", "https://")) else ""


def _bare(title: str) -> str:
    """Sites differ on a leading "The", and their search takes it literally."""
    return re.sub(r"^the\s+(?=\S)", "", title.strip(), flags=re.I)


def _timestamp(milliseconds) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(milliseconds) / 1000, timezone.utc) if int(milliseconds) > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _is_recent(fetched_at) -> bool:
    try:
        seconds = float(fetched_at)
    except (TypeError, ValueError):
        return False
    return 0 <= time.time() - seconds < BACKGROUND_REFRESH_SECONDS


# Shared by source id: instances are rebuilt whenever settings change.
@lru_cache(maxsize=None)
def _site_limiter(source_id: str) -> RateLimiter:
    return RateLimiter(rate=1, per_seconds=1)


@lru_cache(maxsize=None)
def _slow_limiter(source_id: str) -> RateLimiter:
    # ComicHubFree refuses 20 requests a minute and accepts 15
    return RateLimiter(rate=1, per_seconds=5)


@lru_cache(maxsize=None)
def _image_limiter(source_id: str) -> RateLimiter:
    return RateLimiter(rate=2, per_seconds=1)


# -------------------------------------------------------------- settings

def validate_sources(value: str) -> list[dict]:
    try:
        entries = json.loads(value or "[]")
    except (TypeError, ValueError):
        raise ValueError("Suwayomi sources must be a JSON list") from None
    if not isinstance(entries, list) or len(entries) > MAX_SOURCES:
        raise ValueError(f"Choose at most {MAX_SOURCES} Suwayomi sources")
    ids = set()
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
            raise ValueError("Each Suwayomi source needs an id and a name")
        if not re.fullmatch(r"-?\d{1,20}", item["id"]) or item["id"] == LOCAL_SOURCE_ID or item["id"] in ids:
            raise ValueError("Suwayomi source ids must be unique numbers from the server")
        if not item["name"].strip() or len(item["name"]) > 100:
            raise ValueError("Suwayomi source names must be 1 to 100 characters")
        if not all(isinstance(item.get(key, False), bool) for key in ("enabled", "auto_link")):
            raise ValueError("Suwayomi source switches must be true or false")
        ids.add(item["id"])
    return entries


def validate_settings(values: dict[str, str]) -> None:
    # Sources without an address are fine: they are simply not used until
    # Suwayomi is connected again.
    validate_sources(values.get("suwayomi_sources", "[]"))
    if url := values.get("suwayomi_url", ""):
        validate_url(url)
    if values.get("suwayomi_auth", "none") not in AUTH_MODES:
        raise ValueError("Suwayomi login must be one of " + ", ".join(AUTH_MODES))


def is_suwayomi(name: str) -> bool:
    return name.startswith(PREFIX)


@lru_cache(maxsize=4)
def _client(connection: Connection) -> SuwayomiClient:
    # cached so a ui_login token outlives one settings snapshot
    return SuwayomiClient(connection)


def client_for(values: dict[str, str]) -> SuwayomiClient | None:
    """The saved connection, else the default address from the environment."""
    if values.get("suwayomi_url"):
        return _client(Connection(
            values["suwayomi_url"], values["suwayomi_auth"],
            values["suwayomi_username"], values["suwayomi_password"],
        ))
    if config.suwayomi_url:
        return _client(Connection(config.suwayomi_url, default=True))
    return None


def merge_priority(order: str, values: dict[str, str]) -> str:
    """A source order from the settings form, brought up to date: the form may
    have been opened before Suwayomi sources were added or removed. Drops the
    removed ones and keeps those it doesn't mention at their saved place."""
    known = labels(values)
    names = [name.strip() for name in order.split(",") if name.strip()]
    names = [name for name in names if name in known or not is_suwayomi(name)]
    place = 0
    for name in values.get("source_priority", "").split(","):
        if name in known and name not in names:
            names.insert(place, name)
        if name in names:
            place = names.index(name) + 1
    return ",".join(names)


def labels(values: dict[str, str]) -> dict[str, str]:
    return {PREFIX + e["id"]: e["name"] for e in validate_sources(values.get("suwayomi_sources", "[]"))}


@lru_cache(maxsize=256)
def _source(client: SuwayomiClient, source_id: str, label: str, auto_link: bool) -> SuwayomiSource:
    """One shared object per source, as for the built-in ones: callers compare
    sources from separate lookups."""
    return SuwayomiSource(client, source_id, label, auto_link)


def configured_sources(values: dict[str, str], *, enabled_only: bool = True) -> list[SuwayomiSource]:
    client = client_for(values)
    if client is None:
        return []
    return [
        _source(client, e["id"], e["name"], e.get("auto_link", False))
        for e in validate_sources(values.get("suwayomi_sources", "[]"))
        if e.get("enabled", False) or not enabled_only
    ]
