"""Ordering series search results.

ComicVine's search relevance is close to arbitrary for popular titles: a
query for "secret wars" returns Spanish, Italian and UK editions ahead of
Marvel's own 2015 series, and "batman" opens with a Mexican reprint. Pullarr
downloads English releases, so results are re-ranked here by, in order:

1. how well the title matches the query (exact > alias > prefix > words),
2. whether the volume is the original English edition rather than a
   translated or regional reprint,
3. a year typed into the query ("secret wars 2015"),
4. issue count, so the main ongoing/limited series beats one-issue
   collected editions of the same name.

ComicVine's original order is the final tie-breaker.

ComicVine has no language field. A volume is treated as a regional edition
when its publisher is a known translation/reprint house or when its deck or
description opens by naming one ("German translation of…", "Italian
publication.", "Batman comics from Sweden"). Unknown publishers stay
neutral, since hiding a small-press comic is worse than an imperfect order.
"""

import re
from datetime import datetime, timezone

from ..util import normalize_title
from .base import SeriesMetadata
from .publishers import is_manga_publisher, normalize_publisher

# Substrings of the normalized publisher name. Covers Panini's national arms
# (including the Panini UK and Marvel UK reprints of US books), Australian
# reprinter Murray, and the large European and Latin American licensees that
# dominate ComicVine's volume list. Kept specific enough not to hit English
# publishers ("norma" alone would match "Abnormal").
REGIONAL_PUBLISHER_MARKERS = frozenset({
    "panini",
    "marveluk",
    "abril",
    "carlsen",
    "crosscult",
    "dargaud",
    "delcourt",
    "dinocomics",
    "edicion",  # Ediciones Zinco, ECC Ediciones
    "edicoes",
    "editions",
    "editora",
    "editori",  # Editorial Televisa, Editoriale Corno
    "edizioni",
    "egmont",
    "forlag",
    "glenat",
    "mondadori",
    "murraycomics",
    "normaeditorial",
    "novaro",
    "pikaedition",
    "planetadeagostini",
    "planetacomic",
    "playpress",
    "semic",
    "soleil",
    "splitter",
    "televisa",
    "urbancomics",
    "verlag",
    "zinco",
})

_LANGUAGES = (
    r"spanish|italian|german|french|portuguese|brazilian|mexican|argentin(?:e|ian)"
    r"|colombian|chilean|peruvian|venezuelan|dutch|flemish|belgian|swedish|norwegian"
    r"|danish|finnish|icelandic|polish|czech|slovak|slovenian|hungarian|romanian"
    r"|bulgarian|greek|turkish|russian|ukrainian|serbian|croatian|bosnian|yugoslavian"
    r"|indonesian|thai|vietnamese|korean|chinese|taiwanese|japanese|hebrew|arabic"
    r"|catalan|basque|galician|filipino"
)
_COUNTRIES = (
    r"spain|italy|germany|france|portugal|brazil|mexico|argentina|colombia|chile"
    r"|peru|venezuela|the netherlands|netherlands|holland|belgium|sweden|norway"
    r"|denmark|finland|iceland|poland|czech republic|czechia|slovakia|hungary"
    r"|romania|bulgaria|greece|turkey|russia|ukraine|serbia|croatia|yugoslavia"
    r"|indonesia|thailand|vietnam|korea|china|taiwan|japan|israel"
)
_EDITION_NOUNS = (
    r"translations?|publications?|editions?|reprints?|series|versions?|language"
    r"|collections?|wing|comics?|trade paperbacks?|hardcovers?"
)
# "German translation of…", "Polish Batman reprints", "French series",
# "Spanish-language", "published by the Italian wing of Panini"
_REGIONAL_PHRASE = re.compile(
    rf"\b(?:{_LANGUAGES})\b(?:[\s-]+[\w'’]+){{0,2}}?[\s-]+(?:{_EDITION_NOUNS})\b"
    rf"|\b(?:comics?|published|publication|printed|released) (?:from|in) (?:{_COUNTRIES})\b"
    rf"|\bin the (?:{_LANGUAGES}) language\b"
    rf"|\btranslat\w* (?:into|in) (?!english\b)\w+",
    re.IGNORECASE,
)
_ENGLISH_PHRASE = re.compile(
    r"\benglish(?:[\s-]+language)?[\s-]+(?:translation|edition|version|release)s?\b"
    r"|\btranslat\w* (?:into|in) english\b",
    re.IGNORECASE,
)
# The country/language note sits at the start of a description; deeper text
# is story synopsis where "French" or "Japanese" is incidental.
_DESCRIPTION_PREFIX = 240

# "(2015)" or a bare trailing year; 1602/2099-style title numbers fall
# outside the accepted range
_TRAILING_YEAR = re.compile(r"^(?P<title>.*?\S)(?:\s*\((?P<paren>\d{4})\)|\s+(?P<bare>\d{4}))\s*$")


def split_query_year(query: str) -> tuple[str, int | None]:
    """("secret wars 2015") -> ("secret wars", 2015). The year is only taken
    when it is plausible as a publication year and leaves a title behind."""
    m = _TRAILING_YEAR.match(query.strip())
    if not m:
        return query.strip(), None
    year = int(m.group("paren") or m.group("bare"))
    if not 1930 <= year <= datetime.now(timezone.utc).year + 1:
        return query.strip(), None
    return m.group("title").strip(), year


def is_regional_edition(meta: SeriesMetadata) -> bool:
    """True for translated or regional reprint volumes (Panini España,
    Marvel UK, Editorial Televisa, …) and Japanese-market manga."""
    publisher = normalize_publisher(meta.publisher)
    if publisher and (
        is_manga_publisher(meta.publisher)
        or any(marker in publisher for marker in REGIONAL_PUBLISHER_MARKERS)
    ):
        return True
    text = f"{meta.deck}\n{meta.description[:_DESCRIPTION_PREFIX]}"
    if _ENGLISH_PHRASE.search(text):
        return False
    return _REGIONAL_PHRASE.search(text) is not None


def _match_tier(meta: SeriesMetadata, wanted: set[str], words: list[str]) -> int:
    title = normalize_title(meta.title)
    if title in wanted:
        return 0
    aliases = [normalize_title(a) for a in meta.alt_titles]
    if any(a in wanted for a in aliases):
        return 1
    for candidate in (title, *aliases):
        if any(candidate.startswith(f"{w} ") for w in wanted):
            return 2
    for candidate in (title, *aliases):
        tokens = set(candidate.split())
        if words and all(w in tokens for w in words):
            return 3
    return 4


def rank_results(query: str, results: list[SeriesMetadata]) -> list[SeriesMetadata]:
    """Best match first; see the module docstring for the ordering."""
    title_query, year = split_query_year(query)
    literal = normalize_title(query)
    bare_year = year is not None and not query.rstrip().endswith(")")
    wanted = {normalize_title(title_query)}
    if bare_year:
        wanted.add(literal)
    wanted.discard("")
    words = normalize_title(title_query).split()

    def key(item: tuple[int, SeriesMetadata]):
        position, meta = item
        return (
            _match_tier(meta, wanted, words),
            is_regional_edition(meta),
            # "Wonder Woman 1984" is a title. Parentheses explicitly
            # request a publication year instead.
            bare_year and normalize_title(meta.title) != literal,
            year is not None and meta.year != year,
            -(meta.total_issues or 0),
            position,
        )

    return [meta for _, meta in sorted(enumerate(results), key=key)]
