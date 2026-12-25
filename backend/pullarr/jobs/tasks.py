"""Background tasks: series refresh (ComicVine metadata + issue list),
source linking, grabbing, DDL download processing, qBittorrent sync, and the
monitor loop."""

import asyncio
from collections.abc import Sequence
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass, field
import logging
import shutil
import time
from threading import Event
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

import httpx
from sqlalchemy import func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from .. import kavita, notifications, settings_service
from ..db import session_scope
from ..download.coordination import importing_download, _importing_downloads
from ..download.ddl import DownloadCancelled, download_release
from ..download.clients import CLIENT_NAMES, client_enabled, create_client, selected_client
from ..download.qbittorrent import category_path
from ..download.torrent import (
    TorrentAlreadyExists, TorrentClientError, fetch_torrent, magnet_btih_hex, normalize_btih,
)
from ..library.importer import ImportedFile, import_payload
from ..library.scanner import (LibraryUnavailableError, library_unavailable, recorded_files_expect_content,
                               require_root_available, resolve_folders, root_unavailable)
from ..library.work import run_library_work, update_file_state
from ..metadata.comicvine import derive_status, provider as comicvine
from ..metadata.metron import provider as metron
from ..models import (
    Download,
    DownloadKind,
    DownloadStatus,
    HistoryEvent,
    Issue,
    JobStatus,
    Series,
    SeriesSourceLink,
    SeriesStatus,
    utcnow,
)
from ..monitoring import issue_wanted, resolve_initial_future
from . import monitor_runs
from .quarantine import QUARANTINE_PATH_PREFIX, quarantine_payload, staging_dir
from .service import series_lock, update_job
from ..sources import registry
from ..sources.base import SourceRelease, background_check
from ..util import (
    collected_volume_span,
    error_chain,
    failure_reason,
    is_collected_entry,
    is_transient_error,
    is_released,
    normalize_title,
    parse_issue_range,
    parse_year,
    publication_span,
    release_covers_issue,
    release_matches_edition,
    release_title_keys,
    release_title_matches,
    standalone_issue_for_release,
    year_distance,
)

log = logging.getLogger(__name__)

# per-series cap on targeted per-issue searches in one monitor pass, so a
# freshly added long series doesn't hammer the source
ISSUE_SEARCH_CAP = 5

NOTHING_TO_SEARCH = "Nothing to search: every released issue is downloaded or already queued"

_active_downloads: dict[int, Event] = {}

_direct_enqueue_lock = asyncio.Lock()


FAILED_GRAB_RETRY_AFTER = timedelta(hours=24)
TRANSIENT_GRAB_RETRY_AFTER = timedelta(hours=2)
TRANSIENT_GRAB_ATTEMPTS = 3
SOURCE_COOLDOWN_SECONDS = 10 * 60
NOT_SOURCE_FAILURES = {
    "library_unavailable", "missing_root_folder", "missing_series_or_source",
    "source_disabled", "source_configuration", "filesystem_error", "import_collision", "import_error",
    "cancelled", "interrupted",
}
_source_cooldown_until: dict[str, float] = {}
_source_cooldown_cause: dict[str, type[Exception]] = {}
_link_retry_at: dict[tuple[int, str], float] = {}


def source_cooldown_remaining(name: str) -> float:
    remaining = _source_cooldown_until.get(name, 0) - time.monotonic()
    if remaining <= 0:
        _source_cooldown_until.pop(name, None)
        return 0
    log.debug("source %s skipped during outage cooldown", name)
    return remaining


def end_cooldowns(prefix: str = "", cause: type[Exception] = Exception) -> None:
    """Let the next call ask sources again that are pausing (those whose name
    starts with `prefix`, paused by `cause`). One that is still down pauses
    again."""
    for name in list(_source_cooldown_until):
        if name.startswith(prefix) and issubclass(_source_cooldown_cause.get(name, Exception), cause):
            del _source_cooldown_until[name]


def forget_failed_links(*, series_id: int | None = None, source_name: str | None = None) -> None:
    """Look for these series on these sources again at the next chance, instead
    of a day after they were last not found."""
    for key in list(_link_retry_at):
        if series_id in (None, key[0]) and source_name in (None, key[1]):
            del _link_retry_at[key]


def _source_failed(name: str, exc: Exception) -> None:
    if not is_transient_error(exc):
        log.warning("source %s failed (%s); check its settings and response", name, type(exc).__name__)
        return
    if not source_cooldown_remaining(name):
        _source_cooldown_until[name] = time.monotonic() + SOURCE_COOLDOWN_SECONDS
        _source_cooldown_cause[name] = type(exc)
        # Exception text can include authenticated indexer URLs.
        log.warning("source %s failed (%s); skipping it for 10 minutes", name, type(exc).__name__)


def failed_release_blocks(dl: Download, now: datetime) -> bool:
    """User blocks last indefinitely; local failures never penalize a source.

    Unclassified existing failures retain the previous 24-hour behavior.
    Failed entries remain available through the failed-queue API indefinitely.
    """
    if dl.blocked:
        return True
    if dl.error_code in NOT_SOURCE_FAILURES or dl.error == "removed by user":
        return False
    window = TRANSIENT_GRAB_RETRY_AFTER if dl.transient_error else FAILED_GRAB_RETRY_AFTER
    return dl.updated_at is not None and dl.updated_at >= now - window


def cancel_downloads(ids: list[int]) -> None:
    for download_id in ids:
        if token := _active_downloads.get(download_id):
            token.set()


def download_is_active(download_id: int) -> bool:
    return download_id in _active_downloads


def download_is_importing(download_id: int) -> bool:
    return download_id in _importing_downloads


async def _import_download_payload(download_id: int, *args, **kwargs):
    return await run_library_work(import_payload, *args, **kwargs)


def _is_cancelled(download_id: int) -> bool:
    token = _active_downloads.get(download_id)
    return token is not None and token.is_set()


# ---------------------------------------------------------------- metadata

async def refresh_series_metadata(session: AsyncSession, series: Series) -> None:
    if not series.comicvine_id:
        return
    meta = await comicvine.get_series(str(series.comicvine_id))
    if meta is None:
        return
    series.title = meta.title
    series.alt_titles = "\n".join(meta.alt_titles)
    series.description = meta.description
    series.publisher = meta.publisher
    series.year = meta.year
    series.cover_url = meta.cover_url
    series.genres = ",".join(meta.genres)
    series.creators = "\n".join(meta.creators) or series.creators
    series.total_issues = meta.total_issues
    series.sort_title = meta.title.lower()
    await session.commit()


def metadata_refresh_due(series: Series, now: datetime | None = None) -> bool:
    """Refresh active series daily and stable finished series monthly."""
    if series.metadata_refreshed_at is None:
        return True
    current = now or datetime.now(timezone.utc)
    refreshed = series.metadata_refreshed_at
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=timezone.utc)
    age = current - refreshed
    if series.status not in (SeriesStatus.FINISHED, SeriesStatus.CANCELLED):
        return age >= timedelta(hours=24)
    return age >= timedelta(days=30)


async def update_issues(session: AsyncSession, series: Series) -> int:
    """Sync the issue list from ComicVine into the DB. Returns # new."""
    if not series.comicvine_id:
        return 0
    issue_meta = await comicvine.list_issues(str(series.comicvine_id))
    by_comicvine = {i.comicvine_id: i for i in series.issues if i.comicvine_id is not None}
    # Rows whose ID ComicVine no longer lists were merged or recreated there.
    # They sort last so they win the label over a current record sharing it.
    live_ids = {int(im.provider_id) for im in issue_meta if im.provider_id}
    by_display = {
        (i.display_number or f"{i.number:g}"): i
        for i in sorted(series.issues, key=lambda i: i.comicvine_id not in live_ids)
        if i.display_number or i.comicvine_id is None
    }
    by_number: dict[float, list[Issue]] = {}
    for issue in series.issues:
        by_number.setdefault(issue.number, []).append(issue)
    added = 0
    for im in issue_meta:
        comicvine_id = int(im.provider_id) if im.provider_id else None
        display_number = im.display_number or f"{im.number:g}"
        issue = by_comicvine.get(comicvine_id) if comicvine_id is not None else None
        if issue is None:
            candidate = by_display.get(display_number)
            # Repeated display labels are legal. Never transfer a different
            # provider record's ownership or monitoring flags to this ID.
            if candidate is not None and (comicvine_id is None or candidate.comicvine_id not in live_ids):
                issue = candidate
        if issue is None:
            # Last-resort compatibility for old rows without provider/display
            # identity. Only use the numeric key when it is unambiguous.
            candidates = by_number.get(im.number, [])
            if (len(candidates) == 1 and not candidates[0].display_number
                    and candidates[0].comicvine_id not in live_ids):
                issue = candidates[0]
        if issue is None:
            issue = Issue(
                comicvine_id=comicvine_id,
                number=im.number,
                display_number=display_number,
                title=im.title,
                released_at=im.released_at,
                monitored=issue_wanted(series, im.number),
            )
            # append via the relationship so series.issues is current for
            # the scan/grab logic later in this same pass
            series.issues.append(issue)
            if comicvine_id is not None:
                by_comicvine[comicvine_id] = issue
            by_display[display_number] = issue
            by_number.setdefault(im.number, []).append(issue)
            added += 1
        else:
            issue.number = im.number
            issue.display_number = display_number
            if im.title:
                issue.title = im.title
            if im.released_at is not None:
                issue.released_at = im.released_at
            if issue.comicvine_id != comicvine_id and comicvine_id is not None:
                issue.comicvine_id = comicvine_id
                by_comicvine[comicvine_id] = issue
    resolve_initial_future(series, series.issues)
    # ComicVine volumes carry no status — derive it from issue recency
    series.status = SeriesStatus(derive_status(issue_meta, series.total_issues))
    await session.commit()
    return added


