"""Suwayomi fallback. Listing and issue names are those of ReadComicsOnline.lol
and ComicHubFree; server answers follow v2.4.2373."""

import json
import time
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import respx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from pullarr import settings_service
from pullarr.api import search as search_api
from pullarr.api import settings as settings_api
from pullarr.download.ddl import DownloadCancelled, download_release
from pullarr.jobs import tasks
from pullarr.models import (
    Base, Download, DownloadStatus, Issue, RootFolder, Series, SeriesSourceLink,
)
from pullarr.sources import registry, suwayomi
from pullarr.sources.base import SourceSeries, background_check
from pullarr.sources.suwayomi import Connection, SuwayomiClient, SuwayomiSource, release_title
from pullarr.util import is_transient_error, release_covers_issue

URL = "http://suwayomi:4567"
NAME = "suwayomi:42"
JPEG = b"\xff\xd8\xff" + b"page"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    async def acquire(self):
        return None

    monkeypatch.setattr("pullarr.util.RateLimiter.acquire", acquire)
    monkeypatch.setattr(suwayomi, "PAGE_RETRY_SECONDS", (0, 0))
    suwayomi._client.cache_clear()
    tasks._link_retry_at.clear()
    tasks._source_cooldown_until.clear()


def entry(id, name, added=None):
    return {"id": id, "url": f"/i/{id}", "realUrl": f"https://site.example/i/{id}", "name": name, "sourceOrder": id,
            "uploadDate": str(int(added.timestamp() * 1000)) if added else "0"}


class Server:
    def __init__(self, listings=None, issues=(), title="Batman (2016)", fetched_at=None, author=None):
        self.listings = listings if listings is not None else [[title]]  # pages of titles
        self.issues, self.title, self.fetched_at = list(issues), title, fetched_at
        self.author = author
        self.asked, self.searched, self.error = [], [], ""

    def __call__(self, request):
        body = json.loads(request.content)
        query, v = body["query"], body["variables"]

        def chapters():
            return [c for c in self.issues if v.get("url", c["url"]) == c["url"] and v.get("chapter", c["id"]) == c["id"]]

        for operation, answer in {
            "aboutServer": lambda: {"name": "Suwayomi-Server", "version": "v2.4.2373"},
            "sources {": lambda: {"nodes": [{"id": "42", "name": "Comics", "displayName": "Comics (EN)", "lang": "en"}]},
            "fetchSourceManga": lambda: {
                "hasNextPage": v["page"] < len(self.listings),
                "mangas": [{"title": t, "url": f"/m/{t}", "realUrl": None} for t in self.listings[v["page"] - 1]]},
            "fetchManga: true": lambda: {"manga": {"author": self.author, "artist": None}},
            "fetchMangaAndChapters": lambda: {"chapters": self.issues},
            "fetchChapterPages": lambda: {
                "pages": [f"/api/v1/manga/8/chapter/{v['chapter']}/page/{i}" for i in (0, 1)],
                "chapter": {"sourceOrder": chapters()[0]["sourceOrder"]}},
            "mangas(": lambda: {"nodes": [{"id": 8, "title": self.title, "chaptersLastFetchedAt": self.fetched_at}]},
            "chapters(": lambda: {"nodes": chapters()},
        }.items():
            if operation in query:
                self.asked.append(operation)
                if operation == "fetchSourceManga":
                    self.searched.append((v["query"], v["page"]))
                if self.error:
                    return httpx.Response(200, json={"errors": [{"message": f"Exception while fetching data (/x) : {self.error}"}]})
                return httpx.Response(200, json={"data": {"fetchMangaAndChapters" if ": true" in operation else operation.strip(" {("): answer()}})
        raise AssertionError(query)


@pytest.fixture
def serve():
    with respx.mock:
        def start(server, page=httpx.Response(200, content=JPEG)):
            respx.post(f"{URL}/api/graphql").mock(side_effect=server)
            respx.get(url__startswith=f"{URL}/api/v1/").mock(return_value=page)
            return server

        yield start


