import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .filename import normalize_issue_label, parse_filename

log = logging.getLogger(__name__)


def error_chain(exc: BaseException):
    """Follow wrapped failures without looping on malformed exception chains."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)


def is_transient_error(exc: BaseException) -> bool:
    """Network interruptions and retryable HTTP responses, including wrappers.

    Parser, authentication and filesystem errors need repair rather than an
    automatic source retry. Do not infer network failure from arbitrary text.
    """
    for cause in error_chain(exc):
        if isinstance(cause, (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
            return False
        if isinstance(cause, (httpx.TransportError, ConnectionError, TimeoutError)):
            return True
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            return status in {408, 425, 429} or 500 <= status < 600
    return False


def failure_reason(exc: BaseException) -> str:
    """Why a source failed, without its message: that can hold signed URLs."""
    return getattr(exc, "public_reason", "") or type(exc).__name__


class RateLimiter:
    """Simple async token-bucket limiter shared per source."""

    def __init__(self, rate: float, per_seconds: float = 1.0) -> None:
        self._interval = per_seconds / rate
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = self._next_at - now
            self._next_at = max(now, self._next_at) + self._interval
        if wait > 0:
            await asyncio.sleep(wait)


# ---- rate-limited HTTP with reactive back-off ----

# statuses that mean "you're going too fast / try again shortly"
_RETRY_STATUS = {429, 503}


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """Seconds to wait per the server, from Retry-After or X-RateLimit-Reset."""
    ra = resp.headers.get("Retry-After")
    if ra:
        try:
            return max(0.0, float(ra))  # delta-seconds form
        except ValueError:
            try:  # HTTP-date form
                when = parsedate_to_datetime(ra)
                return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError):
                pass
    reset = resp.headers.get("X-RateLimit-Reset")
    if reset:
        try:
            return max(0.0, float(reset) - datetime.now(timezone.utc).timestamp())
        except ValueError:
            pass
    return None


async def rl_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    limiter: RateLimiter | None = None,
    retries: int = 4,
    max_wait: float = 60.0,
    **kwargs,
) -> httpx.Response:
    """HTTP request with proactive rate limiting plus reactive back-off.

    The limiter (if given) paces requests up front; on a 429/503 response the
    call waits (honoring Retry-After) and retries, and transient network
    errors are retried with exponential back-off. Returns the final response
    (the caller still checks its status)."""
    resp: httpx.Response | None = None
    for attempt in range(retries + 1):
        if limiter is not None:
            await limiter.acquire()
        try:
            resp = await client.request(method, url, **kwargs)
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if attempt >= retries:
                raise
            wait = min(2.0 ** attempt, max_wait)
            log.warning("%s %s network error (%s); retrying in %.0fs",
                        method, url, exc.__class__.__name__, wait)
            await asyncio.sleep(wait)
            continue
        if resp.status_code in _RETRY_STATUS and attempt < retries:
            wait = _retry_after_seconds(resp)
            if wait is None:
                wait = min(2.0 ** attempt, max_wait)
            wait = min(wait, max_wait)
            log.warning("%s %s -> %d; backing off %.0fs (attempt %d/%d)",
                        method, url, resp.status_code, wait, attempt + 1, retries)
            await asyncio.sleep(wait)
            continue
        return resp
    return resp  # type: ignore[return-value]


def raise_for_status_redacted(resp: httpx.Response, service: str) -> None:
    """raise_for_status without the request URL in the message: ComicVine,
    Torznab and indexer download URLs carry API keys in their query strings,
    and these exceptions end up in logs, job details, and API errors."""
    if not resp.is_success:
        raise httpx.HTTPStatusError(
            f"{service} returned HTTP {resp.status_code}",
            request=resp.request, response=resp,
        )


ILLEGAL_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# Leave room for issue labels, archive extensions and atomic-write suffixes.
NAME_MAX_BYTES = 255
TITLE_MAX_BYTES = 200
WINDOWS_RESERVED_NAME = re.compile(
    r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?= *\.|$)", re.I
)
_DIGEST_BYTES = 18  # ~ + 64-bit hexadecimal digest + ~


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Cut on a Unicode character boundary, measured in filesystem bytes."""
    return text.encode("utf-8")[:max(0, max_bytes)].decode("utf-8", errors="ignore")