# ---------------------------------------------------------- source linking

def _titles_of(series: Series) -> list[str]:
    return [series.title, *[t for t in series.alt_titles.split("\n") if t]]


async def link_sources(
    session: AsyncSession, series: Series, values: dict[str, str], *, save: bool = True,
) -> None:
    """Link the series on every enabled DDL source it isn't linked to. For a
    DDL source the link is the search term whose posts belong to this series;
    when the source has no matching posts (yet) we still link by title so the
    monitor can start finding releases as soon as they appear."""
    linked = {sl.source_name for sl in series.source_links}
    titles = _titles_of(series)
    for src in registry.enabled_ddl_sources(values):
        key = (series.id, src.name)
        if (src.name in linked or not src.auto_link or source_cooldown_remaining(src.name)
                or _link_retry_at.get(key, 0) > time.monotonic()):
            continue
        try:
            match = await src.find_series(titles, series, unattended=True)
        except Exception as exc:
            _source_failed(src.name, exc)
            _link_retry_at[key] = time.monotonic() + (
                SOURCE_COOLDOWN_SECONDS if is_transient_error(exc) else 24 * 60 * 60
            )
            log.debug("source %s linking failed (%s)", src.name, type(exc).__name__)
            continue
        if match is None and src.complete_listing:
            # A title isn't a listing. The site may add the series later.
            _link_retry_at[key] = time.monotonic() + 24 * 60 * 60
            continue
        _link_retry_at.pop(key, None)
        external_id = match.external_id if match else series.title
        series.source_links.append(
            SeriesSourceLink(
                source_name=src.name,
                external_id=external_id,
                external_title=match.title if match else series.title,
                external_url=match.url if match else "",
            )
        )
        if save:
            log.info("Linked %r to %s search term %r", series.title, src.name, external_id)
    if save:
        await session.commit()


# --------------------------------------------------------------- refreshes

async def root_expects_content(session: AsyncSession, series: Series) -> bool:
    """A new series shares the mount assumptions of all its root's neighbours."""
    if series.root_folder is None:
        return False
    root = Path(series.root_folder.path)
    if recorded_files_expect_content(root, (issue.file_path for issue in series.issues if issue.downloaded)):
        return True
    owned = await session.execute(
        select(Issue.file_path).join(Series, Issue.series_id == Series.id).where(
            Series.root_folder_id == series.root_folder.id,
            Issue.downloaded == True,  # noqa: E712
        )
    )
    return recorded_files_expect_content(root, owned.scalars())


async def library_root_unavailable(session: AsyncSession, series: Series) -> str:
    if series.root_folder is None:
        return ""
    # Some callers hold a newly persisted Series rather than _load_series's
    # eagerly loaded graph. Never trigger synchronous lazy I/O on this loop.
    if "extra_folders" in inspect(series).unloaded:
        await session.refresh(series, ["extra_folders"])
    return await run_in_threadpool(
        library_unavailable, Path(series.root_folder.path),
        resolve_folders(Path(series.root_folder.path), series, [f.path for f in series.extra_folders]),
        [issue.file_path for issue in series.issues if issue.downloaded],
        await root_expects_content(session, series),
    )


async def reconcile_downloaded_files(session: AsyncSession, series: Series) -> int:
    """Clear downloaded state for issues whose recorded media file is gone."""
    reason = await library_root_unavailable(session, series)
    if reason:
        log.warning("Not checking files of %r: %s", series.title, reason)
        return 0
    # Defer mutation until the final root check, so losing a share during the
    # file checks cannot clear only part of the series.
    recorded = [(issue, issue.file_path, issue.file_mapped) for issue in series.issues if issue.downloaded]

    def missing_on_disk():
        return [issue for issue, path, mapped in recorded
                if not path or not (Path(path).exists() if mapped else Path(path).is_file())]

    missing_issues = await run_in_threadpool(missing_on_disk)
    if await library_root_unavailable(session, series):
        return 0
    missing = 0
    for issue in missing_issues:
        if await update_file_state(session, issue, downloaded=False, file_path="", file_source="",
                                   file_download_id=None, file_mapped=False, file_confirmed=False):
            missing += 1
    if missing_issues:
        await session.commit()
    if missing:
        log.info("Marked %d missing file(s) for %r", missing, series.title)
    return missing


async def scan_series_folder(session: AsyncSession, series: Series, *, save: bool = True) -> None:
    """Adopt existing library folders for the series and mark issues that are
    already on disk as owned (so they aren't re-downloaded).

    With ``save=False`` a detached series is updated in memory only."""
    from ..library.folders import adopt_missing_folder
    from ..library.scanner import resolve_folders, scan_series, scan_series_async

    if series.root_folder is None:
        return
    if reason := await library_root_unavailable(session, series):
        raise LibraryUnavailableError(reason)
    root = Path(series.root_folder.path)
    await adopt_missing_folder(session, root, series)
    folders = resolve_folders(root, series, [f.path for f in series.extra_folders])
    expect_content = await root_expects_content(session, series)
    if save:
        result = await scan_series_async(
            session, series, list(series.issues), folders, root=root, expect_content=expect_content,
        )
    else:
        result = await run_library_work(
            scan_series, series, list(series.issues), folders, root, expect_content,
            naming_template=await settings_service.get(session, "naming_template"),
        )
    if result.root_unavailable:
        raise LibraryUnavailableError(result.root_unavailable)
    if save:
        await session.commit()


async def refresh_series_full(
    series_id: int, grab_missing: bool = False, only_monitored: bool = False,
    job_id: int | None = None, force_scan: bool = False, retry_sources: bool = False,
) -> None:
    """`retry_sources` is for a refresh the user starts for one series: they
    expect every source to be asked, even one that failed moments ago. Bulk
    refreshes leave it off, as they would wait for a dead source every time."""
    if retry_sources:
        end_cooldowns()
        forget_failed_links(series_id=series_id)
    try:
        async with series_lock(series_id):
            await _refresh_series_full_impl(
                series_id, grab_missing=grab_missing,
                only_monitored=only_monitored, job_id=job_id, force_scan=force_scan,
            )
    except Exception as exc:
        log.exception("series job failed for %d", series_id)
        async with session_scope() as session:
            await update_job(
                session, job_id, status=JobStatus.FAILED,
                phase="failed", error=str(exc),
            )


