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

import json
import re
import time
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

import httpx

from .. import USER_AGENT
from ..util import RateLimiter, normalize_title, parse_issue_number, release_title_keys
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
GRAPHQL_TIMEOUT = 60.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# Sites list search results alphabetically, so a common title such as Batman
# can start several pages in.
SEARCH_PAGES = 5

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
FIND_MANGA = """query ($source: LongString!, $url: String!) {
  mangas(condition: { sourceId: $source, url: $url }) { nodes { id title chaptersLastFetchedAt } }
}"""
_CHAPTER_FIELDS = "id url realUrl name sourceOrder"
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


_HTTP_STATUS = re.compile(r"\bHTTP(?: error)?\s*:?\s*(\d{3})\b", re.I)
_TIMEOUT = re.compile(r"time[d ]*\s*out|timeout|unable to resolve host|failed to connect|connection reset", re.I)


def _extension_error(message: str) -> SuwayomiError:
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
                timeout=GRAPHQL_TIMEOUT, trust_env=False, follow_redirects=False,
                headers={"User-Agent": USER_AGENT}, auth=self._basic(),
            ) as client:
                response = await client.post(
                    f"{self.base}/api/graphql", json={"query": query, "variables": variables},
                    headers=headers,
                )
        except httpx.TimeoutException:
            raise SuwayomiUnavailable("Suwayomi timed out", "timed out in Suwayomi") from None
        except httpx.HTTPError:
            raise SuwayomiUnavailable("Cannot reach Suwayomi",
                                      "is unavailable: Suwayomi could not be reached") from None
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
            raise _extension_error(message)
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
            raise SuwayomiUnavailable(f"Suwayomi could not load a page (HTTP {response.status_code})")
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
_WHOLE_BOOK = {"full", "one shot", "oneshot", "one-shot"}


def split_listing(title: str) -> tuple[str, int | None]:
    """A listing's name and the year its run started: "Batman (2016-)"."""
    match = _LISTING_YEAR.search(title)
    return (title[:match.start()].strip(), int(match[1])) if match else (title.strip(), None)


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
        # Off until the user trusts the site's matches; manual links always work.
        self.auto_link = auto_link
        self.server = client
        self._limiter = _site_limiter(source_id)
        self._image_limiter = _image_limiter(source_id)

    @property
    def label(self) -> str:
        return self._label

    def link_titles(self, link) -> list[str]:
        return [split_listing(link.external_title)[0]]

    async def search_series(self, query: str) -> list[SourceSeries]:
        found: dict[str, SourceSeries] = {}
        for page in range(1, SEARCH_PAGES + 1):
            await self._limiter.acquire()
            result = (await self.server.query(
                SEARCH, source=self.source_id, query=query, page=page)).get("fetchSourceManga") or {}
            before = len(found)
            for m in result.get("mangas") or []:
                title = str(m.get("title") or "").strip()
                if m.get("url") and title:
                    found.setdefault(str(m["url"]), SourceSeries(
                        self.name, str(m["url"]), title, url=_web_url(m), alt_titles=[]))
            if not result.get("hasNextPage") or len(found) == before:
                break
        wanted = release_title_keys(split_listing(query)[0])
        # Stable: the site's own order within exact and other matches.
        return sorted(found.values(), key=lambda s: not release_title_keys(split_listing(s.title)[0]) & wanted)

    def match_series(
        self, candidates: list[SourceSeries], wanted: set[str], series, *, unattended: bool = False,
    ) -> SourceSeries | None:
        """The listing for this run of the title, or None if that's unclear."""
        listings = [(split_listing(c.title), c) for c in candidates]
        same = [(year, c) for (name, year), c in listings if release_title_keys(name) & wanted]
        if series.year is not None:
            near = [(abs(year - series.year), c) for year, c in same
                    if year is not None and abs(year - series.year) <= 1]
            best = min((distance for distance, _ in near), default=None)
            nearest = [c for distance, c in near if distance == best]
            if nearest:
                return nearest[0] if len(nearest) == 1 else None
        # Sites leave the year out of some listings. One that shares its title
        # with others could be any run, and alone it is still only a guess.
        if not unattended and len(same) == 1 and same[0][0] is None:
            return same[0][1]
        return None

    async def _manga(self, url: str) -> dict:
        nodes = ((await self.server.query(FIND_MANGA, source=self.source_id, url=url))
                 .get("mangas") or {}).get("nodes") or []
        if not nodes:
            raise SuwayomiError(
                f"Suwayomi no longer knows this series; link {self.label} again",
                "has a series Suwayomi no longer knows; link it again",
            )
        return nodes[0]

    async def list_releases(self, external_id: str) -> list[SourceRelease]:
        manga = await self._manga(external_id)
        if background_check.get() and _is_recent(manga.get("chaptersLastFetchedAt")):
            data = await self.server.query(STORED_CHAPTERS, manga=manga["id"])
            items = (data.get("chapters") or {}).get("nodes") or []
        else:
            await self._limiter.acquire()
            data = await self.server.query(FETCH_CHAPTERS, manga=manga["id"])
            items = (data.get("fetchMangaAndChapters") or {}).get("chapters") or []
        name, year = split_listing(str(manga.get("title") or ""))
        releases = []
        for item in sorted(items, key=lambda i: int(i.get("sourceOrder") or 0)):
            if not item.get("url"):
                continue
            title = release_title(name, str(item.get("name") or ""))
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
        wanted = normalize_title(split_listing(query)[0])
        listings = [s for s in await self.search_series(query)
                    if normalize_title(split_listing(s.title)[0]) == wanted]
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
        await self._limiter.acquire()
        result = (await self.server.query(FETCH_PAGES, chapter=chapter["id"])).get("fetchChapterPages") or {}
        position = (result.get("chapter") or {}).get("sourceOrder")
        urls = [urljoin(self.server.base + "/", self._page_path(p)) for p in result.get("pages") or []]
        if not urls:
            raise SuwayomiError(f"{self.label} has no pages for this issue")

        async def fetch(url: str) -> bytes:
            await self._image_limiter.acquire()
            return await self.server.get_image(url)

        async def verify() -> None:
            # Pages are addressed by the entry's position in the list, so a
            # list refresh during the download could serve another issue.
            found = ((await self.server.query(CHAPTER_POSITION, chapter=chapter["id"]))
                     .get("chapters") or {}).get("nodes") or []
            if not found or found[0].get("url") != chapter_url or found[0].get("sourceOrder") != position:
                raise SuwayomiUnavailable("Suwayomi's issue list changed during the download")

        name, _ = split_listing(str(manga.get("title") or ""))
        return IssuePages(
            title=release_title(name, str(chapter.get("name") or "")), series=name,
            web_url=_web_url(chapter), urls=urls, fetch=fetch, verify=verify,
        )

    @staticmethod
    def _page_path(page: str) -> str:
        # Relative to the server root. Keep a reverse proxy's base path.
        if not isinstance(page, str) or not page.startswith("/api/") or "\\" in page:
            raise ValueError("Suwayomi returned an unexpected page address")
        return page.lstrip("/")


