"""Tests for the GetComics wanted-issue simulation (PR #248 review fixes 5 & 8).

Fix 5: the simulation must honor `limit` and bound the live search work, rather
       than searching every issue of every series synchronously.
Fix 8: the simulation must skip issues covered by a range pack it would download,
       mirroring the real scheduled_getcomics_download.
"""

from unittest.mock import MagicMock, patch


def _series(i):
    return {"id": i, "name": f"S{i}", "mapped_path": f"/data/S{i}",
            "monitored": 1, "volume": 1, "volume_year": 2020,
            "year_began": 2020, "publisher_name": "DC"}


def test_simulation_bounds_series_to_limit():
    import routes.downloads as dl

    series = [_series(i) for i in range(5)]
    issues = [{"number": "1", "store_date": "2000-01-01"}]

    searched = []

    def fake_search(**kw):
        searched.append(kw["series_name"])
        return []

    with patch("routes.downloads.get_all_mapped_series", return_value=series), \
         patch("routes.downloads.get_issues_for_series", return_value=issues), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", side_effect=fake_search), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        dl._run_wanted_simulation(limit=2, target_series_id=None, target_series_name=None)

    # Only 2 of the 5 mapped series were simulated (live searches bounded).
    assert len(set(searched)) == 2


def test_simulation_skips_issues_covered_by_range():
    import routes.downloads as dl

    series = [_series(1)]
    issues = [{"number": n, "store_date": "2000-01-01"} for n in ("1", "2", "3")]

    searched = []

    def fake_search(**kw):
        searched.append(kw["issue_num"])
        return [{"title": "S1 #1-3", "link": "http://x/1", "download_url": ""}]

    with patch("routes.downloads.get_all_mapped_series", return_value=series), \
         patch("routes.downloads.get_issues_for_series", return_value=issues), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", side_effect=fake_search), \
         patch("routes.downloads.score_getcomics_result", return_value=(39, True, True)), \
         patch("routes.downloads.accept_result", return_value="FALLBACK"), \
         patch("routes.downloads.get_result_parts",
               return_value=[{"label": None, "links": {}}]), \
         patch("routes.downloads.select_download_url", return_value=(("pixeldrain", None), [])), \
         patch("core.config.is_download_packs_enabled", return_value=True), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        dl._run_wanted_simulation(limit=10, target_series_id=None, target_series_name=None)

    # Issue 1 resolves to a range pack (#1-3); issues 2 and 3 are covered by it
    # and must not be searched again.
    assert searched == ["1"]


def _run_same_name_sim(order):
    """Two mapped series both named "Supergirl" (Vol. 4, id 4, and Vol. 7,
    id 7), both missing #21. Vol. 4's search finds a #1-80 pack; Vol. 7's a
    single issue. Returns the (volume, issue) pairs searched."""
    import routes.downloads as dl

    series = {
        4: {"id": 4, "name": "Supergirl", "mapped_path": "/data/Supergirl4",
            "monitored": 1, "volume": 4, "volume_year": 1996,
            "year_began": 1996, "publisher_name": "DC"},
        7: {"id": 7, "name": "Supergirl", "mapped_path": "/data/Supergirl7",
            "monitored": 1, "volume": 7, "volume_year": 2016,
            "year_began": 2016, "publisher_name": "DC"},
    }
    searched = []

    def fake_search(**kw):
        searched.append((kw["series_volume"], kw["issue_num"]))
        if kw["series_volume"] == 4:
            return [{"title": "Supergirl Vol. 4 #1-80", "link": "http://x/4", "download_url": ""}]
        return [{"title": "Supergirl Vol. 7 #21", "link": "http://x/7", "download_url": ""}]

    with patch("routes.downloads.get_all_mapped_series",
               return_value=[series[i] for i in order]), \
         patch("routes.downloads.get_issues_for_series",
               return_value=[{"number": "21", "store_date": "2018-01-01"}]), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", side_effect=fake_search), \
         patch("routes.downloads.score_getcomics_result", return_value=(39, True, True)), \
         patch("routes.downloads.accept_result", return_value="FALLBACK"), \
         patch("routes.downloads.get_result_parts",
               return_value=[{"label": None, "links": {}}]), \
         patch("routes.downloads.select_download_url", return_value=(("pixeldrain", None), [])), \
         patch("core.config.is_download_packs_enabled", return_value=True), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        dl._run_wanted_simulation(limit=10, target_series_id=None, target_series_name=None)
    return searched


