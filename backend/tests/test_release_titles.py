"""The direct source and both search paths should agree about title spellings."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from pullarr.api import search
from pullarr.jobs import tasks
from pullarr.models import Issue, RootFolder, Series, SeriesSourceLink
from pullarr.sources.base import SourceRelease, SourceSeries
from pullarr.sources.getcomics import GetComicsSource
from pullarr.util import release_title_keys, release_title_matches, standalone_issue_for_release


@pytest.mark.parametrize("wanted,post,expected", [
    ("North & South", "North and South #1", True),
    ("North and South", "North & South #1–3 (2020)", True),
    ("North & South", "North – South #2", True),
    ("North and South", "North & South Vol. 2 (TPB)", True),
    ("North & South", "North and South Annual #1", False),
    ("North & South", "North and South Vol. 2 #1", False),
    ("North and South", "North South #1", False),
    ("North South", "North and South #1", False),
    ("AT&T", "AT and T #1", False),
])
def test_match_requires_the_full_title(wanted, post, expected):
    assert release_title_matches(post, release_title_keys(wanted)) is expected


def test_standalone_alternate_spelling_still_requires_compatible_year():
    series = Series(title="Book", alt_titles="North & South", year=2020, total_issues=1,
                    status="finished", issues=[Issue(number=1)])
    assert standalone_issue_for_release(series, "North and South (2020)") is series.issues[0]
    assert standalone_issue_for_release(series, "North and South (2015)") is None


@respx.mock
async def test_source_listing_matches_spelled_out_posts_only_for_the_requested_series():
    html = "".join(
        f'<article><div class="post-info"><h1 class="post-title"><a href="/{i}/">{title}</a>'
        '</h1></div></article>'
        for i, title in enumerate(["North and South #1 (2020)", "North and South Special #1 (2020)"])
    )
    respx.get("https://getcomics.org/", params={"s": "North & South"}).respond(200, html=html)
    async with httpx.AsyncClient() as client:
        found = await GetComicsSource(client).list_releases("North & South")
        assert [release.title for release in found] == ["North and South #1 (2020)"]


async def test_source_link_interactive_search_and_monitor_agree(sessions, tmp_path, monkeypatch):
    posts = [SourceRelease("test", "annual", "North and South Annual #1", issue_number=1),
             SourceRelease("test", "issue", "North and South #1", issue_number=1)]
    source = SimpleNamespace(
        name="test", list_releases=AsyncMock(return_value=posts), search_releases=AsyncMock(return_value=posts),
        search_series=AsyncMock(return_value=[SourceSeries("test", "North and South", "North and South")]),
    )
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: [source])
    async with sessions() as session:
        series = Series(title="North & South", root_folder=RootFolder(path=str(tmp_path)),
                        source_links=[], issues=[Issue(number=1)])
        session.add(series)
        await session.commit()
        await tasks.link_sources(session, series, {})
        assert series.source_links[0].external_id == "North and South"
        # Existing links can still use the original spelling.
        series.source_links[0].external_id = series.title
        issue = series.issues[0]
        found = await search.search_releases(issue_id=issue.id, session=session)
        assert [r.title for r in found] == [posts[1].title]
        assert await tasks.find_release_for_issue(series, issue, {}) == ("test", posts[1])
        assert await tasks.grab_missing_issues(session, series, {}, dry_run=True) == 1


async def test_linked_alias_does_not_carry_over_to_unrelated_source(sessions, tmp_path, monkeypatch):
    wrong = SourceRelease("second", "post", "Other Book #1", issue_number=1)
    sources = [
        SimpleNamespace(name=name, list_releases=AsyncMock(return_value=posts),
                        search_releases=AsyncMock(return_value=posts))
        for name, posts in [("first", []), ("second", [wrong])]
    ]
    monkeypatch.setattr(tasks.registry, "enabled_ddl_sources", lambda _: sources)
    async with sessions() as session:
        series = Series(title="Book", root_folder=RootFolder(path=str(tmp_path)), issues=[Issue(number=1)],
                        source_links=[SeriesSourceLink(source_name="first", external_id="Other Book"),
                                      SeriesSourceLink(source_name="second", external_id="Book")])
        session.add(series)
        await session.commit()
        assert await tasks.find_release_for_issue(series, series.issues[0], {}) is None
        assert await tasks.grab_missing_issues(session, series, {}, dry_run=True) == 0
