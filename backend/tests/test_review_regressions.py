import asyncio
import io
import subprocess
import struct
import zipfile
import zlib
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr.api import queue, search
from pullarr.download.archive import ArchiveBudget, ImportValidationError, validate_archive
from pullarr.jobs import tasks
from pullarr.jobs.service import recover_interrupted_downloads
from pullarr.library.importer import import_payload
from pullarr.library.naming import DEFAULT_TEMPLATE
from pullarr.models import Base, Download, DownloadKind, DownloadStatus, HistoryEvent, Issue, RootFolder, Series, SeriesSourceLink
from pullarr.sources.base import SourceRelease


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def download(session, status=DownloadStatus.QUEUED, kind=DownloadKind.DIRECT):
    row = Download(kind=kind, status=status, source_name="getcomics", payload="bad-url")
    session.add(row)
    await session.commit()
    return row


async def test_removing_queued_download_does_not_cancel_retry(session):
    row = await download(session)
    await queue._remove_downloads(session, [row.id])
    await queue.retry_download(row.id, session)
    assert row.status == DownloadStatus.QUEUED
    assert not tasks._is_cancelled(row.id)


async def test_retry_waits_for_cancelled_worker_to_exit(session):
    row = await download(session, DownloadStatus.DOWNLOADING)
    token = Event()
    tasks._active_downloads[row.id] = token
    try:
        await queue._remove_downloads(session, [row.id])
        assert token.is_set()
        with pytest.raises(HTTPException) as exc:
            await queue.retry_download(row.id, session)
        assert exc.value.status_code == 409
    finally:
        tasks._active_downloads.pop(row.id)
    await queue.retry_download(row.id, session)
    assert not tasks._is_cancelled(row.id)


async def test_import_cannot_be_cancelled_halfway_through_files(session):
    row = await download(session, DownloadStatus.IMPORTING)
    tasks._importing_downloads.add(row.id)
    try:
        with pytest.raises(HTTPException) as exc:
            await queue._remove_downloads(session, [row.id])
        assert exc.value.status_code == 409
        assert row.status == DownloadStatus.IMPORTING
    finally:
        tasks._importing_downloads.discard(row.id)


async def test_stalled_import_without_file_work_can_be_removed(session):
    row = await download(session, DownloadStatus.IMPORTING, DownloadKind.TORRENT)
    await queue._remove_downloads(session, [row.id])
    assert row.status == DownloadStatus.FAILED


async def test_restart_only_recovers_interrupted_direct_attempts(session):
    rows = [await download(session, state) for state in DownloadStatus]
    torrent = await download(session, DownloadStatus.DOWNLOADING, DownloadKind.TORRENT)
    assert await recover_interrupted_downloads(session) == 2
    assert await recover_interrupted_downloads(session) == 0
    for row, original in zip(rows, DownloadStatus):
        if original in (DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING):
            assert row.status == DownloadStatus.FAILED
            assert row.error_code == "interrupted"
            await queue.retry_download(row.id, session)
            assert row.status == DownloadStatus.QUEUED
        else:
            assert row.status == original
    assert torrent.status == DownloadStatus.DOWNLOADING


async def test_worker_token_removed_even_on_early_failure(session, monkeypatch):
    row = await download(session)
    async def fail(*args):
        assert tasks.download_is_active(row.id)
        raise RuntimeError("test failure")
    monkeypatch.setattr(tasks, "_run_direct_attempt", fail)
    with pytest.raises(RuntimeError):
        await tasks._run_direct_download(session, row)
    assert not tasks.download_is_active(row.id)


async def series_fixture(session):
    series = Series(title="Test", sort_title="test", alt_titles="", issues=[
        Issue(number=1, display_number="1", monitored=True, downloaded=False),
    ], source_links=[SeriesSourceLink(source_name="getcomics", external_id="Test")])
    session.add(series)
    await session.commit()
    return series


