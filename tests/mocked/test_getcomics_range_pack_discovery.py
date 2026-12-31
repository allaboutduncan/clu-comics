"""A range pack is found for an issue in the middle of its range (#558).

The sitemap candidates and the scrape index only returned ACCEPTs, and a range
pack scores at most 39, so both dropped "Supergirl Vol. 4 #1 – 80 + Annuals
(1996-2003)". The live search finds it only for a query whose number is in the
title (#1, #80), so #2 to #79 never saw the post even when it was the only one
that held them. Those routes now keep their distinct FALLBACKs and add them to
what the live search returned: the sweep's own scoring then picks it, and a
single issue the live search found still wins over it.
"""
from unittest.mock import MagicMock, patch

import pytest

import models.getcomics as gc

PACK_TITLE = "Supergirl Vol. 4 #1 – 80 + Annuals (1996-2003)"
PACK_PAGE = "https://getcomics.org/dc/supergirl-vol-4-1-80-annuals-1996-2003/"
SINGLE_TITLE = "Supergirl Vol. 4 #20 (1998)"
SINGLE_PAGE = "https://getcomics.org/dc/supergirl-20-1998/"


def _page(title):
    resp = MagicMock()
    resp.status_code = 200
    resp.text = f"""
<html><head><title>{title} – GetComics</title></head><body>
<section class="post-contents">
  <div class="aio-pulse"><a href="https://getcomics.org/dls/pd1" title="PIXELDRAIN">PIXELDRAIN</a></div>
</section></body></html>"""
    return resp


def _choose(results, issue):
    """The sweep's two-tier pick over what the search returned."""
    best_accept = best_fallback = None
    single_found = False
    for result in results:
        score, is_range, series_match = gc.score_getcomics_result(
            result["title"], "Supergirl", issue, None,
            series_volume=4, volume_year=1996)
        decision = gc.accept_result(score, is_range, series_match,
                                    single_issue_found=single_found)
        if decision == "ACCEPT":
            if best_accept is None or score > best_accept[1]:
                best_accept = (result, score)
            single_found = True
        elif decision == "FALLBACK":
            best_fallback = gc.better_fallback(best_fallback, result, score)
    chosen = best_accept or best_fallback
    return (chosen[0]["link"], "ACCEPT" if best_accept else "FALLBACK") if chosen else None


def _as_results(answer):
    return answer if isinstance(answer, gc.SearchResults) else gc.SearchResults(answer)


def _search(issue, live, series_urls=(), index_rows=()):
    with patch.object(gc, "lookup_series_urls", return_value=list(series_urls)), \
            patch.object(gc, "search_scrape_index", return_value=list(index_rows)), \
            patch.object(gc, "index_live_results"), \
            patch.object(gc, "scraper") as scraper, \
            patch.object(gc.time, "sleep"), \
            patch.object(gc, "search_getcomics",
                         side_effect=lambda q, max_pages=1: _as_results(live(q))):
        scraper.get.return_value = _page(PACK_TITLE)
        return gc.search_getcomics_for_issue(
            series_name="Supergirl", issue_num=issue, series_volume=4,
            series_year=1996, series_aliases=[])


def _index_row():
    return {"title": PACK_TITLE, "url": PACK_PAGE, "issue_range": "(1, 80)",
            "download_url": "https://getcomics.org/dls/pack"}


def _sitemap_entry():
    return {"full_url": PACK_PAGE}


def _nothing(q):
    return []


@pytest.mark.parametrize("route", ["index", "sitemap"])
class TestMidRangeIssue:
    def _routes(self, route):
        if route == "index":
            return {"index_rows": [_index_row()]}
        return {"series_urls": [_sitemap_entry()]}

    @pytest.mark.parametrize("issue", ["2", "20", "40", "79"])
    def test_the_pack_is_returned_as_a_fallback(self, route, issue):
        results = _search(issue, _nothing, **self._routes(route))
        assert [r["link"] for r in results] == [PACK_PAGE]
        assert _choose(results, issue) == (PACK_PAGE, "FALLBACK")

    def test_a_single_issue_from_the_live_search_still_wins(self, route):
        def live(q):
            return [{"title": SINGLE_TITLE, "link": SINGLE_PAGE}]

        results = _search("20", live, **self._routes(route))
        assert _choose(results, "20") == (SINGLE_PAGE, "ACCEPT")

    def test_the_pack_is_not_added_twice(self, route):
        def live(q):
            return [{"title": PACK_TITLE, "link": PACK_PAGE}]

        results = _search("20", live, **self._routes(route))
        assert [r["link"] for r in results] == [PACK_PAGE]

    def test_an_issue_outside_the_range_gets_nothing(self, route):
        assert _search("81", _nothing, **self._routes(route)) == []