def source(auto_link=False):
    return SuwayomiSource(SuwayomiClient(Connection(URL)), "42", "Comics (EN)", auto_link)


def values(**changes):
    item = {"id": "42", "name": "Comics (EN)", "enabled": True, "auto_link": False, **changes}
    return {**settings_service.DEFAULTS, "source_getcomics_enabled": "false",
            "suwayomi_url": URL, "suwayomi_sources": json.dumps([item])}


# ------------------------------------------------------------- issue labels

@pytest.mark.parametrize("label, title", [
    ("Issue #50", "Batman #50"),
    ("#50", "Batman #50"),
    ("65.Deaths", "Batman #65.Deaths"),
    ("Full", "Batman"),
    ("TPB_1_-_Family_matters", "Batman Vol. 1 (TPB) - Family matters"),
    ("TPB 24 - The End Of All Things Part One", "Batman TPB 24 - The End Of All Things Part One"),
    ("Annual 1", "Batman Annual 1"),
    ("#Annual 2026", "Batman Annual 2026"),
    ("1 Noir Edition", "Batman 1 Noir Edition"),
    ("#1 Noir Edition", "Batman 1 Noir Edition"),
])
def test_site_labels_become_release_titles(label, title):
    assert release_title("Batman", label) == title


@pytest.mark.parametrize("name, year, label, expected", [
    ("Superman", 2023, "Superman (2023-) #36", "#36"),
    ("Absolute Wonder Woman", None, "(2024-) #19", "#19"),
    ("Batman", 2016, "Batman (2016-) #Annual 2", "#Annual 2"),
    ("Batman", 2016, "Batman #4", "#4"),
    ("Batman", 2016, "Batman (2025-) #4", "Batman (2025-) #4"),  # another run's issue
    ("Batman", 2016, "Batman Day 1", "Batman Day 1"),
    ("Batman", 2016, "Issue #4", "Issue #4"),
])
def test_the_listing_repeated_in_front_of_an_entry_is_dropped(name, year, label, expected):
    assert suwayomi.entry_label(name, year, label) == expected


async def test_only_a_plain_issue_label_covers_that_issue(serve):
    names = ["Issue #1", "#1 Noir Edition", "1 Noir Edition", "Annual 1", "TPB 1 - I Am Gotham", "Full", "65.Deaths", "#65"]
    serve(Server(issues=[entry(i, n) for i, n in enumerate(names, 1)]))
    releases = await source().list_releases("/m")
    series = Series(title="Batman", year=2016, total_issues=150)
    # issue 1 of a run is years older than its last ones; the listing's year must not count against them
    released = datetime(2024, 1, 1, tzinfo=timezone.utc)

    def covering(number, display):
        issue = Issue(id=1, number=number, display_number=display, title="", released_at=released)
        return [json.loads(r.external_id)[1] for r in releases if release_covers_issue(r, issue, series)]

    assert covering(1, "1") == ["/i/1"]
    assert covering(65, "65") == ["/i/8"]
    assert covering(65.01, "65.DEATHS") == ["/i/7"]
    assert releases[0].title == "Batman #1 [2016 series]"


# ----------------------------------------------------------------- listings

@pytest.mark.parametrize("titles, year, expected", [
    (["Batman (2011)", "Batman (2016)", "Batman (2025-)"], 2016, "Batman (2016)"),
    (["Batman (2015)", "Batman (2016)"], 2016, "Batman (2016)"),  # exact beats near
    (["Batman (2015)"], 2016, "Batman (2015)"),
    (["Batman (2011)", "Batman (2025)"], 2016, None),
    (["Batman (2015)", "Batman (2017)"], 2016, None),             # two equally near
    (["Absolute Batman"], 2016, None),
    (["Batman", "Batman (2016)"], 2016, "Batman (2016)"),
    (["Batman", "Batman (2011)"], 2016, None),                    # undated could be any run
    (["Batman (2016)"], None, None),
])
def test_a_listing_must_be_clearly_the_same_run(titles, year, expected):
    found = source().match_run([SourceSeries(NAME, t, t) for t in titles], {"batman"}, Series(title="Batman", year=year))
    assert (found.title if found else None) == expected