async def _refresh_series_full_impl(
    series_id: int, grab_missing: bool = False, only_monitored: bool = False,
    job_id: int | None = None, force_scan: bool = False,
) -> None:
    async with session_scope() as session:
        await update_job(session, job_id, status=JobStatus.RUNNING,
                         phase="metadata", progress=0.05)
        series = await _load_series(session, series_id)
        if series is None:
            await update_job(session, job_id, status=JobStatus.FAILED,
                             phase="failed", error="Series no longer exists")
            return
        values = await registry.apply_settings(session)
        warnings: list[str] = []
        try:
            await refresh_series_metadata(session, series)
            await update_issues(session, series)
            series.metadata_refreshed_at = datetime.now(timezone.utc)
            await session.commit()
            if values.get("metron_enabled") == "true" and metron.enabled:
                try:
                    await metron.enrich_series(series)
                    await session.commit()
                    limit = int(values.get("metron_issue_enrichment_limit", "5"))
                    candidates = sorted(
                        (i for i in series.issues if i.comicvine_id and i.metadata_refreshed_at is None),
                        key=lambda i: (not i.downloaded, -i.number),
                    )[:limit]
                    for index, candidate in enumerate(candidates, start=1):
                        await update_job(
                            session, job_id, phase="enriching metadata",
                            progress=0.1 + (0.2 * index / max(len(candidates), 1)),
                            detail=f"Enriched {index} of {len(candidates)} issue records",
                        )
                        try:
                            await metron.enrich_issue(candidate)
                            await session.commit()
                        except Exception as exc:
                            warnings.append(f"Metron issue {candidate.display_number}: {exc}")
                except Exception as exc:
                    warnings.append(f"Metron: {exc}")
                    log.warning("Metron enrichment failed for series %d: %s", series_id, exc)
        except Exception as exc:
            warnings.append(f"Metadata: {exc}")
            log.warning("metadata refresh failed for series %d: %s", series_id, exc)
        await update_job(session, job_id, phase="sources", progress=0.35)
        await link_sources(session, series, values)
        # adopt existing on-disk files before the monitor considers grabbing
        if grab_missing or force_scan or values.get("library_scan_on_add", "true") == "true":
            await update_job(session, job_id, phase="scanning", progress=0.55)
            # Never clear ownership or grab against an incomplete scan.
            try:
                await scan_series_folder(session, series)
            except Exception as exc:
                raise RuntimeError(f"Library scan failed: {exc}") from exc
        await reconcile_downloaded_files(session, series)
        # Explicit one-time search, independent of the ongoing monitor toggle:
        # if the user asks to search now, grab released missing issues after
        # metadata/source linking and disk adoption have completed.
        queued_downloads: int | None = None
        if grab_missing:
            await update_job(session, job_id, phase="searching", progress=0.75)
            try:
                # an explicit one-time search: hunt every missing issue now
                search_notes: list[str] = []
                search_problems: list[str] = []
                queued_downloads = await grab_missing_issues(
                    session, series, values,
                    only_monitored=only_monitored, straggler_cap=None,
                    notes=search_notes, problems=search_problems,
                )
                warnings.extend(search_problems if queued_downloads else search_notes)
            except Exception as exc:
                raise RuntimeError(f"Search failed ({type(exc).__name__})") from exc
        if queued_downloads is not None:
            noun = "download" if queued_downloads == 1 else "downloads"
            warnings.insert(0, f"Queued {queued_downloads} {noun}")
        await update_job(
            session, job_id, status=JobStatus.DONE, phase="complete", progress=1.0,
            detail="; ".join(warnings) if warnings else "Completed successfully",
        )


async def scan_all_series(job_id: int | None = None) -> None:
    """Scan every series' folder to adopt on-disk files (background job)."""
    try:
        await _scan_all_series(job_id)
    except Exception as exc:
        log.exception("Library scan failed")
        async with session_scope() as session:
            await update_job(session, job_id, status=JobStatus.FAILED,
                             phase="failed", error=str(exc))


async def _scan_all_series(job_id: int | None) -> None:
    async with session_scope() as session:
        await update_job(session, job_id, status=JobStatus.RUNNING,
                         phase="scanning", progress=0.0)
        series_ids = [row[0] for row in (await session.execute(select(Series.id))).all()]
    warnings: list[str] = []
    for index, series_id in enumerate(series_ids, start=1):
        try:
            async with series_lock(series_id), session_scope() as session:
                series = await _load_series(session, series_id)
                if series is not None:
                    await scan_series_folder(session, series)
        except Exception as exc:
            warnings.append(f"Series {series_id}: {exc}")
            log.warning("library scan failed for series %d: %s", series_id, exc)
        async with session_scope() as session:
            await update_job(
                session, job_id, phase="scanning",
                progress=index / max(len(series_ids), 1),
                detail=f"Scanned {index} of {len(series_ids)} series",
            )
    async with session_scope() as session:
        await update_job(
            session, job_id, status=JobStatus.FAILED if warnings else JobStatus.DONE,
            phase="partial" if warnings else "complete", progress=1.0,
            detail=f"Scanned {len(series_ids) - len(warnings)} of {len(series_ids)} series",
            error=f"{len(warnings)} scans failed. " + "; ".join(warnings[:5]) if warnings else "",
        )


def _notify_kavita(values: dict[str, str], series: Series) -> None:
    """Ask Kavita to scan the library this series' files live in.

    Kavita names a series from what its parser reads on disk, usually the
    folder name. Comic titles repeat across reboots, so the year-qualified
    names go first — matching "Batman (2016)" avoids having to choose between
    every Batman in the library. Alternate titles may belong to an unrelated
    existing series, so leave them out and discover new folders by library scan.
    """
    if series.root_folder is None:
        return
    from ..library.naming import series_folder

    titles = [
        series.folder_name,
        series_folder(series.title, series.year),
        series.title,
    ]
    seen: set[str] = set()
    ordered = [t for t in titles if t and not (t in seen or seen.add(t))]
    kavita.notify_import(values, series.root_folder_id, series.root_folder.path, ordered)


async def _load_series(session: AsyncSession, series_id: int) -> Series | None:
    from sqlalchemy.orm import selectinload

    result = await session.execute(
        select(Series)
        .options(selectinload(Series.issues), selectinload(Series.source_links),
                 selectinload(Series.root_folder), selectinload(Series.extra_folders))
        .where(Series.id == series_id)
    )
    return result.scalar_one_or_none()


# ------------------------------------------------------------------- grabs

def _release_matches_series(release: SourceRelease, wanted_titles: set[str]) -> bool:
    return release_title_matches(release.title, wanted_titles)


async def find_release_for_issue(
    series: Series, issue: Issue, values: dict[str, str]
) -> tuple[str, SourceRelease] | None:
    """Best release for one issue: (source_name, release), by priority.
    Used by interactive search-driven grabs."""
    links = {sl.source_name: sl for sl in series.source_links}
    for src in registry.enabled_ddl_sources(values):
        link = links.get(src.name)
        if link is None:
            continue
        wanted_titles = release_title_keys(*_titles_of(series), *src.link_titles(link))
        if source_cooldown_remaining(src.name):
            continue
        try:
            releases = await src.list_releases(link.external_id)
        except Exception as exc:
            _source_failed(src.name, exc)
            log.debug("list_releases failed on %s (%s)", src.name, type(exc).__name__)
            continue
        matches = [r for r in releases if release_covers_issue(r, issue, series)
                   and _release_matches_series(r, wanted_titles)]
        if matches:
            return src.name, min(matches, key=lambda r: _year_rank(r, issue))
    return None


class DirectAlreadyQueued(Exception):
    """A concurrent or repeated grab is already in progress."""


async def enqueue_direct(
    session: AsyncSession, series: Series, issue: Issue | None,
    source_name: str, external_id: str, title: str = "",
) -> Download:
    # The manual and automatic paths can both discover a release while
    # waiting on a source. Only one may enqueue it at a time.
    async with _direct_enqueue_lock:
        await _require_not_queued(session, series, source_name, external_id)
        return await _insert_direct(session, series, issue, source_name, external_id, title)


async def _require_not_queued(session: AsyncSession, series: Series, source_name: str, external_id: str) -> None:
    active = await session.scalar(select(Download.id).where(
        Download.kind == DownloadKind.DIRECT, Download.series_id == series.id,
        Download.source_name == source_name, Download.payload == external_id,
        Download.status.in_([DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]),
    ).limit(1))
    if active is not None:
        raise DirectAlreadyQueued("This release is already in the queue.")


async def _insert_direct(
    session: AsyncSession, series: Series, issue: Issue | None,
    source_name: str, external_id: str, title: str,
) -> Download:
    if issue is None and title:
        issue = standalone_issue_for_release(series, title)
    dl = Download(
        series_id=series.id,
        issue_id=issue.id if issue else None,
        kind=DownloadKind.DIRECT,
        status=DownloadStatus.QUEUED,
        title=title or (f"{series.title} #{issue.number:g}" if issue else series.title),
        source_name=source_name,
        payload=external_id,
    )
    session.add(dl)
    session.add(HistoryEvent(
        series_id=series.id, issue_id=issue.id if issue else None, event="grabbed",
        source_name=source_name, detail=external_id,
    ))
    await session.commit()
    return dl


class SuppressedTorrentRelease(ValueError):
    """The release matches a torrent already blocked by the monitor."""


async def submit_torrent(
    magnet: str, values: dict[str, str], *, keep_existing: bool = False,
    blocked_hashes: set[str] | None = None, client_name: str = "qbittorrent",
) -> str:
    """Submit a torrent to its download client and return its v1 info hash.

    Kept separate from the database row creation so a failed torrent can be
    submitted again without replacing its Activity entry. With
    ``keep_existing``, a torrent the client still has (e.g. one whose import
    failed) is tracked again instead of being submitted twice.
    """
    torrent_data = None
    if magnet.startswith(("http://", "https://")):
        magnet, torrent_hash, torrent_data = await fetch_torrent(magnet)
    else:
        torrent_hash = magnet_btih_hex(magnet)
    if not torrent_hash:
        raise ValueError("Torrent must include a valid btih info hash")
    if blocked_hashes and torrent_hash in blocked_hashes:
        raise SuppressedTorrentRelease
    client = create_client(values, client_name)
    try:
        if keep_existing and await client.get_torrent(torrent_hash):
            return torrent_hash
        if client_name == "transmission":
            await client.add_release(
                magnet, torrent_data, torrent_hash, values["transmission_download_dir"],
                keep_existing=keep_existing,
            )
        else:
            category = values["qbittorrent_category"]
            base = await client.default_save_path()
            save_path = category_path(base, category)
            await client.ensure_category(category, save_path)
            if torrent_data is not None:
                await client.add_torrent(torrent_data, category=category, save_path=save_path)
            else:
                await client.add_magnet(magnet, category=category, save_path=save_path)
    finally:
        await client.close()
    return torrent_hash