def test_a_sitemap_fallback_keeps_the_page_parts():
    """The held sitemap result is the scraped one, so a split post's parts
    are still there for select_parts_for_issue."""
    results = _search("20", _nothing, series_urls=[_sitemap_entry()])
    assert "parts" in results[0]


def test_an_accept_from_the_index_is_still_returned_without_a_live_search():
    row = {"title": SINGLE_TITLE, "url": SINGLE_PAGE, "issue_range": None,
           "download_url": "https://getcomics.org/dls/single"}
    live = MagicMock(return_value=[])
    results = _search("20", live, index_rows=[_index_row(), row])
    assert [r["title"] for r in results] == [SINGLE_TITLE]
    live.assert_not_called()


def test_scrape_and_score_candidate_still_returns_only_accepts():
    """Callers that read its return value keep getting ACCEPTs only."""
    held = []
    with patch.object(gc, "scraper") as scraper:
        scraper.get.return_value = _page(PACK_TITLE)
        assert gc.scrape_and_score_candidate(
            PACK_PAGE, "Supergirl", "20", None, series_volume=4,
            volume_year=1996, fallbacks=held) is None
    assert [(r["link"], s) for r, s in held] == [(PACK_PAGE, 39)]


def test_try_scrape_index_still_returns_only_accepts():
    held = []
    with patch.object(gc, "search_scrape_index", return_value=[_index_row()]):
        assert gc.try_scrape_index("Supergirl", "20", None, 4, 1996,
                                   fallbacks=held) == (None, 0)
    assert [r["title"] for r, _ in held] == [PACK_TITLE]


def test_a_tie_between_sitemap_packs_keeps_the_first_candidate():
    """Candidates are scraped concurrently; the slower first one still wins a tie."""
    import threading

    first, second = PACK_PAGE, "https://getcomics.org/dc/supergirl-vol-4-16-30/"
    pages = {first: _page(PACK_TITLE),
             second: _page("Supergirl Vol. 4 #16 – 30 (1997-1998)")}

    def get(url, timeout=30):
        if url == first:
            threading.Event().wait(0.3)
        return pages[url]

    with patch.object(gc, "lookup_series_urls",
                      return_value=[{"full_url": first}, {"full_url": second}]), \
            patch.object(gc, "search_scrape_index", return_value=[]), \
            patch.object(gc, "index_live_results"), \
            patch.object(gc, "scraper") as scraper, \
            patch.object(gc.time, "sleep"), \
            patch.object(gc, "search_getcomics",
                         side_effect=lambda q, max_pages=1: gc.SearchResults()):
        scraper.get.side_effect = get
        results = gc.search_getcomics_for_issue(
            series_name="Supergirl", issue_num="20", series_volume=4,
            series_year=1996, series_aliases=[])
    assert [r["link"] for r in results] == [first, second]
    assert _choose(results, "20") == (first, "FALLBACK")


def _failed(rate_limited=False):
    def live(q):
        answer = gc.SearchResults()
        answer.failed = True
        answer.rate_limited = rate_limited
        return answer
    return live


@pytest.mark.parametrize("route", ["index", "sitemap"])
class TestLiveSearchNotCompleted:
    """A search that could not be completed is not a miss (#914): the issue
    is recorded as search_failed and tried again, never settled with a pack
    while the search that could have found the single issue did not run."""

    def _routes(self, route):
        if route == "index":
            return {"index_rows": [_index_row()]}
        return {"series_urls": [_sitemap_entry()]}

    @pytest.mark.parametrize("rate_limited", [True, False], ids=["http_429", "request_failed"])
    def test_no_pack_when_every_query_failed(self, route, rate_limited):
        results = _search("20", _failed(rate_limited), **self._routes(route))
        assert list(results) == []
        assert results.failed
        assert gc.search_failure_detail(results)

    def test_no_pack_when_one_query_failed(self, route):
        def live(q):
            # Only the bare query is asked; the others fail.
            return [] if q == "Supergirl 20" else _failed()(q)

        results = _search("20", live, **self._routes(route))
        assert list(results) == []
        assert results.failed and results.failed_queries < results.total_queries

    def test_no_pack_during_the_search_cooldown(self, route):
        """The stand-down after a 429, through the real search client."""
        routes = self._routes(route)
        with patch.object(gc, "lookup_series_urls",
                          return_value=routes.get("series_urls", [])), \
                patch.object(gc, "search_scrape_index",
                             return_value=routes.get("index_rows", [])), \
                patch.object(gc, "index_live_results"), \
                patch.object(gc, "provider_cooldown_remaining", return_value=120), \
                patch.object(gc, "scraper") as scraper, \
                patch.object(gc.time, "sleep"):
            scraper.get.return_value = _page(PACK_TITLE)
            results = gc.search_getcomics_for_issue(
                series_name="Supergirl", issue_num="20", series_volume=4,
                series_year=1996, series_aliases=[])
        assert list(results) == []
        assert results.rate_limited
        assert "429" in gc.search_failure_detail(results)