MONTHLY = [datetime(2024, month, 9, tzinfo=timezone.utc) for month in range(1, 7)]


@pytest.mark.parametrize("added, linked", [
    ([day + timedelta(days=20) for day in MONTHLY], True),
    ([MONTHLY[0]] * 2 + MONTHLY[2:5] + [datetime(2025, 6, 1, tzinfo=timezone.utc)], True),  # one late upload
    ([day.replace(year=2016) for day in MONTHLY], False),       # an earlier run
    ([MONTHLY[3]] * 6, False),                                  # added in one go, so the dates say nothing
    (MONTHLY[:2], False),                                       # too few to tell
    ([None] * 6, False),
])
async def test_an_undated_listing_is_linked_only_when_its_issues_came_out_with_the_series(serve, added, linked):
    serve(Server(listings=[["Saga"]], title="Saga", issues=[entry(n, f"#{n}", day) for n, day in enumerate(added, 1)]))
    series = Series(title="Saga", year=2024, issues=[
        Issue(number=n, display_number=str(n), released_at=day) for n, day in enumerate(MONTHLY, 1)])
    found = await source().find_series(["Saga"], series, unattended=True)
    assert (found is not None) is linked
    # a user who looks at the choice is still offered it
    assert (await source().find_series(["Saga"], series)).title == "Saga"