def shorten_utf8(text: str, max_bytes: int) -> str:
    """Keep shortened names distinct and stable, including shared long prefixes.

    Delimit both ends of the digest so the scanner cannot read a numeric
    digest as a trailing issue number or join it onto an issue/volume marker.
    """
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    tag = "~" + hashlib.blake2s(text.encode("utf-8"), digest_size=8).hexdigest() + "~"
    if max_bytes < _DIGEST_BYTES:
        return truncate_utf8(text, max_bytes).rstrip(" .")
    return truncate_utf8(text, max_bytes - _DIGEST_BYTES).rstrip(" .") + tag


def sanitize_filename(name: str, max_bytes: int = TITLE_MAX_BYTES) -> str:
    cleaned = re.sub(r"\s+", " ", ILLEGAL_PATH_CHARS.sub("", name)).strip(" .")
    cleaned = WINDOWS_RESERVED_NAME.sub(r"\1_", cleaned)
    return shorten_utf8(cleaned or "Unknown", max_bytes)


# Comic issue markers: "#12", "# 12.5", "No. 12", "Issue 12". The "#" form is
# the canonical one on GetComics and in scene release names; the word forms
# use a lookbehind (no preceding letter) so they also match after "_"/"["
ISSUE_PREFIX_PATTERN = re.compile(
    r"(?:#[ ]?|(?<![a-z])(?:no|issue)[ ._]{0,2})(\d+(?:\.\d+)?)", re.I
)
TRAILING_NUMBER_PATTERN = re.compile(r"\b(\d+(?:\.\d+)?)\s*$")
BRACKET_GROUPS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
# "v2"/"Vol. 3"/"Volume 04" — for comics this marks a TPB/collected volume
# when no issue marker sits next to it; in "Batman v2 #12" it's the series
# iteration and the file is still issue 12
VOLUME_PATTERN = re.compile(r"(?<![a-z0-9])v(?:ol(?:ume)?)?[ ._]{0,2}(\d+)", re.I)
YEAR_PATTERN = re.compile(r"\(((?:19|20)\d{2})\)")


# a hyphen-separated pair of issue-like numbers: "#1-3", "#1 – 3", "#1-#3",
# "001-003", "1 - 12". Applied after bracket groups are stripped so a "(2019)"
# year can't be read as a range.
ISSUE_RANGE_PATTERN = re.compile(r"#?\s*0*(\d{1,4})\s*[-–—]\s*#?\s*0*(\d{1,4})(?!\d)")
_MAX_RANGE_SPAN = 60  # sanity cap so garbage can't claim a huge span


def has_issue_marker(text: str) -> bool:
    return parse_filename(text).explicit_issue


def parse_issue_range(text: str) -> tuple[float, float] | None:
    coverage = parse_filename(text)
    if not coverage.ambiguous and coverage.issue and coverage.issue[0] != coverage.issue[1]:
        return coverage.issue
    return None


def parse_issue_number(text: str) -> float | None:
    return parse_filename(text).issue_number


# Same marker forms as ISSUE_PREFIX_PATTERN but keeping a variant suffix
# ("#78.BEY", "#16.HU") that the numeric pattern stops before.
ISSUE_LABEL_PATTERN = re.compile(
    r"(?:#[ ]?|(?<![a-z])(?:no|issue)[ ._]{0,2})(\d+(?:\.[a-z0-9]+|[a-z]+)?)", re.I
)
_PLAIN_LABEL = re.compile(r"\d+(?:\.\d+)?$")


def parse_issue_label(text: str) -> str | None:
    """The full issue token after an explicit marker, lowercased and keeping
    variant suffixes: "#78.BEY" → "78.bey" (parse_issue_number reads 78)."""
    m = ISSUE_LABEL_PATTERN.search(text)
    return m.group(1).lower() if m else None


