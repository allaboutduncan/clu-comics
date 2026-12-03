"""A title with no year must not beat the correctly dated release (#876).

Wanted: ComicTitle (2026) #5. A Usenet result set held both ``ComicTitle 05``
(any volume's #5) and ``ComicTitle 005 [2026] [Digital] [F] [Shan-Empire]``.
The undated one scored 65 and the real release 60, so the wrong volume was
downloaded, filed into the 2026 folder and tagged as the 2026 issue.
"""
import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from models.getcomics import (
    ACCEPT_THRESHOLD,
    accept_result,
    better_accept,
    score_getcomics_result,
    score_result,
)

REPO = Path(__file__).resolve().parents[2]

UNDATED = "ComicTitle 05"
SCENE = "ComicTitle 005 [2026] [Digital] [F] [Shan-Empire]"
DATED = [
    SCENE,
    "ComicTitle 005 (2026)",
    "ComicTitle 005 (2026) (Digital) (Shan-Empire)",
    "ComicTitle 005 (2026) (digital) (Son of Ultron-Empire)",
]


@pytest.fixture(autouse=True)
def _fixed_clock():
    with patch("models.getcomics._current_year", return_value=2026):
        yield


def _score(title, year=2026, volume_year=2026, series="ComicTitle", issue="5"):
    return score_getcomics_result(
        title, series, issue, year, series_volume=15, volume_year=volume_year,
        publisher_name="ComicPublisher")[0]


class TestDatedReleaseOutscoresUndated:

    @pytest.mark.parametrize("year", [2026, "2026", None])
    @pytest.mark.parametrize("title", DATED)
    def test_with_a_volume_year(self, title, year):
        assert _score(title, year) > _score(UNDATED, year)

    @pytest.mark.parametrize("title", DATED)
    def test_with_only_an_issue_year(self, title):
        assert _score(title, 2026, None) > _score(UNDATED, 2026, None)

    def test_undated_title_costs_the_same_with_or_without_a_volume_year(self):
        assert _score(UNDATED, 2026, 2026) == _score(UNDATED, 2026, None)

    def test_undated_current_issue_is_still_accepted(self):
        """GetComics lists new releases without a year; they must still download."""
        for title in (UNDATED, "ComicTitle #5"):
            assert _score(title) >= ACCEPT_THRESHOLD


class TestReleaseTagsAreNotExtraWords:

    @pytest.mark.parametrize("year", [2026, None])
    def test_tags_after_the_year_do_not_change_the_score(self, year):
        bare = _score("ComicTitle 005 (2026)", year)
        for title in DATED:
            assert _score(title, year) == bare

    def test_words_outside_brackets_still_count(self):
        assert _score("ComicTitle 005 (2026) Special Edition") < _score("ComicTitle 005 (2026)")

    def test_words_before_the_year_still_count(self):
        assert _score("ComicTitle 005 (Director's Cut) (2026)") < _score("ComicTitle 005 (2026)")

    def test_tags_do_not_rescue_the_wrong_year(self):
        for year, volume_year in ((2026, 2026), (2026, None), (None, 2026)):
            score, is_range, series_match = score_getcomics_result(
                "ComicTitle 005 (2009) (Digital) (Shan-Empire)", "ComicTitle", "5",
                year, volume_year=volume_year)
            assert accept_result(score, is_range, series_match) == "REJECT"


class TestYearGivenAsText:

    @pytest.mark.parametrize("title", DATED + [UNDATED, "ComicTitle 05 (2009)"])
    def test_scores_like_the_number(self, title):
        assert _score(title, "2026") == _score(title, 2026)

    def test_unreadable_year_is_no_year(self):
        assert _score(SCENE, "n/a") == _score(SCENE, None)


class TestYearMatched:

    def _details(self, title, year=2026, volume_year=2026):
        return score_result(title, "ComicTitle", "5", year, volume_year=volume_year)

    def test_dated_release_matches(self):
        assert self._details(SCENE).year_matched is True
        assert self._details(SCENE, None, 2026).year_matched is True
        assert self._details(SCENE, 2026, None).year_matched is True

    def test_undated_and_wrong_year_do_not(self):
        assert self._details(UNDATED).year_matched is False
        assert self._details("ComicTitle 05 (2009)").year_matched is False
        assert self._details("ComicTitle #5 (2009)", None, 2026).year_matched is False

    def test_tuple_scorer_agrees_with_the_details(self):
        details = self._details(SCENE)
        assert score_getcomics_result(
            SCENE, "ComicTitle", "5", 2026, volume_year=2026,
            return_issue_matched=True,
        ) == (details.score, details.range_contains_target,
              details.series_match, details.issue_matched)