UPLOADED = datetime(2025, 3, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("author, numbers, added, linked", [
    ("Fiona Staples, Brian Vaughan", range(1, 7), UPLOADED, True),
    ("Brian K. Vaughan", range(1, 7), None, True),
    ("Brian K. Vaughan", range(1, 6), UPLOADED, True),              # sites lack an issue here and there
    ("Someone Else - Brian Staples", range(1, 7), UPLOADED, False),
    (None, range(1, 7), UPLOADED, False),
    ("Brian K. Vaughan", range(1, 20), UPLOADED, False),            # a longer run
    ("Brian K. Vaughan", range(1, 4), UPLOADED, False),             # a shorter run
    ("Brian K. Vaughan", range(1, 7), datetime(2020, 1, 1, tzinfo=timezone.utc), False),  # an older run
])
async def test_a_run_added_in_one_go_is_known_by_its_creators_and_issues(serve, author, numbers, added, linked):
    server = serve(Server(listings=[["Saga"]], title="Saga", author=author, issues=[entry(n, f"#{n}", added) for n in numbers]))
    series = Series(title="Saga", year=2024, creators="Fiona Staples\nBrian K. Vaughan", issues=[
        Issue(number=n, display_number=str(n), released_at=day) for n, day in enumerate(MONTHLY, 1)])
    assert (await source().find_series(["Saga"], series, unattended=True) is not None) is linked
    series.creators = ""
    server.asked.clear()
    assert await source().find_series(["Saga"], series, unattended=True) is None
    assert "fetchManga: true" not in server.asked


async def test_two_listings_that_fit_are_left_to_the_user(serve):
    server = serve(Server(title="Saga", author="Brian K. Vaughan", issues=[entry(n, f"#{n}") for n in range(1, 7)]))
    server.listings = [["Saga", "The Saga"]]
    series = Series(title="Saga", year=2024, creators="Brian K. Vaughan", issues=[
        Issue(number=n, display_number=str(n), released_at=day) for n, day in enumerate(MONTHLY, 1)])
    assert await source().find_series(["Saga"], series, unattended=True) is None


async def test_a_listing_renamed_by_its_own_page_is_still_recognized(serve):
    """XOXO's search says "Superman (2023)", its page "Superman (2023) Comic"."""
    serve(Server(listings=[["Superman (2023) Comic"]], title="Superman (2023) Comic", issues=[entry(1, "Superman (2023) #1")]))
    found = await source().find_series(["Superman"], Series(title="Superman", year=2023), unattended=True)
    assert found.title == "Superman (2023)"
    assert [r.title for r in await source().list_releases("/m")] == ["Superman #1 [2023 series]"]


async def test_a_neighbouring_year_alone_does_not_link_unattended(serve):
    """Daredevil relaunched in 2022 and again in 2023."""
    def listing(year):
        days = [day.replace(year=year) for day in MONTHLY]
        return Server(listings=[["Daredevil (2023)"]], title="Daredevil (2023)",
                      issues=[entry(n, f"#{n}", day) for n, day in enumerate(days, 1)])

    series = Series(title="Daredevil", year=2022, issues=[
        Issue(number=n, display_number=str(n), released_at=day.replace(year=2022)) for n, day in enumerate(MONTHLY, 1)])
    serve(listing(2023))
    assert await source().find_series(["Daredevil"], series, unattended=True) is None
    assert (await source().find_series(["Daredevil"], series)).title == "Daredevil (2023)"
    serve(listing(2022))
    assert (await source().find_series(["Daredevil"], series, unattended=True)).title == "Daredevil (2023)"


async def test_a_run_is_searched_by_title_and_year_first(serve):
    server = serve(Server(listings=[["The Flash (2016)"]] * 9))
    series = Series(title="The Flash", year=2016)
    assert (await source().find_series(["The Flash"], series, unattended=True)).title == "The Flash (2016)"
    assert server.searched == [("Flash 2016", 1)]


async def test_a_leading_the_does_not_hide_a_listing(serve):
    server = serve(Server(listings=[["Immortal Hulk"]]))
    await source().find_series(["The Immortal Hulk"], Series(title="The Immortal Hulk", year=2018, issues=[]))
    assert [query for query, _ in server.searched] == ["Immortal Hulk 2018", "The Immortal Hulk", "Immortal Hulk"]


async def test_looking_by_hand_puts_the_series_own_run_first(serve):
    server = serve(Server(listings=[["Batman (2011)"]]))
    series = Series(title="Batman", year=2016)
    await source().suggest_series("Batman", series)
    assert [query for query, _ in server.searched] == ["Batman 2016", "Batman"]
    server.searched.clear()
    await source().suggest_series("Dark Knight", series)
    assert [query for query, _ in server.searched] == ["Dark Knight"]


@pytest.mark.parametrize("query, listings", [
    ("Batman", ["Batman (2011)", "Batman (2016)"]),
    ("Batman 2016", ["Batman (2016)"]),
    ("Batman (2016)", ["Batman (2016)"]),
    ("Batman 2029", ["Batman 2029"]),  # the year is part of this title
])
async def test_a_typed_year_picks_the_run(serve, monkeypatch, query, listings):
    serve(Server(listings=[["Batman (2011)", "Batman (2016)", "Batman 2029", "Batman Beyond"]]))
    site, read = source(), []

    async def list_releases(external_id):
        read.append(external_id.removeprefix("/m/"))
        return []

    monkeypatch.setattr(site, "list_releases", list_releases)
    await site.search_releases(query)
    assert read == listings


async def test_search_reads_past_the_first_page_and_lists_exact_titles_first(serve):
    serve(Server(listings=[["Absolute Batman", "All Star Batman"], ["Batman (2016)"]]))
    found = await source().search_series("Batman")
    assert [s.title for s in found] == ["Batman (2016)", "Absolute Batman", "All Star Batman"]


@pytest.mark.parametrize("background, hours, scraped", [(True, 1, False), (True, 7, True), (False, 1, True)])
async def test_only_scheduled_passes_reuse_a_recent_list(serve, background, hours, scraped):
    server = serve(Server(issues=[entry(1, "#1")], fetched_at=str(int(time.time() - hours * 3600))))
    token = background_check.set(background)
    try:
        assert len(await source().list_releases("/m")) == 1
    finally:
        background_check.reset(token)
    assert ("fetchMangaAndChapters" in server.asked) is scraped


# ---------------------------------------------------------------- downloads

EXTERNAL_ID = json.dumps(["/m", "/i/1"])


async def test_pages_are_packed_into_a_cbz(serve, tmp_path):
    serve(Server(issues=[entry(1, "Issue #50")]))
    progress = []
    folder = await download_release(source(), EXTERNAL_ID, tmp_path, progress_cb=lambda done, total: progress.append((done, total)))
    [path] = folder.iterdir()
    assert path.name == "Batman #50.cbz" and progress == [(1, 2), (2, 2)]
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["ComicInfo.xml", "001.jpg", "002.jpg"]
        assert "https://site.example/i/1" in archive.read("ComicInfo.xml").decode()


@pytest.mark.parametrize("page, message", [
    (httpx.Response(200, content=b"<html>blocked</html>"), "page 1 of 2 is not an image"),
    (httpx.Response(302, headers={"Location": "http://elsewhere/"}), "did not deliver page 1 of 2"),
    (httpx.Response(200, content=b""), "did not deliver page 1 of 2"),
])
async def test_a_bad_page_fails_the_download_and_leaves_nothing(serve, tmp_path, page, message):
    serve(Server(issues=[entry(1, "#1")]), page)
    with pytest.raises(RuntimeError, match=message):
        await download_release(source(), EXTERNAL_ID, tmp_path)
    assert list(tmp_path.iterdir()) == []


async def test_a_page_that_fails_once_is_asked_for_again(serve, tmp_path):
    serve(Server(issues=[entry(1, "#1")]))
    ok = httpx.Response(200, content=JPEG)
    pages = respx.get(url__startswith=f"{URL}/api/v1/").mock(side_effect=[ok, httpx.Response(500), ok])
    assert [p.name for p in (await download_release(source(), EXTERNAL_ID, tmp_path)).iterdir()] == ["Batman #1.cbz"]
    assert pages.call_count == 3


async def test_an_issue_whose_images_are_gone_is_given_up_quickly(serve, tmp_path, monkeypatch):
    monkeypatch.setattr(suwayomi, "PAGE_RETRY_SECONDS", (0, 3600))
    serve(Server(issues=[entry(1, "#1")]), httpx.Response(500, text="Server Error"))
    with pytest.raises(RuntimeError, match="did not deliver page 1 of 2"):
        await download_release(source(), EXTERNAL_ID, tmp_path)


async def test_a_list_refresh_during_a_download_never_mixes_issues(serve, tmp_path):
    server = serve(Server(issues=[entry(1, "#1")]))
    with pytest.raises(suwayomi.SuwayomiUnavailable, match="changed during") as caught:
        await download_release(source(), EXTERNAL_ID, tmp_path,
                               progress_cb=lambda *_: server.issues[0].update(sourceOrder=2))
    assert is_transient_error(caught.value) and list(tmp_path.iterdir()) == []


async def test_a_download_can_be_cancelled_between_pages(serve, tmp_path):
    serve(Server(issues=[entry(1, "#1")]))
    seen = []
    with pytest.raises(DownloadCancelled):
        await download_release(source(), EXTERNAL_ID, tmp_path,
                               progress_cb=lambda done, _: seen.append(done), cancel_cb=lambda: bool(seen))
    assert seen == [1]


# --------------------------------------------------- linking, search, grabs

@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        library = tmp_path / "library"
        library.mkdir()
        root = RootFolder(path=str(library))
        series = Series(title="Batman", year=2016, folder_name="Batman (2016)", total_issues=3, monitored=True)
        series.root_folder = root
        series.issues = [Issue(number=n, display_number=str(n), monitored=True,
                               released_at=datetime(2024, 1, 1, tzinfo=timezone.utc)) for n in (1, 2, 3)]
        session.add(series)
        await settings_service.set_many(session, {**values(), "ddl_directory": str(tmp_path / "staging")})
        await session.commit()
        yield session
    await engine.dispose()


async def load(session):
    return (await session.scalars(select(Series).options(
        selectinload(Series.issues), selectinload(Series.source_links), selectinload(Series.root_folder),
        selectinload(Series.extra_folders)))).one()


@pytest.mark.parametrize("auto_link, listings, linked", [
    (False, ["Batman (2016)"], []),
    (True, ["Batman (2011)", "Batman (2016)"], ["/m/Batman (2016)"]),
    (True, ["Batman"], []),
    (True, ["Batman (2011)"], []),  # never linked by bare title, as a search term would be
])
async def test_linking_by_title_is_opt_in_and_needs_the_right_run(serve, session, auto_link, listings, linked):
    serve(Server(listings=[listings]))
    series = await load(session)
    await tasks.link_sources(session, series, values(auto_link=auto_link))
    assert [link.external_id for link in series.source_links] == linked


async def test_missing_issues_come_from_one_listing_request(serve, session):
    server = serve(Server(issues=[entry(1, "#1"), entry(2, "#2"), entry(3, "Annual 3")]))
    series = await load(session)
    series.source_links.append(SeriesSourceLink(source_name=NAME, external_id="/m", external_title="Batman (2016)"))
    await session.commit()
    notes = []
    assert await tasks.grab_missing_issues(session, series, values(), notes=notes) == 2
    assert server.asked.count("fetchMangaAndChapters") == 1 and "fetchSourceManga" not in server.asked
    queued = (await session.scalars(select(Download).order_by(Download.id))).all()
    assert [d.title for d in queued] == ["Batman #1 [2016 series]", "Batman #2 [2016 series]"]

    await tasks._run_direct_download(session, queued[0])
    assert queued[0].status == DownloadStatus.DONE, queued[0].error
    issue = next(i for i in (await load(session)).issues if i.number == 1)
    assert issue.downloaded and issue.file_source == NAME and issue.file_path.endswith(".cbz")


async def test_an_unlinked_fallback_is_mentioned_but_is_not_a_problem(serve, session):
    serve(Server())
    notes, problems = [], []
    await tasks.grab_missing_issues(session, await load(session), values(), notes=notes, problems=problems)
    assert any("Comics (EN): not linked" in n for n in notes) and not problems


async def test_an_issue_without_images_does_not_pause_its_site(serve, session):
    serve(Server(issues=[entry(1, "#1")]), httpx.Response(500, text="Server Error"))
    series = await load(session)
    dl = await tasks.enqueue_direct(session, series, series.issues[0], NAME, EXTERNAL_ID, "Batman #1")
    await tasks._run_direct_download(session, dl)
    assert dl.status == DownloadStatus.FAILED and "did not deliver page 1 of 2" in dl.error
    assert not tasks.source_cooldown_remaining(NAME)


async def test_a_site_behind_cloudflare_is_named_and_left_alone_for_a_while(serve, session):
    server = serve(Server())
    server.error = "Cloudflare bypass currently disabled"
    series = await load(session)
    found = await releases(session, series_id=series.id, q="Batman", raises=True)
    assert "Comics (EN) is blocked by Cloudflare" in found and "FlareSolverr" in found
    await tasks.link_sources(session, series, values(auto_link=True))
    assert tasks.source_cooldown_remaining(NAME)


async def test_a_failing_flaresolverr_is_not_blamed_on_the_site(serve, session):
    server = serve(Server())
    server.error = ("java.io.IOException: timeout\n\tat eu.kanade.tachiyomi.network.interceptor."
                    "CFClearance.resolveWithFlareSolver(CloudflareInterceptor.kt:352)")
    series = await load(session)
    found = await releases(session, series_id=series.id, q="Batman", raises=True)
    assert "Comics (EN) is blocked by Cloudflare, and FlareSolverr did not get past it" in found


async def test_a_disabled_source_does_not_download(serve, session):
    serve(Server(issues=[entry(1, "#1")]))
    series = await load(session)
    dl = await tasks.enqueue_direct(session, series, series.issues[0], NAME, EXTERNAL_ID, "Batman #1")
    await settings_service.set_many(session, {"suwayomi_sources": values(enabled=False)["suwayomi_sources"]})
    await session.commit()
    await tasks._run_direct_download(session, dl)
    assert dl.status == DownloadStatus.FAILED and "disabled" in dl.error


async def releases(session, *, raises=False, **query):
    if raises:
        with pytest.raises(HTTPException) as caught:
            await releases(session, **query)
        return str(caught.value.detail)
    return await search_api.search_releases(**{
        "series_id": None, "issue_id": None, "q": None, "include_source_status": True, "session": session, **query})


async def test_interactive_search_finds_the_run_without_a_link(serve, session):
    serve(Server(listings=[["Batman (2011)", "Batman (2016)"]], issues=[entry(1, "#1"), entry(2, "#2"), entry(3, "Annual 1")]))
    series = await load(session)
    found = await releases(session, issue_id=series.issues[1].id)
    assert [r.title for r in found.releases] == ["Batman #2 [2016 series]"]
    assert len((await releases(session, series_id=series.id)).releases) == 3


async def test_a_long_run_is_listed_completely(serve, session):
    serve(Server(issues=[entry(n, f"#{n}") for n in range(1, 171)]))
    assert len((await releases(session, series_id=(await load(session)).id)).releases) == 170


async def test_failures_are_explained_without_extension_text(serve, session):
    server = serve(Server())
    server.error = "HTTP error 503 https://signed.example/secret"
    with pytest.raises(HTTPException) as caught:
        await releases(session, series_id=(await load(session)).id)
    assert "Comics (EN) answered Suwayomi with HTTP 503" in caught.value.detail and "secret" not in caught.value.detail


# ----------------------------------------------------------------- settings

def test_fallbacks_rank_after_getcomics_until_reordered():
    v = {**values(), "source_getcomics_enabled": "true"}
    assert [s.name for s in registry.enabled_ddl_sources(v)] == ["getcomics", NAME]
    v["source_priority"] = f"{NAME},getcomics"
    assert [s.name for s in registry.enabled_ddl_sources(v)] == [NAME, "getcomics"]
    assert not registry.is_source_enabled(values(enabled=False), NAME)
    assert NAME in registry.configured_ddl_sources(values(enabled=False))


@pytest.mark.parametrize("change", [
    {"suwayomi_url": "ftp://x"}, {"suwayomi_auth": "simple"}, {"suwayomi_sources": "{}"},
])
async def test_bad_settings_are_rejected(session, change):
    with pytest.raises(ValueError):
        await settings_service.set_many(session, change)


@pytest.mark.parametrize("headers, error, message", [
    ({"WWW-Authenticate": "Basic"}, suwayomi.SuwayomiAuthError, "rejected the login"),
    ({}, suwayomi.SuwayomiError, "check its URL"),
])
async def test_a_rejected_basic_login_is_not_mistaken_for_a_wrong_address(headers, error, message):
    # v2.4.2373 answers both with 404
    with respx.mock:
        respx.post(f"{URL}/api/graphql").mock(return_value=httpx.Response(404, text="Not Found", headers=headers))
        with pytest.raises(error, match=message):
            await SuwayomiClient(Connection(URL, "basic", "u", "wrong")).list_sources()