_EDITION = (
    r"annual|special|one ?shot|preview|free comic book day|fcbd|halloween comicfest"
    r"|giant size|king size|director(?:s| s)? cut|facsimile|sketchbook|ashcan"
    r"|tpb|hc|hardcover|trade paperback|omnibus|compendium|gn|graphic novel"
)
_EDITION_WORD = re.compile(rf"\b({_EDITION})s?\b")
_EDITION_TAG = re.compile(rf"(?:{_EDITION})s?(?: (?:edition|issue|book))?(?: \d+)?")
_ISSUE_SPAN_TAIL = re.compile(r"\s*[-–—]\s*#?\s*\d+(?:\.\d+)?\b")
_ISSUE_TITLE_SEPARATOR = re.compile(r"[\s_.]*[-–—:]")
COLLECTED_EDITION = "collected"
_EDITION_ALIASES = dict.fromkeys(
    ("tpb", "hc", "hardcover", "trade paperback", "omnibus", "compendium", "gn", "graphic novel"),
    COLLECTED_EDITION,
)
_EDITION_ALIASES.update({"fcbd": "freecomicbookday", "director cut": "directorscut"})


def edition_markers(text: str) -> set[str]:
    return {_EDITION_ALIASES.get(word, word.replace(" ", ""))
            for word in _EDITION_WORD.findall(normalize_title(text))}


def filename_edition_markers(name: str) -> set[str]:
    """Identify edition labels while leaving release groups and story titles alone."""
    found = set()
    for tag in BRACKET_GROUPS.findall(name):
        if _EDITION_TAG.fullmatch(normalize_title(tag)):
            found.update(edition_markers(tag))
    text = BRACKET_GROUPS.sub(" ", name)
    issue = ISSUE_PREFIX_PATTERN.search(text)
    if issue:
        suffix = text[issue.end():]
        if span := _ISSUE_SPAN_TAIL.match(suffix):
            suffix = suffix[span.end():]
        if suffix.lstrip().startswith(("+", "&")):
            suffix = ""  # A bundle can include an annual alongside its regular issues.
        elif separator := _ISSUE_TITLE_SEPARATOR.match(suffix):
            suffix = suffix[separator.end():]
            if not _EDITION_TAG.fullmatch(normalize_title(suffix)):
                suffix = ""
        text = f"{text[:issue.start()]} {suffix}"
    return found | edition_markers(text)


def additional_editions(markers: set[str] | frozenset[str], series, issue_count: int) -> set[str]:
    if not markers:
        return set()
    series_markers = edition_markers(f"{series.title or ''}\n{series.alt_titles or ''}") if series else set()
    extra = set(markers) - series_markers
    if issue_count == 1:
        extra.discard("oneshot")
        if series is not None and series.status == "finished":
            extra.discard(COLLECTED_EDITION)
    return extra


def declared_issue_editions(label: str, title: str, format_name: str) -> set[str]:
    carried = edition_markers(f"{label} {format_name}")
    if _EDITION_TAG.fullmatch(normalize_title(title)):
        carried.update(edition_markers(title))
    return carried


def issue_has_editions(issue, markers: set[str]) -> bool:
    if not markers:
        return True
    title = issue.title or ""
    carried = declared_issue_editions(issue.display_number or "", title, issue.format or "")
    if re.match(r"^\s*(?:vol(?:ume)?|book)\b", title, re.I):
        carried.add(COLLECTED_EDITION)
    return markers <= carried


_NUMBER_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen"
    "|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty"
)
# "Volume One", "Vol. 2", "Book 3: …" as the whole identity of a tracked entry
_COLLECTED_ENTRY_TITLE = re.compile(
    rf"^\s*(?:vol(?:ume)?\.?|book)\s*(?:\d+|{_NUMBER_WORDS})\b", re.I
)


def is_collected_entry(issue) -> bool:
    """Whether a tracked entry is itself one collected volume.

    ComicVine lists many trade/hardcover lines as their own series whose
    "issues" are the books: Avengers: Time Runs Out (2015) #1-4 are titled
    "Volume One" … "Volume Four". Such an entry is satisfied by a release or
    file for that volume number ("… Vol. 2 (TPB)")."""
    if _COLLECTED_ENTRY_TITLE.match(issue.title or ""):
        return True
    return COLLECTED_EDITION in declared_issue_editions(
        issue.display_number or "", issue.title or "", issue.format or "",
    )


