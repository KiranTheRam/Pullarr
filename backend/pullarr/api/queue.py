import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..db import get_session
from ..download.clients import CLIENT_NAMES, client_enabled, create_client, selected_client
from ..download.coordination import queue_mutation
from ..download.torrent import UnsupportedTorrentVersion, magnet_btih_hex, normalize_btih
from ..jobs.tasks import (
    DirectAlreadyQueued,
    cancel_downloads,
    download_is_active,
    download_is_importing,
    enqueue_direct,
    enqueue_torrent,
    submit_torrent,
    undelivered_issues,
)
from ..models import Download, DownloadKind, DownloadStatus, HistoryEvent, Issue, Series
from ..schemas import GrabIn, HistoryOut, QueueItemOut, QueueRemoveIn, QueueRemoveOut
from ..sources import registry

log = logging.getLogger(__name__)

router = APIRouter(tags=["queue"])

ACTIVE = [DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING]
VISIBLE_QUEUE = [*ACTIVE, DownloadStatus.NEEDS_ATTENTION]


@router.get("/queue", response_model=list[QueueItemOut])
async def get_queue(session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Download, Series.title)
        .outerjoin(Series, Download.series_id == Series.id)
        .where(Download.status.in_(VISIBLE_QUEUE))
        .order_by(Download.id)
    )
    items = []
    for dl, series_title in result.all():
        out = QueueItemOut.model_validate(dl)
        out.series_title = series_title or ""
        items.append(out)
    return items


@router.get("/queue/failed", response_model=list[QueueItemOut])
async def get_failed_queue(limit: int = 100, offset: int = 0, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Download, Series.title)
        .outerjoin(Series, Download.series_id == Series.id)
        .where(Download.status == DownloadStatus.FAILED)
        .order_by(Download.id.desc())
        .offset(max(offset, 0))
        .limit(min(max(limit, 1), 500))
    )
    items = []
    for dl, series_title in result.all():
        out = QueueItemOut.model_validate(dl)
        out.series_title = series_title or ""
        items.append(out)
    return items


@router.post("/queue/{download_id}/retry", response_model=QueueItemOut)
async def retry_download(download_id: int, session: AsyncSession = Depends(get_session)):
    """Retry a failed Activity item using its original source payload."""
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status not in (DownloadStatus.FAILED, DownloadStatus.NEEDS_ATTENTION):
        raise HTTPException(409, "Only failed downloads can be retried")
    if download_is_active(download_id):
        raise HTTPException(409, "This download is still stopping. Retry in a moment.")
    if dl.kind == DownloadKind.TORRENT:
        values = await registry.apply_settings(session)
        client_name = dl.torrent_client
        label = CLIENT_NAMES.get(client_name, "The original torrent client")
        if not client_enabled(values, client_name):
            raise HTTPException(400, f"{label} is not enabled in settings")
        try:
            dl.torrent_hash = await submit_torrent(dl.payload, values, keep_existing=True, client_name=client_name)
        except UnsupportedTorrentVersion as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Torrent submission failed; check the indexer and {label} settings") from exc
        dl.status = DownloadStatus.DOWNLOADING
    else:
        dl.status = DownloadStatus.QUEUED
    dl.progress = 0.0
    dl.attempt_count = 0
    dl.transient_error = False
    dl.next_retry_at = None
    dl.error = ""
    dl.error_code = ""
    dl.blocked = False
    session.add(HistoryEvent(
        series_id=dl.series_id, issue_id=dl.issue_id, event="retrying",
        source_name=dl.source_name, detail=f"Manual retry: {dl.title}",
    ))
    await session.commit()
    await session.refresh(dl)
    out = QueueItemOut.model_validate(dl)
    series = await session.get(Series, dl.series_id) if dl.series_id else None
    out.series_title = series.title if series else ""
    return out


