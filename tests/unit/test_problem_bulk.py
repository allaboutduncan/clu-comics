"""core.problem_bulk: the background run of a Library Health selection."""

from unittest.mock import patch

import pytest

from core import problem_bulk
from core.problem_bulk import FAILED, OK, UNCHANGED


@pytest.fixture(autouse=True)
def clean_state():
    problem_bulk.reset()
    yield
    problem_bulk.reset()


PAIRS = [("/data/a.cbz", "thumbnail"), ("/data/b.cbz", "integrity"), ("/data/c.cbz", "thumbnail")]


class TestRun:
    def test_sorts_rows_into_ok_unchanged_and_failed(self):
        outcomes = {"/data/a.cbz": (OK, None), "/data/b.cbz": (UNCHANGED, "Still failing"),
                    "/data/c.cbz": (FAILED, "File not found")}
        result = problem_bulk.run("retry", PAIRS, lambda p, s: outcomes[p])
        assert (result["total"], result["done"], result["ok"]) == (3, 3, 1)
        assert result["unchanged"] == [
            {"path": "/data/b.cbz", "source": "integrity", "reason": "Still failing"}]
        assert result["failed"] == [
            {"path": "/data/c.cbz", "source": "thumbnail", "reason": "File not found"}]
        assert result["stopped"] is False and result["finished_at"]

    def test_one_row_raising_does_not_end_the_run(self):
        def step(path, source):
            if path == "/data/a.cbz":
                raise OSError("mount went away")
            return OK, None

        result = problem_bulk.run("delete", PAIRS, step)
        assert result["ok"] == 2
        assert "mount went away" in result["failed"][0]["reason"]

    def test_stop_ends_it_after_the_current_row(self):
        seen = []

        def step(path, source):
            seen.append(path)
            problem_bulk.request_stop()
            return OK, None

        assert problem_bulk.claim("retry", len(PAIRS))
        result = problem_bulk.run("retry", PAIRS, step)
        assert seen == ["/data/a.cbz"]
        assert result["stopped"] is True and result["done"] == 1

    def test_the_slot_is_free_and_the_report_kept_afterwards(self):
        assert problem_bulk.claim("retry", 1)
        assert problem_bulk.claim("delete", 1) is False
        problem_bulk.run("retry", PAIRS[:1], lambda p, s: (OK, None))
        status = problem_bulk.status()
        assert status["running"] is None
        assert status["result"]["ok"] == 1
        assert problem_bulk.claim("delete", 1)

    def test_progress_is_readable_while_it_runs(self):
        seen = []

        def step(path, source):
            seen.append(problem_bulk.status()["running"]["current"])
            return OK, None

        assert problem_bulk.claim("retry", len(PAIRS))
        problem_bulk.run("retry", PAIRS, step)
        assert seen == [0, 1, 2]

    def test_a_finished_run_cannot_release_the_next_ones_slot(self):
        # run() frees the slot itself, so another run may hold it by the time
        # the first one's thread gets to its own release.
        first = problem_bulk.claim("retry", 1)
        problem_bulk.run("retry", PAIRS[:1], lambda p, s: (OK, None))
        second = problem_bulk.claim("delete", 2)
        assert first and second and first != second

        problem_bulk.release(first)
        assert problem_bulk.status()["running"]["action"] == "delete"
        assert problem_bulk.request_stop() is True
        assert problem_bulk.claim("retry", 1) is False

        problem_bulk.release(second)
        assert problem_bulk.status()["running"] is None

    def test_stop_with_nothing_running(self):
        assert problem_bulk.request_stop() is False


class TestRetryStep:
    @patch("core.problem_files.retry_problem", return_value=(True, "Thumbnail rebuilt"))
    @patch("core.problem_files.get_problem")
    def test_fixed_is_the_rows_own_state(self, get_problem, _retry):
        # Listed before the retry, gone after it: fixed.
        get_problem.side_effect = [{"path": "x"}, None]
        assert problem_bulk.retry_step("/data/a.cbz", "thumbnail") == (OK, None)

    @patch("core.problem_files.retry_problem", return_value=(True, "Thumbnail rebuilt"))
    @patch("core.problem_files.get_problem", return_value={"path": "x"})
    def test_a_row_that_is_still_listed_is_not_fixed(self, _get, _retry):
        # The return value alone is never the answer.
        assert problem_bulk.retry_step("/data/a.cbz", "thumbnail")[0] == UNCHANGED

    @patch("core.problem_files.retry_problem")
    @patch("core.problem_files.get_problem", return_value=None)
    def test_a_row_that_is_not_listed_is_not_touched(self, _get, retry):
        assert problem_bulk.retry_step("/data/a.cbz", "thumbnail") == (FAILED, "No longer listed")
        retry.assert_not_called()


class TestSeriesJsonStep:
    @patch("core.series_json_check.refresh_one")
    @patch("core.problem_files.get_problem", return_value=None)
    def test_only_a_listed_series_json_row_is_refreshed(self, _get, refresh_one):
        step = problem_bulk.series_json_step()
        assert step("/data/x/series.json", "series-json")[0] == FAILED
        assert step("/data/a.cbz", "thumbnail")[0] == FAILED
        refresh_one.assert_not_called()

    @patch("core.series_json_check.refresh_one", return_value="description is blank")
    @patch("core.problem_files.get_problem", return_value={"path": "x"})
    def test_the_rechecks_reason_is_reported(self, _get, refresh_one):
        step = problem_bulk.series_json_step("metron")
        assert step("/data/x/series.json", "series-json") == (UNCHANGED, "description is blank")
        refresh_one.assert_called_once_with("/data/x/series.json", provider="metron")