def collected_volume_span(title: str) -> tuple[int, int] | None:
    """Volumes a collected release covers when it names volumes and no
    issues: "X Vol. 1 – 4 (TPB)" → (1, 4), "X Vol. 3 (TPB)" → (3, 3)."""
    coverage = parse_filename(title)
    if coverage.ambiguous or coverage.issue is not None or coverage.volume is None:
        return None
    lo, hi = coverage.volume
    return (lo, hi) if lo <= hi else None


_COLLECTED_TITLE_MARKERS = ("vol", "volume", "tpb", "hc", "hardcover", "omnibus")


def release_title_keys(*titles: str) -> set[str]:
    """Cross-source spellings. Keep punctuation-only separators as before,
    and allow a standalone ampersand to be spelled out. Never drop "and"
    from a title that uses the actual word."""
    keys = set()
    for title in titles:
        keys.add(normalize_title(title))
        if "&" in title:
            keys.add(normalize_title(re.sub(r"(?<!\S)&(?!\S)", "and", title)))
    keys.discard("")
    return keys


def release_title_matches(title: str, wanted_titles: set[str]) -> bool:
    """Whether a release is for one of the wanted series titles. Collected
    editions keep the base title and append a volume/format marker
    ("Avengers – Time Runs Out Vol. 1 – 4"); numbered issues must match
    exactly so similarly named series do not bleed into one another."""
    keys = release_title_keys(strip_issue_suffix(title))
    if keys & wanted_titles:
        return True
    if parse_filename(title).issue is not None:
        return False
    return any(
        parsed == f"{wanted} {marker}" or parsed.startswith(f"{wanted} {marker} ")
        for parsed in keys
        for wanted in wanted_titles if wanted
        for marker in _COLLECTED_TITLE_MARKERS
    )


def release_matches_edition(title: str, issue, series=None) -> bool:
    issue_count = series.total_issues if series is not None else 0
    markers = additional_editions(filename_edition_markers(title), series, issue_count)
    if parse_issue_range(title) is not None:
        markers.discard(COLLECTED_EDITION)
    return issue_has_editions(issue, markers)


_DIGIT_RUNS = re.compile(r"(\d+)")


def natural_key(text: str) -> tuple[tuple[int | str, ...], str]:
    # The split retains empty text between consecutive positions, so every
    # numeric component is compared to a number at the same tuple position.
    parts = tuple(int(part) if i % 2 else part.casefold()
                  for i, part in enumerate(_DIGIT_RUNS.split(text)))
    return parts, text


def standalone_issue_for_release(series, title: str, *, year: int | None = None):
    """Resolve an unnumbered book only against a complete, single-book series.

    A newly announced series may also have one issue, so require standalone
    metadata or finished status, an exact title, and a compatible known year.
    Never infer coverage for volumes, collections, or numbered releases.
    """
    if series.total_issues != 1 or len(series.issues) != 1:
        return None
    issue = series.issues[0]
    if issue.number != 1 or (issue.display_number or "1").strip() not in {"1", "1.0", "001"}:
        return None
    book_format = (issue.format or "").lower()
    book_label = (issue.title or "").strip().lower()
    if not (
        series.status == "finished"
        or book_format in {"graphic novel", "trade paperback", "hardcover"}
        or book_label in {"gn", "tpb", "hc", "graphic novel"}
    ):
        return None
    if parse_issue_number(title) is not None or parse_volume_number(title) is not None:
        return None
    if re.search(r"\b(collection|omnibus|compendium|box\s+set)\b", title, re.I):
        return None
    wanted = release_title_keys(series.title, *(series.alt_titles or "").splitlines())
    if not release_title_keys(strip_issue_suffix(title)) & wanted:
        return None
    year = parse_year(title) or year
    expected_year = issue.released_at.year if issue.released_at else series.year
    if year is None or expected_year is None or abs(year - expected_year) > 1:
        return None
    return issue