async def _check_torrent(magnet: str, values: dict[str, str], blocked_hashes: set[str]) -> None:
    """Raise what submitting this release would raise, without submitting it.

    Torrent-file links are not fetched, since indexers can count that as a grab.
    """
    client_name = selected_client(values)
    torrent_hash = magnet_btih_hex(magnet)
    if not torrent_hash and not magnet.startswith(("http://", "https://")):
        raise ValueError("Torrent must include a valid btih info hash")
    if torrent_hash in blocked_hashes:
        raise SuppressedTorrentRelease
    # Only Transmission refuses a torrent it already has.
    if torrent_hash and client_name == "transmission":
        client = create_client(values, client_name)
        try:
            if await client.get_torrent(torrent_hash):
                raise TorrentAlreadyExists("Transmission already has this torrent")
        finally:
            await client.close()


async def enqueue_torrent(
    session: AsyncSession, series: Series | None, magnet: str, title: str, values: dict[str, str],
    source_name: str = "manual", issue: Issue | None = None, *, blocked_hashes: set[str] | None = None,
) -> Download:
    client_name = selected_client(values)
    if client_name is None:
        raise TorrentClientError("No torrent download client is enabled")
    torrent_hash = await submit_torrent(magnet, values, blocked_hashes=blocked_hashes, client_name=client_name)
    dl = Download(
        series_id=series.id if series else None,
        issue_id=issue.id if issue else None,
        kind=DownloadKind.TORRENT,
        status=DownloadStatus.DOWNLOADING,
        title=title,
        source_name=source_name,
        payload=magnet,
        torrent_client=client_name,
        torrent_hash=torrent_hash,
    )
    session.add(dl)
    session.add(HistoryEvent(
        series_id=series.id if series else None, event="grabbed",
        source_name=source_name, detail=title,
    ))
    await session.commit()
    return dl


# ------------------------------------------------------------ DDL downloads

def _download_error_code(exc: Exception) -> str:
    causes = list(error_chain(exc))
    # Local failures take precedence over the transfer they interrupted.
    if any(isinstance(c, LibraryUnavailableError) for c in causes):
        return "library_unavailable"
    if any(isinstance(c, DownloadCancelled) for c in causes):
        return "cancelled"
    if any(isinstance(c, (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.LocalProtocolError)) for c in causes):
        return "source_configuration"
    # An HTTP transport can wrap a raw socket/DNS OSError. Only filesystem
    # errors outside that transport wrapper belong to the local filesystem.
    for cause in causes:
        if isinstance(cause, (httpx.TransportError, ConnectionError, TimeoutError)):
            break
        if isinstance(cause, OSError):
            return "filesystem_error"
    if is_transient_error(exc):
        for cause in causes:
            status = getattr(getattr(cause, "response", None), "status_code", None)
            if status:
                return f"http_{status}"
            if isinstance(cause, TimeoutError) or "timeout" in type(cause).__name__.lower():
                return "timeout"
        return "incomplete_transfer" if any("protocol" in type(c).__name__.lower() for c in causes) else "network_error"
    for cause in causes:
        status = getattr(getattr(cause, "response", None), "status_code", None)
        if status:
            return f"http_{status}"
    message = str(exc).lower()
    if "peer closed" in message or "incomplete transfer" in message:
        return "incomplete_transfer"
    if "no usable download link" in message or "no files downloaded" in message:
        return "no_working_link"
    if "collision" in message:
        return "import_collision"
    if message.startswith("invalid series folder"):
        return "import_error"
    if "invalid" in message or "corrupt" in message:
        return "invalid_archive"
    return "download_error"


def _retryable_download_error(code: str) -> bool:
    if code in {"timeout", "incomplete_transfer", "network_error"}:
        return True
    if code.startswith("http_"):
        try:
            status = int(code.split("_", 1)[1])
        except ValueError:
            return False
        return status in {408, 425, 429} or 500 <= status < 600
    return False


async def _record_direct_failure(
    session: AsyncSession,
    dl: Download,
    series: Series,
    issue: Issue | None,
    exc: Exception,
    values: dict[str, str],
    *, code_override: str | None = None,
) -> None:
    code = code_override or _download_error_code(exc)
    if dl.status == DownloadStatus.IMPORTING and code == "download_error":
        code = "import_error"
    transient = _retryable_download_error(code)
    if transient:
        _source_failed(dl.source_name, exc)
    message = str(exc)[:500] or exc.__class__.__name__
    max_attempts = int(values.get("download_retry_attempts", "4")) + 1
    retry = transient and dl.attempt_count < max_attempts
    dl.transient_error = transient
    dl.error = message
    dl.error_code = code
    if retry:
        delay_minutes = min(2 ** max(dl.attempt_count - 1, 0), 60)
        dl.status = DownloadStatus.QUEUED
        delay_seconds = max(delay_minutes * 60, source_cooldown_remaining(dl.source_name))
        dl.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        event = "retrying"
        detail = f"{message} — retry {dl.attempt_count}/{max_attempts - 1} in {delay_seconds / 60:.0f}m"
    else:
        dl.status = DownloadStatus.FAILED
        dl.next_retry_at = None
        if transient:
            earlier = await session.scalar(select(func.count()).select_from(Download).where(
                Download.id != dl.id,
                Download.series_id == dl.series_id,
                Download.source_name == dl.source_name,
                Download.payload == dl.payload,
                Download.status == DownloadStatus.FAILED,
                Download.transient_error == True,  # noqa: E712
                Download.updated_at >= datetime.now(timezone.utc) - FAILED_GRAB_RETRY_AFTER,
            ))
            dl.transient_error = earlier + 1 < TRANSIENT_GRAB_ATTEMPTS
        event = "failed"
        detail = message
    session.add(HistoryEvent(
        series_id=series.id,
        issue_id=issue.id if issue else None,
        event=event,
        source_name=dl.source_name,
        detail=detail,
    ))
    await session.commit()


async def process_direct_queue() -> None:
    """Processes all queued DDL downloads, one release at a time."""
    while True:
        async with session_scope() as session:
            result = await session.execute(
                select(Download)
                .where(Download.kind == DownloadKind.DIRECT,
                       Download.status == DownloadStatus.QUEUED,
                       or_(Download.next_retry_at.is_(None),
                           Download.next_retry_at <= datetime.now(timezone.utc)))
                .order_by(Download.id)
                .limit(1)
            )
            dl = result.scalar_one_or_none()
            if dl is None:
                return
            await _run_direct_download(session, dl)


async def _run_direct_download(session: AsyncSession, dl: Download) -> None:
    # A cancellation belongs to one active attempt, never to a queued retry.
    if download_is_active(dl.id):
        return
    _active_downloads[dl.id] = Event()
    try:
        async with AsyncExitStack() as import_stack:
            await _run_direct_attempt(session, dl, import_stack)
    finally:
        _active_downloads.pop(dl.id, None)


