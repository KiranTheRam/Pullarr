"""Folder discovery must never assign another run's files by title fragment."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from pullarr.api import library, series as series_api
from pullarr.api.library_import import _candidate_dirs
from pullarr.jobs import tasks
from pullarr.library.folders import find_existing_folder
from pullarr.metadata.base import SeriesMetadata
from pullarr.models import Issue, RootFolder, Series, SeriesFolder
from pullarr.schemas import AddSeriesIn, FolderPreviewIn


@pytest.mark.parametrize("other", ["Paper Girls (2016)", "Paper Girls Deluxe (2015)", "Paper", "Girls"])
def test_different_run_or_partial_title_is_not_a_match(tmp_path, other):
    (tmp_path / other).mkdir()
    series = Series(title="Paper Girls", year=2015)
    assert find_existing_folder(tmp_path, series) is None


def test_rank_across_publishers_and_decline_ties(tmp_path):
    book = Series(title="Lumberjanes/Gotham Academy", year=2016, alt_titles="Crossover")
    (tmp_path / "Crossover").mkdir()
    (tmp_path / "Crossover (2016)").mkdir()
    assert find_existing_folder(tmp_path, book) == "Crossover (2016)"
    for publisher in ("A", "B"):
        (tmp_path / publisher / "LumberjanesGotham Academy (2016)").mkdir(parents=True)
        expected = "A/LumberjanesGotham Academy (2016)" if publisher == "A" else None
        assert find_existing_folder(tmp_path, book) == expected


async def test_preview_and_add_keep_same_year_editions_separate_before_files_exist(sessions, tmp_path, monkeypatch):
    async with sessions() as db:
        root = RootFolder(path=str(tmp_path))
        existing = Series(title="Saga", year=2012, root_folder=root, comicvine_id=1,
                          folder_name="Saga (2012)", extra_folders=[SeriesFolder(path="Extras")])
        db.add(existing)
        await db.commit()
        preview = await library.folder_preview(FolderPreviewIn(
            root_folder_id=root.id, title="Saga", year=2012, comicvine_id=2,
        ), db)
        assert not preview.exists and not preview.matched
        assert preview.folder_name == "Saga (2012) [cv-2]"
        monkeypatch.setattr(series_api.comicvine, "get_series", AsyncMock(
            return_value=SeriesMetadata("comicvine", "2", "Saga", year=2012)))
        body = AddSeriesIn(root_folder_id=root.id, comicvine_id=2)
        for name in ("Saga (2012)", "Extras", str(tmp_path / "Extras" / "Issues")):
            with pytest.raises(HTTPException) as exc:
                await series_api.create_series_record(body.model_copy(update={"folder_name": name}), db)
            assert exc.value.status_code == 409
        second = await series_api.create_series_record(body, db)
        assert second.folder_name == preview.folder_name
        assert not (tmp_path / second.folder_name).exists()


@pytest.mark.parametrize("mode", ["scan", "monitor", "preview"])
@pytest.mark.parametrize("other,custom", [
    ("Giant Days (2018)", ""),
    ("Giant Days Annual", ""),
    ("Giant Days", "My chosen folder"),
    ("Giant Days", ""),
])
async def test_scans_do_not_adopt_wrong_reserved_or_custom_folders(sessions, tmp_path, mode, other, custom):
    async with sessions() as db:
        root = RootFolder(path=str(tmp_path))
        book = Series(title="Giant Days", year=2015, folder_name=custom or "Giant Days (2015)",
                      root_folder=root, issues=[Issue(number=1)], extra_folders=[])
        db.add(book)
        if not custom and other == "Giant Days":
            db.add(Series(title="Another edition", root_folder=root, folder_name=other))
        (tmp_path / other).mkdir()
        (tmp_path / other / "Giant Days #001.pdf").write_bytes(b"%PDF-1.7\n")
        await db.commit()
        if mode == "scan":
            await library.scan(book.id, db)
        else:
            await tasks.scan_series_folder(db, book, save=mode == "monitor")
        assert book.folder_name == (custom or "Giant Days (2015)")
        assert not book.issues[0].downloaded


async def test_available_matching_folder_still_adopted(sessions, tmp_path):
    async with sessions() as db:
        root = RootFolder(path=str(tmp_path))
        book = Series(title="Giant Days", year=2015, folder_name="Giant Days (2015)",
                      root_folder=root, issues=[Issue(number=1)], extra_folders=[])
        db.add(book)
        path = tmp_path / "Boom" / "Giant Days (2015)"
        path.mkdir(parents=True)
        (path / "Giant Days #001.pdf").write_bytes(b"%PDF-1.7\n")
        await db.commit()
        await tasks.scan_series_folder(db, book)
        assert book.folder_name == "Boom/Giant Days (2015)"
        assert book.issues[0].downloaded


@pytest.mark.parametrize("title", ["100 Bullets (1999)", "52 (2006)", "The 99", "300", "An Ordinary Title"])
@pytest.mark.parametrize("art", [None, "folder.jpg", "Cover.PNG"])
def test_numbers_and_artwork_do_not_merge_sibling_series(tmp_path, title, art):
    publisher = tmp_path / "Publisher"
    for name in (title, "Other Series"):
        folder = publisher / name
        folder.mkdir(parents=True)
        (folder / f"{name} #1.pdf").write_bytes(b"%PDF-1.7\n")
    if art:
        (publisher / art).touch()
    assert {f.folder_name for f in _candidate_dirs(tmp_path, set(), set())} == {
        f"Publisher/{title}", "Publisher/Other Series",
    }


@pytest.mark.parametrize("marker", ["Issue ", "Vol. ", "#", ""])
def test_numbered_subdirectories_still_form_one_series(tmp_path, marker):
    for i in (1, 2):
        folder = tmp_path / "Book" / f"{marker}{i:03}"
        folder.mkdir(parents=True)
        (folder / "001.jpg").touch()
    assert [(f.folder_name, f.file_count) for f in _candidate_dirs(tmp_path, set(), set())] == [("Book", 2)]
