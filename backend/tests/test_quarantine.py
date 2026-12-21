from datetime import datetime, timedelta, timezone
import os
import time

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr import settings_service
from pullarr.jobs.quarantine import expire_quarantine, quarantine_payload
from pullarr.models import Base, Download, DownloadKind, DownloadStatus, HistoryEvent


@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        await settings_service.set_many(db, {"ddl_directory": str(tmp_path)})
        yield db
    await engine.dispose()


def age(folder, days):
    stamp = time.time() - days * 86400
    for path in [*folder.iterdir(), folder]:
        os.utime(path, (stamp, stamp), follow_symlinks=False)


def quarantine(tmp_path, number=1):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "pack.zip").write_bytes(b"download")
    return quarantine_payload(incoming, {"ddl_directory": str(tmp_path)}, number)


@pytest.mark.parametrize("value", ["-1", "1.5", "366", "", "bad"])
def test_retention_requires_whole_days(value):
    with pytest.raises(ValueError, match="Quarantine retention"):
        settings_service.validate_updates({"quarantine_retention_days": value})


async def test_default_expiry_respects_recent_changes_and_replacements(session, tmp_path):
    old = quarantine(tmp_path)
    changed = quarantine(tmp_path, 2)
    replaced = quarantine(tmp_path, 3)
    recent = quarantine(tmp_path, 4)
    for folder in [old, changed, replaced]:
        age(folder, 3)
    (changed / "pack.zip").touch()
    quarantine(tmp_path, 3)
    age(recent, 1.99)
    assert await expire_quarantine(session) == 1
    assert not old.exists()
    assert all((path / "pack.zip").is_file() for path in [changed, replaced, recent])
    assert await expire_quarantine(session) == 0


async def test_disabled_and_custom_retention_apply_without_restart(session, tmp_path):
    old = quarantine(tmp_path)
    age(old, 10)
    for days in ("0", "11"):
        await settings_service.set_many(session, {"quarantine_retention_days": days})
        assert await expire_quarantine(session) == 0
        assert old.exists()
    await settings_service.set_many(session, {"quarantine_retention_days": "9"})
    assert await expire_quarantine(session) == 1
    assert not old.exists()


async def test_legacy_quarantine_requires_recorded_path_and_preserves_failure(session, tmp_path):
    folder = tmp_path / "quarantine" / "download-150"
    folder.mkdir(parents=True)
    (folder / "pack.zip").touch()
    age(folder, 3)
    assert await expire_quarantine(session) == 0
    failed_at = datetime.now(timezone.utc) - timedelta(days=3)
    dl = Download(id=150, kind=DownloadKind.DIRECT, status=DownloadStatus.FAILED,
                  error_code="import_collision", updated_at=failed_at,
                  error=f"import collision; downloaded payload kept at {folder}")
    session.add(dl)
    await session.commit()
    assert await expire_quarantine(session) == 1
    assert not folder.exists()
    await session.refresh(dl)
    assert dl.updated_at == failed_at
    assert dl.status == DownloadStatus.FAILED and dl.error_code == "import_collision"
    assert dl.error == "import collision. Quarantined files expired."


async def test_active_retries_are_skipped_and_old_copies_expire_after_success(session, tmp_path):
    for i, status in enumerate([DownloadStatus.QUEUED, DownloadStatus.DOWNLOADING, DownloadStatus.IMPORTING], 1):
        age(quarantine(tmp_path, i), 4)
        session.add(Download(id=i, kind=DownloadKind.DIRECT, status=status))
    await session.commit()
    assert await expire_quarantine(session) == 0
    retry = await session.get(Download, 1)
    retry.status = DownloadStatus.DONE
    await session.commit()
    assert await expire_quarantine(session) == 1
    assert not (tmp_path / "quarantine" / "download-1").exists()
    assert retry.status == DownloadStatus.DONE and retry.error == ""


async def test_cleanup_skips_links_unrecognized_folders_and_nested_files(session, tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    comic = library / "comic.cbz"
    comic.write_bytes(b"book")
    linked = quarantine(tmp_path)
    (linked / "link").symlink_to(comic)
    nested = quarantine(tmp_path, 2)
    (nested / "subdir").mkdir()
    unknown = quarantine(tmp_path, 3).rename(linked.parent / "other")
    (linked.parent / "download-4").symlink_to(library)
    for path in (linked, nested, unknown):
        age(path, 3)
    assert await expire_quarantine(session) == 0
    assert comic.read_bytes() == b"book"
    assert all((path / "pack.zip").exists() for path in (linked, nested, unknown))
    age(quarantine(tmp_path, 5), 4)
    external = (tmp_path / "quarantine").rename(tmp_path / "external")
    (tmp_path / "quarantine").symlink_to(external)
    assert await expire_quarantine(session) == 0


async def test_legacy_successful_retry_still_expires_by_history(session, tmp_path):
    folder = tmp_path / "quarantine" / "download-42"
    folder.mkdir(parents=True)
    (folder / "old.zip").touch()
    age(folder, 3)
    session.add(Download(id=42, kind=DownloadKind.DIRECT, status=DownloadStatus.DONE))
    session.add(HistoryEvent(event="failed", detail=f"collision; downloaded payload kept at {folder}"))
    await session.commit()
    assert await expire_quarantine(session) == 1
    assert not folder.exists()


async def test_unexpected_user_files_protect_the_whole_folder(session, tmp_path):
    folder = quarantine(tmp_path)
    (folder / "notes.txt").write_text("Do not delete")
    age(folder, 4)
    assert await expire_quarantine(session) == 0
    assert (folder / "notes.txt").read_text() == "Do not delete"
    assert (folder / "pack.zip").is_file()
