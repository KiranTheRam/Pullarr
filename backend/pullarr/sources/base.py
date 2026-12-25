from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime

from ..util import normalize_title, release_title_keys

# True in scheduled passes, where a source that is costly to ask may answer from
# a recent copy. Anything the user starts gets a live answer.
background_check: ContextVar[bool] = ContextVar("background_check", default=False)


@dataclass
class SourceSeries:
    """A series identity on a source. For DDL sites without series pages the
    external_id is the search term whose posts belong to the series."""

    source_name: str
    external_id: str
    title: str
    url: str = ""
    alt_titles: list[str] = field(default_factory=list)


@dataclass
class SourceRelease:
    """One downloadable release (post) on a DDL source: a single issue, a
    TPB/collected volume, or a multi-issue pack."""

    source_name: str
    external_id: str  # what resolve_downloads needs (the post URL)
    title: str
    url: str = ""
    issue_number: float | None = None  # parsed from the title, if single-issue
    # for a multi-issue bundle ("#1-3"), issue_number is the first and
    # issue_end the last; the release covers every issue in [start, end]
    issue_end: float | None = None
    volume_number: int | None = None  # parsed TPB/volume marker
    year: int | None = None
    size_text: str = ""  # human-readable ("125 MB")
    posted_at: datetime | None = None
    year_span: tuple[int, int] | None = None


@dataclass
class TorrentRelease:
    source_name: str
    title: str
    magnet: str  # magnet URI or HTTP(S) torrent-file URL
    url: str = ""
    size_bytes: int = 0
    seeders: int = 0
    leechers: int = 0


@dataclass
class IssuePages:
    """One issue served as page images instead of an archive."""

    title: str  # as a release title; names the packed file
    series: str
    web_url: str
    urls: list[str]
    fetch: Callable[[str], Awaitable[bytes]]
    verify: Callable[[], Awaitable[None]]  # raises if the pages can't be trusted


class DDLSource(ABC):
    """A site we can search for releases and resolve into direct-download
    file URLs. Files arrive as ready-made CBR/CBZ archives (or packs of
    them), so downloads go through the shared archive importer."""

    name: str
    # A link names one listing holding the whole run, not a search term, so
    # list_releases is complete and searching issue by issue adds nothing.
    complete_listing: bool = False
    # Whether a refresh may link series here by title without being asked.
    auto_link: bool = True

    @property
    def label(self) -> str:
        """Name for messages shown to the user."""
        return self.name

    def link_titles(self, link) -> list[str]:
        """Titles this link's releases may carry besides the series' own."""
        return [link.external_id]

    async def find_series(self, titles: list[str], series, *, unattended: bool = False) -> SourceSeries | None:
        """The entry for this series, searched by each of its titles.
        ``unattended`` means nobody will look at the choice before issues are
        downloaded from it."""
        wanted = release_title_keys(*titles)
        for title in titles[:4]:
            if normalize_title(title):
                for found in await self.search_series(title):
                    if wanted & release_title_keys(found.title, *found.alt_titles):
                        return found
        return None

    async def suggest_series(self, query: str, series) -> list[SourceSeries]:
        """Entries to offer when the user looks for this series by hand."""
        return await self.search_series(query)

    async def open_pages(self, release_external_id: str) -> IssuePages | None:
        """The release as page images, or None when it is a file to download."""
        return None

    @abstractmethod
    async def search_series(self, query: str) -> list[SourceSeries]: ...

    @abstractmethod
    async def list_releases(self, external_id: str) -> list[SourceRelease]:
        """Releases whose titles match the series search term."""

    @abstractmethod
    async def search_releases(self, query: str) -> list[SourceRelease]:
        """Free-form release search (interactive search / issue fallback)."""

    @abstractmethod
    async def resolve_downloads(self, release_external_id: str) -> list[list[str]]:
        """Ordered download options for a release, best mirror first. Each
        option is a list of file-part URLs that together make up the release
        (usually one file). The worker tries options in order until one fully
        downloads, so a blocked/dead primary mirror falls back to the next."""


class TorrentIndexer(ABC):
    name: str

    @abstractmethod
    async def search(self, query: str) -> list[TorrentRelease]: ...
