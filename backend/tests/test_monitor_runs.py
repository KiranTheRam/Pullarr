"""Monitor previews change nothing, agree with the real pass, and are saved."""

import asyncio
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

from pullarr import settings_service
from pullarr.api import system
from pullarr.jobs import monitor_runs, tasks
from pullarr.models import (
    Base, Download, DownloadKind, DownloadStatus, Issue, MonitorRun, RootFolder, Series, SeriesSourceLink, utcnow,
)
from pullarr.schemas import MonitorRunDetailOut
from pullarr.sources.base import SourceRelease, SourceSeries, TorrentRelease

from .stubs import StubSource

HASH = "a" * 40


@pytest.fixture(autouse=True)
def no_active_runs(monkeypatch):
    monkeypatch.setattr(monitor_runs, "active", active := {})
    monkeypatch.setattr(system, "active_monitor_runs", active)


@pytest.fixture
def source(monkeypatch):
    source = StubSource(
        name="test", search_series=AsyncMock(return_value=[SourceSeries("test", "Saga", "Saga", "")]),
        list_releases=AsyncMock(return_value=[
            SourceRelease("test", "pack", "Saga #2-3", issue_number=2, issue_end=3),
            SourceRelease("test", "single", "Saga #5", issue_number=5),
        ]), search_releases=AsyncMock(return_value=[]))
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [source])
    return source


