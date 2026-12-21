"""Keep failed direct downloads separate from the library until they expire."""

import json
import logging
from pathlib import Path
import re
import shutil
import time

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from .. import settings_service
from ..config import config
from ..db import session_scope
from ..download.coordination import queue_mutation
from ..models import Download, DownloadKind, DownloadStatus, HistoryEvent

log = logging.getLogger(__name__)
MARKER = ".pullarr-quarantined"
QUARANTINE_PATH_PREFIX = "; downloaded payload kept at "


def staging_dir(values: dict[str, str]) -> Path:
    configured = values.get("ddl_directory", "").strip()
    return Path(configured) if configured else (config.data_dir / "ddl")


def quarantine_payload(payload_dir: Path, values: dict[str, str], download_id: int) -> Path:
    quarantine = staging_dir(values) / "quarantine"
    quarantine.mkdir(parents=True, exist_ok=True)
    target = quarantine / f"download-{download_id}"
    if quarantine.is_symlink() or target.is_symlink() or target.is_mount():
        raise OSError("Unsafe quarantine destination")
    # A move can preserve an old directory timestamp. Mark the new failure
    # explicitly, even when the same download ID is retried successfully later.
    members = sorted(file.name for file in payload_dir.iterdir())
    with (payload_dir / MARKER).open("x", encoding="utf-8") as marker:
        json.dump(members, marker)
    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(payload_dir), target)
    return target


def _candidates(root: Path) -> list[tuple[int, Path]]:
    if root.is_symlink() or not root.is_dir():
        return []
    return [
        (int(match[1]), path) for path in root.iterdir()
        if (match := re.fullmatch(r"download-([1-9][0-9]{0,18})", path.name))
        and int(match[1]) < 2**63
    ]


def _expire(path: Path, cutoff: float, recorded: bool) -> bool:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_dir() or path.is_mount():
        return False
    if path.stat().st_mtime > cutoff:
        return False
    # DDL staging only creates flat folders of regular files. Never recurse
    # into unexpected subdirectories or follow links in a custom staging root.
    files = list(path.iterdir())
    for file in files:
        if file.is_symlink() or not file.is_file() or file.stat().st_mtime > cutoff:
            return False
    marker = path / MARKER
    if marker in files:
        files.remove(marker)
        # Only delete the files we put here. Never interpret manifest entries
        # as paths, even if someone has replaced the marker.
        if json.loads(marker.read_text(encoding="utf-8")) != sorted(file.name for file in files):
            return False
        files.append(marker)
    elif not recorded:
        return False
    for file in files:
        file.unlink()
    path.rmdir()
    return True


async def expire_quarantine(session: AsyncSession) -> int:
    values = await settings_service.get_all(session)
    days = settings_service.parse_quarantine_days(values["quarantine_retention_days"])
    if days == 0:
        return 0
    cutoff = time.time() - days * 86400
    root = staging_dir(values) / "quarantine"
    count = 0
    for download_id, path in await run_in_threadpool(_candidates, root):
        # Serialize with the import that may replace this ID's old payload.
        async with queue_mutation([download_id]):
            row = (await session.execute(
                select(Download.kind, Download.status, Download.error, Download.series_id)
                .where(Download.id == download_id)
            )).one_or_none()
            if row and (row.kind != DownloadKind.DIRECT or row.status not in (
                DownloadStatus.FAILED, DownloadStatus.DONE, DownloadStatus.NEEDS_ATTENTION,
            )):
                continue
            suffix = QUARANTINE_PATH_PREFIX + str(path)
            recorded = bool(row and row.error.endswith(suffix))
            # A successful retry clears Download.error. Pre-marker copies
            # can still be identified by their original failure event.
            legacy = False
            if row and not recorded and not await run_in_threadpool((path / MARKER).is_file):
                legacy = bool(await session.scalar(
                    select(HistoryEvent.id).where(
                        HistoryEvent.series_id == row.series_id,
                        HistoryEvent.event == "failed",
                        HistoryEvent.detail.endswith(suffix, autoescape=True),
                    ).limit(1)
                ))
            try:
                if not await run_in_threadpool(_expire, path, cutoff, recorded or legacy):
                    continue
            except (OSError, ValueError) as exc:
                log.warning("Could not expire quarantine %s: %s", path, exc)
                continue
            count += 1
            if recorded:
                # Keep the original failure time and retry policy intact.
                await session.execute(
                    update(Download).where(Download.id == download_id, Download.error == row.error)
                    .values(error=row.error.removesuffix(suffix) + ". Quarantined files expired.",
                            updated_at=Download.updated_at)
                )
                await session.commit()
            log.info("Expired quarantined download %s after %d days", download_id, days)
    return count


async def cleanup_quarantine() -> int:
    async with session_scope() as session:
        return await expire_quarantine(session)
