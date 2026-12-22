from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from pullarr.api import search
from pullarr.metadata.base import SeriesMetadata
from pullarr.metadata.comicvine import ComicVineError
from pullarr.models import Issue, Series
from pullarr.sources.base import SourceRelease
from pullarr.sources.getcomics import parse_search_page


def volume(id, title, year, issues):
    return SeriesMetadata("comicvine", str(id), title, year=year, total_issues=issues)


async def test_literal_year_title_and_library_link(sessions, monkeypatch):
    run = volume(10, "Wonder Woman", 1942, 329)
    tie_in = volume(20, "Wonder Woman 1984", 2020, 1)
    provider = AsyncMock(side_effect=[[run], [tie_in, run, volume(30, "1984", 1984, 1)]])
    monkeypatch.setattr(search.comicvine, "search", provider)
    async with sessions() as db:
        local = Series(title=tie_in.title, comicvine_id=20)
        db.add(local)
        await db.commit()
        rows = await search.search_metadata("Wonder Woman 1984", db)
        assert [(r.provider_id, r.in_library, r.library_id) for r in rows] == [
            ("20", True, local.id), ("10", False, None),
        ]
        assert provider.await_args_list == [
            call("Wonder Woman", limit=50), call("Wonder Woman 1984", limit=25),
        ]


async def test_parenthesized_year_and_blank_query_avoid_extra_requests(sessions, monkeypatch):
    provider = AsyncMock(return_value=[
        volume(10, "Iron Man 2020", 1994, 30), volume(20, "Iron Man", 2020, 1),
    ])
    monkeypatch.setattr(search.comicvine, "search", provider)
    async with sessions() as db:
        assert await search.search_metadata("  ", db) == []
        rows = await search.search_metadata("Iron Man (2020)", db)
        assert rows[0].provider_id == "20"
        provider.assert_awaited_once_with("Iron Man", limit=50)


async def test_optional_literal_lookup_failure_preserves_results(sessions, monkeypatch):
    provider = AsyncMock(side_effect=[[volume(1, "Batman", 2016, 163)], ComicVineError("busy")])
    monkeypatch.setattr(search.comicvine, "search", provider)
    async with sessions() as db:
        assert (await search.search_metadata("Batman 2016", db))[0].year == 2016


def cards(*titles):
    return parse_search_page("".join(
        f'<article><div class="post-title"><a href="/{i}">{t}</a></div></article>'
        for i, t in enumerate(titles)
    ), "https://example.org")


@pytest.fixture
async def older_run(sessions, monkeypatch):
    async with sessions() as db:
        series = Series(title="New Avengers", year=2013, status="cancelled", total_issues=33,
                        issues=[Issue(number=i, display_number=str(i),
                                      released_at=datetime(2013 + (i - 1) // 12, 1, 1, tzinfo=timezone.utc))
                                for i in range(1, 34)])
        db.add(series)
        await db.commit()
        source = SimpleNamespace(name="getcomics", list_releases=AsyncMock(return_value=[
            SourceRelease("getcomics", "trade", "New Avengers Vol. 2 (TPB) (2026)", year=2026),
        ]), search_releases=AsyncMock(return_value=[]))
        monkeypatch.setattr(search.registry, "enabled_ddl_sources", lambda _: [source])
        yield db, series, source


async def test_year_fallback_finds_matching_run_without_other_volumes_or_spinoffs(older_run):
    db, series, source = older_run
    source.search_releases.return_value = cards(
        "New Avengers Vol. 2 #1 – 34 + Annual + TPBs (2010-2013)",
        "New Avengers Vol. 3 #1 – 33 + Extras (2013-2015)",
        "New Avengers #1 – 28 + Annual (2013-2015)",
        "New Avengers Annual #1 (2013)",
        "New Avengers #24 (2026)",
        "New Avengers #1",
    )
    rows = await search.search_releases(series_id=series.id, session=db)
    source.search_releases.assert_awaited_once_with("New Avengers 2013")
    assert [(r.issue_end, r.outside_run) for r in rows] == [(33, False), (28, False), (None, True)]


async def test_failed_year_fallback_keeps_manual_choices(older_run):
    db, series, source = older_run
    source.search_releases.side_effect = TimeoutError("private")
    result = await search.search_releases(series_id=series.id, session=db, include_source_status=True)
    assert len(result.releases) == 1 and result.releases[0].outside_run
    assert len(result.warnings) == 1 and "private" not in result.warnings[0]


@pytest.mark.parametrize("case", ["ongoing", "incomplete", "unknown_year", "within_tolerance"])
async def test_no_extra_search_without_clear_date_conflict(older_run, case):
    db, series, source = older_run
    if case == "ongoing":
        series.status = "releasing"
    elif case == "incomplete":
        series.issues[-1].released_at = None
    elif case == "unknown_year":
        source.list_releases.return_value[0].year = None
    else:
        source.list_releases.return_value[0].year = 2016
    rows = await search.search_releases(series_id=series.id, session=db)
    assert not rows[0].outside_run
    source.search_releases.assert_not_awaited()


async def test_custom_query_is_not_rewritten(older_run):
    db, series, source = older_run
    await search.search_releases(series_id=series.id, session=db, q="Other title")
    source.search_releases.assert_awaited_once_with("Other title")
    source.list_releases.assert_not_awaited()
