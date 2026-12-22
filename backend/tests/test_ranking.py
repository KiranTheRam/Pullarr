import httpx
import pytest
import respx

from pullarr.metadata.base import SeriesMetadata
from pullarr.metadata.comicvine import API_URL, ComicVineProvider
from pullarr.metadata.ranking import (
    is_regional_edition,
    rank_results,
    split_query_year,
)


def _vol(provider_id, title, year, publisher, issues, description="", deck="", aliases=()):
    return SeriesMetadata(
        provider="comicvine",
        provider_id=str(provider_id),
        title=title,
        alt_titles=list(aliases),
        description=description,
        publisher=publisher,
        year=year,
        total_issues=issues,
        deck=deck,
    )


# ComicVine's own first page for "secret wars" (Dec 2026), in its order.
SECRET_WARS = [
    _vol(51453, "Secret Wars", 1985, "Marvel UK/Panini UK", 80,
         "Launched on 27 April 1985, Marvel Super Heroes Secret Wars was a fortnightly "
         "Marvel UK title reprinting Marvel USA's Secret Wars as its lead feature."),
    _vol(49729, "Secret Wars", 2011, "Marvel", 1,
         "Drawn from Earth across the stars, the Marvel Universe's greatest villains..."),
    _vol(84347, "Secret Wars", 2015, "Panini España", 9,
         "Spanish translation of Secret Wars, published by the Spanish wing of Panini Comics."),
    _vol(45831, "Secret Wars", 1992, "Marvel", 1,
         "Collects the twelve issue Marvel Super-Heroes Secret Wars series."),
    _vol(88953, "Secret Wars", 2016, "Marvel", 1,
         "Hardcover and trade paperback collecting Secret Wars."),
    _vol(110257, "Secret Wars", 2017, "Panini Comics", 1,
         "Italian hardcover and trade paperback translating Secret Wars.",
         deck="Published by the Italian wing of Panini Comics."),
    _vol(157271, "Secret Wars", 2016, "Marvel UK/Panini UK", 1,
         "Collecting Secret Wars #1-9."),
    _vol(81833, "Secret Wars", 2015, "Marvel", 9,
         "Primary nine issue mini-series for the new Secret Wars event."),
    _vol(90781, "Secret Wars", 2016, "Panini Verlag", 7,
         "German translation of Secret Wars and Secret Wars Journal."),
    _vol(110259, "Secret Wars: Il Guanto Dell'Infinito", 2018, "Panini Comics", 1,
         "Italian trade paperback translating The Infinity Gauntlet."),
    _vol(82102, "Deadpool's Secret Secret Wars", 2015, "Marvel", 4, "Four issue mini-series."),
    _vol(82107, "Secret Wars: Battleworld", 2015, "Marvel", 4,
         "Four issue Secret Wars: Battleworld tie-in mini-series."),
    _vol(3506, "Secret Wars II", 1985, "Marvel", 9, "The sequel to the mini series."),
    _vol(3352, "Marvel Super Heroes Secret Wars", 1984, "Marvel", 12,
         "The crossover comic-series that set the bar for all other crossovers to come."),
    _vol(80011, "Secret Six", 2015, "DC Comics", 2),
]


def _ids(results):
    return [int(r.provider_id) for r in results]


class TestRankResults:
    def test_secret_wars_2015_ranks_first(self):
        ranked = _ids(rank_results("secret wars", SECRET_WARS))
        assert ranked[0] == 81833
        # the remaining English "Secret Wars" volumes follow before any
        # translated or UK edition of the same name
        assert ranked[1:4] == [49729, 45831, 88953]
        assert set(ranked[4:9]) == {51453, 84347, 110257, 157271, 90781}

    def test_regional_editions_sorted_by_issue_count_after_english(self):
        ranked = _ids(rank_results("secret wars", SECRET_WARS))
        assert ranked[4:9] == [51453, 84347, 90781, 110257, 157271]

    def test_prefix_matches_after_exact_and_unrelated_last(self):
        ranked = _ids(rank_results("secret wars", SECRET_WARS))
        # "Secret Wars II" (9) and "Secret Wars: Battleworld" (4) are prefix
        # matches; English first, then the Italian "Il Guanto" collection
        assert ranked[9:12] == [3506, 82107, 110259]
        # contains-the-words matches, then the stray "Secret Six"
        assert ranked[12:] == [3352, 82102, 80011]

    def test_query_year_breaks_ties_within_exact_titles(self):
        ranked = _ids(rank_results("Secret Wars (2015)", SECRET_WARS))
        assert ranked[0] == 81833
        # Spanish 2015 edition still ranks below every English one
        assert ranked.index(84347) > ranked.index(88953)

    def test_bare_trailing_year(self):
        assert _ids(rank_results("secret wars 2016", SECRET_WARS))[0] == 88953

    def test_alias_match_beats_prefix(self):
        original = _vol(3352, "Marvel Super Heroes Secret Wars", 1984, "Marvel", 12,
                        aliases=["Secret Wars"])
        sequel = _vol(3506, "Secret Wars II", 1985, "Marvel", 9)
        assert _ids(rank_results("secret wars", [sequel, original])) == [3352, 3506]

    def test_leading_the_and_punctuation_ignored(self):
        results = [
            _vol(43672, "X-Men", 2001, "Panini Verlag", 150),
            _vol(2133, "The X-Men", 1963, "Marvel", 141),
            _vol(72113, "Wolverine & the X-Men", 2014, "Marvel", 12),
        ]
        assert _ids(rank_results("x-men", results)) == [2133, 43672, 72113]

    def test_more_issues_wins_among_english_exact_matches(self):
        results = [
            _vol(126840, "Batman", 1954, "Editorial Novaro", 1287, "Mexican publication."),
            _vol(97898, "Batman", 2017, "DC Comics", 13, "Series of trade paperback collecting..."),
            _vol(796, "Batman", 1940, "DC Comics", 716),
            _vol(57809, "Batman", 1989, "SatellitFörlaget", 23, "Batman comics from Sweden"),
            _vol(91273, "Batman", 2016, "DC Comics", 163),
        ]
        assert _ids(rank_results("batman", results)) == [796, 91273, 97898, 126840, 57809]

    def test_falls_back_to_comicvine_order(self):
        results = [_vol(1, "Saga", 2012, "Image", None), _vol(2, "Saga", 2012, "Image", None)]
        assert _ids(rank_results("saga", results)) == [1, 2]