def _web_url(item: dict) -> str:
    url = str(item.get("realUrl") or "")
    return url if url.startswith(("http://", "https://")) else ""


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
def _image_limiter(source_id: str) -> RateLimiter:
    return RateLimiter(rate=5, per_seconds=1)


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
    entries = validate_sources(values.get("suwayomi_sources", "[]"))
    url = values.get("suwayomi_url", "")
    if url:
        validate_url(url)
    elif any(item.get("enabled") for item in entries):
        raise ValueError("Enter the Suwayomi URL before enabling its sources")
    if values.get("suwayomi_auth", "none") not in AUTH_MODES:
        raise ValueError("Suwayomi login must be one of " + ", ".join(AUTH_MODES))


def is_suwayomi(name: str) -> bool:
    return name.startswith(PREFIX)


@lru_cache(maxsize=4)
def _client(connection: Connection) -> SuwayomiClient:
    # cached so a ui_login token outlives one settings snapshot
    return SuwayomiClient(connection)


def client_for(values: dict[str, str]) -> SuwayomiClient:
    return _client(Connection(
        values["suwayomi_url"], values["suwayomi_auth"],
        values["suwayomi_username"], values["suwayomi_password"],
    ))


def labels(values: dict[str, str]) -> dict[str, str]:
    return {PREFIX + e["id"]: e["name"] for e in validate_sources(values.get("suwayomi_sources", "[]"))}


@lru_cache(maxsize=256)
def _source(client: SuwayomiClient, source_id: str, label: str, auto_link: bool) -> SuwayomiSource:
    """One shared object per source, as for the built-in ones: callers compare
    sources from separate lookups."""
    return SuwayomiSource(client, source_id, label, auto_link)


def configured_sources(values: dict[str, str], *, enabled_only: bool = True) -> list[SuwayomiSource]:
    if not values.get("suwayomi_url"):
        return []
    client = client_for(values)
    return [
        _source(client, e["id"], e["name"], e.get("auto_link", False))
        for e in validate_sources(values.get("suwayomi_sources", "[]"))
        if e.get("enabled", False) or not enabled_only
    ]
