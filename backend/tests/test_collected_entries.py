"""Trade lines that ComicVine tracks as their own series.

Avengers: Time Runs Out (2015), ComicVine 4050-79464, has four "issues"
titled "Volume One" … "Volume Four"; GetComics posts them as a single
"Avengers – Time Runs Out Vol. 1 – 4 (TPB) (2015)". Searches used to find
that post and queue nothing, without saying why.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr.jobs import tasks
from pullarr.library.matcher import find_media_files, match_files
from pullarr.models import Base, Download, Issue, RootFolder, Series, SeriesSourceLink
from pullarr.sources.base import SourceRelease
from pullarr.util import (
    collected_volume_span,
    is_collected_entry,
    release_covers_issue,
    release_title_matches,
)

from .stubs import StubSource

PACK = "Avengers – Time Runs Out Vol. 1 – 4 (TPB) (2015)"
STORY_ARC = "Avengers – Time Runs Out (Story Arc) (2014-2015)"
WORDS = ["One", "Two", "Three", "Four"]


def trade_line() -> Series:
    series = Series(id=29, title="Avengers: Time Runs Out", alt_titles="", year=2015,
                    total_issues=4, status="finished")
    series.issues = [
        Issue(id=n, series_id=29, number=float(n), display_number=str(n),
              title=f"Volume {WORDS[n - 1]}", format="", downloaded=False, monitored=True,
              released_at=datetime(2015, 6 + n, 1, tzinfo=timezone.utc))
        for n in range(1, 5)
    ]
    return series


def release(title: str, issue_number=None) -> SourceRelease:
    return SourceRelease(source_name="getcomics", external_id=f"https://getcomics.test/{title}",
                         title=title, issue_number=issue_number, year=2015)


class TestHelpers:
    @pytest.mark.parametrize("title,format_name,expected", [
        ("Volume One", "", True),
        ("Vol. 2", "", True),
        ("Volume 3: The Last Days", "", True),
        ("Book 4", "", True),
        ("", "Trade Paperback", True),
        ("Book of Doom", "", False),
        ("The Court of Owls, Part One", "", False),
        ("", "Comic", False),
    ])
    def test_is_collected_entry(self, title, format_name, expected):
        issue = Issue(number=1.0, display_number="1", title=title, format=format_name)
        assert is_collected_entry(issue) is expected

    @pytest.mark.parametrize("title,expected", [
        (PACK, (1, 4)),
        ("Batman Vol. 3 – I Am Bane (TPB) (2017)", (3, 3)),
        ("Batman v2 #12 (2012)", None),
        ("Batman #12 (2012)", None),
        (STORY_ARC, None),
    ])
    def test_collected_volume_span(self, title, expected):
        assert collected_volume_span(title) == expected

    def test_title_match_accepts_collected_suffix_only(self):
        wanted = {"avengers time runs out"}
        assert release_title_matches(PACK, wanted)
        assert release_title_matches("Avengers – Time Runs Out (2015)", wanted)
        # a numbered issue must match the series title exactly
        assert not release_title_matches("Avengers – Time Runs Out Vol. 2 #3 (2015)", wanted)
        # a longer, different series that merely starts the same way
        assert not release_title_matches("Avengers – Time Runs Out Again Vol. 1 (2016)", wanted)


class TestCoverage:
    def test_pack_covers_every_volume_entry(self):
        series = trade_line()
        assert [release_covers_issue(release(PACK), i, series) for i in series.issues] == [True] * 4

    def test_single_volume_covers_only_its_entry(self):
        series = trade_line()
        single = release("Avengers – Time Runs Out Vol. 2 (TPB) (2015)")
        assert [release_covers_issue(single, i, series) for i in series.issues] == [False, True, False, False]

    def test_story_arc_of_single_issues_is_not_a_volume(self):
        series = trade_line()
        assert not any(release_covers_issue(release(STORY_ARC), i, series) for i in series.issues)

    def test_regular_issues_are_not_satisfied_by_a_trade(self):
        series = Series(id=1, title="Batman", alt_titles="", year=2016, total_issues=50, status="finished")
        series.issues = [Issue(id=3, series_id=1, number=3.0, display_number="3",
                               title="I Am Gotham, Part Three", format="",
                               released_at=datetime(2016, 8, 1, tzinfo=timezone.utc))]
        trade = release("Batman Vol. 3 – I Am Bane (TPB) (2016)")
        assert not release_covers_issue(trade, series.issues[0], series)


async def test_grab_queues_one_download_for_the_pack(monkeypatch):
    grabbed = []

    async def fake_enqueue(session, series, issue, source_name, external_id, title=""):
        grabbed.append((issue.number, title))

    monkeypatch.setattr(tasks, "enqueue_direct", fake_enqueue)
    series = trade_line()
    remaining = {i.number: i for i in series.issues}
    count = await tasks._grab_matches(
        None, series, "getcomics", [release(STORY_ARC), release(PACK)], remaining,
        {"avengers time runs out"}, failed_releases=set(),
    )
    assert count == 1
    assert grabbed == [(1.0, PACK)]
    assert remaining == {}


def test_in_flight_pack_reserves_every_volume():
    series = trade_line()
    download = Download(series_id=29, issue_id=1, title=PACK)
    assert tasks._download_covered_issue_ids(download, series.issues) == {1, 2, 3, 4}


class TestImport:
    def test_volume_files_without_comicinfo_land_on_volume_entries(self, tmp_path):
        series = trade_line()
        for n in (1, 2, 3, 4):
            (tmp_path / f"Avengers - Time Runs Out v0{n} (2015) (Digital) (Zone-Empire).cbr").write_bytes(b"x")
        result = match_files(find_media_files(tmp_path), series.issues, series)
        assert not result.unmatched
        assert sorted((m.media.volume_number, m.issue.number) for m in result.matched) == [
            (1, 1.0), (2, 2.0), (3, 3.0), (4, 4.0),
        ]

    def test_one_archive_spanning_the_volumes_covers_them(self, tmp_path):
        series = trade_line()
        (tmp_path / "Avengers - Time Runs Out v01-04 (2015).cbz").write_bytes(b"x")
        result = match_files(find_media_files(tmp_path), series.issues, series)
        assert [sorted(i.number for i in m.covered_issues) for m in result.matched] == [[1.0, 2.0, 3.0, 4.0]]

    def test_regular_issue_is_not_taken_by_a_volume_file(self, tmp_path):
        issues = [Issue(id=3, series_id=1, number=3.0, display_number="3",
                        title="I Am Gotham, Part Three", format="")]
        (tmp_path / "Batman v03 (2017).cbz").write_bytes(b"x")
        result = match_files(find_media_files(tmp_path), issues)
        assert all(m.issue is None and not m.covered_issues for m in result.matched)


# ------------------------------------------------------- explaining an empty search

@pytest.fixture(autouse=True)
def clean_outages(monkeypatch):
    monkeypatch.setattr(tasks, "_source_cooldown_until", {})
    monkeypatch.setattr(tasks, "_link_retry_at", {})


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


class ListingSource(StubSource):
    name = "fake"

    def __init__(self, titles):
        self.titles = titles

    async def list_releases(self, query):
        return [release(t) for t in self.titles]

    async def search_releases(self, query):
        return []


async def stored_series(session, tmp_path, *, linked=True, trade=False):
    series = Series(title="Avengers: Time Runs Out", sort_title="avengers time runs out",
                    folder_name="Avengers Time Runs Out (2015)", alt_titles="", year=2015,
                    total_issues=4, status="finished", root_folder=RootFolder(path=str(tmp_path)))
    series.issues = [
        Issue(number=float(n), display_number=str(n), monitored=True,
              title=f"Volume {WORDS[n - 1]}" if trade else f"Chapter {n}")
        for n in range(1, 5)
    ]
    if linked:
        series.source_links = [SeriesSourceLink(source_name="fake", external_id="Avengers – Time Runs Out")]
    session.add(series)
    await session.commit()
    return await tasks._load_series(session, series.id)


def use_source(monkeypatch, source, tmp_path):
    values = {"source_fake_enabled": "true", "source_priority": "fake",
              "qbittorrent_enabled": "false", "ddl_directory": str(tmp_path / "staging")}
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda values: [source])
    return values


async def test_empty_search_says_what_the_source_had(db_session, tmp_path, monkeypatch):
    values = use_source(monkeypatch, ListingSource([STORY_ARC]), tmp_path)
    series = await stored_series(db_session, tmp_path)
    notes: list[str] = []
    assert await tasks.grab_missing_issues(db_session, series, values, only_monitored=False,
                                           straggler_cap=None, notes=notes) == 0
    assert notes == ["fake: 1 release found, none covered the 4 missing issues"]


async def test_unlinked_source_is_reported(db_session, tmp_path, monkeypatch):
    values = use_source(monkeypatch, ListingSource([PACK]), tmp_path)
    series = await stored_series(db_session, tmp_path, linked=False)
    notes: list[str] = []
    await tasks.grab_missing_issues(db_session, series, values, notes=notes)
    assert notes == ["fake: not linked to this series (use Edit sources to pick its listing)"]


async def test_trade_line_search_queues_the_pack(db_session, tmp_path, monkeypatch):
    values = use_source(monkeypatch, ListingSource([STORY_ARC, PACK]), tmp_path)
    series = await stored_series(db_session, tmp_path, trade=True)
    notes: list[str] = []
    assert await tasks.grab_missing_issues(db_session, series, values, only_monitored=False,
                                           straggler_cap=None, notes=notes) == 1
    downloads = (await db_session.execute(select(Download))).scalars().all()
    assert [d.title for d in downloads] == [PACK]
    assert notes == []
    # the next monitor pass sees all four volumes reserved by the pack
    assert await tasks.grab_missing_issues(db_session, series, values, notes=notes) == 0
    assert notes == ["Nothing to search: every released issue is downloaded or already queued"]