class TestRegionalEdition:
    @pytest.mark.parametrize("publisher", [
        "Panini España", "Panini Comics", "Panini Verlag", "Marvel UK/Panini UK",
        "Editorial Televisa", "Ediciones Zinco", "ECC Ediciones", "Planeta DeAgostini",
        "Urban Comics", "Carlsen Verlag", "Semic/Nordisk Forlag AS", "Editions Héritage",
        "Edizioni Williams Inteuropa", "Kodansha",
    ])
    def test_publishers(self, publisher):
        assert is_regional_edition(_vol(1, "X", 2000, publisher, 1))

    @pytest.mark.parametrize("publisher", [
        "Marvel", "DC Comics", "Image", "Dark Horse Comics", "IDW Publishing",
        "Titan Comics", "Abnormal Comics", "Planetary Press", "", "self published",
    ])
    def test_english_publishers_are_not_regional(self, publisher):
        assert not is_regional_edition(_vol(1, "X", 2000, publisher, 1))

    @pytest.mark.parametrize("deck,description", [
        ("", "Mexican publication."),
        ("", "Polish Batman reprints."),
        ("", "Batman comics from Sweden"),
        ("Batman comics from Colombia", ""),
        ("Spanish publication of Batman.", ""),
        ("", "Published in Germany from 1997-2001"),
        ("", "Brazilian publication (in the Portuguese language), the first of many."),
        ("", "Spanish language Batman comic"),
        ("", "French series."),
        ("", "Series of French collections."),
        ("", "Czech publication."),
    ])
    def test_description_markers(self, deck, description):
        assert is_regional_edition(_vol(1, "Batman", 1990, "Crew", 10, description, deck))

    @pytest.mark.parametrize("description", [
        "English translation of the French series by Goscinny and Uderzo.",
        "The Dark Knight returns.",
        "",
    ])
    def test_english_or_plain_descriptions_are_not_regional(self, description):
        assert not is_regional_edition(_vol(1, "Asterix", 2020, "Papercutz", 3, description))

    def test_late_mentions_in_synopsis_ignored(self):
        synopsis = "A" * 300 + " The French series of heists continues."
        assert not is_regional_edition(_vol(1, "Heist", 2020, "Image", 5, synopsis))


class TestSplitQueryYear:
    @pytest.mark.parametrize("query,expected", [
        ("secret wars 2015", ("secret wars", 2015)),
        ("Secret Wars (2015)", ("Secret Wars", 2015)),
        ("secret wars", ("secret wars", None)),
        ("Marvel 1602", ("Marvel 1602", None)),
        ("Spider-Man 2099", ("Spider-Man 2099", None)),
        ("2015", ("2015", None)),
    ])
    def test_split(self, query, expected):
        assert split_query_year(query) == expected


def _provider() -> ComicVineProvider:
    p = ComicVineProvider(client=httpx.AsyncClient())
    p.configure("test-key")
    return p


def _page(start, count, total):
    return httpx.Response(200, json={
        "status_code": 1,
        "number_of_total_results": total,
        "results": [{"id": i, "name": f"Vol {i}"} for i in range(start, start + count)],
    })


@pytest.mark.asyncio
@respx.mock
async def test_search_fetches_pages_up_to_limit():
    route = respx.get(f"{API_URL}/search/")
    route.side_effect = [_page(1, 25, 200), _page(26, 25, 200)]
    results = await _provider().search("secret wars", limit=50)
    assert [r.provider_id for r in results] == [str(i) for i in range(1, 51)]
    assert [c.request.url.params["page"] for c in route.calls] == ["1", "2"]
    assert {c.request.url.params["limit"] for c in route.calls} == {"25"}


@pytest.mark.asyncio
@respx.mock
async def test_search_stops_when_results_run_out():
    route = respx.get(f"{API_URL}/search/")
    route.side_effect = [_page(1, 7, 7)]
    results = await _provider().search("obscure", limit=50)
    assert len(results) == 7
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_small_limit_uses_one_request():
    route = respx.get(f"{API_URL}/search/")
    route.side_effect = [_page(1, 1, 2000)]
    results = await _provider().search("batman", limit=1)
    assert len(results) == 1
    assert route.calls[0].request.url.params["limit"] == "1"


def test_bare_year_prioritizes_the_full_title_even_when_only_a_regional_edition_matches():
    runs = [_vol(1, "Superman", 1939, "DC Comics", 488),
            _vol(2, "Superman 1978", 2022, "ECC Ediciones", 1)]
    assert _ids(rank_results("Superman 1978", runs)) == [2, 1]
    assert _ids(rank_results("Superman (1978)", runs)) == [1, 2]
    assert split_query_year("WW1984") == ("WW1984", None)
