"""Stores, extensions and sites managed from Pullarr. Answers follow v2.4.2373."""

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
import respx
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullarr import settings_service
from pullarr.api import settings as settings_api
from pullarr.api import suwayomi as api
from pullarr.config import AppConfig, config
from pullarr.jobs import tasks
from pullarr.models import Base
from pullarr.schemas import SuwayomiAddIn, SuwayomiConnectionIn, SuwayomiStoreIn, SuwayomiSwitchIn, SuwayomiUpdateIn
from pullarr.sources import registry, suwayomi, suwayomi_sites as sites

URL = "http://suwayomi:4567"
STORE = "https://store.example.org/index.json"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20


def extension(pkg, name, lang="en", *, sources=None, warning="SAFE", **changes):
    sources = sources or [(f"{abs(hash(pkg)) % 10**9}", lang)]
    return {
        "pkgName": pkg, "name": name, "lang": lang, "contentWarning": warning, "isInstalled": False,
        "hasUpdate": False, "isObsolete": False, "storeIndexUrl": STORE,
        "_sources": [{"id": id, "name": name, "displayName": f"{name} ({code.upper()})", "lang": code,
                      "contentWarning": warning} for id, code in sources],
        **changes,
    }


class Suwayomi:
    """A server with one store, and sites that can be read unless told otherwise."""

    def __init__(self, *extensions, stores=(STORE,)):
        self.extensions = {e["pkgName"]: e for e in extensions}
        self.stores = list(stores)
        self.asked = []
        self.fail = {}      # operation -> extension message
        self.down = False
        self.search = None  # titles a search finds, if not the popular ones
        self.chapters = [("/c/1", "#1"), ("/c/2", "#2"), ("/c/3", "#3")]
        self.locked = set()
        self.page = httpx.Response(200, content=PNG)
        self.pages_fetched = 0

    def view(self, e):
        return {k: v for k, v in e.items() if k != "_sources"} | {
            "source": {"nodes": e["_sources"] if e["isInstalled"] else []}}

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("no")
        if "/api/v1/" in request.url.path:
            self.pages_fetched += 1
            return self.page
        body = json.loads(request.content)
        query, v = body["query"], body["variables"]
        operation, answer = self.answer(query, v)
        self.asked.append(operation)
        if message := self.fail.get(operation):
            return httpx.Response(200, json={"errors": [{"message": f"Exception while fetching data (/x) : {message}"}]})
        return httpx.Response(200, json={"data": answer})

    def answer(self, query, v):
        manga = [{"title": f"{t} (2012-)", "url": f"/m/{t}", "realUrl": None} for t in ("Locked", "Saga")]
        chapters = [{"id": i, "url": url, "realUrl": None, "name": name, "uploadDate": "0", "sourceOrder": i} for i, (url, name) in enumerate(self.chapters, 1)]
        if "aboutServer" in query:
            return "about", {"aboutServer": {"version": "v2.4.2373"}}
        if "sources {" in query and "extension" not in query:
            return "sources", {"sources": {"nodes": []}}
        if "fetchExtensions" in query:
            return "fetch", {"fetchExtensions": {"extensionStores": []}}
        if "addExtensionStore" in query:
            self.stores.append(v["url"])
            return "add_store", {"addExtensionStore": {"extensionStore": {"name": "A store"}}}
        if "removeExtensionStore" in query:
            self.stores.remove(v["url"])
            return "remove_store", {}
        if "updateExtension" in query:
            e = self.extensions[v["pkg"]]
            (action,) = v["patch"]
            if not self.fail.get(action):
                e.update({"install": {"isInstalled": True}, "uninstall": {"isInstalled": False},
                          "update": {"hasUpdate": False}}[action])
            return action, {"updateExtension": {"extension": self.view(e)}}
        if "extensions" in query:
            found = [self.view(e) for e in self.extensions.values()
                     if v.get("pkg", e["pkgName"]) == e["pkgName"] and (e["isInstalled"] or "isInstalled: {" not in query)]
            return "list", {"extensions": {"nodes": found}, "extensionStores": {"nodes": [
                {"name": "A store", "indexUrl": url} for url in self.stores]}}
        if "POPULAR" in query:
            return "popular", {"fetchSourceManga": {"mangas": manga}}
        if "SEARCH" in query:
            found = [m for m in manga if v["query"] in (m["title"][:-8], m["title"][:-8] + " 2012")
                     and (self.search is None or m["title"][:-8] in self.search)]
            return "search", {"fetchSourceManga": {"hasNextPage": False, "mangas": found}}
        if "fetchChapterPages" in query:
            return "pages", {"fetchChapterPages": {
                "pages": [] if chapters[v["chapter"] - 1]["url"] in self.locked else ["/api/v1/p/0", "/api/v1/p/1"],
                "chapter": {"sourceOrder": v["chapter"]}}}
        if "fetchMangaAndChapters" in query:
            return "chapters", {"fetchMangaAndChapters": {"chapters": chapters}}
        if "mangas(" in query:
            return "manga", {"mangas": {"nodes": [{"id": 8, "title": "Saga (2012-)", "chaptersLastFetchedAt": None}]}}
        if "chapters(" in query:
            return "chapter", {"chapters": {"nodes": [
                c for c in chapters if v.get("url", c["url"]) == c["url"] and v.get("chapter", c["id"]) == c["id"]]}}
        raise AssertionError(query)


