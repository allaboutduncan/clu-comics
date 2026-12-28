"""A GetComics search that could not be asked is not "no results" (#914).

getcomics.org answered bursts of live searches with HTTP 429.
``search_getcomics`` logged it and returned ``[]``, so one nightly sweep
recorded 194 rate-limited issues as "no results" and 121 as "no match".
"""

from unittest.mock import MagicMock, patch

import pytest
import requests

import models.getcomics as gc
from core.download_utils import provider_rate_limited

RESULTS_HTML = """
<html><body>
<article class="post"><h1 class="post-title">
  <a href="https://getcomics.org/angela-2">Angela, Queen of Hel #2 (2015)</a>
</h1></article>
</body></html>
"""
EMPTY_HTML = "<html><body><p>Nothing found</p></body></html>"


def _resp(status=200, html=RESULTS_HTML, headers=None):
    resp = MagicMock()
    resp.status_code = status
    resp.text = html
    resp.headers = headers or {}
    resp.raise_for_status = MagicMock()
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            f"{status} Client Error")
    return resp


@pytest.fixture
def scraper():
    with patch.object(gc, "scraper") as mock, \
            patch.object(gc, "_is_cloudflare_challenge", return_value=False):
        yield mock


@pytest.fixture
def pacer():
    """Records what the search asks of the shared pacer."""
    with patch.object(gc, "_search_pacer") as mock:
        yield mock


class TestSearchRetries:
    def test_a_429_is_retried_and_the_results_returned(self, scraper, pacer):
        scraper.get.side_effect = [_resp(429), _resp()]
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert [r["title"] for r in results] == ["Angela, Queen of Hel #2 (2015)"]
        assert results.failed is False
        assert scraper.get.call_count == 2

    def test_every_send_takes_a_turn_at_the_pacer(self, scraper, pacer):
        scraper.get.side_effect = [_resp(429), _resp(429), _resp()]
        gc.search_getcomics("Angela 2", max_pages=1)
        assert pacer.wait_turn.call_count == 3

    def test_retry_after_sets_the_wait(self, scraper, pacer):
        scraper.get.side_effect = [_resp(429, headers={"Retry-After": "42"}), _resp()]
        gc.search_getcomics("Angela 2", max_pages=1)
        pacer.note_rate_limited.assert_called_once_with(42)

    def test_without_retry_after_the_backoff_grows(self, scraper, pacer):
        scraper.get.side_effect = [_resp(429), _resp(429), _resp()]
        gc.search_getcomics("Angela 2", max_pages=1)
        waits = [c.args[0] for c in pacer.note_rate_limited.call_args_list]
        assert waits == list(gc.SEARCH_BACKOFF_SECONDS)

    def test_a_429_on_every_attempt_is_a_failed_search(self, scraper, pacer):
        scraper.get.return_value = _resp(429)
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert results == []
        assert results.failed is True and results.rate_limited is True
        assert scraper.get.call_count == gc.SEARCH_MAX_ATTEMPTS

    def test_a_server_error_is_retried(self, scraper, pacer):
        scraper.get.side_effect = [_resp(503), _resp()]
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert len(results) == 1 and results.failed is False
        pacer.hold.assert_called_once_with(gc.SEARCH_BACKOFF_SECONDS[0])
        pacer.note_rate_limited.assert_not_called()

    def test_a_server_error_every_time_fails_without_a_cooldown(self, scraper, pacer):
        scraper.get.return_value = _resp(502)
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert results.failed is True and results.rate_limited is False
        assert not provider_rate_limited(gc.SEARCH_PROVIDER)

    def test_a_dropped_connection_is_retried(self, scraper, pacer):
        scraper.get.side_effect = [requests.exceptions.ConnectionError("reset"), _resp()]
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert len(results) == 1 and results.failed is False

    def test_a_timeout_every_time_is_a_failed_search(self, scraper, pacer):
        scraper.get.side_effect = requests.exceptions.Timeout("slow")
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert results.failed is True
        assert scraper.get.call_count == gc.SEARCH_MAX_ATTEMPTS

    def test_a_client_error_is_failed_but_not_retried(self, scraper, pacer):
        scraper.get.return_value = _resp(403)
        results = gc.search_getcomics("Angela 2", max_pages=1)
        assert results.failed is True and results.rate_limited is False
        assert scraper.get.call_count == 1

    def test_an_unresolved_challenge_503_is_not_retried(self, pacer):
        """Retrying a challenge page without a clearance gets the same page."""
        with patch.object(gc, "scraper") as scraper, \
                patch.object(gc, "_is_cloudflare_challenge", return_value=True), \
                patch.object(gc.flaresolverr, "clear_challenge", return_value=False):
            scraper.get.return_value = _resp(503)
            results = gc.search_getcomics("Angela 2", max_pages=1)
        assert results.failed is True
        assert scraper.get.call_count == 1

    def test_a_search_that_found_nothing_is_not_failed(self, scraper, pacer):
        scraper.get.return_value = _resp(html=EMPTY_HTML)
        results = gc.search_getcomics("Nonexistent 1", max_pages=1)
        assert results == [] and results.failed is False
        assert gc.search_failure_detail(results) is None

    def test_a_later_page_failing_keeps_the_first_pages_answer(self, scraper, pacer):
        scraper.get.side_effect = [_resp(), _resp(403)]
        results = gc.search_getcomics("Angela 2", max_pages=2)
        assert len(results) == 1 and results.failed is False