@pytest.mark.parametrize("issue_linked", [True, False])
async def test_blocked_release_does_not_hide_alternative(session, monkeypatch, tmp_path, issue_linked):
    series = await series_fixture(session)
    from pullarr.models import RootFolder
    series.root_folder = RootFolder(path=str(tmp_path))
    blocked = await download(session, DownloadStatus.FAILED)
    blocked.series_id = series.id
    blocked.issue_id = series.issues[0].id if issue_linked else None
    blocked.blocked = True
    await session.commit()
    source = SimpleNamespace(name="getcomics", list_releases=AsyncMock(return_value=[
        SourceRelease("getcomics", "bad-url", "Test #1", issue_number=1),
        SourceRelease("getcomics", "good-url", "Test #1", issue_number=1),
    ]))
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda values: [source])
    assert await tasks.grab_missing_issues(session, series, {}) == 1
    queued = (await session.execute(select(Download).where(Download.status == DownloadStatus.QUEUED))).scalar_one()
    assert queued.payload == "good-url"


async def test_search_failure_is_distinct_from_no_matches(session, monkeypatch):
    series = await series_fixture(session)
    source = SimpleNamespace(name="getcomics", list_releases=AsyncMock(side_effect=RuntimeError("secret-url")))
    monkeypatch.setattr(search.registry, "apply_settings", AsyncMock(return_value={"qbittorrent_enabled": "false"}))
    monkeypatch.setattr(search.registry, "enabled_ddl_sources", lambda values: [source])
    with pytest.raises(HTTPException) as exc:
        await search.search_releases(series_id=series.id, session=session)
    assert exc.value.status_code == 502
    assert "getcomics" in exc.value.detail
    assert "secret-url" not in exc.value.detail
    source.list_releases = AsyncMock(return_value=[])
    assert await search.search_releases(series_id=series.id, session=session) == []


async def test_partial_source_failure_keeps_results_and_warns(session, monkeypatch):
    series = await series_fixture(session)
    sources = [
        SimpleNamespace(name="bad", list_releases=AsyncMock(side_effect=TimeoutError())),
        SimpleNamespace(name="good", list_releases=AsyncMock(return_value=[SourceRelease("good", "url", "Test #1", issue_number=1)])),
    ]
    monkeypatch.setattr(search.registry, "apply_settings", AsyncMock(return_value={"qbittorrent_enabled": "false"}))
    monkeypatch.setattr(search.registry, "enabled_ddl_sources", lambda values: sources)
    result = await search.search_releases(series_id=series.id, session=session, include_source_status=True)
    assert len(result.releases) == 1
    assert len(result.warnings) == 1
    assert "bad" in result.warnings[0]


async def test_resolving_manual_repair_never_requeues_payload(session):
    row = await download(session, DownloadStatus.NEEDS_ATTENTION)
    await queue.resolve_download(row.id, session)
    assert row.status == DownloadStatus.DONE
    assert (await session.execute(select(HistoryEvent.event))).scalar_one() == "resolved"
    with pytest.raises(HTTPException):
        await queue.resolve_download(row.id, session)


async def test_failed_downloads_can_be_paged(session):
    rows = [await download(session, DownloadStatus.FAILED) for _ in range(4)]
    page = await queue.get_failed_queue(limit=2, offset=2, session=session)
    assert [item.id for item in page] == [rows[1].id, rows[0].id]


async def test_filesystem_workers_are_serialized_without_blocking_loop(monkeypatch):
    from pullarr.library import work
    monkeypatch.setattr(work, "_filesystem_lock", asyncio.Lock())
    started, release, second_started = Event(), Event(), Event()
    def first():
        started.set()
        assert release.wait(timeout=5)
    first_task = asyncio.create_task(work.run_library_work(first))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        second_task = asyncio.create_task(work.run_library_work(second_started.set))
        await asyncio.sleep(0)
        assert not second_started.is_set()
        release.set()
        await asyncio.gather(first_task, second_task)
        assert second_started.is_set()
    finally:
        release.set()
        await first_task