async def _run_direct_attempt(
    session: AsyncSession, dl: Download, import_stack: AsyncExitStack,
) -> None:
    values = await registry.apply_settings(session)
    await session.refresh(dl)
    if dl.status != DownloadStatus.QUEUED or _is_cancelled(dl.id):
        return
    series = await _load_series(session, dl.series_id) if dl.series_id else None
    issue = await session.get(Issue, dl.issue_id) if dl.issue_id else None
    source = registry.configured_ddl_sources(values).get(dl.source_name)
    if series is None or source is None:
        dl.status = DownloadStatus.FAILED
        dl.error = "series/source no longer exists"
        dl.error_code = "missing_series_or_source"
        await session.commit()
        return

    if not registry.is_source_enabled(values, dl.source_name):
        await _record_direct_failure(session, dl, series, issue,
            ValueError("source is disabled; enable it before retrying"), values,
            code_override="source_disabled")
        return
    root = series.root_folder.path if series.root_folder else None
    if not root:
        await _record_direct_failure(session, dl, series, issue,
            ValueError("series has no root folder configured"), values,
            code_override="missing_root_folder")
        return

    unavailable = await library_root_unavailable(session, series)
    if unavailable:
        await _record_direct_failure(
            session, dl, series, issue, LibraryUnavailableError(unavailable), values,
        )
        return
    if cooldown := source_cooldown_remaining(dl.source_name):
        dl.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=cooldown)
        await session.commit()
        return
    expect_content = await root_expects_content(session, series)

    def check_library() -> None:
        require_root_available(Path(root), expect_content)

    dl.status = DownloadStatus.DOWNLOADING
    dl.attempt_count += 1
    dl.progress = 0.0
    dl.next_retry_at = None
    dl.error = ""
    dl.error_code = ""
    dl.transient_error = False
    await session.commit()

    last_progress_commit = 0.0

    async def on_progress(done: int, total: int) -> None:
        nonlocal last_progress_commit
        if _is_cancelled(dl.id):
            raise DownloadCancelled("removed by user")
        progress = min(done / total, 1.0) if total > 0 else dl.progress
        now = time.monotonic()
        if now - last_progress_commit >= 1.0 or progress >= 1.0:
            # Leave no pending progress UPDATE between commits. An ORM read
            # would autoflush it and hold the write lock across the next slow
            # download chunk, blocking settings saves and other jobs.
            dl.progress = progress
            last_progress_commit = now
            await session.commit()

    def should_cancel() -> bool:
        check_library()
        return _is_cancelled(dl.id)

    payload_dir: Path | None = None
    try:
        payload_dir = await download_release(
            source, dl.payload, staging_dir(values),
            progress_cb=on_progress, cancel_cb=should_cancel,
        )
        # Hold through all later awaits, cleanup and completion bookkeeping.
        await import_stack.enter_async_context(importing_download(dl.id))
        await session.refresh(dl)
        if dl.status == DownloadStatus.FAILED or _is_cancelled(dl.id):
            dl.status = DownloadStatus.FAILED
            dl.error = dl.error or "removed by user"
            await session.commit()
            return
        check_library()
        dl.status = DownloadStatus.IMPORTING
        await session.commit()
        if issue is not None and values.get("metron_enabled") == "true" and metron.enabled:
            try:
                if await metron.enrich_issue(issue):
                    await session.commit()
            except Exception as exc:
                log.warning("Metron issue enrichment failed for %s: %s", issue.id, exc)
        if _is_cancelled(dl.id):
            raise DownloadCancelled("removed by user")
        imported = await _import_download_payload(dl.id,
            payload_dir, series, list(series.issues), Path(root),
            values["naming_template"], force_issue=issue, move=True,
            check_library=check_library,
        )
    except DownloadCancelled as exc:
        await _record_direct_failure(session, dl, series, issue, exc, values)
        return
    except Exception as exc:
        log.exception("DDL download %d failed", dl.id)
        if isinstance(exc, OSError):
            reason = root_unavailable(Path(root), expect_content)
            if reason:
                exc = LibraryUnavailableError(reason)
        code = _download_error_code(exc)
        if payload_dir is not None and code in {"import_collision", "invalid_archive"}:
            try:
                kept = await run_in_threadpool(quarantine_payload, payload_dir, values, dl.id)
                payload_dir = None
                exc = RuntimeError(f"{exc}{QUARANTINE_PATH_PREFIX}{kept}")
            except OSError as quarantine_error:
                log.warning("could not quarantine failed payload: %s", quarantine_error)
        await _record_direct_failure(session, dl, series, issue, exc, values)
        return
    finally:
        if payload_dir is not None:
            await run_in_threadpool(shutil.rmtree, payload_dir, ignore_errors=True)

    covered_count = await _mark_imported(session, series, imported, dl)
    dl.undelivered = undelivered_issues(dl, list(series.issues), imported)
    needs_attention, detail = _import_result(imported, dl.title, covered_count)
    dl.status = DownloadStatus.NEEDS_ATTENTION if needs_attention else DownloadStatus.DONE
    dl.progress = 1.0
    dl.next_retry_at = None
    dl.error = ""
    dl.error_code = ""
    session.add(HistoryEvent(
        series_id=series.id, issue_id=issue.id if issue else None,
        event="needs_attention" if needs_attention else "imported",
        source_name=dl.source_name,
        detail=detail,
    ))
    await session.commit()
    if covered_count:
        notifications.notify_import(values, series.id, f"{covered_count} issue(s) from {dl.title}")
        _notify_kavita(values, series)


def _import_result(imported: list[ImportedFile], title: str, covered_count: int) -> tuple[bool, str]:
    """Return whether manual matching is needed and a summary for history."""
    kept = [item for item in imported if item.status == "kept_existing"]
    placed = len(imported) - len(kept)
    # An entirely owned pack is complete. Skips alone can't resolve unmatched files.
    needs_attention = covered_count == 0 and (placed > 0 or not kept)
    action = " need manual matching" if needs_attention else ""
    detail = f"{placed} file(s){action} from {title}"
    if kept:
        labels = [issue.display_number or f"{issue.number:g}" for item in kept for issue in item.covered]
        detail += ". Kept existing library files for " + ", ".join(f"#{label}" for label in labels)
    return needs_attention, detail


def undelivered_issues(
    download: Download, issues: list[Issue], imported: Sequence[ImportedFile] = (),
) -> list[int]:
    """Issues this release advertised that its files did not provide."""
    advertised = _download_covered_issue_ids(download, issues) or set()
    delivered = {issue.id for item in imported for issue in item.covered}
    owned = {issue.id for issue in issues if issue.downloaded}
    return sorted(advertised - delivered - owned)


async def _mark_imported(session: AsyncSession, series: Series, imported: list, download: Download | None = None) -> int:
    marked: set[int] = set()
    for item in imported:
        if item.status == "kept_existing":
            continue
        covered = list(item.covered)
        if not covered and item.volume is not None:
            # a volume archive covers every issue assigned to that volume
            covered = [i for i in series.issues if i.volume == item.volume]
        for issue in covered:
            was_same_file = issue.file_path == str(item.dest)
            if issue.file_mapped and issue.file_path and Path(issue.file_path).exists():
                if was_same_file:
                    marked.add(issue.id)
                continue
            state = {"downloaded": True, "file_path": str(item.dest), "file_mapped": False, "file_confirmed": False}
            if item.status != "duplicate":
                state.update(file_source=download.source_name if download else "",
                             file_download_id=download.id if download else None)
            elif not was_same_file:
                # The existing file was not written by this download.
                state.update(file_source="", file_download_id=None)
            updated = await update_file_state(session, issue, **state)
            # A concurrent scan can already have adopted this same archive.
            if updated or (issue.downloaded and issue.file_path == state["file_path"]):
                marked.add(issue.id)
    return len(marked)


# --------------------------------------------------------------- torrent sync

SYNCED_TORRENT_STATUSES = (
    DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING,
)


