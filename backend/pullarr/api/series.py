import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db import get_session
from ..jobs.tasks import refresh_series_full
from ..jobs.service import create_job, series_busy
from ..library.folders import assigned_folders, default_folder, overlaps_folder
from ..metadata.comicvine import ComicVineError, provider as comicvine
from ..monitoring import apply_mode, issue_wanted
from ..models import Issue, JobKind, RootFolder, Series, SeriesFolder
from ..schemas import (
    AddSeriesIn,
    IssueMonitorIn,
    SeriesDetailOut,
    SeriesOut,
    SeriesUpdateIn,
)
from ..sources import registry

router = APIRouter(prefix="/series", tags=["series"])
_add_lock = asyncio.Lock()


def _series_out(series: Series, issue_count: int, downloaded_count: int) -> SeriesOut:
    out = SeriesOut.model_validate(series)
    out.issue_count = issue_count
    out.downloaded_count = downloaded_count
    return out


async def _normalize_folder_name(session: AsyncSession, series: Series, folder_name: str) -> str:
    """Store the folder relative to the series' root folder when the given path
    is under it (so it survives a root-folder move); otherwise keep as given."""
    folder_name = folder_name.strip()
    if series.root_folder_id is not None and folder_name.startswith("/"):
        root = await session.get(RootFolder, series.root_folder_id)
        if root is not None:
            try:
                return str(Path(folder_name).relative_to(root.path))
            except ValueError:
                pass  # outside the root — keep absolute
    return folder_name.strip("/") if not folder_name.startswith("/") else folder_name


@router.get("", response_model=list[SeriesOut])
async def list_series(session: AsyncSession = Depends(get_session)):
    counts: dict[int, tuple[int, int]] = {}
    rows = await session.execute(
        select(
            Issue.series_id,
            func.count(Issue.id),
            func.sum(cast(Issue.downloaded, Integer)),
        ).group_by(Issue.series_id)
    )
    for series_id, total, downloaded in rows.all():
        counts[series_id] = (total, int(downloaded or 0))
    result = await session.execute(select(Series).order_by(Series.sort_title, Series.title))
    return [
        _series_out(s, *counts.get(s.id, (0, 0)))
        for s in result.scalars().all()
    ]


@router.post("", response_model=SeriesDetailOut, status_code=201)
async def add_series(body: AddSeriesIn, session: AsyncSession = Depends(get_session)):
    series = await create_series_record(body, session)
    # Fetch the issue list + link sources in the background. `search_now`
    # explicitly queues missing released issues after the initial disk scan.
    job = await create_job(
        session,
        JobKind.SEARCH_MISSING if body.search_now else JobKind.REFRESH_SERIES,
        series_id=series.id,
        detail="Initial series sync",
    )
    asyncio.get_running_loop().create_task(
        refresh_series_full(series.id, grab_missing=body.search_now, job_id=job.id, retry_sources=True)
    )
    return await get_series(series.id, session)


async def create_series_record(body: AddSeriesIn, session: AsyncSession) -> Series:
    """Shared add path for the search page and confirmed library imports."""
    if body.monitor_mode == "from_issue" and (body.monitor_from is None or body.monitor_from <= 0):
        raise HTTPException(422, "Starting issue must be greater than zero")
    root = await session.get(RootFolder, body.root_folder_id)
    if root is None:
        raise HTTPException(404, "Root folder not found")
    existing = await session.execute(
        select(Series).where(Series.comicvine_id == body.comicvine_id)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(409, "Series already in library")
    await registry.apply_settings(session)  # configures the ComicVine key
    try:
        meta = await comicvine.get_series(str(body.comicvine_id))
    except ComicVineError as exc:
        raise HTTPException(400, str(exc)) from exc
    if meta is None:
        raise HTTPException(404, "ComicVine volume not found")
    series = Series(
        comicvine_id=body.comicvine_id,
        title=meta.title,
        sort_title=meta.title.lower(),
        alt_titles="\n".join(meta.alt_titles),
        description=meta.description,
        publisher=meta.publisher,
        year=meta.year,
        cover_url=meta.cover_url,
        genres=",".join(meta.genres),
        total_issues=meta.total_issues,
        monitored=body.monitored,
        monitor_mode=body.monitor_mode,
        monitor_from=body.monitor_from if body.monitor_mode == "from_issue" else None,
        root_folder_id=body.root_folder_id,
    )
    if body.folder_name.strip():
        series.folder_name = await _normalize_folder_name(session, series, body.folder_name)
    extras: list[str] = []
    for extra in body.extra_folders:
        path = await _normalize_folder_name(session, series, extra)
        if path and path not in extras:
            extras.append(path)
    # Two adds can finish metadata lookup together. Reserve the chosen
    # folders before another add can make the same choice.
    async with _add_lock:
        if await session.scalar(select(Series.id).where(Series.comicvine_id == body.comicvine_id)):
            raise HTTPException(409, "Series already in library")
        assigned = await assigned_folders(session)
        if not series.folder_name:
            series.folder_name = default_folder(Path(root.path), series, assigned)
        for name in [series.folder_name, *extras]:
            if overlaps_folder(Path(root.path) / name, assigned):
                raise HTTPException(409, f"Folder overlaps another series: {name}. Choose a separate folder.")
        series.extra_folders = [SeriesFolder(path=p) for p in extras if p != series.folder_name]
        session.add(series)
        await session.commit()
    await session.refresh(series)
    return series


@router.get("/{series_id}", response_model=SeriesDetailOut)
async def get_series(series_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Series)
        .options(selectinload(Series.issues), selectinload(Series.source_links))
        .where(Series.id == series_id)
    )
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    out = SeriesDetailOut.model_validate(series)
    out.issue_count = len(series.issues)
    out.downloaded_count = sum(1 for i in series.issues if i.downloaded)
    return out