async def test_scan_applies_detached_worker_results_on_the_loop(monkeypatch, tmp_path, session):
    import threading
    from pullarr.library import scanner
    original = Issue(id=1, number=1, downloaded=False, file_path="")
    series = Series(title="Test", issues=[original])
    session.add(series)
    await session.commit()
    loop_thread = threading.get_ident()
    def scan(series, copies, folders, root=None, expect_content=None, *, naming_template):
        assert threading.get_ident() != loop_thread
        assert copies[0] is not original
        copies[0].downloaded = True
        copies[0].file_path = str(tmp_path / "comic.cbz")
        assert original.downloaded is False
        return scanner.ScanResult(matched_issues=1)
    monkeypatch.setattr(scanner, "scan_series", scan)
    result = await scanner.scan_series_async(session, series, [original], [tmp_path])
    assert result.matched_issues == 1
    assert original.downloaded


@pytest.mark.parametrize("payload", [b"<html>blocked</html>", b"PK\x03\x04truncated", b"Rar!\x1a\x07\x00broken", b"7z\xbc\xaf\x27\x1cbroken"])
def test_invalid_archive_never_enters_library(tmp_path, payload):
    path = tmp_path / "Test 001.cbz"
    path.write_bytes(payload)
    issue = Issue(id=1, number=1, display_number="1", downloaded=False)
    series = Series(id=1, title="Test", alt_titles="", folder_name="Test")
    (tmp_path / "library").mkdir()
    with pytest.raises(ImportValidationError):
        import_payload(path, series, [issue], tmp_path / "library", DEFAULT_TEMPLATE)
    assert not issue.downloaded
    assert not list((tmp_path / "library").rglob("*.cbz"))


def test_valid_7z_pages_are_decoded_without_extraction(tmp_path):
    # bsdtar can create 7z without adding a Python dependency or test fixture download.
    page = tmp_path / "001.png"
    page.write_bytes(b"page fixture")
    archive = tmp_path / "comic.cb7"
    subprocess.run(["bsdtar", "--format=7zip", "-cf", str(archive), "-C", str(tmp_path), page.name], check=True)
    page.unlink()
    validate_archive(archive)
    assert not page.exists()


def stored_rar(members):
    # Synthetic RAR4 entries, with header and file CRCs; no external fixture.
    def block(kind, flags, body):
        header = struct.pack("<BHH", kind, flags, 7 + len(body)) + body
        return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

    archive = b"Rar!\x1a\x07\x00" + block(0x73, 0, b"\0" * 6)
    for name, content in members:
        name = name.encode()
        header = struct.pack(
            "<IIBIIBBHI", len(content), len(content), 3, zlib.crc32(content),
            0, 20, 0x30, len(name), 0o100644,
        ) + name
        archive += block(0x74, 0x8000, header) + content
    return archive + block(0x7B, 0, b"")


def comic_zip(name="001.png", content=b"synthetic page fixture"):
    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, "w") as comic:
            comic.writestr(name, content)
        return buffer.getvalue()


def test_valid_stored_rar_pages_are_decoded_without_extraction(tmp_path):
    path = tmp_path / "comic.cbr"
    path.write_bytes(stored_rar([("001.png", b"synthetic page fixture")]))
    validate_archive(path)
    validate_archive(path, allow_pack=True)
    assert not (tmp_path / "001.png").exists()