def test_simulation_keeps_ranges_per_series_not_per_name():
    """Vol. 4's pack covers Vol. 4 #21 only: Vol. 7 #21 is still searched,
    whichever series comes first."""
    assert _run_same_name_sim([4, 7]) == [(4, "21"), (7, "21")]
    assert _run_same_name_sim([7, 4]) == [(7, "21"), (4, "21")]


def test_simulation_skips_only_the_range_of_the_part_it_picks():
    """#542: a split post covers only the part that would be downloaded.

    The post title says #1-80, but each part is its own download. Recording
    the title's range would mark #16-80 as covered after grabbing #1-15.
    """
    import routes.downloads as dl

    series = [_series(1)]
    issues = [{"number": str(n), "store_date": "2000-01-01"} for n in range(1, 31)]
    parts = [
        {"label": "S1 #1 – 15 (2000)", "links": {"pixeldrain": "https://getcomics.org/dls/a"}},
        {"label": "S1 #16 – 28 (2001)", "links": {"pixeldrain": "https://getcomics.org/dls/b"}},
        {"label": "S1 Annual #1 – 2", "links": {"pixeldrain": "https://getcomics.org/dls/c"}},
    ]

    searched = []

    def fake_search(**kw):
        searched.append(kw["issue_num"])
        return [{"title": "S1 #1 – 80 (2000-2003)", "link": "http://x/1", "download_url": ""}]

    with patch("routes.downloads.get_all_mapped_series", return_value=series), \
         patch("routes.downloads.get_issues_for_series", return_value=issues), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", side_effect=fake_search), \
         patch("routes.downloads.score_getcomics_result", return_value=(39, True, True)), \
         patch("routes.downloads.accept_result", return_value="FALLBACK"), \
         patch("routes.downloads.get_result_parts", return_value=parts), \
         patch("core.config.is_download_packs_enabled", return_value=True), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        dl._run_wanted_simulation(limit=10, target_series_id=None, target_series_name=None)

    # #1 takes part #1-15 and #16 takes part #16-28; no part holds #29 or #30,
    # so each is searched and nothing is recorded for it.
    assert searched == ["1", "16", "29", "30"]


def _run_pack_sim(title, parts, issue_numbers):
    """Simulate one series whose every search returns *title* as a range
    fallback, with Download Packs off. Returns (issues searched, results)."""
    import routes.downloads as dl

    issues = [{"number": n, "store_date": "2000-01-01"} for n in issue_numbers]
    searched = []

    def fake_search(**kw):
        searched.append(kw["issue_num"])
        return [{"title": title, "link": "http://x/1", "download_url": ""}]

    with patch("routes.downloads.get_all_mapped_series", return_value=[_series(1)]), \
         patch("routes.downloads.get_issues_for_series", return_value=issues), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", side_effect=fake_search), \
         patch("routes.downloads.score_getcomics_result", return_value=(39, True, True)), \
         patch("routes.downloads.accept_result", return_value="FALLBACK"), \
         patch("routes.downloads.get_result_parts", return_value=parts), \
         patch("core.config.is_download_packs_enabled", return_value=False), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        results = dl._run_wanted_simulation(limit=10, target_series_id=None,
                                            target_series_name=None)
    return searched, results


def test_simulation_with_packs_off_skips_a_range_post():
    """Download Packs off: a #1-3 pack is not taken, so nothing is covered."""
    searched, results = _run_pack_sim(
        "S1 #1-3", [{"label": None, "links": {"pixeldrain": "https://pixeldrain.com/u/a"}}],
        ["1", "2", "3"])
    assert searched == ["1", "2", "3"]
    assert [r["status"] for r in results] == ["pack_skipped"] * 3
    assert all(r["best_fallback"] is None and r["best_accept"] is None for r in results)
    assert results[0]["skipped_pack"]["title"] == "S1 #1-3"
    assert results[0]["skipped_pack"]["tier"] == "range fallback"


def test_simulation_with_packs_off_still_takes_a_single_issue_part():
    """Ginseng Roots: the post is titled #1-12, but #11 is a download of its own."""
    parts = [
        {"label": "S1 #1 – 10", "links": {"pixeldrain": "https://getcomics.org/dls/a"}},
        {"label": "S1 #11 (2022)", "links": {"pixeldrain": "https://getcomics.org/dls/b"}},
        {"label": "S1 #12 (2023)", "links": {"pixeldrain": "https://getcomics.org/dls/c"}},
    ]
    searched, results = _run_pack_sim("S1 #1 – 12 (2019-2023)", parts, ["5", "11"])
    assert searched == ["5", "11"]
    by_issue = {r["issue"]: r for r in results}
    assert by_issue["5"]["status"] == "pack_skipped"
    assert by_issue["11"]["status"] == "match_found"
    assert by_issue["11"]["best_fallback"] is not None