@router.put("/{series_id}", response_model=SeriesDetailOut)
async def update_series(
    series_id: int, body: SeriesUpdateIn, session: AsyncSession = Depends(get_session)
):
    result = await session.execute(select(Series).options(selectinload(Series.issues), selectinload(Series.extra_folders)).where(Series.id == series_id))
    series = result.scalar_one_or_none()
    if series is None:
        raise HTTPException(404, "Series not found")
    if body.search_templates is not None:
        from ..sources.queries import validate_templates
        try:
            validate_templates(body.search_templates)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        series.search_templates = body.search_templates.strip()
    if body.search_title is not None:
        series.search_title = body.search_title.strip()
    monitoring_changed = False
    if body.monitored is not None and body.monitored != series.monitored:
        series.monitored = body.monitored
        monitoring_changed = True
    if body.monitor_mode is not None and (
        body.monitor_mode != series.monitor_mode
        or (body.monitor_mode == "from_issue" and body.monitor_from != series.monitor_from)
    ):
        if body.monitor_mode == "from_issue" and (body.monitor_from is None or body.monitor_from <= 0):
            raise HTTPException(422, "Starting issue must be greater than zero")
        series.monitor_mode = body.monitor_mode
        series.monitor_from = body.monitor_from if body.monitor_mode == "from_issue" else None
        apply_mode(series, series.issues)
    elif monitoring_changed:
        for issue in series.issues:
            issue.monitored = issue_wanted(series, issue.number)
    if body.root_folder_id is not None:
        if body.root_folder_id != series.root_folder_id:
            raise HTTPException(400, "Use the library editor to change root folders safely")
    if body.folder_name is not None:
        if body.folder_name.startswith("/"):
            selected = Path(body.folder_name.strip())
            roots = (await session.execute(select(RootFolder))).scalars().all()
            matching = [root for root in roots if selected.is_relative_to(Path(root.path))]
            if matching:
                new_root = max(matching, key=lambda root: len(Path(root.path).parts))
                if new_root.id != series.root_folder_id:
                    old_root = await session.get(RootFolder, series.root_folder_id)
                    if old_root is not None:
                        for extra in series.extra_folders:
                            if not Path(extra.path).is_absolute():
                                extra.path = str(Path(old_root.path) / extra.path)
                    series.root_folder_id = new_root.id
        series.folder_name = await _normalize_folder_name(session, series, body.folder_name)
    await session.commit()
    return await get_series(series_id, session)


@router.delete("/{series_id}", status_code=204)
async def delete_series(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    if await series_busy(session, series_id):
        raise HTTPException(409, "Downloads or a series job are in progress. Check Activity before removing this series.")
    await remove_series_record(series, session)


async def remove_series_record(series: Series, session: AsyncSession) -> None:
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import update as sa_update

    from ..models import Download, HistoryEvent, Job

    # remove this series' download + history rows too, so a later series that
    # reuses the id doesn't inherit stale failed-grab records (which would
    # otherwise block re-grabbing those issues)
    await session.execute(sa_delete(Download).where(Download.series_id == series.id))
    await session.execute(sa_delete(HistoryEvent).where(HistoryEvent.series_id == series.id))
    await session.execute(sa_update(Job).where(Job.series_id == series.id).values(series_id=None))
    await session.delete(series)
    await session.commit()


@router.post("/{series_id}/refresh", status_code=202)
async def refresh_series(series_id: int, session: AsyncSession = Depends(get_session)):
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    job = await create_job(session, JobKind.REFRESH_SERIES, series_id=series_id)
    asyncio.get_running_loop().create_task(refresh_series_full(series_id, job_id=job.id, retry_sources=True))
    return {"status": "refreshing", "job_id": job.id}


@router.post("/{series_id}/search", status_code=202)
async def search_missing_issues(
    series_id: int, session: AsyncSession = Depends(get_session)
):
    """On-demand hunt for every released missing issue in this series.

    Monitoring controls automatic scheduled grabs; an explicit user search
    intentionally ignores both the series and per-issue monitor toggles.
    """
    series = await session.get(Series, series_id)
    if series is None:
        raise HTTPException(404, "Series not found")
    job = await create_job(session, JobKind.SEARCH_MISSING, series_id=series_id)
    asyncio.get_running_loop().create_task(
        refresh_series_full(
            series_id, grab_missing=True, only_monitored=False, job_id=job.id, retry_sources=True
        )
    )
    return {"status": "searching", "job_id": job.id}


@router.put("/{series_id}/issues/monitor", status_code=204)
async def monitor_issues(
    series_id: int, body: IssueMonitorIn, session: AsyncSession = Depends(get_session)
):
    result = await session.execute(
        select(Issue).where(Issue.series_id == series_id, Issue.id.in_(body.issue_ids))
    )
    for issue in result.scalars().all():
        issue.monitored = body.monitored
    await session.commit()
