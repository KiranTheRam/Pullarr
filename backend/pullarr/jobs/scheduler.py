import asyncio
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from ..db import session_scope
from ..download.clients import selected_client
from ..models import utcnow
from ..sources import prowlarr
from .. import settings_service
from .monitor_runs import recover_interrupted_runs
from .quarantine import cleanup_quarantine
from .tasks import monitor_all, process_direct_queue, sync_torrent_clients
from .service import recover_interrupted_downloads, recover_interrupted_jobs

log = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()


async def start() -> None:
    async with session_scope() as session:
        recovered = await recover_interrupted_jobs(session)
        if recovered:
            log.warning("Marked %d interrupted background job(s) failed", recovered)
        recovered_downloads = await recover_interrupted_downloads(session)
        if recovered_downloads:
            log.warning("Recovered %d interrupted download(s) for retry", recovered_downloads)
        await recover_interrupted_runs(session)
        values = await settings_service.get_all(session)

    _runs.clear()
    for name, seconds in (("monitor", _monitor_minutes(values) * 60), ("direct_queue", 10),
                          ("torrent_sync", 20), ("quarantine_cleanup", 3600),
                          ("prowlarr_sync", 86400)):
        _runs[name] = Run()
        scheduler.add_job(
            _run, "interval", seconds=seconds, args=[name], name=name,
            id=name, max_instances=1, coalesce=True,
            # also soon after a start, or a server restarted daily never syncs
            **({"next_run_time": utcnow() + timedelta(minutes=2)} if name == "prowlarr_sync" else {}),
        )
    scheduler.start(paused=True)
    apply_schedule(values)
    scheduler.resume()
    log.info("Scheduler started")


@dataclass
class Run:
    running: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    outcome: str = ""
    detail: str = ""


# One snapshot per recurring task. Persisting every 10-second queue check
# would flood the job history and keep SQLite writing even while idle.
_runs: dict[str, Run] = {}


async def _run(name: str) -> None:
    run = _runs[name] = Run(running=True, started_at=utcnow())
    try:
        if name == "monitor":
            result = await monitor_all()
            run.detail = result.summary()
            if result.failed or result.warnings:
                run.outcome = "warning"
        elif name == "direct_queue":
            await process_direct_queue()
        elif name == "torrent_sync":
            failed = await sync_torrent_clients()
            if failed:
                run.outcome = "warning"
                run.detail = "Could not sync " + ", ".join(failed)
        elif name == "quarantine_cleanup":
            count = await cleanup_quarantine()
            run.detail = f"Expired {count} quarantined downloads"
        elif name == "prowlarr_sync":
            run.detail = await prowlarr.sync_daily()
            if run.detail:
                run.outcome = "warning"
        run.outcome = run.outcome or "done"
    except asyncio.CancelledError:
        run.outcome = "interrupted"
        raise
    except Exception as exc:
        run.outcome = "failed"
        # Upstream exception messages can include credentials or signed URLs.
        run.detail = f"{type(exc).__name__}. Check the server log."
        raise
    finally:
        run.running = False
        run.finished_at = utcnow()


def schedule_status() -> list[dict]:
    if not scheduler.running:
        return []
    return [
        {"id": name, **asdict(run), "interval_seconds": int(job.trigger.interval.total_seconds()),
         "next_run_at": job.next_run_time}
        for name, run in _runs.items()
        if (job := scheduler.get_job(name)) is not None
    ]


def _monitor_minutes(values: dict[str, str]) -> int:
    try:
        return settings_service.parse_monitor_interval(values["monitor_interval_minutes"])
    except ValueError:
        log.warning("Invalid monitor interval, using default")
        return int(settings_service.DEFAULTS["monitor_interval_minutes"])


def apply_schedule(values: dict[str, str]) -> None:
    """Apply saved settings without postponing unchanged jobs."""
    if not scheduler.running:
        return
    minutes = _monitor_minutes(values)
    monitor = scheduler.get_job("monitor")
    if monitor and monitor.trigger.interval.total_seconds() != minutes * 60:
        scheduler.reschedule_job("monitor", trigger="interval", minutes=minutes)
    enabled = {
        "monitor": values["monitor_enabled"] == "true",
        "torrent_sync": selected_client(values) is not None,
        "quarantine_cleanup": values["quarantine_retention_days"] != "0",
    }
    for name, active in enabled.items():
        job = scheduler.get_job(name)
        if job and active != (job.next_run_time is not None):
            if active:
                job.resume()
            else:
                job.pause()


def shutdown() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