def test_simulation_reports_a_split_post_with_no_part_for_the_issue():
    """The sweep queues nothing when no part holds the issue, so the simulation
    must not report the post as a match."""
    parts = [
        {"label": "S1 #1 – 15 (2000)", "links": {"pixeldrain": "https://getcomics.org/dls/a"}},
        {"label": "S1 #16 – 28 (2001)", "links": {"pixeldrain": "https://getcomics.org/dls/b"}},
    ]
    searched, results = _run_pack_sim("S1 #1 – 80 (2000-2003)", parts, ["29", "30"])
    # Nothing was downloaded, so nothing is covered: each issue is searched.
    assert searched == ["29", "30"]
    assert [r["status"] for r in results] == ["no_part_matched"] * 2
    assert all(r["best_accept"] is None and r["best_fallback"] is None for r in results)
    assert results[0]["unmatched_post"]["title"] == "S1 #1 – 80 (2000-2003)"


def _sim_patches(order):
    """Common patches for a simulation run with a given source priority."""
    return [
        patch("routes.downloads.get_issues_for_series",
              return_value=[{"number": "1", "store_date": "2000-01-01"}]),
        patch("routes.downloads.get_manual_status_for_series", return_value={}),
        patch("routes.downloads.get_series_alias_list", return_value=[]),
        patch("routes.downloads.match_issues_to_collection", return_value={}),
        patch("core.database.get_user_preference", return_value=order),
    ]


def test_simulation_tries_dcpp_before_getcomics():
    """A source ranked above GetComics is searched first and short-circuits it."""
    import contextlib
    import routes.downloads as dl

    getcomics_searched = []
    dcpp_match = {
        "source": "dcpp", "status": "match_found",
        "chosen": {"title": "S1 001", "result_token": "t1", "filename": "S1 1.cbz"},
        "all_results": [{"title": "S1 001", "score": 90, "decision": "ACCEPT"}],
    }

    with contextlib.ExitStack() as stack:
        for p in _sim_patches('["dcpp","getcomics","usenet"]'):
            stack.enter_context(p)
        stack.enter_context(
            patch("routes.downloads.get_all_mapped_series", return_value=[_series(1)]))
        stack.enter_context(
            patch("routes.downloads.search_getcomics_for_issue",
                  side_effect=lambda **kw: getcomics_searched.append(kw) or []))
        stack.enter_context(
            patch("models.dcpp.dcpp_enabled_and_configured", return_value=True))
        stack.enter_context(
            patch("models.usenet.usenet_enabled_and_configured", return_value=False))
        stack.enter_context(
            patch("models.dcpp.try_download_for_issue", return_value=dcpp_match))

        results = dl._run_wanted_simulation(limit=10, target_series_id=None,
                                            target_series_name=None)

    assert getcomics_searched == [], "GetComics ran despite a DC++ match"
    assert any(r["source"] == "dcpp" and r["status"] == "match_found" for r in results)


def test_simulation_skips_dcpp_ranked_below_getcomics():
    """Fallback sources never run in the simulation — it does not submit."""
    import contextlib
    import routes.downloads as dl

    with contextlib.ExitStack() as stack:
        for p in _sim_patches('["getcomics","dcpp"]'):
            stack.enter_context(p)
        stack.enter_context(
            patch("routes.downloads.get_all_mapped_series", return_value=[_series(1)]))
        stack.enter_context(
            patch("routes.downloads.search_getcomics_for_issue", return_value=[]))
        stack.enter_context(
            patch("models.dcpp.dcpp_enabled_and_configured", return_value=True))
        stack.enter_context(
            patch("models.usenet.usenet_enabled_and_configured", return_value=False))
        dcpp_try = stack.enter_context(patch("models.dcpp.try_download_for_issue"))

        dl._run_wanted_simulation(limit=10, target_series_id=None,
                                  target_series_name=None)

    dcpp_try.assert_not_called()


