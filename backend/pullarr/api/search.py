import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..download.clients import selected_client
from ..db import get_session
from ..metadata.comicvine import SEARCH_PAGE_SIZE, ComicVineError, provider as comicvine
from ..metadata.ranking import rank_results, split_query_year
from ..models import Issue, Series
from ..schemas import MetadataResult, ReleaseOut, ReleaseSearchOut
from ..sources import registry
from ..sources.base import SourceRelease
from ..util import normalize_title, release_covers_issue, release_title_keys, release_title_matches, strip_issue_suffix

router = APIRouter(prefix="/search", tags=["search"])

# Candidates pulled from ComicVine per search (two of its 25-result pages)
# before ranking; its own order buries English series under translations.
METADATA_CANDIDATES = 50


@router.get("/metadata", response_model=list[MetadataResult])
async def search_metadata(q: str, session: AsyncSession = Depends(get_session)):
    q = q.strip()
    if not q:
        return []
    await registry.apply_settings(session)  # configures the ComicVine key
    # ComicVine treats a trailing year ("secret wars 2015") as title text and
    # favours "Free Comic Book Day 2015"; search the title, rank by the year.
    title_query, year = split_query_year(q)
    try:
        candidates = await comicvine.search(title_query, limit=METADATA_CANDIDATES)
    except ComicVineError as exc:
        raise HTTPException(400, str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, _source_error("ComicVine", exc)) from exc
    # A bare year can be part of the name ("Superman 1978"). Check at
    # most one additional page and keep only exact titles from it.
    if year and not q.endswith(")"):
        literal = normalize_title(q)
        if not any(normalize_title(r.title) == literal for r in candidates):
            try:
                extra = await comicvine.search(q, limit=SEARCH_PAGE_SIZE)
            except (ComicVineError, httpx.HTTPStatusError):
                if not candidates:
                    raise HTTPException(502, "ComicVine could not complete the title search.")
            else:
                seen = {r.provider_id for r in candidates}
                candidates.extend(r for r in extra if r.provider_id not in seen and normalize_title(r.title) == literal)
    results = rank_results(q, candidates)[:METADATA_CANDIDATES]
    ids = [int(r.provider_id) for r in results]
    in_library = dict((await session.execute(
        select(Series.comicvine_id, Series.id).where(Series.comicvine_id.in_(ids))
    )).all())
    return [
        MetadataResult(
            provider=r.provider,
            provider_id=r.provider_id,
            title=r.title,
            alt_titles=r.alt_titles,
            description=r.description,
            status=r.status,
            publisher=r.publisher,
            year=r.year,
            cover_url=r.cover_url,
            genres=r.genres,
            total_issues=r.total_issues,
            in_library=int(r.provider_id) in in_library,
            library_id=in_library.get(int(r.provider_id)),
        )
        for r in results
    ]


def _run_years(series: Series) -> tuple[int, int] | None:
    """Only flag conflicts when the complete run has known publication dates."""
    if series.status not in {"finished", "cancelled"} or not series.issues:
        return None
    years = [i.released_at.year for i in series.issues if i.released_at]
    if len(years) != len(series.issues) or len(years) != series.total_issues:
        return None
    return min(years), max(years)


def _outside_run(release: SourceRelease, years: tuple[int, int] | None) -> bool:
    if not years or not (release.year_span or release.year):
        return False
    first, last = release.year_span or (release.year, release.year)
    return first > years[1] + 1 or last < years[0] - 1


def _year_search_match(release: SourceRelease, series: Series, wanted: set[str],
                       years: tuple[int, int]) -> bool:
    """The year search is free text. Require evidence for this run before
    including any result, especially for numbered relaunches."""
    if release.year_span is None and release.year is None:
        return False
    if not release_title_matches(release.title, wanted):
        # "New Avengers Vol. 3 #1–33 (2013-2015)" uses Vol. 3 for
        # the run. Accept this only in manual search, with matching dates.
        prefixes = release_title_keys(strip_issue_suffix(release.title))
        if (not release.volume_number or release.issue_end is None
                or release.year_span != years or not any(
                    f"{title} {marker} {release.volume_number}" in prefixes
                    for title in wanted for marker in ("vol", "volume", "v")
                )):
            return False
    return any(release_covers_issue(release, i, series) for i in series.issues)