_PUBLICATION_SPAN = re.compile(r"\(((?:19|20)\d{2})\s*[-–—/]\s*((?:19|20)\d{2})\)")


def publication_span(text: str) -> tuple[int, int] | None:
    match = _PUBLICATION_SPAN.search(text)
    if match and int(match[1]) <= int(match[2]):
        return int(match[1]), int(match[2])
    return None


def year_distance(issue, year: int | None, span: tuple[int, int] | None = None) -> int | None:
    """Distance to the nearest publication year, or no evidence."""
    if not issue.released_at or (span is None and year is None):
        return None
    first, last = span or (year, year)
    return max(first - issue.released_at.year, issue.released_at.year - last, 0)


def release_covers_issue(release, issue, series=None) -> bool:
    """Whether a source release provides this specific issue.

    Beyond the numeric span check, two guards keep lookalikes apart:
    variant point issues ("#78.BEY") match only on the exact display number
    (their sort number is synthetic, and a plain "#78" is a different issue);
    and when both sides carry a year they must be within a year of each
    other, so a relaunch reusing the same numbers (a later series' "#73")
    can't satisfy an older series' #73.
    """
    if (year_distance(issue, release.year, release.year_span) or 0) > 1:
        return False
    if not release_matches_edition(release.title, issue, series):
        return False
    display = (issue.display_number or "").strip().lower()
    label = parse_issue_label(release.title)
    issue_is_variant = bool(display) and _PLAIN_LABEL.fullmatch(display) is None
    release_is_variant = label is not None and _PLAIN_LABEL.fullmatch(label) is None
    if issue_is_variant or release_is_variant:
        return bool(label) and normalize_issue_label(label) == normalize_issue_label(display)
    if release.issue_number is None:
        if series is None:
            return False
        standalone = standalone_issue_for_release(series, release.title, year=release.year)
        if standalone is not None:
            return standalone is issue or standalone.id == issue.id
        # A trade line tracked as issues: "Vol. 1 – 4 (TPB)" covers entries 1-4.
        span = collected_volume_span(release.title)
        return (
            span is not None
            and is_collected_entry(issue)
            and span[0] <= issue.number <= span[1]
        )
    hi = release.issue_end if release.issue_end is not None else release.issue_number
    return release.issue_number <= issue.number <= hi


def parse_volume_number(text: str) -> int | None:
    return parse_filename(text).volume_number


def parse_year(text: str) -> int | None:
    """Publication year from a "(2026)" group in a release/post title."""
    m = YEAR_PATTERN.search(text)
    return int(m.group(1)) if m else None


def strip_issue_suffix(title: str) -> str:
    """The series-name part of a release title: everything before the issue
    marker and bracket groups. "Absolute Batman #15 (2025)" → "Absolute Batman"."""
    t = BRACKET_GROUPS.sub(" ", title)
    m = ISSUE_PREFIX_PATTERN.search(t)
    if m:
        t = t[: m.start()]
    else:
        t = TRAILING_NUMBER_PATTERN.sub("", t.strip())
    t = re.sub(r"[-–—:|,+]+\s*$", "", t.strip())
    return re.sub(r"\s+", " ", t).strip()


def normalize_title(title: str) -> str:
    """Loose normalization for cross-source title matching. A leading "The"
    is dropped because sources disagree on it (ComicVine's "The Amazing
    Spider-Man" is posted on GetComics as "Amazing Spider-Man")."""
    t = title.lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"^the ", "", t) or t


def as_utc(value: datetime) -> datetime:
    """Return a timezone-aware UTC datetime.

    SQLite can round-trip aware datetimes as naive values; the app stores all
    persisted datetimes as UTC, so naive values are interpreted as UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_released(value: datetime | None, now: datetime | None = None) -> bool:
    """True when an issue date is due for grabbing/listing as wanted."""
    if value is None:
        return True
    current = as_utc(now or datetime.now(timezone.utc))
    return as_utc(value) <= current