def test_all_distinct_index_packs_reach_the_caller_in_order():
    rows = [dict(_index_row(), url=url) for url in ["post/a", "post/b", "post/a"]]
    results = _search("20", _nothing, index_rows=rows)
    assert [r["link"] for r in results] == ["post/a", "post/b"]


def test_sitemap_alias_and_base_lookup_use_the_callers_scoring_context():
    canonical = "Amazing Spider-Man"
    alias = "Friendly Archive"
    alias_url = "https://example.invalid/alias"
    base_rows = [
        {"title": "Spider-Man #40 (2000)", "url": "base/wrong-single"},
        {"title": "Spider-Man #1-98 (1999-2002)", "url": "base/wrong-pack"},
        {"title": "Amazing Spider-Man #1-50 (1999-2002)", "url": "base/genuine"},
    ]

    def rows(criteria, limit):
        return base_rows if criteria.series_norm == "Spider-Man" else []

    with patch.object(gc, "lookup_series_urls", return_value=[{"full_url": alias_url}]), \
            patch.object(gc, "search_scrape_index", side_effect=rows), \
            patch.object(gc, "scraper") as scraper, patch.object(gc.time, "sleep"), \
            patch.object(gc, "search_getcomics", return_value=gc.SearchResults()), \
            patch.object(gc, "score_getcomics_result", wraps=gc.score_getcomics_result) as score:
        scraper.get.return_value = _page(alias + " #1-60 (1999-2002)")
        results = gc.search_getcomics_for_issue(
            canonical, "40", issue_year=2000, series_year=1999,
            series_aliases=[alias], publisher_name="Marvel",
        )
    assert [r["link"] for r in results] == [alias_url, "base/genuine"]
    assert all(call.args[1] == canonical and call.kwargs["series_aliases"] == [alias]
               and call.kwargs["publisher_name"] == "Marvel" for call in score.call_args_list)


def test_distinct_sitemap_listing_entries_keep_their_own_links():
    url = "https://example.invalid/list"
    entries = [(f"Supergirl Vol. 4 #1-{n} (1996-2003)", f"https://example.invalid/{n}")
               for n in (40, 80)]
    html = "".join(f'<div class="post-content"><h5><a href="entry">{title}</a></h5>'
                   f'<div class="aio-pulse"><a title="PIXELDRAIN" href="{file}">PIXELDRAIN</a>'
                   f'</div></div>' for title, file in entries)
    with patch.object(gc, "scraper") as scraper:
        scraper.get.return_value = MagicMock(status_code=200, text=html)
        held = []
        assert gc.scrape_and_score_candidate(url, "Supergirl", "20", None, 4, 1996,
                                             fallbacks=held) is None
    assert [(r["link"], r["links"]["pixeldrain"]) for r, _ in held] == [
        (f"{url}#{gc._slugify_entry_title(title)}", file) for title, file in entries]


def test_range_parts_are_selected_afresh_and_preserve_entry_identity():
    page = {"link": "https://example.invalid/list#one", "download_url": "stored/one"}
    parts = [{"label": f"Supergirl #{n}", "links": {"pixeldrain": f"file/{n}"}} for n in (2, 3)]
    empty = [{"label": None, "links": dict.fromkeys(gc.PROVIDER_LABELS)}]
    with patch.object(gc, "get_download_parts", side_effect=[empty, parts, parts, [], []]) as resolve:
        assert gc.get_result_parts(page) == empty
        for n in (2, 3):
            (part,) = gc.select_parts_for_issue(gc.get_result_parts(page), n, "Supergirl")
            assert part["links"]["pixeldrain"] == f"file/{n}"
        assert resolve.call_count == 3
        assert not gc.get_result_parts(dict(page, link=page["link"] + "-two"))
        assert not gc.get_result_parts(dict(page, download_url="stored/different"))
        assert resolve.call_count == 5
        assert resolve.call_args_list[-2].args == (page["link"] + "-two",)
        assert resolve.call_args_list[-2].kwargs == {"stored_download_url": "stored/one"}
        assert resolve.call_args_list[-1].args == (page["link"],)
        assert resolve.call_args_list[-1].kwargs == {"stored_download_url": "stored/different"}


