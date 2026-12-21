"""Persistence helpers for observable background work."""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Download, DownloadKind, DownloadStatus, HistoryEvent, Job, JobKind, JobStatus, utcnow


# One process owns the scheduler. Serialize metadata, adoption and search for
# the same series before opening a session, so a waiter sees fresh queue state.
_series_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def series_lock(series_id: int) -> asyncio.Lock:
    return _series_locks.setdefault(series_id, asyncio.Lock())


async def series_busy(session: AsyncSession, series_id: int) -> bool:
    active_download = (await session.execute(select(Download.id).where(
        Download.series_id == series_id,
        Download.status.in_([DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING,
                            DownloadStatus.IMPORTING]),
    ).limit(1))).scalar_one_or_none()
    active_job = (await session.execute(select(Job.id).where(
        Job.series_id == series_id,
        Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
    ).limit(1))).scalar_one_or_none()
    return series_lock(series_id).locked() or active_download is not None or active_job is not None


async def create_job(
    session: AsyncSession,
    kind: JobKind,
    *,
    series_id: int | None = None,
    detail: str = "",
    payload: str = "",
) -> Job:
    job = Job(
        kind=kind,
        status=JobStatus.QUEUED,
        series_id=series_id,
        detail=detail,
        payload=payload,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


async def update_job(
    session: AsyncSession,
    job_id: int | None,
    *,
    status: JobStatus | None = None,
    phase: str | None = None,
    progress: float | None = None,
    detail: str | None = None,
    error: str | None = None,
) -> Job | None:
    if job_id is None:
        return None
    job = await session.get(Job, job_id)
    if job is None:
        return None
    if status is not None:
        job.status = status
        if status == JobStatus.RUNNING and job.started_at is None:
            job.started_at = utcnow()
        if status in (JobStatus.DONE, JobStatus.FAILED):
            job.finished_at = utcnow()
    if phase is not None:
        job.phase = phase
    if progress is not None:
        job.progress = max(0.0, min(progress, 1.0))
    if detail is not None:
        job.detail = detail
    if error is not None:
        job.error = error[:1000]
    await session.commit()
    return job


async def recover_interrupted_jobs(session: AsyncSession) -> int:
    """Close work that cannot safely survive a process restart."""
    result = await session.execute(
        select(Job).where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
    )
    jobs = result.scalars().all()
    for job in jobs:
        job.status = JobStatus.FAILED
        job.phase = "interrupted"
        job.error = "Pullarr restarted before this job completed; run it again"
        job.finished_at = utcnow()
    if jobs:
        await session.commit()
    return len(jobs)


async def recover_interrupted_downloads(session: AsyncSession) -> int:
    """Expose interrupted direct attempts for safe, explicit retry.

    An import may already have placed some files. Preserve its payload and
    ownership records; the importer's duplicate checks make retry idempotent.
    Torrent state is reconciled separately with qBittorrent.
    """
    downloads = (await session.execute(select(Download).where(
        Download.kind == DownloadKind.DIRECT,
        Download.status.in_([DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]),
    ))).scalars().all()
    for dl in downloads:
        dl.status = DownloadStatus.FAILED
        dl.error_code = "interrupted"
        dl.error = "Pullarr restarted during this download. Retry to finish importing; existing files are preserved."
        dl.next_retry_at = None
        session.add(HistoryEvent(
            series_id=dl.series_id, issue_id=dl.issue_id, event="failed",
            source_name=dl.source_name, detail=dl.error,
        ))
    if downloads:
        await session.commit()
    return len(downloads)