def _simulate_one(answer):
    import contextlib
    import routes.downloads as dl

    issues = [{"number": "1", "store_date": "2000-01-01"}]
    with contextlib.ExitStack() as stack:
        for target, value in [
            ("routes.downloads.get_all_mapped_series", [_series(1)]),
            ("routes.downloads.get_issues_for_series", issues),
            ("routes.downloads.get_manual_status_for_series", {}),
            ("routes.downloads.get_series_alias_list", []),
            ("routes.downloads.match_issues_to_collection", {}),
            ("routes.downloads.search_getcomics_for_issue", answer),
            ("models.usenet.usenet_enabled_and_configured", False),
        ]:
            stack.enter_context(patch(target, return_value=value))
        return dl._run_wanted_simulation(
            limit=10, target_series_id=None, target_series_name=None)


def _failed_answer(results=()):
    from models.getcomics import SearchResults

    answer = SearchResults(results)
    answer.failed = True
    answer.rate_limited = True
    answer.failed_queries = 2
    answer.total_queries = 5
    return answer


def test_simulation_reports_a_failed_search_not_no_results():
    """#914: the simulation follows the sweep, so a rate-limited search is not
    shown as an issue GetComics does not have."""
    (row,) = _simulate_one(_failed_answer())
    assert row["status"] == "search_failed"
    assert "2 of 5 searches" in row["search_failure"]


def test_simulation_reports_a_failed_search_when_nothing_was_accepted():
    (row,) = _simulate_one(_failed_answer([{"title": "Unrelated Book #9", "link": "u"}]))
    assert row["status"] == "search_failed"


def test_simulation_still_reports_a_real_empty_search():
    (row,) = _simulate_one([])
    assert row["status"] == "no_results"
    assert row["search_failure"] is None


# #558: a range pack the scrape index holds is used for an issue in the middle
# of its range. These run the real search_getcomics_for_issue (GetComics itself
# is mocked) so the simulation's own range bookkeeping sees what it returns.
SUPERGIRL_PACK = {
    "title": "Supergirl Vol. 4 #1 – 80 + Annuals (1996-2003)",
    "url": "https://getcomics.org/dc/supergirl-vol-4-1-80-annuals-1996-2003/",
    "issue_range": "(1, 80)",
    "download_url": "https://getcomics.org/dls/pack",
}


PACK_PAGE_HTML = """
<html><head><title>Supergirl Vol. 4 #1 – 80 + Annuals (1996-2003) – GetComics</title></head>
<body><section class="post-contents">
  <div class="aio-pulse"><a href="https://getcomics.org/dls/pack" title="PIXELDRAIN">PIXELDRAIN</a></div>
</section></body></html>"""


def _simulate_supergirl(issue_numbers, live=None, cooldown=0, packs=True):
    """Simulate Supergirl Vol. 4 with the pack only in the scrape index.
    Returns (live queries asked, simulation rows)."""
    import contextlib
    import routes.downloads as dl
    import models.getcomics as gc

    series = {"id": 1, "name": "Supergirl", "mapped_path": "/data/Supergirl",
              "monitored": 1, "volume": 4, "volume_year": 1996,
              "year_began": 1996, "publisher_name": "DC"}
    issues = [{"number": n, "store_date": "1998-01-01"} for n in issue_numbers]
    asked = []

    def search(query, max_pages=1):
        asked.append(query)
        return gc.SearchResults(live(query) if live else [])

    with contextlib.ExitStack() as stack:
        for target, value in [
            ("routes.downloads.get_all_mapped_series", [series]),
            ("routes.downloads.get_issues_for_series", issues),
            ("routes.downloads.get_manual_status_for_series", {}),
            ("routes.downloads.get_series_alias_list", []),
            ("routes.downloads.match_issues_to_collection", {}),
            ("models.usenet.usenet_enabled_and_configured", False),
            ("core.config.is_download_packs_enabled", packs),
            ("models.getcomics.lookup_series_urls", []),
            ("models.getcomics.search_scrape_index", [SUPERGIRL_PACK]),
            ("models.getcomics.provider_cooldown_remaining", cooldown),
        ]:
            stack.enter_context(patch(target, return_value=value))
        stack.enter_context(patch("models.getcomics.index_live_results"))
        stack.enter_context(patch("models.getcomics.time.sleep"))
        # The post page the pack's download link is read from.
        page = MagicMock(status_code=200, text=PACK_PAGE_HTML)
        scraper = stack.enter_context(patch("models.getcomics.scraper"))
        scraper.get.return_value = page
        stack.enter_context(patch("models.getcomics._make_scraper", return_value=scraper))
        if not cooldown:
            stack.enter_context(patch("models.getcomics.search_getcomics", side_effect=search))
        rows = dl._run_wanted_simulation(limit=10, target_series_id=None,
                                         target_series_name=None)
    return asked, rows


