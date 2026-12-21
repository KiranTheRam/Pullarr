from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..download.clients import selected_client
from ..db import get_session
from ..metadata.comicvine import ComicVineError, provider as comicvine
from ..metadata.ranking import rank_results, split_query_year
from ..models import Issue, Series
from ..schemas import MetadataResult, ReleaseOut, ReleaseSearchOut
from ..sources import registry
from ..util import normalize_title, release_covers_issue, release_title_matches

router = APIRouter(prefix="/search", tags=["search"])

# Candidates pulled from ComicVine per search (two of its 25-result pages)
# before ranking; its own order buries English series under translations.
METADATA_CANDIDATES = 50


@router.get("/metadata", response_model=list[MetadataResult])
async def search_metadata(q: str, session: AsyncSession = Depends(get_session)):
    await registry.apply_settings(session)  # configures the ComicVine key
    # ComicVine treats a trailing year ("secret wars 2015") as title text and
    # favours "Free Comic Book Day 2015"; search the title, rank by the year.
    title_query, _ = split_query_year(q)
    try:
        results = rank_results(q, await comicvine.search(title_query, limit=METADATA_CANDIDATES))
    except ComicVineError as exc:
        raise HTTPException(400, str(exc)) from exc
    in_library = {
        row[0]
        for row in (await session.execute(select(Series.comicvine_id))).all()
        if row[0] is not None
    }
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
        )
        for r in results
    ]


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
    wanted = {normalize_title(series.title)}
    wanted.update(normalize_title(t) for t in series.alt_titles.split("\n") if t)
    wanted.discard("")

    for src in registry.enabled_ddl_sources(values):
        attempted += 1
        link = links.get(src.name)
        term = link.external_id if link else series.title
        wanted.add(normalize_title(term))
        try:
            if issue is not None:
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
                    and release_title_matches(r.title, wanted)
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
        except Exception as exc:
            warnings.append(_source_error(src.name, exc))
            continue
        succeeded += 1
        for r in found[:40]:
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


def _source_error(name: str, error: Exception) -> str:
    # Exception messages may contain proxy credentials or signed download URLs.
    status = getattr(getattr(error, "response", None), "status_code", None)
    reason = f"HTTP {status}" if status else type(error).__name__
    return f"{name}: {reason}. Check the source URL, credentials, and proxy, then retry."
