"""GetComics scraper (getcomics.org).

Search results are WordPress <article> cards; each post page carries
download buttons (div.aio-button-center > a, titled DOWNLOAD NOW / MEGA /
PIXELDRAIN / …). The "DOWNLOAD NOW" main-server link is an encoded
/dls/ URL that 302-redirects to the actual file (comicfiles.ru), which is
the one reliable direct download — mirrors need per-host handling and are
skipped.

All traffic (searches and the file downloads made by the DDL worker using
`client`) honors the optional proxy setting so it can be routed through a
VPN."""

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urldefrag, urljoin

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from .. import USER_AGENT
from ..util import (
    RateLimiter,
    collected_volume_span,
    has_issue_marker,
    normalize_title,
    parse_issue_number,
    parse_issue_range,
    parse_volume_number,
    parse_year,
    rl_request,
    strip_issue_suffix,
)
from .base import DDLSource, SourceRelease, SourceSeries

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://getcomics.org"

# be a polite scraper: one page fetch per 2s
_limiter = RateLimiter(rate=1, per_seconds=2)

SEARCH_PAGES = 2  # result pages fetched per series query (20 posts/page)

SIZE_RE = re.compile(r"Size\s*:\s*([\d.,]+\s*[KMGT]?B)", re.I)
# The card excerpt's "Language : English | Year : 2016 | Size : 41 MB".
CARD_YEAR_RE = re.compile(r"\bYear\s*:\s*((?:19|20)\d{2})\b(?!\s*[-–—/]\s*\d)", re.I)
YEAR_SPAN_RE = re.compile(r"(?:19|20)\d{2}\s*[-–—/]\s*\d{2,4}\b")


@dataclass
class DownloadButton:
    label: str
    url: str


# Labels of the primary file host: newer posts say DOWNLOAD NOW, older
# list-style posts say Main Server. Both are /dls/ links that redirect.
MAIN_SERVER_LABELS = {"DOWNLOAD NOW", "MAIN SERVER"}
BUNDLE_LINK_LABELS = {"LINK 1", "LINK 2", "PIXELDRAIN", "MEDIAFIRE"} | MAIN_SERVER_LABELS


def _leading_text(item: Tag) -> str:
    """A list row's text before its first line break or link:
    "Avengers – Time Runs Out Vol. 1 (2015) (210 MB) :" in
    <li>Avengers … (210 MB)<strong> :</strong><br/><strong><a>Main Server</a> …"""
    parts: list[str] = []
    for node in item.children:
        if isinstance(node, NavigableString):
            parts.append(str(node))
        elif isinstance(node, Tag):
            if node.name in {"br", "a", "ul", "ol"} or node.find("a"):
                break
            parts.append(node.get_text(" "))
    return re.sub(r"\s+", " ", "".join(parts)).strip().rstrip(" :")


@dataclass
class CollectionBundle:
    title: str
    key: str
    buttons: list[DownloadButton]


def parse_collection_bundles(html: str) -> list[CollectionBundle]:
    """Older collection posts put independent bundles in list items.

    Never combine these links: different rows are different books, and
    Link 1/Link 2 within a row are alternative mirrors, not file parts.
    """
    soup = BeautifulSoup(html, "lxml")
    content = soup.select_one(".post-contents, .entry-content, .post-content") or soup
    bundles = []
    for item in content.find_all("li"):
        if item.find("li"):
            continue
        heading = item.find(["strong", "b"])
        title = ""
        if heading is not None and not heading.find("a"):
            title = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).rstrip(" :")
        if not title:
            # older posts: the book's name is plain text ahead of the links
            title = _leading_text(item)
        buttons = [
            DownloadButton(a.get_text(" ", strip=True).upper(), a["href"])
            for a in item.find_all("a", href=True)
            if a.get_text(" ", strip=True).upper() in BUNDLE_LINK_LABELS
        ]
        if title and buttons:
            key = hashlib.sha256(title.encode()).hexdigest()[:20]
            bundles.append(CollectionBundle(title, key, buttons))
    return bundles