class TestCooldown:
    def test_spent_retries_stand_the_search_down(self, scraper, pacer):
        scraper.get.return_value = _resp(429)
        gc.search_getcomics("Angela 2", max_pages=1)
        assert provider_rate_limited(gc.SEARCH_PROVIDER)

    def test_a_search_during_the_cooldown_sends_nothing(self, scraper, pacer):
        scraper.get.return_value = _resp(429)
        gc.search_getcomics("Angela 2", max_pages=1)
        scraper.get.reset_mock()
        results = gc.search_getcomics("Angela 3", max_pages=1)
        scraper.get.assert_not_called()
        assert results.failed is True and results.rate_limited is True

    def test_the_cooldown_is_announced_once(self, scraper, pacer):
        """A banner repeats only when its content changes."""
        scraper.get.return_value = _resp(429)
        with patch.object(gc.app_logger, "warning") as warn:
            gc.search_getcomics("Angela 2", max_pages=1)
            gc.search_getcomics("Angela 3", max_pages=1)
            gc._stand_search_down(300)
        assert warn.call_count == 1

    def test_a_rate_limited_search_is_not_logged_as_an_error(self, scraper, pacer):
        scraper.get.return_value = _resp(429)
        with patch.object(gc.logger, "error") as error:
            gc.search_getcomics("Angela 2", max_pages=1)
            gc.search_getcomics("Angela 3", max_pages=1)
        error.assert_not_called()

    def test_a_long_retry_after_lengthens_the_cooldown(self, scraper, pacer):
        from core.download_utils import provider_cooldown_remaining

        scraper.get.return_value = _resp(429, headers={"Retry-After": "100"})
        with patch.object(gc, "SEARCH_COOLDOWN_SECONDS", 10):
            gc.search_getcomics("Angela 2", max_pages=1)
        assert provider_cooldown_remaining(gc.SEARCH_PROVIDER) > 90


def _issue_search(search, **kw):
    """search_getcomics_for_issue with the indexes empty, so it searches live."""
    with patch.object(gc, "search_scrape_index", return_value=[]), \
            patch.object(gc, "try_scrape_index", return_value=(None, 0)), \
            patch.object(gc, "lookup_series_urls", return_value=[]), \
            patch.object(gc, "index_live_results"), \
            patch.object(gc, "search_getcomics", side_effect=search):
        return gc.search_getcomics_for_issue(
            series_name="Angela, Queen of Hel", issue_num="2", issue_year=2015,
            series_volume=1, series_year=2015, series_aliases=[], **kw)


def _failed(rate_limited=True):
    out = gc.SearchResults()
    out.failed = True
    out.rate_limited = rate_limited
    return out


class TestIssueSearch:
    def test_every_query_rejected_is_a_failed_search_not_an_empty_one(self):
        results = _issue_search(lambda q, max_pages=1: _failed())
        assert results == []
        assert results.failed is True and results.rate_limited is True
        assert results.failed_queries == results.total_queries > 0
        assert "HTTP 429" in gc.search_failure_detail(results)

    def test_some_queries_rejected_is_reported_with_what_came_back(self):
        """121 'no match' issues: the query that would have found it never ran."""
        hit = [{"title": "Angela – Asgard's Assassin #2", "link": "https://x/1"}]

        def search(q, max_pages=1):
            return hit if "vol" not in q else _failed()

        results = _issue_search(search)
        assert [r["link"] for r in results] == ["https://x/1"]
        assert results.failed is True
        assert 0 < results.failed_queries < results.total_queries
        assert gc.search_failure_detail(results).startswith(
            f"{results.failed_queries} of {results.total_queries} searches")

    def test_all_queries_answered_is_a_plain_answer(self):
        results = _issue_search(lambda q, max_pages=1: gc.SearchResults())
        assert results == [] and results.failed is False
        assert gc.search_failure_detail(results) is None

    def test_a_failure_that_is_not_a_429_says_so(self):
        results = _issue_search(lambda q, max_pages=1: _failed(rate_limited=False))
        assert results.failed is True and results.rate_limited is False
        assert "429" not in gc.search_failure_detail(results)

    def test_variant_searches_count_too(self):
        plain = []

        def search(q, max_pages=1):
            if "annual" in q:
                return _failed()
            plain.append(q)
            return gc.SearchResults()

        results = _issue_search(search, search_variants=["annual"])
        assert results.failed is True
        assert results.total_queries == len(plain) + results.failed_queries

    def test_no_sleep_in_the_workers(self):
        """Pacing is the shared pacer's job; a per-worker sleep spaced nothing."""
        with patch.object(gc.time, "sleep") as sleep:
            _issue_search(lambda q, max_pages=1: gc.SearchResults(), rate_limit=5)
        sleep.assert_not_called()

    def test_a_plain_list_from_an_index_hit_is_not_failed(self):
        assert gc.search_failure_detail([{"title": "x"}]) is None
        assert gc.search_failure_detail([]) is None
        assert gc.search_failure_detail(None) is None