@router.post("/queue/{download_id}/block", response_model=QueueItemOut)
async def block_download(download_id: int, session: AsyncSession = Depends(get_session)):
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status != DownloadStatus.FAILED or download_is_active(download_id):
        raise HTTPException(409, "Only stopped, failed downloads can be blocked")
    dl.blocked = True
    dl.status = DownloadStatus.FAILED
    dl.error = dl.error or "blocked by user"
    dl.error_code = dl.error_code or "blocked"
    dl.next_retry_at = None
    session.add(HistoryEvent(
        series_id=dl.series_id, issue_id=dl.issue_id, event="blocked",
        source_name=dl.source_name, detail=dl.title or dl.payload,
    ))
    await session.commit()
    await session.refresh(dl)
    out = QueueItemOut.model_validate(dl)
    series = await session.get(Series, dl.series_id) if dl.series_id else None
    out.series_title = series.title if series else ""
    return out


@router.post("/queue/{download_id}/resolve", status_code=204)
async def resolve_download(download_id: int, session: AsyncSession = Depends(get_session)):
    """Acknowledge manual repair without fetching the payload again."""
    dl = await session.get(Download, download_id)
    if dl is None:
        raise HTTPException(404, "Download not found")
    if dl.status != DownloadStatus.NEEDS_ATTENTION:
        raise HTTPException(409, "Only downloads needing attention can be resolved")
    dl.status = DownloadStatus.DONE
    # Whatever is still missing after the repair is not in this payload.
    if dl.series_id and (series := await _series_for_grab(session, dl.series_id)):
        dl.undelivered = undelivered_issues(dl, list(series.issues))
    dl.error = ""
    dl.error_code = ""
    dl.next_retry_at = None
    session.add(HistoryEvent(
        series_id=dl.series_id, issue_id=dl.issue_id, event="resolved",
        source_name=dl.source_name, detail=f"Manually resolved: {dl.title}",
    ))
    await session.commit()


async def _remove_downloads(session: AsyncSession, ids: list[int]) -> int:
    """Mark downloads as removed and stop transfers on their original client."""
    if any(download_is_importing(download_id) for download_id in ids):
        raise HTTPException(409, "An import is writing library files. Wait for it to finish before removing it.")
    errors: list[str] = []
    unavailable = False
    async with queue_mutation(ids):
        # A stale selection may have completed while the user was deciding.
        # Never turn a finished import or an existing failure into a cancellation.
        downloads = (await session.scalars(select(Download).where(
            Download.id.in_(ids), Download.status.in_(VISIBLE_QUEUE),
        ).execution_options(populate_existing=True))).all()
        if any(download_is_importing(dl.id) for dl in downloads):
            raise HTTPException(409, "An import is writing library files. Wait for it to finish before removing it.")
        transfers: dict[str, list[tuple[Download, str]]] = {}
        removed: list[Download] = []
        for dl in downloads:
            if dl.kind == DownloadKind.TORRENT and dl.status in ACTIVE:
                if info_hash := normalize_btih(dl.torrent_hash) or magnet_btih_hex(dl.payload):
                    transfers.setdefault(dl.torrent_client, []).append((dl, info_hash))
                    continue
            removed.append(dl)

        if transfers:
            values = await registry.apply_settings(session)
            # Release the SQLite transaction during RPC. The per-download
            # locks still prevent a completed transfer starting an import.
            await session.commit()
            for client_name, items in transfers.items():
                label = CLIENT_NAMES.get(client_name, "The original torrent client")
                if not client_enabled(values, client_name):
                    errors.append(f"{label} is disabled. Enable it and retry removal.")
                    continue
                try:
                    client = create_client(values, client_name)
                    try:
                        await client.delete_torrents([info_hash for _, info_hash in items])
                    finally:
                        await client.close()
                except Exception as exc:
                    log.warning("failed to delete %d torrent(s) from %s: %s", len(items), label, type(exc).__name__)
                    errors.append(f"{label} did not confirm removal. The downloads are still in the queue.")
                    unavailable = True
                else:
                    removed.extend(dl for dl, _ in items)

        for dl in removed:
            dl.status = DownloadStatus.FAILED
            dl.error = "removed by user"
            dl.error_code = "cancelled"
            dl.next_retry_at = None
            dl.blocked = False
            session.add(HistoryEvent(
                series_id=dl.series_id,
                issue_id=dl.issue_id,
                event="removed",
                source_name=dl.source_name,
                detail=dl.title or "Download removed by user",
            ))
        await session.commit()
    cancel_downloads([dl.id for dl in removed if dl.kind == DownloadKind.DIRECT])
    if errors:
        progress = f"Removed {len(removed)} download(s). " if removed else ""
        raise HTTPException(502 if unavailable else 409, progress + " ".join(errors))
    return len(removed)