def bundle_release(bundle: CollectionBundle, parent: SourceRelease) -> SourceRelease:
    title = bundle.title
    # Sources sometimes explicitly label the original series as Year One.
    # Keep that label visible without confusing it with a separate series.
    base = strip_issue_suffix(parent.title)
    name = strip_issue_suffix(title)
    if normalize_title(name) in {
        normalize_title(base) + " year one", normalize_title(base) + " year 1",
    }:
        title = re.sub(
            r"\s*[-–—]?\s*Year\s+(One|1)\s*(?=#)", r" (Year \1) ", title, flags=re.I,
        )
    span = parse_issue_range(title)
    volume = parse_volume_number(title)
    number = parse_issue_number(title) if has_issue_marker(title) else None
    size = re.search(r"\(([\d.,]+\s*[KMGT]B)\)", title, re.I)
    year = re.search(r"\(((?:19|20)\d{2})(?:\s*[-–—]\s*\d{4})?\)", title)
    return SourceRelease(
        source_name="getcomics", external_id=f"{parent.url}#pullarr-bundle={bundle.key}",
        url=parent.url, title=title, issue_number=span[0] if span else number,
        issue_end=span[1] if span else None, volume_number=volume,
        year=int(year[1]) if year else None, size_text=size[1] if size else "",
        posted_at=parent.posted_at,
    )


def parse_search_page(html: str, base_url: str) -> list[SourceRelease]:
    """Parse the post cards on a search results page."""
    soup = BeautifulSoup(html, "lxml")
    releases: list[SourceRelease] = []
    for article in soup.find_all("article"):
        title_el = article.select_one(".post-title a")
        if title_el is None:
            continue
        url = urljoin(base_url, title_el.get("href", ""))
        title = title_el.get_text(strip=True)
        if not title or not url:
            continue
        # the excerpt's "Size :" marker sits in invalidly-nested <p> tags that
        # parsers relocate, so read it from the whole card's text
        card_text = article.get_text(" ", strip=True)
        m = SIZE_RE.search(card_text)
        size_text = m.group(1).strip() if m else ""
        year = parse_year(title)
        if year is None and not YEAR_SPAN_RE.search(title):
            # Older posts leave the year out of the title ("New Avengers #10"
            # is the 2016 series); without it the year guard cannot tell
            # same-titled runs apart. Titles with a span ("(2013-2015)") keep
            # no single year rather than a misleading one.
            card_year = CARD_YEAR_RE.search(card_text)
            year = int(card_year[1]) if card_year else None
        posted_at = None
        time_el = article.find("time")
        if time_el is not None and time_el.get("datetime"):
            try:
                posted_at = datetime.fromisoformat(time_el["datetime"]).replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                pass
        issue = parse_issue_number(title)
        volume = parse_volume_number(title)
        issue_range = parse_issue_range(title)
        issue_end = None
        if issue_range is not None:
            # a multi-issue bundle ("#1-3"): first..last, covers the whole span
            issue, issue_end = issue_range
        elif volume is not None and not has_issue_marker(title):
            # a bare volume title ("Batman Vol. 3 – … (TPB)") has no issue
            # marker, so a trailing number would be the volume, not an issue
            issue = None
        releases.append(SourceRelease(
            source_name="getcomics",
            external_id=url,
            title=title,
            url=url,
            issue_number=issue,
            issue_end=issue_end,
            volume_number=volume,
            year=year,
            size_text=size_text,
            posted_at=posted_at,
        ))
    return releases


def parse_download_buttons(html: str) -> list[DownloadButton]:
    """All download buttons on a post page, in page order."""
    soup = BeautifulSoup(html, "lxml")
    buttons: list[DownloadButton] = []
    for div in soup.select("div.aio-button-center"):
        a = div.find("a", href=True)
        if a is None:
            continue
        label = (a.get("title") or a.get_text(strip=True) or "").strip()
        buttons.append(DownloadButton(label=label, url=a["href"]))
    return buttons


def main_server_links(buttons: list[DownloadButton]) -> list[str]:
    """The main-server ("DOWNLOAD NOW") links — resolve to a direct file via a
    plain redirect. Multi-part packs have several (all parts of one release)."""
    return [b.url for b in buttons if b.label.upper() in MAIN_SERVER_LABELS]


def mirror_link(buttons: list[DownloadButton], label: str) -> str | None:
    for b in buttons:
        if b.label.upper() == label.upper():
            return b.url
    return None