class TestBetterAccept:

    def test_first_accept_is_kept(self):
        assert better_accept(None, "a", 50, False) == ("a", 50, False)

    def test_year_match_beats_a_higher_undated_score(self):
        assert better_accept(("a", 65, False), "b", 45, True) == ("b", 45, True)
        assert better_accept(("b", 45, True), "a", 65, False) == ("b", 45, True)

    def test_score_decides_between_equals(self):
        assert better_accept(("a", 50, True), "b", 60, True) == ("b", 60, True)
        assert better_accept(("a", 60, False), "b", 50, False) == ("a", 60, False)

    def test_a_tie_keeps_the_earlier_result(self):
        assert better_accept(("a", 60, True), "b", 60, True) == ("a", 60, True)

    @pytest.mark.parametrize("path", ["models/usenet.py", "models/dcpp.py"])
    def test_usenet_and_dcpp_pick_their_accept_with_it(self, path):
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "better_accept"]
        assert calls, f"{path} no longer picks its ACCEPT with better_accept()"


# An undated title that outscores a dated one even after the scoring fixes:
# an explicit '#' against release tags that are not in brackets.
UNDATED_HASH = "ComicTitle #5"
DATED_LOOSE = "ComicTitle 005 2026 Digital Shan-Empire"


class TestUsenetPrefersTheDatedRelease:

    def _search(self, titles, **kwargs):
        from models import usenet
        from models.indexers import NZBSearchResult

        impl = MagicMock()
        impl.last_error = None
        impl.search.return_value = [
            NZBSearchResult(indexer_id=5, indexer_name="NZBgeek", title=t,
                            nzb_url=f"https://x/{i}.nzb", size=1)
            for i, t in enumerate(titles)
        ]
        indexers = [{"id": 5, "name": "NZBgeek", "url": "https://x", "api_key": "k",
                     "categories": None, "enabled": True, "indexer_type": "newznab"}]
        with patch("models.indexers.get_indexer_impl", return_value=impl), \
             patch("core.database.get_enabled_indexers", return_value=indexers):
            return usenet.search_usenet_for_issue("ComicTitle", "5", **kwargs)

    @pytest.mark.parametrize("year", [2026, "2026", None])
    @pytest.mark.parametrize("titles", [[UNDATED, SCENE], [SCENE, UNDATED]])
    def test_reported_result_set(self, titles, year):
        res = self._search(titles, issue_year=year, series_volume=15, series_year=2026)
        assert res["tier"] == "direct match"
        assert res["chosen"][0].title == SCENE

    @pytest.mark.parametrize("titles", [
        [UNDATED_HASH, DATED_LOOSE], [DATED_LOOSE, UNDATED_HASH]])
    def test_dated_accept_wins_even_on_a_lower_score(self, titles):
        res = self._search(titles, issue_year=2026, series_year=2026)
        scores = {r["title"]: r["score"] for r in res["all_results"]}
        assert scores[UNDATED_HASH] > scores[DATED_LOOSE] >= ACCEPT_THRESHOLD
        assert res["chosen"][0].title == DATED_LOOSE
        assert res["chosen"][1] == scores[DATED_LOOSE]
        assert res["best_accept"] == res["chosen"]

    def test_undated_is_still_taken_when_it_is_all_there_is(self):
        res = self._search([UNDATED], issue_year=2026, series_year=2026)
        assert res["chosen"][0].title == UNDATED


class TestDcppPrefersTheDatedRelease:

    def _search(self, names):
        from models import dcpp

        client = MagicMock()
        client.last_error = None
        client.search.return_value = ("inst", [
            {"result_id": str(i), "name": n, "tth": f"T{i}", "size": 1, "users": 1}
            for i, n in enumerate(names)
        ])
        with patch("models.dcpp._active_client", return_value=client):
            return dcpp.search_dcpp_for_issue(
                "ComicTitle", "5", issue_year=2026, series_year=2026)

    @pytest.mark.parametrize("names", [
        [UNDATED_HASH + ".cbz", DATED_LOOSE + ".cbz"],
        [DATED_LOOSE + ".cbz", UNDATED_HASH + ".cbz"]])
    def test_dated_accept_wins_even_on_a_lower_score(self, names):
        res = self._search(names)
        assert res["tier"] == "direct match"
        assert res["chosen"][0]["title"] == DATED_LOOSE + ".cbz"
        assert res["best_accept"] == res["chosen"]