@pytest.fixture
async def library(sessions, source, tmp_path):
    """#1 is on disk but not recorded. #5 is already queued. #2-4 and #6-8 are missing."""
    folder = tmp_path / "lib" / "Saga"
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / "Saga 001.cbz", "w") as archive:
        archive.writestr("001.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    async with sessions() as session:
        session.add(Series(title="Saga", folder_name="Saga", metadata_refreshed_at=utcnow(),
                           root_folder=RootFolder(path=str(tmp_path / "lib")),
                           issues=[Issue(number=n) for n in range(1, 9)]))
        await session.commit()
        session.add(Download(series_id=1, issue_id=5, kind=DownloadKind.DIRECT, status=DownloadStatus.QUEUED,
                             source_name="test", payload="single", title="Saga #5"))
        await session.commit()
    return sessions


async def snapshot(sessions):
    async with sessions() as session:
        return {table.name: (await session.execute(text(f"SELECT * FROM {table.name}"))).all()
                for table in Base.metadata.sorted_tables if table.name != "monitor_runs"}


async def run_preview(sessions):
    async with sessions() as session:
        run_id = await monitor_runs.start_run(session, preview=True)
    await tasks.preview_monitor(run_id)
    async with sessions() as session:
        return await session.get(MonitorRun, run_id)


async def test_preview_changes_nothing_and_matches_the_real_pass(library):
    before = await snapshot(library)
    preview = await run_preview(library)
    assert await snapshot(library) == before
    # #1 was found on disk, so the pass will not search for it.
    assert preview.status == "done" and preview.queued == 1
    assert preview.items[0]["grabs"] == [
        {"title": "Saga #2-3", "source": "test", "kind": "direct", "issues": ["2", "3"]}]

    await tasks.monitor_all()
    async with library() as session:
        real = (await session.scalars(select(MonitorRun).where(MonitorRun.preview.is_(False)))).one()
        assert [i["grabs"] for i in real.items] == [i["grabs"] for i in preview.items]
        assert (real.status, real.total, real.checked, real.queued) == ("done", 1, 1, 1)
        assert [d.payload for d in (await session.scalars(select(Download).order_by(Download.id))).all()] == [
            "single", "pack"]
        assert (await session.get(Issue, 1)).downloaded


async def test_preview_searches_the_same_stragglers_as_the_next_pass(library, source):
    source.list_releases.return_value = []
    await run_preview(library)
    previewed = [c.args[0] for c in source.search_releases.await_args_list]
    source.search_releases.reset_mock()
    await tasks.monitor_all()
    assert previewed == [c.args[0] for c in source.search_releases.await_args_list] and len(previewed) == 5


async def test_preview_works_while_monitoring_is_paused_and_explains_gaps(library, source):
    source.list_releases.return_value = []
    async with library() as session:
        await settings_service.set_many(session, {"monitor_enabled": "false"})
    run = await run_preview(library)
    assert run.checked == 1 and run.queued == 0
    assert "none covered" in run.items[0]["notes"][0]


async def test_preview_reports_unavailable_library_without_queueing(library, tmp_path):
    (tmp_path / "lib").rename(tmp_path / "gone")
    run = await run_preview(library)
    assert (run.status, run.failed) == ("warning", 1)
    assert run.items[0]["title"] == "Saga" and run.items[0]["problems"] == ["Library unavailable"]


@pytest.mark.parametrize("magnet,in_client,expected", [
    (f"magnet:?xt=urn:btih:{HASH}", False, 1),
    (f"magnet:?xt=urn:btih:{HASH}", True, 0),
    ("magnet:?xt=broken", False, 0),
    ("https://indexer.example/file.torrent", False, 1),
])
async def test_torrent_preview_never_submits(library, source, monkeypatch, magnet, in_client, expected):
    source.list_releases.return_value = []
    client = SimpleNamespace(get_torrent=AsyncMock(return_value=in_client or None), close=AsyncMock())
    indexer = SimpleNamespace(name="indexer", search=AsyncMock(
        side_effect=lambda q: [TorrentRelease("indexer", "Saga 2", magnet, seeders=3)]))
    monkeypatch.setattr(tasks, "create_client", lambda *_: client)
    monkeypatch.setattr(tasks, "submit_torrent", submit := AsyncMock())
    monkeypatch.setattr(tasks, "fetch_torrent", fetch := AsyncMock())
    monkeypatch.setattr(tasks.registry, "enabled_torrent_indexers", lambda _: [indexer])
    async with library() as session:
        await settings_service.set_many(session, {"transmission_enabled": "true"})
    assert (await run_preview(library)).queued == expected
    submit.assert_not_awaited()
    fetch.assert_not_awaited()


async def test_failure_after_queueing_still_records_the_download(library, monkeypatch):
    grab = tasks.grab_missing_issues

    async def grab_then_fail(*args, **kwargs):
        await grab(*args, **kwargs)
        raise RuntimeError("secret url")

    monkeypatch.setattr(tasks, "grab_missing_issues", grab_then_fail)
    result = await tasks.monitor_all()
    assert (result.queued, result.failed, len(result.items)) == (1, 1, 1)
    assert result.items[0]["grabs"] and "RuntimeError" in result.items[0]["problems"]
    assert "secret" not in str(result.items)


async def test_preview_endpoints_start_once_and_cancel(library, source):
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait(_):
        entered.set()
        await release.wait()
        return []

    async with library() as session:
        session.add(Series(title="Other", root_folder_id=1, metadata_refreshed_at=utcnow(), issues=[Issue(number=1)]))
        await session.commit()
        source.list_releases = wait
        run = await system.start_monitor_preview(session)
        assert run.status == "running"
        with pytest.raises(HTTPException) as busy:
            await system.start_monitor_preview(session)
        assert busy.value.status_code == 409
        await entered.wait()
        await system.cancel_monitor_preview(run.id, session)
        release.set()
        await asyncio.gather(*system._previews)
    async with library() as session:
        saved = await system.monitor_run(run.id, session)
        assert (saved.status, saved.checked, saved.total) == ("cancelled", 1, 2)
        with pytest.raises(HTTPException):
            await system.cancel_monitor_preview(run.id, session)
        with pytest.raises(HTTPException) as missing:
            await system.monitor_run(999, session)
        assert missing.value.status_code == 404


async def test_history_is_bounded_and_kept_apart_from_previews(sessions, monkeypatch):
    monkeypatch.setattr(monitor_runs, "KEEP_RUNS", {False: 3, True: 1})
    for _ in range(5):
        await tasks.monitor_all()
    for _ in range(2):
        await run_preview(sessions)
    async with sessions() as session:
        assert [r.id for r in await system.monitor_runs(session=session)] == [5, 4, 3]
        assert [r.id for r in await system.monitor_runs(preview=True, session=session)] == [7]


async def test_restart_closes_an_unfinished_run(sessions):
    async with sessions() as session:
        run_id = await monitor_runs.start_run(session, preview=False)
        await monitor_runs.recover_interrupted_runs(session)
    async with sessions() as session:
        run = await session.get(MonitorRun, run_id)
        assert run.status == "interrupted" and run.finished_at
        assert MonitorRunDetailOut.model_validate(run).items == []


async def test_history_write_failure_does_not_stop_a_pass(library, monkeypatch):
    # A value that cannot be stored stands in for a locked or full database.
    monkeypatch.setattr(tasks.MonitorResult, "saved", lambda self: {"items": object()})
    assert (await tasks.monitor_all()).queued == 1
