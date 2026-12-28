"""The GetComics sweep's release gate (#910).

The sweep skipped every issue with no ``store_date`` as "unreleased". The Pull
List, the Wanted page and the series page all count such an issue as missing,
and ComicVine and Metron often have no store date for older books, so most
back-catalogue gaps were shown as missing and never searched for.

``core.download_utils.issue_release_date`` is the one rule: the store date,
else the cover date. The sweep and its dry-run simulation both use it; app.py
cannot be imported in tests, so that half is asserted against the AST.
"""

import ast
import os

import pytest

from core import download_runs
from core.download_utils import issue_release_date

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestIssueReleaseDate:
    def test_store_date_wins(self):
        issue = {"store_date": "2024-05-01", "cover_date": "2024-07-01"}
        assert issue_release_date(issue) == "2024-05-01"

    def test_falls_back_to_cover_date(self):
        # Secret Wars II Omnibus: cover date, no store date.
        assert issue_release_date(
            {"store_date": None, "cover_date": "2009-06-10"}
        ) == "2009-06-10"

    def test_empty_store_date_falls_back(self):
        assert issue_release_date(
            {"store_date": "", "cover_date": "2009-06-10"}
        ) == "2009-06-10"

    def test_missing_keys(self):
        assert issue_release_date({"cover_date": "1986-03-01"}) == "1986-03-01"
        assert issue_release_date({}) is None

    def test_neither_date_is_none(self):
        assert issue_release_date({"store_date": None, "cover_date": ""}) is None

    def test_time_part_is_dropped(self):
        # "2026-12-27 00:00:00" sorts after "2026-12-27", so an issue out
        # today would read as unreleased.
        assert issue_release_date(
            {"store_date": "2026-12-27 00:00:00"}
        ) == "2026-12-27"
        assert issue_release_date(
            {"cover_date": "2009-06-10T00:00:00"}
        ) == "2009-06-10"

    def test_unreadable_store_date_falls_back(self):
        assert issue_release_date(
            {"store_date": "TBD", "cover_date": "2009-06-10"}
        ) == "2009-06-10"

    def test_unreadable_dates_are_none(self):
        assert issue_release_date({"store_date": "TBD", "cover_date": "soon"}) is None

    def test_result_compares_with_an_iso_today(self):
        today = "2026-12-27"
        assert issue_release_date({"cover_date": "2009-06-10"}) <= today
        assert issue_release_date({"cover_date": "2027-02-01"}) > today

    def test_year_is_readable(self):
        assert int(issue_release_date({"cover_date": "2009-06-10"})[:4]) == 2009


def _function(path, name):
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    pytest.fail(f"{name} not found in {path}")


def _calls(node, name):
    return [
        c for c in ast.walk(node)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Name)
        and c.func.id == name
    ]


def _reads_name(node, name):
    return any(
        isinstance(n, ast.Name) and n.id == name for n in ast.walk(node)
    )


SWEEP = (os.path.join(PROJECT_ROOT, "app.py"), "scheduled_getcomics_download")
SIMULATION = (
    os.path.join(PROJECT_ROOT, "routes", "downloads.py"),
    "_run_wanted_simulation",
)


@pytest.mark.parametrize("path,name", [SWEEP, SIMULATION], ids=["sweep", "simulation"])
class TestBothPathsUseTheSharedRule:
    def test_calls_issue_release_date(self, path, name):
        assert _calls(_function(path, name), "issue_release_date")

    def test_no_gate_on_store_date_alone(self, path, name):
        # The old gate was ``if not store_date or store_date > today``.
        func = _function(path, name)
        gates = [
            stmt for stmt in ast.walk(func)
            if isinstance(stmt, ast.If) and _reads_name(stmt.test, "store_date")
        ]
        assert not gates

    def test_year_is_not_read_from_store_date(self, path, name):
        func = _function(path, name)
        assert not [
            sub for sub in ast.walk(func)
            if isinstance(sub, ast.Subscript) and _reads_name(sub.value, "store_date")
        ]


class TestSweepCountsUndatedSeparately:
    def test_no_date_has_its_own_counter(self):
        assert download_runs.COUNT_NO_DATE == "skipped_no_date"
        assert download_runs.COUNT_NO_DATE != download_runs.COUNT_UNRELEASED

    def test_sweep_counts_both(self):
        func = _function(*SWEEP)
        counted = {
            arg.attr
            for call in ast.walk(func)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "count"
            for arg in call.args
            if isinstance(arg, ast.Attribute)
        }
        assert {"COUNT_UNRELEASED", "COUNT_NO_DATE"} <= counted

    def test_status_page_labels_the_counter(self):
        with open(
            os.path.join(PROJECT_ROOT, "templates", "status.html"), encoding="utf-8"
        ) as fh:
            assert "skipped_no_date:" in fh.read()