async def test_rar_bundle_download_marks_each_issue_downloaded(session, tmp_path, monkeypatch):
    pack = stored_rar([
        ("Year One/Series #1.cbr", stored_rar([("001.png", b"page one")])),
        ("Year One/Series #2.cbz", comic_zip()),
        ("info.txt", b"ignored sidecar"),
    ])
    library = tmp_path / "library"
    library.mkdir()
    issues = [Issue(number=n, display_number=str(n)) for n in (1, 2)]
    series = Series(title="Series", folder_name="Series", issues=issues,
                    root_folder=RootFolder(path=str(library)))
    session.add(series)
    await session.flush()
    row = Download(series_id=series.id, issue_id=issues[0].id, kind=DownloadKind.DIRECT,
                   status=DownloadStatus.QUEUED, source_name="fixture", payload="year-one")
    session.add(row)
    await session.commit()
    staging = tmp_path / "staging"
    monkeypatch.setattr(tasks.registry, "apply_settings", AsyncMock(return_value={
        "source_fixture_enabled": "true", "naming_template": DEFAULT_TEMPLATE,
        "ddl_directory": str(staging),
    }))
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=pack),
    )) as client:
        source = SimpleNamespace(client=client, resolve_downloads=AsyncMock(
            return_value=[["https://example.test/year-one.rar"]],
        ))
        monkeypatch.setitem(tasks.registry.DDL_SOURCES, "fixture", source)
        await tasks._run_direct_download(session, row)

    assert row.status == DownloadStatus.DONE, row.error
    for issue, filename in zip(issues, ("Series #001.cbr", "Series #002.cbz"), strict=True):
        await session.refresh(issue)
        assert issue.downloaded
        assert issue.file_download_id == row.id
        assert issue.file_path == str(library / "Series" / filename)
        assert Path(issue.file_path).is_file()
    assert list(staging.iterdir()) == []


def test_multiple_packs_and_mixed_nesting_import_together(tmp_path):
    payload = tmp_path / "payload"
    payload.mkdir()
    inner_rar = stored_rar([("Series #1.cbz", comic_zip())])
    (payload / "part1.zip").write_bytes(comic_zip("inner.rar", inner_rar))
    (payload / "part2.rar").write_bytes(stored_rar([
        ("inner.zip", comic_zip("Series #2.cbz", comic_zip())),
    ]))
    for path in payload.iterdir():
        validate_archive(path, allow_pack=True)
    library = tmp_path / "library"
    library.mkdir()
    series = Series(id=1, title="Series", folder_name="Series")
    issues = [Issue(id=n, number=n, display_number=str(n), downloaded=False) for n in (1, 2)]
    imported = import_payload(payload, series, issues, library, DEFAULT_TEMPLATE)
    assert [item.issue.id for item in imported] == [1, 2]


@pytest.mark.parametrize(("name", "content", "error"), [
    pytest.param("Series #2.cbz", b"corrupt comic", "not ZIP, RAR, or 7z", id="corrupt-comic"),
    pytest.param("../Series #2.cbz", comic_zip(), "unsafe member path", id="unsafe-path"),
])
def test_invalid_rar_bundle_never_partially_imports(tmp_path, name, content, error):
    path = tmp_path / "bundle.rar"
    path.write_bytes(stored_rar([("Series #1.cbz", comic_zip()), (name, content)]))
    with pytest.raises(ImportValidationError, match=error):
        validate_archive(path, allow_pack=True)
    library = tmp_path / "library"
    library.mkdir()
    series = Series(id=1, title="Series", folder_name="Series")
    issues = [Issue(id=n, number=n, display_number=str(n), downloaded=False) for n in (1, 2)]
    with pytest.raises(ImportValidationError, match=error):
        import_payload(path, series, issues, library, DEFAULT_TEMPLATE, move=True)
    assert path.is_file()
    assert not list(library.rglob("*.cbz"))


def test_rar_pack_and_its_comics_share_the_expanded_size_budget(tmp_path):
    comic = comic_zip(content=b"page" * 10)
    path = tmp_path / "bundle.rar"
    path.write_bytes(stored_rar([("Series #1.cbz", comic), ("Series #2.cbz", comic)]))
    budget = ArchiveBudget(limit=2 * len(comic) + 79)
    with pytest.raises(ImportValidationError, match="expanded size"):
        validate_archive(path, allow_pack=True, _budget=budget)
