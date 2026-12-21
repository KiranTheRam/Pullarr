"""Bounded, saved history of monitor passes and previews."""

import logging
from threading import Event

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MonitorRun, utcnow

log = logging.getLogger(__name__)

# About two days of hourly passes. Only the newest previews stay useful.
KEEP_RUNS = {False: 50, True: 5}

# Work in this process, by run id. The event asks a preview to stop.
active: dict[int, Event] = {}


async def start_run(session: AsyncSession, *, preview: bool) -> int:
    run = MonitorRun(preview=preview, status="running")
    session.add(run)
    await session.commit()
    active[run.id] = Event()
    return run.id


async def save_run(session: AsyncSession, run_id: int, values: dict, *, prune: bool = False) -> None:
    """History must never decide whether a pass can finish."""
    try:
        await session.execute(update(MonitorRun).where(MonitorRun.id == run_id).values(**values))
        if prune:
            await _prune(session)
        await session.commit()
    except Exception:
        await session.rollback()
        log.exception("Could not save monitor run %d", run_id)


async def _prune(session: AsyncSession) -> None:
    for preview, keep in KEEP_RUNS.items():
        recent = select(MonitorRun.id).where(MonitorRun.preview.is_(preview)).order_by(
            MonitorRun.id.desc()).limit(keep)
        await session.execute(delete(MonitorRun).where(
            MonitorRun.preview.is_(preview), MonitorRun.id.not_in(recent), MonitorRun.status != "running",
        ).execution_options(synchronize_session=False))


async def recover_interrupted_runs(session: AsyncSession) -> None:
    await session.execute(update(MonitorRun).where(MonitorRun.status == "running").values(
        status="interrupted", finished_at=utcnow(), note="Pullarr restarted before this finished.",
    ))
    await session.commit()