@pytest.mark.parametrize("fragment", [False, True], ids=["thin-response", "missing-listing"])
def test_range_parts_retry_real_resolver_after_no_links(fragment):
    post = "https://example.invalid/post"
    url = post + "#" + gc._slugify_entry_title(PACK_TITLE) if fragment else post
    result = {"link": url}

    thin = MagicMock(status_code=200, text="<html></html>", headers={})
    if fragment:
        # A stale listing must not resolve to the other entry's button.
        thin.text = """
<div class="post-content"><h5><a href="elsewhere">Other comic #20</a></h5>
<a href="https://example.invalid/wrong" title="PIXELDRAIN">PIXELDRAIN</a></div>"""
    recovered = _page(PACK_TITLE)
    recovered.headers = {}
    if fragment:
        recovered.text = f"""
<div class="post-content"><h5><a href="entry">{PACK_TITLE}</a></h5>
<a href="https://example.invalid/right" title="PIXELDRAIN">PIXELDRAIN</a></div>"""
    else:
        recovered.text = recovered.text.replace("https://getcomics.org/dls/pd1",
                                                "https://example.invalid/right")
    expected_calls = 2 if fragment else 4
    replies = [thin] * (expected_calls - 1) + [recovered]
    with patch.object(gc, "scraper") as scraper:
        scraper.get.side_effect = replies
        empty = gc.get_result_parts(result)
        assert empty == [{"label": None, "links": dict.fromkeys(gc.PROVIDER_LABELS)}]
        good = gc.get_result_parts(result)
        assert good[0]["links"]["pixeldrain"] == "https://example.invalid/right"
        assert scraper.get.call_count == expected_calls


@pytest.mark.parametrize("incomplete", [
    None,
    [],
    [{}],
    [{"links": None}],
    [{"links": {}}],
    [{"links": {"unsupported": "https://example.invalid/file"}}],
    [{"links": {"mega": ""}}],
    [{"links": {"download_now": "  "}}],
    [{"links": {"pixeldrain": True}}],
    [{"links": ["https://example.invalid/file"]}],
    [None],
    [{"label": "Issue #1", "links": {"mega": "https://example.invalid/one"}},
     {"label": "Issue #2", "links": dict.fromkeys(gc.PROVIDER_LABELS)}],
], ids=["none", "empty", "missing-links", "null-links", "empty-links", "unsupported",
        "empty-url", "whitespace-url", "non-string-url", "malformed-links",
        "missing-part", "partially-resolved"])
def test_range_parts_preserve_each_resolvers_response(incomplete):
    # A result never retains the previous response, whatever its shape.
    result = {"link": "https://example.invalid/pack"}
    valid = [{"label": None, "links": {"download_now": "https://example.invalid/file"}}]
    with patch.object(gc, "get_download_parts", side_effect=[incomplete, valid, valid]) as resolve:
        assert gc.get_result_parts(result) == incomplete
        assert gc.get_result_parts(result) == valid
        assert gc.get_result_parts(result) == valid
        assert resolve.call_count == 3


@pytest.mark.parametrize("provider", list(gc.PROVIDER_LABELS))
def test_range_parts_resolve_each_supported_provider(provider):
    result = {"link": "https://example.invalid/pack"}
    valid = [{"label": None, "links": {provider: "https://example.invalid/file"}}]
    with patch.object(gc, "get_download_parts", return_value=valid) as resolve:
        assert gc.get_result_parts(result) == valid
        assert gc.get_result_parts(result) == valid
        assert resolve.call_count == 2

def test_range_parts_retry_when_an_unsupported_split_part_becomes_available():
    wanted = {"link": "https://example.invalid/post"}

    def split_page(middle_available):
        mid_provider = "PIXELDRAIN" if middle_available else "MEDIAFIRE"
        labels = [(7, "PIXELDRAIN"), (8, mid_provider), (9, "PIXELDRAIN")]
        content = "".join(
            f'<li>Supergirl #{n} (20 MB) : <strong>'
            f'<a title="{provider}" href="https://example.invalid/{n}">{provider}</a>'
            f'</strong></li>'
            for n, provider in labels
        )
        return MagicMock(status_code=200, headers={},
                         text=f"<html><article><ul>{content}</ul></article></html>")

    with patch.object(gc, "scraper") as scraper:
        scraper.get.side_effect = [split_page(False), split_page(True), split_page(True)]
        for n in (7, 8, 9):
            # The real extractor drops the unavailable #8 from the first
            # response. A fresh resolution can still select it for #8 later.
            parts = gc.get_result_parts(wanted)
            assert len(parts) == (2 if n == 7 else 3)
            (part,) = gc.select_parts_for_issue(parts, str(n), "Supergirl")
            assert part["links"]["pixeldrain"] == f"https://example.invalid/{n}"
        assert scraper.get.call_count == 3