def test_simulation_takes_the_pack_once_for_two_mid_range_issues():
    """The concern on #558: the same pack must not be taken again for a
    second issue it holds. #20 takes it; #40 is covered and not searched."""
    asked, rows = _simulate_supergirl(["20", "40"])
    assert [r["issue"] for r in rows] == ["20"]
    assert rows[0]["status"] == "match_found"
    assert rows[0]["best_fallback"]["result"]["title"] == SUPERGIRL_PACK["title"]
    assert asked and all(q.endswith(" 20") for q in asked)


def test_simulation_records_a_rate_limited_search_not_the_pack():
    """During the 429 stand-down the live search does not run: the issue is
    a failed search to retry, not a pack download (#914)."""
    _, rows = _simulate_supergirl(["20"], cooldown=120)
    (row,) = rows
    assert row["status"] == "search_failed"
    assert row["best_fallback"] is None and row["best_accept"] is None
    assert "429" in row["search_failure"]


def test_simulation_does_not_fetch_index_pack_parts_when_packs_are_off():
    with patch("routes.downloads.get_result_parts") as parts:
        asked, rows = _simulate_supergirl(["20", "40"], packs=False)
    assert asked and [r["issue"] for r in rows] == ["20", "40"]
    parts.assert_not_called()
    assert all(not r["best_accept"] and not r["best_fallback"] for r in rows)


def _simulate_fallbacks(results, parts_by_link, packs=True):
    """Simulate one issue whose search returns ``results`` as FALLBACKs."""
    import routes.downloads as dl

    scores = {r["title"]: r["score"] for r in results}
    with patch("routes.downloads.get_all_mapped_series", return_value=[_series(1)]), \
         patch("routes.downloads.get_issues_for_series",
               return_value=[{"number": "11", "store_date": "2020-01-01"}]), \
         patch("routes.downloads.get_manual_status_for_series", return_value={}), \
         patch("routes.downloads.get_series_alias_list", return_value=[]), \
         patch("routes.downloads.match_issues_to_collection", return_value={}), \
         patch("routes.downloads.search_getcomics_for_issue", return_value=results), \
         patch("routes.downloads.score_getcomics_result",
               side_effect=lambda title, *a, **k: (scores[title], True, True)), \
         patch("routes.downloads.get_result_parts",
               side_effect=lambda r: parts_by_link[r["link"]]), \
         patch("routes.downloads.get_setting", return_value="pixeldrain"), \
         patch("core.config.is_download_packs_enabled", return_value=packs), \
         patch("models.usenet.usenet_enabled_and_configured", return_value=False):
        (row,) = dl._run_wanted_simulation(limit=1, target_series_id=None,
                                           target_series_name=None)
    return row


DEAD = {"title": "Dead #1 – 80", "link": "http://x/dead", "score": 39}
LIVE = {"title": "Live #1 – 80 + Annuals", "link": "http://x/live", "score": 20}
NO_LINKS = [{"label": None, "links": {"pixeldrain": None}}]


def test_simulation_tries_the_next_pack_when_the_best_has_no_links():
    row = _simulate_fallbacks([DEAD, LIVE], {
        "http://x/dead": NO_LINKS,
        "http://x/live": [{"label": None, "links": {"pixeldrain": "http://f"}}],
    })
    assert row["status"] == "match_found"
    assert row["best_fallback"]["result"]["link"] == "http://x/live"


def test_simulation_passes_over_a_pack_for_a_single_part_when_packs_are_off():
    row = _simulate_fallbacks([DEAD, LIVE], {
        "http://x/dead": [{"label": None, "links": {"pixeldrain": "http://pack"}}],
        "http://x/live": [{"label": "S #11", "links": {"pixeldrain": "http://11"}},
                          {"label": "S #12", "links": {"pixeldrain": "http://12"}}],
    }, packs=False)
    assert row["status"] == "match_found"
    assert row["best_fallback"]["result"]["link"] == "http://x/live"


def test_simulation_reports_the_best_match_when_no_fallback_is_usable():
    pack = [{"label": None, "links": {"pixeldrain": "http://pack"}}]
    row = _simulate_fallbacks([DEAD, LIVE], {
        "http://x/dead": pack, "http://x/live": pack}, packs=False)
    assert row["status"] == "pack_skipped"
    assert row["skipped_pack"]["link"] == "http://x/dead"