async def _update_if_still_synced(session: AsyncSession, dl: Download, **values) -> bool:
    """Commit a status transition only if the torrent is still in the queue.

    qBittorrent calls yield while the API can remove this download in another
    session. Check and write in one UPDATE so the stale ORM row cannot undo a
    removal that committed first.
    """
    result = await session.execute(
        update(Download)
        .where(Download.id == dl.id, Download.status.in_(SYNCED_TORRENT_STATUSES))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if result.rowcount != 1:
        return False
    # Keep subsequent ORM writes diffed against the committed transition.
    await session.refresh(dl, list(values))
    return True


def _torrent_files(save_path: str, names: list[str]) -> list[Path]:
    """Resolve the client's relative file names without escaping its save path."""
    if not names:
        raise ValueError("torrent has no files selected for import")
    if not save_path or not Path(save_path).is_absolute():
        raise ValueError("torrent has no absolute save path; cannot scope its files safely")
    root = Path(save_path).resolve()
    files = []
    for name in names:
        relative = PurePosixPath(name)
        if (not name or relative.is_absolute() or ".." in relative.parts
                or "\\" in name or PureWindowsPath(name).drive):
            raise ValueError("torrent file list contains an unsafe path")
        path = root.joinpath(*relative.parts).resolve()
        if not path.is_relative_to(root):
            raise ValueError("torrent file list escapes its save path")
        files.append(path)
    return files


async def sync_torrent_clients() -> list[str]:
    failed = []
    for name, label in CLIENT_NAMES.items():
        try:
            await sync_torrents(name)
        except TorrentClientError as exc:
            failed.append(label)
            log.warning("Could not sync %s torrents: %s", label, exc)
        except Exception as exc:
            # Unexpected failures can contain daemon responses or credentials.
            # Each backend uses a separate DB session and can retry next pass.
            failed.append(label)
            log.error("Could not sync %s torrents (%s)", label, type(exc).__name__)
    return failed


async def sync_torrents(client_name: str) -> None:
    async with session_scope() as session:
        values = await registry.apply_settings(session)
        if not client_enabled(values, client_name):
            return
        result = await session.execute(
            select(Download).where(
                Download.kind == DownloadKind.TORRENT,
                Download.torrent_client == client_name,
                Download.status.in_(SYNCED_TORRENT_STATUSES),
            )
        )
        downloads = result.scalars().all()
        if not downloads:
            return
        client = create_client(values, client_name)
        try:
            for dl in downloads:
                torrent_hash = normalize_btih(dl.torrent_hash) or magnet_btih_hex(dl.payload)
                if not torrent_hash:
                    if dl.error_code != "missing_hash":
                        await _update_if_still_synced(
                            session, dl, error_code="missing_hash",
                            error="Missing torrent hash. Check the transfer in the client before removing this entry.",
                        )
                    continue
                dl.torrent_hash = torrent_hash
                torrent = await client.get_torrent(torrent_hash)
                if torrent is None:
                    if dl.error_code != "missing_torrent":
                        await _update_if_still_synced(
                            session, dl, error_code="missing_torrent",
                            error=f"{CLIENT_NAMES[client_name]} did not report this torrent. Pullarr will check again.",
                        )
                    continue
                dl.progress = torrent.progress
                if torrent.is_complete and not torrent.save_path:
                    await _update_if_still_synced(
                        session, dl, status=DownloadStatus.DOWNLOADING,
                        error="waiting for the torrent client to report a save path",
                        error_code="content_unavailable",
                    )
                    continue
                if torrent.is_complete and torrent.content_path:
                    try:
                        files = _torrent_files(
                            torrent.save_path, await client.torrent_files(torrent.hash),
                        )
                    except TorrentClientError as exc:
                        await _update_if_still_synced(
                            session, dl, status=DownloadStatus.DOWNLOADING,
                            error=f"waiting for torrent file list: {exc}", error_code="content_unavailable",
                        )
                        continue
                    except ValueError as exc:
                        await _update_if_still_synced(
                            session, dl, status=DownloadStatus.FAILED,
                            error=str(exc)[:500], error_code="invalid_payload",
                        )
                        continue
                    async with importing_download(dl.id):
                        if not await _update_if_still_synced(
                            session, dl, status=DownloadStatus.IMPORTING,
                        ):
                            log.info("torrent download %d left the queue during sync; "
                                     "not importing it", dl.id)
                            continue
                        await _import_torrent(
                            session, dl, Path(torrent.content_path), values, files=files,
                        )
                elif dl.error_code in {"missing_torrent", "missing_hash", "content_unavailable", "library_unavailable"}:
                    await _update_if_still_synced(
                        session, dl, status=DownloadStatus.DOWNLOADING, error="", error_code="",
                    )
                else:
                    await session.commit()
        finally:
            await client.close()


async def _import_torrent(
    session: AsyncSession, dl: Download, content_path: Path, values: dict[str, str],
    *, files: list[Path] | None = None,
) -> None:
    series = await _load_series(session, dl.series_id) if dl.series_id else None
    if series is None or not series.root_folder:
        dl.status = DownloadStatus.FAILED
        dl.error = "torrent has no linked series/root folder; import manually"
        await session.commit()
        return
    unavailable = await library_root_unavailable(session, series)
    if unavailable:
        dl.status = DownloadStatus.DOWNLOADING
        dl.error = f"waiting for the library: {unavailable}"[:500]
        dl.error_code = "library_unavailable"
        await session.commit()
        return
    expect_content = await root_expects_content(session, series)
    if not await run_in_threadpool(content_path.exists):
        # The client path may not be mounted here yet.
        dl.status = DownloadStatus.DOWNLOADING
        dl.error_code = "content_unavailable"
        dl.error = f"content path not found: {content_path}"
        await session.commit()
        return
    try:
        imported = await _import_download_payload(dl.id,
            content_path, series, list(series.issues), Path(series.root_folder.path),
            values["naming_template"],
            force_issue=next((i for i in series.issues if i.id == dl.issue_id), None),
            files=files,
            check_library=lambda: require_root_available(
                Path(series.root_folder.path), expect_content,
            ),
        )
    except LibraryUnavailableError as exc:
        dl.status = DownloadStatus.DOWNLOADING
        dl.error = f"waiting for the library: {exc}"[:500]
        dl.error_code = "library_unavailable"
        await session.commit()
        return
    except Exception as exc:
        reason = (root_unavailable(Path(series.root_folder.path), expect_content)
                  if isinstance(exc, OSError) else "")
        if reason:
            dl.status = DownloadStatus.DOWNLOADING
            dl.error = f"waiting for the library: {reason}"[:500]
            dl.error_code = "library_unavailable"
            await session.commit()
            return
        if isinstance(exc, FileNotFoundError):
            dl.status = DownloadStatus.DOWNLOADING
            dl.error = f"torrent content moved during import; retrying: {exc}"[:500]
            dl.error_code = "content_unavailable"
            await session.commit()
            return
        log.exception("torrent import %d failed", dl.id)
        dl.status = DownloadStatus.FAILED
        dl.error = str(exc)[:500]
        dl.error_code = _download_error_code(exc)
        await session.commit()
        return
    covered_count = await _mark_imported(session, series, imported, dl)
    dl.undelivered = undelivered_issues(dl, list(series.issues), imported)
    needs_attention, detail = _import_result(imported, dl.title, covered_count)
    dl.status = DownloadStatus.NEEDS_ATTENTION if needs_attention else DownloadStatus.DONE
    dl.error = ""
    dl.error_code = ""
    dl.progress = 1.0
    session.add(HistoryEvent(
        series_id=series.id,
        event="needs_attention" if needs_attention else "imported",
        source_name=dl.source_name or "torrent",
        detail=detail,
    ))
    await session.commit()
    if covered_count:
        notifications.notify_import(values, series.id, f"{covered_count} issue(s) from {dl.title}")
        _notify_kavita(values, series)


# ------------------------------------------------------------ monitor loop

def _releasable(issue: Issue) -> bool:
    """Only hunt issues that are actually out (or undated)."""
    return is_released(issue.released_at)


def _download_covered_issue_ids(download: Download, issues: list[Issue]) -> set[int] | None:
    """Issue ids reserved by an active download.

    None means a series-level pack is in flight and coverage is unknown.
    """
    if download.issue_id is None:
        return None
    covered = {download.issue_id}
    issue_range = parse_issue_range(download.title)
    if issue_range is not None:
        lo, hi = issue_range
        covered.update(issue.id for issue in issues if lo <= issue.number <= hi)
    volume_span = collected_volume_span(download.title)
    if volume_span is not None:
        lo, hi = volume_span
        covered.update(issue.id for issue in issues
                       if is_collected_entry(issue) and lo <= issue.number <= hi)
    return covered


def _torrent_matches(release, queries, series, issue, failed_releases) -> bool:
    # A feed can ignore q. Require an entire rendered title/number query,
    # a compatible publication year and the correct edition.
    if release.seeders < 1 or (release.source_name, release.magnet) in failed_releases:
        return False
    title = " " + normalize_title(release.title) + " "
    if not any(" " + normalize_title(q) + " " in title for q in queries):
        return False
    distance = year_distance(issue, parse_year(release.title), publication_span(release.title))
    return (distance is None or distance <= 1) and release_matches_edition(release.title, issue, series)


async def grab_missing_issues(
    session: AsyncSession, series: Series, values: dict[str, str],
    only_monitored: bool = True,
    straggler_cap: int | None = ISSUE_SEARCH_CAP,
    notes: list[str] | None = None,
    problems: list[str] | None = None,
    grabs: list[dict] | None = None,
    dry_run: bool = False,
) -> int:
    """Queue missing released issues from linked DDL sources.

    Shared by the scheduled monitor and the add-time refresh path, so a newly
    added monitored series starts pulling available issues as soon as its
    source links and issue list exist when the user requests a one-time
    search. The scheduled monitor keeps `only_monitored=True`; add-time
    search uses `False` because it is an explicit user action.

    `straggler_cap` bounds the targeted per-issue searches in one pass; the
    recurring monitor keeps the default so its hourly footprint stays small,
    while explicit one-time searches pass None to hunt every missing issue
    (still paced by the source's rate limiter).

    `notes`, when given, collects plain-language reasons nothing was queued
    (unlinked or failing sources, releases that matched no missing issue) so
    an explicit search can tell the user why it came back empty.

    `grabs`, when given, collects each chosen release. With `dry_run` the
    choice is made the same way, but nothing is queued or saved."""
    def note(message: str, *, problem: bool = False) -> None:
        if notes is not None and message not in notes:
            notes.append(message)
        if problem and problems is not None and message not in problems:
            problems.append(message)

    if series.root_folder is None:
        log.warning("Not grabbing for %r: it has no root folder", series.title)
        note("Not searched: the series has no root folder", problem=True)
        return 0
    reason = await library_root_unavailable(session, series)
    if reason:
        log.warning("Not grabbing for %r: %s", series.title, reason)
        note(f"Not searched: {reason}", problem=True)
        return 0
    if only_monitored and not series.monitored:
        return 0
    # active downloads for this series → don't double-grab
    result = await session.execute(
        select(Download).where(
            Download.series_id == series.id,
            Download.status.in_([DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING,
                                 DownloadStatus.IMPORTING]),
        )
    )
    active: set[int] = set()
    for dl in result.scalars().all():
        covered = _download_covered_issue_ids(dl, list(series.issues))
        if covered is None:
            # a series-level download (a pack/TPB) is in flight — its issue
            # coverage is unknown until it imports, so grabbing per-issue now
            # would duplicate everything
            log.info("monitor: %r has a series-level download in flight; skipping grabs",
                     series.title)
            note("Not searched: a download for this series is still in progress")
            return 0
        active.update(covered)
    wanted = [
        i for i in series.issues
        if (i.monitored or not only_monitored) and not i.downloaded and i.id not in active
        and _releasable(i)
    ]
    if not wanted:
        note(NOTHING_TO_SEARCH)
        return 0

    # Explicit blocklisting suppresses a release indefinitely. Exhausted
    # permanent failures keep their 24-hour suppression. Transient failures
    # expire after two hours, escalating after repeated exhausted attempts.
    result = await session.execute(
        select(Download).where(
            Download.series_id == series.id,
            Download.status.in_([DownloadStatus.FAILED, DownloadStatus.NEEDS_ATTENTION]),
        )
    )
    failed_downloads = result.scalars().all()
    now = datetime.now(timezone.utc)
    # An unmatched payload is already on disk. Allow other releases while
    # this one waits for manual mapping, including a pack with no issue ID.
    suppressed = [dl for dl in failed_downloads
                  if dl.status == DownloadStatus.NEEDS_ATTENTION or failed_release_blocks(dl, now)]
    failed_releases = {(dl.source_name, dl.payload) for dl in suppressed if dl.payload}
    failed_torrent_hashes = {
        info_hash
        for dl in suppressed
        if dl.kind == DownloadKind.TORRENT
        and (info_hash := normalize_btih(dl.torrent_hash) or magnet_btih_hex(dl.payload))
    }

    # A finished release can lack issues its title promised. Fetching it again
    # cannot fill those gaps, though it can restore an issue it did provide.
    exhausted: dict[tuple[str, str], set[int]] = {}
    # Prowlarr's download links differ in every answer, so torrents are also
    # told apart by their hash.
    exhausted_hashes: dict[str, set[int]] = {}
    for dl in (await session.scalars(select(Download).where(
        Download.series_id == series.id, Download.status == DownloadStatus.DONE,
    ))).all():
        if dl.undelivered and dl.payload:
            exhausted.setdefault((dl.source_name, dl.payload), set()).update(dl.undelivered)
            if info_hash := normalize_btih(dl.torrent_hash):
                exhausted_hashes.setdefault(info_hash, set()).update(dl.undelivered)

    links = {sl.source_name: sl for sl in series.source_links}
    if straggler_cap and len(wanted) > straggler_cap:
        # Rotate the bounded fallback across the backlog, even after restart.
        offset = (series.search_offset or 0) % len(wanted)
        wanted = wanted[offset:] + wanted[:offset]
        if not dry_run:
            series.search_offset = (offset + straggler_cap) % len(wanted)
    remaining = {i.id: i for i in wanted}
    queued = 0
    ddl_sources = registry.enabled_ddl_sources(values)
    indexers = registry.enabled_torrent_indexers(values) if selected_client(values) is not None else []
    if not ddl_sources and not indexers:
        note("No download source is enabled (Settings → Sources)", problem=True)
    for src in ddl_sources:
        if not remaining:
            break
        link = links.get(src.name)
        if link is None:
            # expected of a fallback that is linked by hand or lacks the series
            note(f"{src.label}: not linked to this series (use Edit sources to pick its listing)",
                 problem=not src.complete_listing)
            continue
        wanted_titles = release_title_keys(*_titles_of(series), *src.link_titles(link))

        if cooldown := source_cooldown_remaining(src.name):
            note(f"{src.label}: skipped, pausing for {max(1, round(cooldown / 60))} min after a source error", problem=True)
            continue
        # one series-wide search, then match all wanted numbers
        try:
            releases = await src.list_releases(link.external_id)
        except Exception as exc:
            _source_failed(src.name, exc)
            log.debug("monitor: %s list failed (%s)", src.name, type(exc).__name__)
            note(f"{src.label}: search failed ({failure_reason(exc)})", problem=True)
            continue
        seen = {r.external_id for r in releases}
        missing_before = len(remaining)
        source_queued = await _grab_matches(session, series, src.name, releases,
                                            remaining, wanted_titles, failed_releases, exhausted,
                                            grabs=grabs, dry_run=dry_run)
        queued += source_queued

        # targeted per-issue searches for stragglers (older issues that fell
        # off the recent-posts pages), capped per pass
        for issue in [] if src.complete_listing else list(remaining.values())[:straggler_cap]:
            if issue.id not in remaining:  # earlier query found a pack
                continue
            query = f"{link.external_id} {issue.display_number or f'{issue.number:g}'}"
            try:
                results = await src.search_releases(query)
            except Exception as exc:
                _source_failed(src.name, exc)
                log.debug("monitor: %s search failed (%s)", src.name, type(exc).__name__)
                # A transient failure must not be repeated for every issue.
                if source_cooldown_remaining(src.name):
                    note(f"{src.label}: search failed ({failure_reason(exc)}), stopped early", problem=True)
                    break
                note(f"{src.label}: issue lookup failed ({failure_reason(exc)})", problem=True)
                continue
            seen.update(r.external_id for r in results)
            found = await _grab_matches(session, series, src.name, results,
                                        remaining, wanted_titles, failed_releases, exhausted,
                                            grabs=grabs, dry_run=dry_run)
            source_queued += found
            queued += found
        if not source_queued:
            skipped = sum((src.name, payload) in failed_releases for payload in seen)
            if skipped:
                note(f"{src.label}: {skipped} of {len(seen)} releases blocked, recently failed or awaiting "
                     "manual matching. Check Activity → Failed and Queue.")
                continue
            spent = sum(bool(exhausted.get((src.name, payload), set()) & remaining.keys()) for payload in seen)
            if spent:
                note(f"{src.label}: {spent} of {len(seen)} releases already downloaded without the missing "
                     "issues. Use Interactive search on an issue to fetch one again.")
                continue
            noun = "release" if len(seen) == 1 else "releases"
            note(f"{src.label}: {len(seen)} {noun} found, none covered the "
                 f"{missing_before} missing issue{'' if missing_before == 1 else 's'}")
    if indexers:
        from ..sources.queries import search_queries, search_variants
        for indexer in indexers:
            if not remaining:
                break
            if source_cooldown_remaining(indexer.name):
                note(f"{indexer.name}: skipped, pausing after an indexer error", problem=True)
                continue
            templates = series.search_templates or values.get("torrent_query_templates", "{series} {issue}")
            if not all("{series}" in t and "{issue" in t for t in templates.splitlines() if t.strip()):
                note(f"{indexer.name}: automatic search needs series and issue in each query template", problem=True)
                continue
            indexer_missing = len(remaining)
            for issue in list(remaining.values())[:straggler_cap]:
                queries = search_queries(series, issue, values)
                blocked_hashes = failed_torrent_hashes | {
                    info_hash for info_hash, missing in exhausted_hashes.items() if issue.id in missing}
                try:
                    try:
                        torrents = await search_variants(
                            indexer, queries,
                            accept=lambda r: (
                                issue.id not in exhausted.get((r.source_name, r.magnet), ())
                                and _torrent_matches(r, queries, series, issue, failed_releases)
                            ),
                        )
                    except Exception as exc:
                        _source_failed(indexer.name, exc)
                        if source_cooldown_remaining(indexer.name):
                            note(f"{indexer.name}: lookup failed ({type(exc).__name__}), stopped early", problem=True)
                            break
                        raise
                    for release in sorted(torrents, key=lambda r: r.seeders, reverse=True):
                        try:
                            if dry_run:
                                await _check_torrent(release.magnet, values, blocked_hashes)
                            else:
                                await enqueue_torrent(
                                    session, series, release.magnet, release.title, values,
                                    source_name=release.source_name, issue=issue,
                                    blocked_hashes=blocked_hashes,
                                )
                        except (SuppressedTorrentRelease, TorrentAlreadyExists):
                            continue
                        except ValueError:
                            log.warning("Skipping invalid torrent metadata from %s", indexer.name)
                            continue
                        remaining.pop(issue.id, None)
                        if grabs is not None:
                            grabs.append(_grab_record("torrent", release.source_name, release.title, [issue]))
                        queued += 1
                        break
                except Exception as exc:
                    log.warning("Torznab search/grab failed for series %d: %s", series.id, type(exc).__name__)
                    note(f"{indexer.name}: search failed ({type(exc).__name__})", problem=True)
            if len(remaining) == indexer_missing:
                note(f"{indexer.name}: no torrent matched the {indexer_missing} missing "
                     f"issue{'' if indexer_missing == 1 else 's'}")
    if queued and not dry_run:
        log.info("Queued %d missing issue(s) for %r", queued, series.title)
    return queued


def _grab_record(kind: str, source: str, title: str, issues: list[Issue]) -> dict:
    return {"title": title, "source": source, "kind": kind,
            "issues": [i.display_number or f"{i.number:g}" for i in sorted(issues, key=lambda i: i.number)]}


@dataclass
class MonitorResult:
    total: int = 0
    checked: int = 0
    skipped: int = 0
    queued: int = 0
    warnings: int = 0
    failed: int = 0
    metadata_due: int = 0
    cancelled: bool = False
    # {"series_id", "title", "grabs", "problems", "notes"} for each series
    # with something to report. Quiet series only appear in the counts.
    items: list[dict] = field(default_factory=list)

    def record(self, series_id: int, title: str, *, grabs=(), problems=(), notes=()) -> None:
        if not (grabs or problems or notes):
            return
        if not self.items or self.items[-1]["series_id"] != series_id:
            self.items.append({"series_id": series_id, "title": title, "grabs": [], "problems": [], "notes": []})
        item = self.items[-1]
        item["grabs"].extend(grabs)
        item["problems"].extend(problems)
        item["notes"].extend(notes)

    def summary(self) -> str:
        counts = (f"{self.checked} checked, {self.skipped} skipped, {self.queued} downloads queued, "
                  f"{self.warnings} with warnings, {self.failed} failed")
        examples = [f"{item['title']} — {item['problems'][0]}" for item in self.items if item["problems"]]
        return " · ".join([counts, *examples[:3]])

    def saved(self) -> dict:
        return {key: getattr(self, key) for key in
                ("total", "checked", "skipped", "queued", "warnings", "failed", "items")}


async def monitor_all() -> MonitorResult:
    """Check every monitored series and queue what is missing."""
    async with session_scope() as session:
        run_id = await monitor_runs.start_run(session, preview=False)
    token = background_check.set(True)
    try:
        return await _monitor_pass(run_id, preview=False)
    finally:
        background_check.reset(token)


async def preview_monitor(run_id: int) -> None:
    """Make the choices of the next pass without queueing or saving them."""
    try:
        await _monitor_pass(run_id, preview=True)
    except Exception:
        log.exception("Monitor preview failed")  # recorded on the run


async def _monitor_pass(run_id: int, *, preview: bool) -> MonitorResult:
    result = MonitorResult()
    stop = monitor_runs.active[run_id]
    outcome: dict = {"status": "failed", "note": "Stopped by an unexpected error. Check the server log."}
    try:
        await _check_series(run_id, result, stop, preview)
        outcome = {"status": "warning" if result.failed or result.warnings else "done", "note": ""}
        if result.cancelled:
            outcome = {"status": "cancelled", "note": "Stopped before every series was checked."}
        elif result.metadata_due:
            outcome["note"] = (f"{result.metadata_due} series will refresh metadata first, "
                               "so the real pass may find newly listed issues.")
        return result
    except asyncio.CancelledError:
        outcome = {"status": "interrupted", "note": "Pullarr stopped before this finished."}
        raise
    finally:
        monitor_runs.active.pop(run_id, None)
        async with session_scope() as session:
            await monitor_runs.save_run(
                session, run_id, {**result.saved(), **outcome, "finished_at": utcnow()}, prune=True)


async def _check_series(run_id: int, result: MonitorResult, stop: Event, preview: bool) -> None:
    """One failed series must not starve the rest of the library."""
    async with session_scope() as session:
        series_ids = (await session.scalars(
            select(Series.id).where(Series.monitored.is_(True)).order_by(Series.id)
        )).all()

    result.total = len(series_ids)
    saved_at = 0.0
    for index, series_id in enumerate(series_ids):
        if stop.is_set():
            result.cancelled = True
            break
        if time.monotonic() - saved_at >= 2:
            async with session_scope() as session:
                await monitor_runs.save_run(session, run_id, result.saved())
            saved_at = time.monotonic()
        lock = series_lock(series_id)
        if lock.locked() and not preview:
            result.skipped += 1
            continue
        title = f"Series {series_id}"
        try:
            # A preview only reads, so it must not hold up work on the series.
            async with nullcontext() if preview else lock, session_scope() as session:
                values = await registry.apply_settings(session)
                if values.get("monitor_enabled") == "false" and not preview:
                    result.skipped += len(series_ids) - index
                    break
                series = await _load_series(session, series_id)
                if series is None or not series.monitored or not _monitor_due(series, values):
                    result.skipped += 1
                    continue
                title = series.title
                if preview:
                    await _preview_series(session, series, values, result)
                else:
                    await _monitor_series(session, series, values, result)
                result.checked += 1
        except Exception as exc:
            result.failed += 1
            reason = "Library unavailable" if isinstance(exc, LibraryUnavailableError) else type(exc).__name__
            result.record(series_id, title, problems=[reason])
            log.exception("Monitor %s failed for series %d", "preview" if preview else "pass", series_id)


async def _preview_series(
    session: AsyncSession, series: Series, values: dict[str, str], result: MonitorResult,
) -> None:
    # Detached rows can be changed freely: no flush or commit can save them.
    session.expunge_all()
    result.metadata_due += metadata_refresh_due(series)
    problems: list[str] = []
    notes: list[str] = []
    grabs: list[dict] = []
    await link_sources(session, series, values, save=False)
    await scan_series_folder(session, series, save=False)
    await grab_missing_issues(session, series, values, notes=notes, problems=problems, grabs=grabs, dry_run=True)
    result.queued += len(grabs)
    result.warnings += bool(problems)
    result.record(series.id, series.title, grabs=grabs, problems=problems,
                  notes=[n for n in notes if n not in problems and n != NOTHING_TO_SEARCH])


def _monitor_due(series: Series, values: dict[str, str]) -> bool:
    # Finished status is inferred, so slow down complete series without
    # silently unmonitoring them.
    if (series.status in (SeriesStatus.FINISHED, SeriesStatus.CANCELLED)
            and series.issues and all(issue.downloaded for issue in series.issues)
            and series.last_monitored_at is not None):
        days = int(values.get("finished_series_check_days", "7"))
        return datetime.now(timezone.utc) - series.last_monitored_at >= timedelta(days=days)
    return True


async def _monitor_series(
    session: AsyncSession, series: Series, values: dict[str, str], result: MonitorResult,
) -> None:
    problems: list[str] = []
    grabs: list[dict] = []
    if metadata_refresh_due(series):
        try:
            await refresh_series_metadata(session, series)
            await update_issues(session, series)
            series.metadata_refreshed_at = datetime.now(timezone.utc)
            await session.commit()
            if values.get("metron_enabled") == "true" and metron.enabled:
                await metron.enrich_series(series)
                await session.commit()
        except Exception as exc:
            problems.append(f"Metadata refresh failed ({type(exc).__name__})")
            log.warning("Monitor metadata refresh failed for %r: %s", series.title, exc)
    await link_sources(session, series, values)
    await scan_series_folder(session, series)
    series_id, title = series.id, series.title
    try:
        await grab_missing_issues(session, series, values, problems=problems, grabs=grabs)
        series.last_monitored_at = datetime.now(timezone.utc)
        await session.commit()
        result.warnings += bool(problems)
    finally:
        # A later failure does not undo downloads that were already queued.
        result.queued += len(grabs)
        result.record(series_id, title, grabs=grabs, problems=problems)


def _year_rank(release: SourceRelease, issue: Issue) -> int:
    # Exact evidence beats a near year, which beats an undated post.
    distance = year_distance(issue, release.year, release.year_span)
    return distance if distance is not None else 2


async def _grab_matches(
    session: AsyncSession,
    series: Series,
    source_name: str,
    releases: list[SourceRelease],
    remaining: dict[int, Issue],
    wanted_titles: set[str],
    failed_releases: set[tuple[str, str]] | None = None,
    exhausted: dict[tuple[str, str], set[int]] | None = None,
    *,
    grabs: list[dict] | None = None,
    dry_run: bool = False,
) -> int:
    """Enqueue every release that matches a still-wanted issue. A multi-issue
    bundle ("#1-3") is grabbed once and covers all wanted issues in its span.
    Returns the number of downloads queued."""
    queued = 0
    failed_releases = failed_releases or set()
    candidates = []
    for r in releases:
        if (source_name, r.external_id) in failed_releases:
            continue
        if not _release_matches_series(r, wanted_titles):
            continue
        # issues this release would satisfy: a single number, a whole span,
        # or a variant point issue matched by display number
        spent = (exhausted or {}).get((source_name, r.external_id), ())
        covered = {key: i for key, i in remaining.items()
                   if key not in spent and release_covers_issue(r, i, series)}
        if covered:
            rank = max(_year_rank(r, i) for i in covered.values())
            candidates.append((rank, r, covered))
    # Keep source order for ties. Do not let an undated single posted more
    # recently take priority over the issue's known publication year.
    for _, r, matches in sorted(candidates, key=lambda item: item[0]):
        covered = [remaining.pop(key) for key in matches if key in remaining]
        if not covered:
            continue
        anchor = min(covered, key=lambda i: i.number)
        # one download, tied to the lowest covered issue; the importer marks
        # every issue the downloaded file actually spans
        try:
            if dry_run:
                await _require_not_queued(session, series, source_name, r.external_id)
            else:
                await enqueue_direct(session, series, anchor, source_name, r.external_id, r.title)
        except DirectAlreadyQueued:
            continue
        if grabs is not None:
            grabs.append(_grab_record("direct", source_name, r.title, covered))
        queued += 1
    return queued