@router.delete("/queue/{download_id}", status_code=204)
async def remove_from_queue(download_id: int, session: AsyncSession = Depends(get_session)):
    removed = await _remove_downloads(session, [download_id])
    if removed == 0:
        raise HTTPException(404, "Download not found")


@router.post("/queue/remove", response_model=QueueRemoveOut)
async def remove_many_from_queue(
    body: QueueRemoveIn, session: AsyncSession = Depends(get_session)
):
    if not body.ids:
        raise HTTPException(422, "No download ids given")
    return QueueRemoveOut(removed=await _remove_downloads(session, body.ids))


async def _series_for_grab(session: AsyncSession, series_id: int) -> Series | None:
    return (await session.execute(
        select(Series).options(selectinload(Series.issues)).where(Series.id == series_id)
    )).scalar_one_or_none()


@router.post("/queue/grab", response_model=QueueItemOut, status_code=201)
async def grab(body: GrabIn, session: AsyncSession = Depends(get_session)):
    values = await registry.apply_settings(session)

    if body.source_name and body.external_id:
        issue = None
        if body.issue_id is not None:
            issue = await session.get(Issue, body.issue_id)
            if issue is None:
                raise HTTPException(404, "Issue not found")
            series = await _series_for_grab(session, issue.series_id)
        elif body.series_id is not None:
            series = await _series_for_grab(session, body.series_id)
        else:
            raise HTTPException(422, "issue_id or series_id required for a DDL grab")
        if series is None:
            raise HTTPException(404, "Series not found")
        if body.series_id is not None and body.series_id != series.id:
            raise HTTPException(422, "Issue must belong to the selected series")
        try:
            dl = await enqueue_direct(
                session, series, issue, body.source_name, body.external_id,
                body.title or "",
            )
        except DirectAlreadyQueued as exc:
            raise HTTPException(409, str(exc)) from exc
    elif body.magnet:
        client_name = selected_client(values)
        if client_name is None:
            raise HTTPException(400, "No torrent download client is enabled in settings")
        if not magnet_btih_hex(body.magnet) and not body.magnet.startswith(("http://", "https://")):
            raise HTTPException(422, "Magnet link must include a valid btih info hash")
        series = await session.get(Series, body.series_id) if body.series_id else None
        if body.series_id and series is None:
            raise HTTPException(404, "Series not found")
        issue = await session.get(Issue, body.issue_id) if body.issue_id else None
        if body.issue_id and (issue is None or series is None or issue.series_id != series.id):
            raise HTTPException(422, "Issue must belong to the selected series")
        try:
            dl = await enqueue_torrent(
                session, series, body.magnet, body.title or "manual torrent", values,
                source_name=body.source_name or "manual", issue=issue
            )
        except UnsupportedTorrentVersion as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Torrent submission failed; check the indexer and {CLIENT_NAMES[client_name]} settings") from exc
    else:
        raise HTTPException(422, "Provide source_name+external_id or magnet")

    out = QueueItemOut.model_validate(dl)
    out.series_title = series.title if series else ""
    return out


@router.get("/history", response_model=list[HistoryOut])
async def get_history(
    limit: int = 100,
    offset: int = 0,
    event: str | None = None,
    series_id: int | None = None,
    session: AsyncSession = Depends(get_session),
):
    query = (
        select(HistoryEvent, Series.title)
        .outerjoin(Series, HistoryEvent.series_id == Series.id)
        .order_by(HistoryEvent.id.desc())
        .offset(max(offset, 0))
        .limit(min(max(limit, 1), 500))
    )
    if event:
        query = query.where(HistoryEvent.event == event)
    if series_id is not None:
        query = query.where(HistoryEvent.series_id == series_id)
    result = await session.execute(query)
    items = []
    for ev, series_title in result.all():
        out = HistoryOut.model_validate(ev)
        out.series_title = series_title or ""
        items.append(out)
    return items