# ---------------------------------------------------------------------------
# With Download Packs off, a held page is added only for a part that is not a pack
# ---------------------------------------------------------------------------


def _search_packs_off(page_html):
    page = MagicMock(status_code=200, text=page_html, headers={})
    with patch.object(gc, "lookup_series_urls", return_value=[_sitemap_entry()]), \
            patch.object(gc, "search_scrape_index", return_value=[]), \
            patch.object(gc, "index_live_results"), \
            patch.object(gc, "scraper") as scraper, \
            patch.object(gc.time, "sleep"), \
            patch.object(gc, "search_getcomics",
                         side_effect=lambda q, max_pages=1: gc.SearchResults()):
        scraper.get.return_value = page
        return gc.search_getcomics_for_issue(
            series_name="Supergirl", issue_num="20", series_volume=4,
            series_year=1996, series_aliases=[], include_unresolved_packs=False)


def _split_html(*labels):
    items = "".join(
        f'<li>{label} (20 MB) : <strong><a title="PIXELDRAIN" '
        f'href="https://example.invalid/{i}">PIXELDRAIN</a></strong></li>'
        for i, label in enumerate(labels))
    return (f"<html><head><title>{PACK_TITLE} – GetComics</title></head>"
            f"<body><article><ul>{items}</ul></article></body></html>")


def test_packs_off_drops_an_unsplit_sitemap_pack():
    """It could only be skipped, and would outrank a live post that has the
    issue as a part of its own."""
    assert list(_search_packs_off(_page(PACK_TITLE).text)) == []


def test_packs_off_drops_a_split_page_whose_part_is_a_range():
    assert list(_search_packs_off(
        _split_html("Supergirl #1 – 40", "Supergirl #41 – 80"))) == []


def test_packs_off_keeps_a_split_page_with_the_issue_as_its_own_part():
    results = _search_packs_off(_split_html("Supergirl #19", "Supergirl #20"))
    assert [r["link"] for r in results] == [PACK_PAGE]


# ---------------------------------------------------------------------------
# Ranking, the pack hold's key, and another volume's pack
# ---------------------------------------------------------------------------


def test_fallbacks_are_tried_best_first_and_a_tie_keeps_the_order():
    ranked = gc.rank_fallbacks([("low", 5), ("a", 39), ("b", 39)])
    assert ranked == [("a", 39), ("b", 39), ("low", 5)]


def test_the_number_of_fallbacks_tried_is_bounded():
    """Each one may cost a page fetch with retries."""
    many = [(n, 39) for n in range(20)]
    assert gc.rank_fallbacks(many) == many[:gc.MAX_FALLBACKS_TRIED]


def test_a_pack_has_one_key_whichever_route_found_it():
    part = {"label": None}
    assert (gc.pack_queue_key({"link": PACK_PAGE}, part)
            == gc.pack_queue_key({"link": PACK_PAGE + "#canonical"}, part))


def test_the_parts_of_a_post_and_entries_of_a_page_have_their_own_keys():
    keys = {gc.pack_queue_key({"link": link}, {"label": label})
            for link in (PACK_PAGE, PACK_PAGE + "#entry")
            for label in (None, "#1 – 15", "#16 – 30")}
    assert len(keys) == 6


@pytest.mark.parametrize("title,volume_year,decision", [
    # Starts at #1 five years after the 2011 volume did: the next volume.
    ("Batman #1 – 85 (2016-2020)", 2011, "REJECT"),
    ("Batman #1 – 85 (2016-2020)", 2016, "FALLBACK"),
    # One year's tolerance: cover date against store date.
    ("Batman #1 – 85 (2016-2020)", 2015, "FALLBACK"),
    # A later stretch of the same volume does start after it.
    ("Batman #41 – 52 (2015-2016)", 2011, "FALLBACK"),
    # No volume year known: nothing to judge by.
    ("Batman #1 – 85 (2016-2020)", None, "FALLBACK"),
])
def test_a_pack_that_starts_a_later_volume_is_rejected(title, volume_year, decision):
    scored = gc.score_getcomics_result(title, "Batman", "50", 2016,
                                       volume_year=volume_year)
    assert gc.accept_result(*scored) == decision