HUB = extension("ext.hub", "ComicHub", sources=[("42", "en")])


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    async def acquire(self):
        return None

    monkeypatch.setattr("pullarr.util.RateLimiter.acquire", acquire)
    monkeypatch.setattr(config, "suwayomi_url", "")
    monkeypatch.setattr(suwayomi, "PAGE_RETRY_SECONDS", (0, 0))
    for memory in ("_source_cooldown_until", "_source_cooldown_cause", "_link_retry_at"):
        monkeypatch.setattr(tasks, memory, {})
    sites._catalog_read_at.clear()
    suwayomi._client.cache_clear()


@pytest.fixture
async def db(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scope():
        async with maker() as session:
            yield session

    monkeypatch.setattr(sites, "session_scope", scope)
    async with maker() as session:
        await settings_service.set_many(session, {"suwayomi_url": URL})
        yield session
    await engine.dispose()


@pytest.fixture
def server():
    server = Suwayomi(dict(HUB))
    with respx.mock(assert_all_called=False) as router:
        router.route(url__startswith=URL).mock(side_effect=server)
        yield server


async def add(db, pkg="ext.hub", **changes):
    out = await api.add_site(SuwayomiAddIn(pkg=pkg, **changes), db)
    await checked()
    return out


async def checked():
    while sites._checks:
        await asyncio.gather(*sites._checks.values())


async def saved(db):
    return json.loads((await settings_service.get_all(db))["suwayomi_sources"])


async def only(db):
    (site,) = (await api.get_overview(db))["sites"]
    return site


# ----------------------------------------------------------- what to do next

async def test_the_next_step_is_told_apart(db, server, monkeypatch):
    await settings_service.set_many(db, {"suwayomi_url": ""})
    assert (await api.get_overview(db))["state"] == "missing"
    monkeypatch.setattr(config, "suwayomi_url", URL)
    out = await api.get_overview(db)
    assert (out["state"], out["saved_address"], out["default_address"]) == ("ready", False, True)
    server.down = True
    assert (await api.get_overview(db))["state"] == "not_started"  # no fault: it is optional
    await settings_service.set_many(db, {"suwayomi_url": URL})
    assert (await api.get_overview(db))["state"] == "unreachable"


async def test_a_saved_address_wins_over_the_default(monkeypatch):
    monkeypatch.setattr(config, "suwayomi_url", "http://default:4567")
    values = {**settings_service.DEFAULTS, "suwayomi_url": URL, "suwayomi_auth": "basic", "suwayomi_username": "u"}
    connection = suwayomi.client_for(values).connection
    assert (connection.url, connection.auth, connection.default) == (URL, "basic", False)
    connection = suwayomi.client_for({**values, "suwayomi_url": ""}).connection
    assert (connection.url, connection.auth, connection.default) == ("http://default:4567", "none", True)


async def test_a_connection_is_saved_only_if_it_works_and_keeps_its_password(db, server):
    await settings_service.set_many(db, {"suwayomi_url": ""})

    async def connect(**changes):
        return await api.set_connection(SuwayomiConnectionIn(
            **{"url": URL, "auth": "basic", "username": "u", "password": "right", **changes}), db)

    with pytest.raises(HTTPException) as caught:
        await connect(auth="simple")
    assert caught.value.status_code == 400
    server.fail["sources"] = "nope"
    with pytest.raises(HTTPException):
        await connect(password="wrong")
    assert (await settings_service.get_all(db))["suwayomi_password"] == ""
    server.fail.clear()
    assert (await connect())["saved_address"]
    assert (await settings_api.get_settings(db))["suwayomi_password"] == settings_api.MASK
    await connect(password=settings_api.MASK)
    assert (await settings_service.get_all(db))["suwayomi_password"] == "right"
    with pytest.raises(HTTPException) as caught:
        await connect(url="http://elsewhere", password=settings_api.MASK)
    assert caught.value.status_code == 422
    assert (await connect(url=""))["state"] == "missing"


@pytest.mark.parametrize("url", ["suwayomi:4567", "ftp://x", "http://u:p@x"])
def test_a_bad_default_address_is_refused(url):
    with pytest.raises(ValueError, match="PULLARR_SUWAYOMI_URL"):
        AppConfig(suwayomi_url=url)


async def test_reaching_suwayomi_again_ends_only_the_pauses_it_caused(db, server):
    tasks._source_failed("suwayomi:42", suwayomi.SuwayomiDown("x"))
    tasks._source_failed("suwayomi:7", suwayomi.SuwayomiBlocked("x"))
    tasks._source_failed("getcomics", httpx.ConnectError("x"))
    server.down = True
    await api.get_overview(db)
    assert tasks.source_cooldown_remaining("suwayomi:42")
    server.down = False
    await api.get_overview(db)
    assert not tasks.source_cooldown_remaining("suwayomi:42")
    # looking at the settings page must not make Pullarr ask a blocked site again
    assert tasks.source_cooldown_remaining("suwayomi:7") and tasks.source_cooldown_remaining("getcomics")


# ------------------------------------------------------------------- stores

async def test_a_store_is_added_and_its_extensions_loaded(db, server):
    server.stores.clear()
    assert (await api.get_overview(db))["stores"] == []
    server.asked.clear()
    out = await api.add_store(SuwayomiStoreIn(url=f" {STORE} "), db)
    assert out["stores"] == [{"name": "A store", "url": STORE}]
    assert server.asked[:2] == ["add_store", "fetch"]
    assert (await api.remove_store(SuwayomiStoreIn(url=STORE), db))["stores"] == []


@pytest.mark.parametrize("address, failure, message", [
    ("store.example.org", "", "full address"), ("ftp://example.org", "", "full address"),
    (STORE, "HTTP error 404", "found no extension store"), (STORE, "Error while decoding x.Y", "found no extension store"),
])
async def test_a_bad_store_address_is_explained(db, server, address, failure, message):
    server.fail["add_store"] = failure
    with pytest.raises(HTTPException, match=message) as caught:
        await api.add_store(SuwayomiStoreIn(url=address), db)
    assert "decoding" not in caught.value.detail and "example.org" not in caught.value.detail


# --------------------------------------------------------------- extensions

async def test_extensions_are_filtered_and_paged_on_the_server(db, server):
    for n in range(45):
        server.extensions[f"ext.{n}"] = extension(f"ext.{n}", f"Site {n:02d}", "en" if n % 2 else "fr")
    for e in (extension("ext.many", "Many Languages", "all"), extension("ext.adult", "Grown-ups", warning="NSFW"),
              extension("ext.gone", "Old store", storeIndexUrl="https://gone.example.org"),
              extension("ext.zip", "Zip Comic")):
        server.extensions[e["pkgName"]] = e

    async def find(**changes):
        return await api.find_extensions(**{"query": "", "language": "", "page": 1, "adult": False, **changes}, session=db)

    out = await find()
    assert (len(out["items"]), out["total"], out["pages"], out["hidden_adult"]) == (10, 48, 5, 1)
    assert out["languages"] == ["en", "fr"]
    assert "Old store" not in str(await find(query="old store"))  # its store was removed
    out = await find(query="comic hub")
    assert [(e["name"], e["added"]) for e in out["items"]] == [("ComicHub", False)]
    out = await find(language="fr", page=99)
    assert out["page"] == out["pages"] == 3
    assert "Many Languages" in str(await find(language="fr", query="many"))
    assert (await find(query="grown"))["hidden_adult"] == 1
    assert (await find(query="grown", adult=True))["items"][0]["adult"]
    assert server.asked.count("fetch") == 1  # the stores are not asked every time


@pytest.mark.parametrize("wanted, found", [
    ("pt-br", ["pt", "pt-BR"]), ("pt", ["pt", "pt-BR"]), ("zh-hans", ["zh", "zh-Hans"]), ("p", []),
])
async def test_language_codes_of_different_sites_are_matched(db, server, wanted, found):
    server.extensions = {f"ext.{lang}": extension(f"ext.{lang}", lang, lang)
                         for lang in ("pt", "pt-BR", "zh", "zh-Hans", "zh-Hant")}
    out = await api.find_extensions(query="", language=wanted, page=1, adult=False, session=db)
    assert [e["lang"] for e in out["items"]] == found


async def test_a_store_that_is_down_does_not_hide_the_extensions(db, server):
    server.fail["fetch"] = "timeout"
    out = await api.find_extensions(query="", language="", page=1, adult=False, session=db)
    assert out["total"] == 1


# ---------------------------------------------------------------- add a site

async def test_adding_a_site_installs_checks_and_switches_it_on(db, server):
    out = await api.add_site(SuwayomiAddIn(pkg="ext.hub"), db)
    (site,) = out["overview"]["sites"]
    assert (site["name"], site["enabled"], site["checking"]) == ("ComicHub (EN)", False, True)
    await checked()
    site = await only(db)
    assert (site["enabled"], site["auto_link"], site["checking"], site["check"]["result"]) == (True, True, False, "works")
    assert server.pages_fetched == 1
    values = await settings_service.get_all(db)
    assert registry.is_source_enabled(values, "suwayomi:42")
    assert "42" not in values["source_priority"]  # new sites go last


# As Suwayomi v2.4.2373 reports it. The first line alone reads like the site's own error.
FLARESOLVERR_FAILED = """eu.kanade.tachiyomi.network.HttpException: HTTP error 500\r

java.io.IOException: eu.kanade.tachiyomi.network.HttpException: HTTP error 500
\tat eu.kanade.tachiyomi.network.interceptor.CloudflareInterceptor.intercept(CloudflareInterceptor.kt:67)
Caused by: eu.kanade.tachiyomi.network.HttpException: HTTP error 500
\tat eu.kanade.tachiyomi.network.interceptor.CFClearance.resolveWithFlareSolver(CloudflareInterceptor.kt:352)"""


@pytest.mark.parametrize("failure, result, detail", [
    ({"search": "Cloudflare bypass currently disabled"}, "cloudflare", ""),
    ({"popular": FLARESOLVERR_FAILED}, "cloudflare", "FlareSolverr did not get past it"),
    ({"popular": "HTTP error 404"}, "broken", "answered Suwayomi with HTTP 404"),
    ({"pages": "Index 0 out of bounds"}, "broken", "failed in its Suwayomi extension"),
])
async def test_a_site_that_fails_its_check_is_added_but_stays_off(db, server, failure, result, detail):
    server.fail.update(failure)
    await add(db)
    site = await only(db)
    assert (site["enabled"], site["check"]["result"], site["check"]["detail"]) == (False, result, detail)
    # fixing it and checking again is all it takes
    server.fail.clear()
    await api.check_site("42", db)
    await checked()
    assert (await only(db))["enabled"]


async def test_a_later_check_never_overrules_the_user(db, server):
    await add(db)
    await api.switch_site("42", SuwayomiSwitchIn(enabled=False), db)
    await api.check_site("42", db)
    await checked()
    assert not (await only(db))["enabled"]
    await api.switch_site("42", SuwayomiSwitchIn(enabled=True), db)
    server.fail["popular"] = "HTTP error 500"
    await api.check_site("42", db)
    await checked()
    site = await only(db)
    assert site["enabled"] and site["check"]["result"] == "broken"


@pytest.mark.parametrize("step", ["install", "too many"])
async def test_a_failed_add_leaves_nothing_behind(db, server, monkeypatch, step):
    if step == "install":
        server.fail["install"] = "HTTP error 404"
    else:
        monkeypatch.setattr(sites, "MAX_SOURCES", 0)
    with pytest.raises(HTTPException):
        await add(db)
    assert await saved(db) == []
    assert server.asked.count("uninstall") == 1
    assert not server.extensions["ext.hub"]["isInstalled"]


MANY = [("1", "en"), ("2", "fr"), ("3", "pt-BR"), ("4", "en")]


@pytest.mark.parametrize("sources, language, added, choices", [
    (MANY, "en", ["1", "4"], 0),
    (MANY, "fr", ["2"], 0),
    (MANY, "pt", ["3"], 0),
    (MANY, "pt-br", ["3"], 0),                      # codes are written in several ways
    (MANY, "de", [], 4),                            # nothing fits: the user picks
    ([("9", "all"), ("2", "fr")], "en", ["9"], 0),  # one source for every language
    ([("2", "fr")], "en", ["2"], 0),                # there is nothing to pick
])
async def test_only_the_wanted_languages_are_added(db, server, sources, language, added, choices):
    server.extensions = {"ext.many": extension("ext.many", "Many", "all", sources=sources)}
    out = await add(db, "ext.many", language=language)
    assert [e["id"] for e in await saved(db)] == added
    assert len(out["choices"]) == choices
    assert server.extensions["ext.many"]["isInstalled"] is bool(added)


async def test_more_languages_are_added_by_choice(db, server):
    server.extensions = {"ext.many": extension("ext.many", "Many", "all", sources=MANY)}
    await add(db, "ext.many", source_ids=["2"])
    offered = await api.extension_sources("ext.many", db)
    assert [(s["id"], s["added"]) for s in offered] == [("1", False), ("2", True), ("3", False), ("4", False)]
    await add(db, "ext.many", source_ids=["3"])
    assert [e["id"] for e in await saved(db)] == ["2", "3"]
    with pytest.raises(HTTPException, match="does not offer that site"):
        await add(db, "ext.many", source_ids=["77"])


async def test_sites_added_at_once_are_all_kept(db, server, monkeypatch):
    server.extensions = {f"ext.{n}": extension(f"ext.{n}", f"Site {n}", sources=[(str(n), "en")]) for n in range(1, 6)}
    async with sites.session_scope() as other:
        await asyncio.gather(*(api.add_site(SuwayomiAddIn(pkg=f"ext.{n}"), session)
                               for n, session in zip((1, 2), (db, other))))
    await checked()
    assert {e["id"] for e in await saved(db)} == {"1", "2"}
    assert all(e["enabled"] for e in await saved(db))


# -------------------------------------------------------------- check a site

async def result(server, **state):
    for key, value in state.items():
        setattr(server, key, value)
    return await sites.check_site(suwayomi.SuwayomiSource(
        suwayomi.SuwayomiClient(suwayomi.Connection(URL)), "42", "ComicHub", False))


async def test_a_locked_first_issue_does_not_fail_a_site(server):
    assert await result(server, locked={"/c/1", "/c/3"}) == ("works", "")
    assert server.pages_fetched == 1


async def test_a_popular_series_the_search_misses_does_not_fail_a_site(server):
    assert await result(server, search=["Saga"]) == ("works", "")


@pytest.mark.parametrize("state, detail", [
    ({"search": []}, "does not find its own series by title"),
    ({"chapters": [("/c/1", "Chapter 1"), ("/c/2", "Vol. 1 Ch. 2")]}, "lists no comic issues Pullarr can read, so it may be a manga site"),
    ({"locked": {"/c/1", "/c/2", "/c/3"}}, "failed in Suwayomi"),
    ({"page": httpx.Response(200, content=b"<html>")}, "sent a page that is not an image"),
    ({"page": httpx.Response(500)}, "did not deliver the pages of the issues tried"),
])
async def test_a_site_that_cannot_be_read_is_broken(server, state, detail):
    assert await result(server, **state) == ("broken", detail)


async def test_an_outage_is_not_blamed_on_the_site(server):
    assert (await result(server, down=True))[0] == "unreachable"


async def test_a_check_gives_up_in_time(server, monkeypatch):
    async def hang(source):
        await asyncio.sleep(30)

    monkeypatch.setattr(sites, "CHECK_SECONDS", 0.01)
    monkeypatch.setattr(sites, "_read_a_page", hang)
    assert await result(server) == ("broken", "took too long to answer")


# ------------------------------------------------------------ remove, update

async def test_removing_a_site_uninstalls_only_what_pullarr_installed(db, server):
    server.extensions["ext.own"] = extension("ext.own", "Own", sources=[("5", "en")], isInstalled=True)
    server.extensions["ext.many"] = extension("ext.many", "Many", "all", sources=MANY)
    await add(db)
    await add(db, "ext.own")
    await add(db, "ext.many")  # two sites from one extension
    await settings_service.set_many(db, {"source_priority": "suwayomi:42,getcomics,suwayomi:1"})
    for id, installed in (("42", ["ext.own", "ext.many"]), ("5", ["ext.own", "ext.many"]),
                          ("1", ["ext.own", "ext.many"]), ("4", ["ext.own"])):
        await api.remove_site(id, db)
        assert [p for p, e in server.extensions.items() if e["isInstalled"]] == installed
    assert await saved(db) == []
    assert (await settings_service.get_all(db))["source_priority"] == "getcomics"
    with pytest.raises(HTTPException):
        await api.remove_site("42", db)


async def test_a_site_can_be_removed_while_suwayomi_is_away(db, server):
    await add(db)
    server.down = True
    assert (await api.remove_site("42", db))["sites"] == []


async def test_updates_are_shown_and_installed(db, server):
    server.extensions["ext.own"] = extension("ext.own", "Own", sources=[("5", "en")], isInstalled=True, hasUpdate=True)
    await add(db)
    server.extensions["ext.hub"]["hasUpdate"] = True
    assert (await only(db))["update"]
    out = await api.update_extensions(SuwayomiUpdateIn(), db)
    assert not out["sites"][0]["update"]
    assert server.extensions["ext.own"]["hasUpdate"]  # not one of Pullarr's


async def test_an_extension_that_went_missing_is_reinstalled(db, server):
    await add(db)
    server.extensions["ext.hub"]["isInstalled"] = False  # a rebuilt Suwayomi
    assert (await only(db))["missing"]
    await add(db)
    site = await only(db)
    assert not site["missing"] and site["enabled"]


async def test_sites_added_before_extensions_were_managed_keep_working(db, server):
    server.extensions["ext.hub"]["isInstalled"] = True
    entry = {"id": "42", "name": "Mine", "enabled": True, "auto_link": True}
    await settings_service.set_many(db, {"suwayomi_sources": json.dumps([entry])})
    site = await only(db)
    assert (site["name"], site["enabled"], site["auto_link"], site["check"], site["pkg"]) == (
        "Mine", True, True, None, "ext.hub")
    await api.remove_site("42", db)
    assert server.extensions["ext.hub"]["isInstalled"]  # the user installed it


# -------------------------------------------------------------- stale forms

async def test_a_settings_form_opened_earlier_does_not_undo_changes(db, server):
    server.extensions["ext.own"] = extension("ext.own", "Own", sources=[("5", "en")])
    await add(db)
    await settings_service.set_many(db, {"source_priority": "suwayomi:42,getcomics"})
    form = await settings_api.get_settings(db)
    await add(db, "ext.own")
    await api.remove_site("42", db)
    await api.switch_site("5", SuwayomiSwitchIn(auto_link=True), db)
    await settings_service.set_many(db, {"source_priority": "getcomics,suwayomi:5"})

    after = await settings_api.update_settings({**form, "monitor_interval_minutes": "90"}, db)
    assert after["monitor_interval_minutes"] == "90"
    assert [(e["id"], e["auto_link"]) for e in json.loads(after["suwayomi_sources"])] == [("5", True)]
    assert after["source_priority"] == "getcomics,suwayomi:5"


@pytest.mark.parametrize("order, saved_order, merged", [
    ("suwayomi:5,getcomics", "getcomics,suwayomi:5", "suwayomi:5,getcomics"),  # reordering works
    ("getcomics", "suwayomi:5,getcomics", "suwayomi:5,getcomics"),
    ("getcomics,suwayomi:42", "getcomics", "getcomics"),
    ("getcomics", "", "getcomics"),
])
def test_an_order_from_an_older_form_is_brought_up_to_date(order, saved_order, merged):
    values = {"suwayomi_sources": '[{"id":"5","name":"x"}]', "source_priority": saved_order}
    assert suwayomi.merge_priority(order, values) == merged


async def test_switching_auto_link_on_looks_for_every_series_again(db, server):
    await add(db)
    tasks._link_retry_at.update({(1, "suwayomi:42"): 9e9, (1, "suwayomi:7"): 9e9})
    await api.switch_site("42", SuwayomiSwitchIn(auto_link=False), db)
    assert len(tasks._link_retry_at) == 2
    await api.switch_site("42", SuwayomiSwitchIn(auto_link=True), db)
    assert list(tasks._link_retry_at) == [(1, "suwayomi:7")]


async def test_an_issue_whose_images_are_gone_does_not_fail_a_site(server, monkeypatch):
    answers = iter([httpx.Response(500)] * 2)
    monkeypatch.setattr(Suwayomi, "page", raising=False, value=property(
        lambda self: next(answers, httpx.Response(200, content=PNG)), lambda self, value: None))
    assert await result(server) == ("works", "")
