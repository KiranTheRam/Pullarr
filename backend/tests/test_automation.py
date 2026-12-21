"""Regression tests for the scheduler and the work it dispatches."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr import settings_service
from pullarr.api import queue, series as series_api, settings, system
from pullarr.db import _migrate_sqlite
from pullarr.jobs import scheduler, tasks
from pullarr.jobs.service import create_job
from pullarr.metadata.base import IssueMetadata
from pullarr.models import (
    Base, Download, DownloadKind, DownloadStatus, Issue, Job, JobKind, JobStatus,
    RootFolder, Series, SeriesSourceLink, utcnow,
)
from pullarr.sources.base import SourceRelease, SourceSeries
from pullarr.sources.getcomics import parse_search_page
from pullarr.util import release_covers_issue


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "session_scope", factory)
    monkeypatch.setattr(scheduler, "session_scope", factory)
    monkeypatch.setattr(tasks.registry, "apply_settings", settings_service.get_all)
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [])
    monkeypatch.setattr(tasks, "_source_cooldown_until", {})
    monkeypatch.setattr(tasks, "_link_retry_at", {})
    try:
        yield factory
    finally:
        await engine.dispose()


async def test_schedule_respects_restart_pause_and_unrelated_settings(sessions, monkeypatch):
    monkeypatch.setattr(scheduler, "scheduler", AsyncIOScheduler())
    monkeypatch.setattr(scheduler, "_runs", {})
    async with sessions() as session:
        await settings_service.set_many(session, {"monitor_enabled": "false"})
        await scheduler.start()
        try:
            jobs = {j["id"]: j for j in await system.schedule()}
            assert {k: v["interval_seconds"] for k, v in jobs.items()} == {
                "monitor": 3600, "direct_queue": 10, "torrent_sync": 20, "quarantine_cleanup": 3600,
            }
            assert {k for k, v in jobs.items() if not v["next_run_at"]} == {"monitor", "torrent_sync"}
            await settings.update_settings({
                "monitor_enabled": "true", "monitor_interval_minutes": "17",
                "quarantine_retention_days": "0", "transmission_enabled": "true",
            }, session)
            updated = {j["id"]: j for j in await system.schedule()}
            assert updated["monitor"]["interval_seconds"] == 17 * 60
            assert updated["monitor"]["next_run_at"] and updated["torrent_sync"]["next_run_at"]
            assert not updated["quarantine_cleanup"]["next_run_at"]
            await settings.update_settings({"monitor_interval_minutes": "17", "download_retry_attempts": "2"}, session)
            assert {j["id"]: j for j in await system.schedule()} == updated
            await settings.update_settings({"monitor_enabled": "false", "monitor_interval_minutes": "31"}, session)
            assert scheduler.scheduler.get_job("monitor").next_run_time is None
            assert scheduler.scheduler.get_job("direct_queue").next_run_time == jobs["direct_queue"]["next_run_at"]
        finally:
            scheduler.shutdown()
            await asyncio.sleep(0)


async def test_scheduler_reports_errors_without_exposing_upstream_text(monkeypatch):
    monkeypatch.setattr(scheduler, "_runs", {})
    monkeypatch.setattr(scheduler, "monitor_all", AsyncMock(side_effect=RuntimeError("secret")))
    with pytest.raises(RuntimeError):
        await scheduler._run("monitor")
    run = scheduler._runs["monitor"]
    assert run.outcome == "failed" and run.finished_at and not run.running
    assert "secret" not in run.detail
    monkeypatch.setattr(scheduler, "monitor_all", AsyncMock(return_value=tasks.MonitorResult(checked=2, failed=1)))
    await scheduler._run("monitor")
    assert scheduler._runs["monitor"].outcome == "warning"
    assert "2 checked" in scheduler._runs["monitor"].detail


async def test_monitor_isolates_scan_failures_and_skips_busy_series(sessions, monkeypatch):
    async with sessions() as session:
        session.add_all([Series(title=name, metadata_refreshed_at=utcnow()) for name in ("Broken", "Busy", "OK")])
        await session.commit()

    async def scan(session, series):
        if series.title == "Broken":
            raise OSError("unreadable folder")

    monkeypatch.setattr(tasks, "scan_series_folder", scan)
    grab = AsyncMock(return_value=2)
    monkeypatch.setattr(tasks, "grab_missing_issues", grab)
    async with tasks.series_lock(2):
        async with sessions() as session:
            with pytest.raises(HTTPException) as blocked:
                await series_api.delete_series(2, session)
            assert blocked.value.status_code == 409
        result = await tasks.monitor_all()
    assert result == tasks.MonitorResult(checked=1, skipped=1, queued=2, failed=1, examples=["Broken — OSError"])
    assert grab.await_count == 1 and grab.await_args.args[1].title == "OK"
    async with sessions() as session:
        assert (await session.get(Series, 1)).last_monitored_at is None
        assert (await session.get(Series, 3)).last_monitored_at is not None


async def test_scan_error_fails_search_without_grabbing_or_reconciling(sessions, monkeypatch):
    async with sessions() as session:
        session.add(Series(title="Secret Wars"))
        job = await create_job(session, JobKind.SEARCH_MISSING, series_id=1)
    monkeypatch.setattr(tasks, "scan_series_folder", AsyncMock(side_effect=OSError("offline")))
    grab, reconcile = AsyncMock(), AsyncMock()
    monkeypatch.setattr(tasks, "grab_missing_issues", grab)
    monkeypatch.setattr(tasks, "reconcile_downloaded_files", reconcile)
    await tasks.refresh_series_full(1, grab_missing=True, job_id=job.id)
    grab.assert_not_awaited()
    reconcile.assert_not_awaited()
    async with sessions() as session:
        finished = await session.get(Job, job.id)
        assert finished.status == JobStatus.FAILED and "offline" in finished.error


async def test_library_scan_finishes_after_a_series_load_error(sessions, monkeypatch):
    async with sessions() as session:
        session.add_all([Series(title="Broken"), Series(title="OK")])
        job = await create_job(session, JobKind.SCAN_LIBRARY)
    monkeypatch.setattr(tasks, "_load_series", AsyncMock(side_effect=[RuntimeError("bad row"), Series(title="OK")]))
    scan = AsyncMock()
    monkeypatch.setattr(tasks, "scan_series_folder", scan)
    await tasks.scan_all_series(job.id)
    scan.assert_awaited_once()
    async with sessions() as session:
        finished = await session.get(Job, job.id)
        assert finished.status == JobStatus.FAILED and finished.finished_at
        assert "1 of 2" in finished.detail and "bad row" in finished.error


async def test_monitor_rotates_backlog_after_reopening_database(sessions, tmp_path, monkeypatch):
    source = SimpleNamespace(name="test", list_releases=AsyncMock(return_value=[]),
                             search_releases=AsyncMock(return_value=[]))
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [source])
    async with sessions() as session:
        session.add(Series(title="Saga", root_folder=RootFolder(path=str(tmp_path)), metadata_refreshed_at=utcnow(),
                           issues=[Issue(number=i) for i in range(1, 11)],
                           source_links=[SeriesSourceLink(source_name="test", external_id="Saga")]))
        await session.commit()
    for _ in range(2):
        assert (await tasks.monitor_all()).checked == 1
    assert [call.args[0] for call in source.search_releases.await_args_list] == [f"Saga {n}" for n in range(1, 11)]


async def test_cursor_migration_is_repeatable(sessions):
    async with sessions() as session:
        session.add(Series(title="Saga"))
        await session.commit()
        conn = await session.connection()
        await conn.exec_driver_sql("ALTER TABLE series DROP COLUMN search_offset")
        await _migrate_sqlite(conn)
        await _migrate_sqlite(conn)
        assert await session.scalar(select(Series.search_offset)) == 0


async def test_unmatched_payload_is_not_downloaded_again(sessions, tmp_path, monkeypatch):
    release = SourceRelease("test", "pack", "Saga #1", issue_number=1)
    source = SimpleNamespace(name="test", list_releases=AsyncMock(return_value=[release]),
                             search_releases=AsyncMock(return_value=[release]))
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [source])
    async with sessions() as session:
        series = Series(title="Saga", root_folder=RootFolder(path=str(tmp_path)), issues=[Issue(number=1)],
                        source_links=[SeriesSourceLink(source_name="test", external_id="Saga")])
        session.add(series)
        await session.commit()
        session.add(Download(series_id=series.id, kind=DownloadKind.DIRECT, status=DownloadStatus.NEEDS_ATTENTION,
                             source_name="test", payload="pack"))
        await session.commit()
        series = await tasks._load_series(session, series.id)
        assert await tasks.grab_missing_issues(session, series, {}) == 0
        source.list_releases.return_value = [release, SourceRelease("test", "alt", "Saga #1", issue_number=1)]
        assert await tasks.grab_missing_issues(session, series, {}) == 1


async def test_shared_prefix_does_not_link_a_spinoff(sessions, monkeypatch):
    source = SimpleNamespace(name="test", search_series=AsyncMock(return_value=[
        SourceSeries("test", "Secret Wars Journal", "Secret Wars Journal"),
    ]))
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [source])
    async with sessions() as session:
        series = Series(title="Secret Wars", alt_titles="", source_links=[])
        session.add(series)
        await tasks.link_sources(session, series, {})
        assert series.source_links[0].external_id == "Secret Wars"


async def test_distinct_provider_ids_keep_separate_ownership_on_refresh(sessions, monkeypatch):
    monkeypatch.setattr(tasks.comicvine, "list_issues", AsyncMock(return_value=[
        IssueMetadata("11", 1, "1", "First"), IssueMetadata("12", 1.001, "1", "Other"),
    ]))
    async with sessions() as session:
        series = Series(title="Saga", comicvine_id=50, issues=[
            Issue(number=1, display_number="1", comicvine_id=11, downloaded=True, monitored=False),
        ])
        session.add(series)
        await session.commit()
        assert await tasks.update_issues(session, series) == 1
        assert await tasks.update_issues(session, series) == 0
        first, other = series.issues
        assert first.downloaded and not first.monitored and first.title == "First"
        assert not other.downloaded and other.monitored and other.comicvine_id == 12


@pytest.mark.parametrize("title,excerpt", [
    ("New Avengers #1-28 (2013-2015)", "Year : 2013"),
    ("New Avengers #1-28", "Year : 2013 – 2015"),
])
def test_year_ranges_protect_against_other_runs(title, excerpt):
    html = f'<article><h1 class="post-title"><a href="/pack">{title}</a></h1>{excerpt}</article>'
    release, = parse_search_page(html, "https://getcomics.org")
    assert release.year is None and release.year_span == (2013, 2015)
    assert release_covers_issue(release, Issue(number=10, released_at=datetime(2015, 1, 1)))
    assert not release_covers_issue(release, Issue(number=10, released_at=datetime(2006, 1, 1)))


async def test_exact_year_beats_undated_and_adjacent_year_releases(monkeypatch):
    enqueue = AsyncMock()
    monkeypatch.setattr(tasks, "enqueue_direct", enqueue)
    issue = Issue(id=7, number=1, released_at=datetime(2015, 5, 1))
    releases = [SourceRelease("test", str(y), "Secret Wars #1", issue_number=1, year=y)
                for y in (None, 2016, 2015)]
    assert await tasks._grab_matches(None, Series(title="Secret Wars"), "test", releases,
                                     {7: issue}, {"secret wars"}) == 1
    assert enqueue.await_args.args[4] == "2015"


async def test_wanted_pages_filter_before_limiting(sessions):
    async with sessions() as session:
        future = datetime.now(timezone.utc) + timedelta(days=30)
        session.add(Series(title="Saga", issues=[Issue(number=1, released_at=future), Issue(number=2, monitored=False),
                                                *[Issue(number=n) for n in range(3, 106)]]))
        await session.commit()
        assert len(await system.wanted(session=session)) == 100
        assert [i.number for i in await system.wanted(offset=100, session=session)] == [103, 104, 105]
        assert [i.number for i in await system.wanted(scope="future", session=session)] == [1]
        assert [i.number for i in await system.wanted(scope="missing", limit=1, session=session)] == [2]


async def test_simultaneous_direct_grabs_create_only_one_queue_entry(sessions):
    async with sessions() as session:
        session.add(Series(title="Saga"))
        await session.commit()

    async def grab():
        async with sessions() as session:
            series = await tasks._load_series(session, 1)
            return await tasks.enqueue_direct(session, series, None, "test", "post", "Saga #1")

    outcomes = await asyncio.gather(grab(), grab(), return_exceptions=True)
    assert sum(isinstance(r, tasks.DirectAlreadyQueued) for r in outcomes) == 1
    async with sessions() as session:
        assert len((await session.scalars(select(Download))).all()) == 1


async def test_torrent_lookup_tries_next_template_after_wrong_year(sessions, tmp_path, monkeypatch):
    from pullarr.sources.base import TorrentRelease

    async with sessions() as session:
        series = Series(title="Secret Wars", root_folder=RootFolder(path=str(tmp_path)),
                        issues=[Issue(number=1, released_at=datetime(2015, 5, 1))],
                        search_templates="{series} {issue}\n{series} T{issue:02d}")
        session.add(series)
        await session.commit()
        series = await tasks._load_series(session, series.id)
        indexer = SimpleNamespace(name="test", search=AsyncMock(side_effect=[
            [TorrentRelease("test", "Secret Wars 1 (1984)", "old", seeders=10)],
            [TorrentRelease("test", "Secret Wars T01 (2015)", "new", seeders=2)],
        ]))
        monkeypatch.setattr(tasks.registry, "enabled_torrent_indexers", lambda _: [indexer])
        enqueue = AsyncMock()
        monkeypatch.setattr(tasks, "enqueue_torrent", enqueue)
        assert await tasks.grab_missing_issues(session, series, {"qbittorrent_enabled": "true"}) == 1
        assert enqueue.await_args.args[2] == "new"


def test_announced_series_refresh_daily():
    from pullarr.models import SeriesStatus

    series = Series(title="New", status=SeriesStatus.NOT_YET_RELEASED,
                    metadata_refreshed_at=utcnow() - timedelta(days=2))
    assert tasks.metadata_refresh_due(series)
    series.status = SeriesStatus.FINISHED
    assert not tasks.metadata_refresh_due(series)


@pytest.mark.parametrize("status", [DownloadStatus.DONE, DownloadStatus.FAILED])
async def test_stale_removal_preserves_terminal_status(sessions, status):
    async with sessions() as session:
        dl = Download(kind=DownloadKind.DIRECT, status=status, error="original")
        session.add(dl)
        await session.commit()
        assert await queue._remove_downloads(session, [dl.id]) == 0
        await session.refresh(dl)
        assert dl.status == status and dl.error == "original"