@router.get("/releases", response_model=list[ReleaseOut] | ReleaseSearchOut)
async def search_releases(
    series_id: int | None = None,
    issue_id: int | None = None,
    session: AsyncSession = Depends(get_session),
    include_source_status: bool = False,
    q: str | None = None,
):
    """Interactive search. With issue_id: releases for that issue. With
    series_id only: everything the sources have for the series (single
    issues, TPBs, packs) plus torrents when enabled."""
    issue = None
    if issue_id is not None:
        issue = await session.get(Issue, issue_id)
        if issue is None:
            raise HTTPException(404, "Issue not found")
        series_id = issue.series_id
    if series_id is None:
        raise HTTPException(422, "series_id or issue_id required")

    result = await session.execute(
        select(Series)
        .options(selectinload(Series.source_links), selectinload(Series.issues))
        .where(Series.id == series_id)
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")

    values = await registry.apply_settings(session)
    releases: list[ReleaseOut] = []
    warnings: list[str] = []
    attempted = 0
    succeeded = 0
    links = {sl.source_name: sl for sl in series.source_links}
    wanted = release_title_keys(series.title, *series.alt_titles.splitlines())
    years = _run_years(series) if issue is None else None

    for src in registry.enabled_ddl_sources(values):
        attempted += 1
        link = links.get(src.name)
        term = link.external_id if link else series.title
        source_titles = wanted | release_title_keys(*(src.link_titles(link) if link else [term]))
        try:
            if src.complete_listing:
                found = await _listing_releases(src, series, link, wanted, q)
                if issue is not None:
                    found = [r for r in found if release_covers_issue(r, issue, series)]
            elif issue is not None:
                issue_term = issue.display_number or f"{issue.number:g}"
                if q and q.strip():
                    found = await src.search_releases(q.strip())
                elif series.total_issues == 1 and len(series.issues) == 1:
                    # Standalone books are often posted without a #1 marker.
                    found = await src.list_releases(term)
                else:
                    found = await src.search_releases(f"{term} {issue_term}")
                found = [
                    r for r in found
                    if release_covers_issue(r, issue, series)
                    and release_title_matches(r.title, source_titles)
                ]
            else:
                found = await src.search_releases(q.strip()) if q and q.strip() else await src.list_releases(term)
                # keep TPBs/packs (no parsed issue number) for manual grabs,
                # but drop numbered releases that can't belong to any issue
                # of this series — a same-titled relaunch ("#27 (2026)" when
                # this series' #27 came out in 2019) fails the year guard
                if series.issues:
                    found = [
                        r for r in found
                        if r.issue_number is None
                        or any(release_covers_issue(r, i, series) for i in series.issues)
                    ]
                # Recent relaunches can fill both pages. Try the original
                # publication year once, without changing a custom query.
                if (years and src.name == "getcomics" and not (q and q.strip())
                        and all(_outside_run(r, years) for r in found)):
                    try:
                        older = await src.search_releases(f"{term} {years[0]}")
                    except Exception as exc:
                        warnings.append(_source_error(src.label, exc))
                    else:
                        found = [r for r in older if _year_search_match(r, series, source_titles, years)] + found
                found.sort(key=lambda r: _outside_run(r, years))
        except Exception as exc:
            warnings.append(_source_error(src.label, exc))
            continue
        succeeded += 1
        # a listing is one run in order, so cutting it short would hide its end
        for r in found if src.complete_listing else found[:40]:
            releases.append(ReleaseOut(
                kind="ddl",
                source_name=src.name,
                title=r.title,
                issue_number=r.issue_number,
                issue_end=r.issue_end,
                volume_number=r.volume_number,
                external_id=r.external_id,
                url=r.url,
                size_text=r.size_text,
                year=r.year,
                year_span=r.year_span,
                outside_run=_outside_run(r, years),
                posted_at=r.posted_at,
            ))

    if selected_client(values) is not None:
        for indexer in registry.enabled_torrent_indexers(values):
            attempted += 1
            try:
                from ..sources.queries import search_queries, search_variants
                queries = [q.strip()] if q and q.strip() else search_queries(series, issue, values)
                torrents = await search_variants(indexer, queries)
            except Exception as exc:
                warnings.append(_source_error(indexer.name, exc))
                continue
            succeeded += 1
            for t in torrents[:25]:
                releases.append(ReleaseOut(
                    kind="torrent",
                    source_name=t.source_name,
                    title=t.title,
                    magnet=t.magnet,
                    url=t.url,
                    size_bytes=t.size_bytes,
                    seeders=t.seeders,
                    leechers=t.leechers,
                ))
    if attempted and not succeeded:
        raise HTTPException(502, "All release sources failed. " + " ".join(warnings))
    if not attempted:
        warnings.append("No release sources are enabled. Enable a source in Settings.")
    if include_source_status:
        return ReleaseSearchOut(releases=releases, warnings=warnings)
    return releases


async def _listing_releases(src, series: Series, link, wanted: set[str], q: str | None):
    """A listing source's issues: from a typed title, the linked listing, or
    the one listing that is clearly this run."""
    if q and q.strip():
        return await src.search_releases(q.strip())
    if link is None:
        link = src.match_series(await src.search_series(series.title), wanted, series)
    return await src.list_releases(link.external_id) if link else []


def _source_error(name: str, error: Exception) -> str:
    # Exception messages may contain proxy credentials or signed download URLs.
    status = getattr(getattr(error, "response", None), "status_code", None)
    if reason := getattr(error, "public_reason", ""):
        return f"{name} {reason}."
    reason = f"HTTP {status}" if status else type(error).__name__
    return f"{name}: {reason}. Check the source URL, credentials, and proxy, then retry."