PIXELDRAIN_ID_RE = re.compile(r"pixeldrain\.com/(?:u|l)/([A-Za-z0-9]+)")
MEDIAFIRE_DIRECT_RE = re.compile(r"https://download[^\"'\\s]+\.mediafire\.com/[^\"'\\s<]+", re.I)


def pixeldrain_api_url(page_url: str) -> str | None:
    """Direct-download API URL for a pixeldrain file/list page."""
    m = PIXELDRAIN_ID_RE.search(page_url)
    if not m:
        return None
    kind = "/list/" if "/l/" in page_url else "/file/"
    suffix = "/zip?download" if kind == "/list/" else "?download"
    return f"https://pixeldrain.com/api{kind}{m.group(1)}{suffix}"


class GetComicsSource(DDLSource):
    name = "getcomics"

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or self._make_client(None)
        self._base_url = DEFAULT_BASE_URL
        self._proxy: str | None = None
        self._service_preference = ["main", "pixeldrain", "mediafire"]
        self._external_client = client is not None

    @staticmethod
    def _make_client(proxy: str | None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=60,
            follow_redirects=True,
            proxy=proxy or None,
        )

    async def configure(self, base_url: str, proxy: str, service_preference: str = "") -> None:
        self._base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        proxy = proxy.strip() or None
        if not self._external_client and proxy != self._proxy:
            old_client = self._client
            self._proxy = proxy
            self._client = self._make_client(proxy)
            await old_client.aclose()
        requested = [v.strip().lower() for v in service_preference.split(",") if v.strip()]
        if requested:
            self._service_preference = list(dict.fromkeys(requested))

    @property
    def client(self) -> httpx.AsyncClient:
        """Shared client (proxy-aware) — the DDL worker downloads files
        through this so file transfers follow the same VPN route."""
        return self._client

    @property
    def limiter(self) -> RateLimiter:
        return _limiter

    async def _search_pages(self, query: str, pages: int) -> list[SourceRelease]:
        releases: list[SourceRelease] = []
        seen: set[str] = set()
        for page in range(1, pages + 1):
            url = self._base_url if page == 1 else f"{self._base_url}/page/{page}"
            resp = await rl_request(
                self._client, "GET", url, limiter=_limiter, params={"s": query}
            )
            if resp.status_code == 404:  # past the last page
                break
            resp.raise_for_status()
            page_releases = parse_search_page(resp.text, self._base_url)
            new = [r for r in page_releases if r.url not in seen]
            seen.update(r.url for r in new)
            releases.extend(new)
            if len(page_releases) < 10:  # short page → last page
                break
        return releases

    async def search_series(self, query: str) -> list[SourceSeries]:
        """Distinct series names appearing in post titles for this query —
        picking one sets the search term used for all future release lookups."""
        releases = await self._search_pages(query, pages=1)
        results: list[SourceSeries] = []
        seen: set[str] = set()
        for r in releases:
            series_name = strip_issue_suffix(r.title)
            key = normalize_title(series_name)
            if not key or key in seen:
                continue
            seen.add(key)
            results.append(SourceSeries(
                source_name=self.name,
                external_id=series_name,
                title=series_name,
                url=r.url,
            ))
        return results

    async def list_releases(self, external_id: str) -> list[SourceRelease]:
        """Releases whose parsed series name matches the linked search term."""
        wanted = normalize_title(external_id)
        releases = await self._search_pages(external_id, pages=SEARCH_PAGES)
        candidates = [
            r for r in releases
            if self._belongs_to_series(r, wanted)
        ]
        expanded = await self._expand_collections(candidates)
        return [r for r in expanded if self._belongs_to_series(r, wanted)]

    async def _expand_collections(self, releases: list[SourceRelease]) -> list[SourceRelease]:
        expanded = []
        for release in releases:
            span = collected_volume_span(release.title)
            # Collections and multi-volume trade posts ("Vol. 1 – 4") list
            # each book separately; expand them so each is grabbed on its own.
            if release.issue_number is None and (
                "collection" in release.title.lower() or (span is not None and span[0] < span[1])
            ):
                resp = await rl_request(self._client, "GET", release.url, limiter=_limiter)
                resp.raise_for_status()
                bundles = parse_collection_bundles(resp.text)
                if bundles:
                    expanded.extend(bundle_release(bundle, release) for bundle in bundles)
                    continue
            expanded.append(release)
        return expanded

    @staticmethod
    def _belongs_to_series(release: SourceRelease, wanted: str) -> bool:
        parsed = normalize_title(strip_issue_suffix(release.title))
        if parsed == wanted:
            return True
        if release.issue_number is not None:
            return False
        # Collected editions normally retain the base title and append a
        # volume/format/subtitle. Keep the prefix boundary strict so similarly
        # named series do not bleed into one another.
        return any(
            parsed == f"{wanted} {marker}" or parsed.startswith(f"{wanted} {marker} ")
            for marker in ("vol", "volume", "tpb", "hc", "hardcover", "omnibus")
        )

    async def search_releases(self, query: str) -> list[SourceRelease]:
        return await self._expand_collections(await self._search_pages(query, pages=1))

    async def resolve_downloads(self, release_external_id: str) -> list[list[str]]:
        post_url, fragment = urldefrag(release_external_id)
        resp = await rl_request(
            self._client, "GET", post_url, limiter=_limiter
        )
        resp.raise_for_status()
        bundles = parse_collection_bundles(resp.text)
        legacy_main = []
        if fragment.startswith("pullarr-bundle="):
            matches = [b for b in bundles if b.key == fragment.removeprefix("pullarr-bundle=")]
            if len(matches) != 1:
                raise RuntimeError(
                    "post has no usable download link for the selected bundle; search releases again"
                )
            buttons = matches[0].buttons
            legacy_main = [[b.url] for b in buttons if b.label in {"LINK 1", "LINK 2"}]
        elif bundles:
            raise RuntimeError(
                "post has no usable download link for the whole collection; "
                "search releases again and select a bundle"
            )
        else:
            buttons = parse_download_buttons(resp.text)
        by_service: dict[str, list[str]] = {}

        # primary: the main server (may be multi-part)
        main = main_server_links(buttons)
        if main:
            by_service["main"] = main

        # fallback: the Pixeldrain mirror — a clean direct download when the
        # main server is blocked/down (older files often 403 on comicfiles).
        # Its getcomics /dls/ link 302s to a pixeldrain page we turn into the
        # download API URL.
        px_dls = mirror_link(buttons, "PIXELDRAIN")
        if px_dls:
            api_url = await self._resolve_pixeldrain(px_dls)
            if api_url:
                by_service["pixeldrain"] = [api_url]

        mediafire_dls = mirror_link(buttons, "MEDIAFIRE")
        if mediafire_dls:
            direct = await self._resolve_mediafire(mediafire_dls)
            if direct:
                by_service["mediafire"] = [direct]

        options = []
        for name in self._service_preference:
            if name == "main":
                options.extend(legacy_main)
            if name in by_service:
                options.append(by_service[name])
        for links in legacy_main:
            if links not in options:
                options.append(links)
        for name, links in by_service.items():
            if links not in options:
                options.append(links)

        if not options:
            raise RuntimeError("post has no usable download link")
        return options

    async def _resolve_pixeldrain(self, dls_url: str) -> str | None:
        try:
            resp = await self._client.get(dls_url, follow_redirects=False)
            location = resp.headers.get("location", "")
            return pixeldrain_api_url(location)
        except httpx.HTTPError as exc:
            log.warning("pixeldrain resolve failed: %s", exc)
            return None

    async def _resolve_mediafire(self, dls_url: str) -> str | None:
        try:
            resp = await self._client.get(dls_url)
            resp.raise_for_status()
            final = str(resp.url)
            host = (resp.url.host or "").lower()
            if "download" in host and "mediafire.com" in host:
                return final
            soup = BeautifulSoup(resp.text, "lxml")
            button = soup.select_one("a#downloadButton[href], a.input.popsok[href]")
            if button and button.get("href"):
                return urljoin(final, button["href"])
            match = MEDIAFIRE_DIRECT_RE.search(resp.text.replace("\\/", "/"))
            return match.group(0) if match else None
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("mediafire resolve failed: %s", exc)
            return None


source = GetComicsSource()
