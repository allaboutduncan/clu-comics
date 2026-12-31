"""The GetComics sweep over several nights, when a queued range pack never lands.

A pack is found for every issue in its range (#558), but only the issue that
queued it is stamped, so a dead one was queued again each night for the next
issue. The pack is held instead, and single issues can still be found.

app.py cannot be imported in tests (it starts the scheduler), so the sweep's
own function is compiled out of it and run with GetComics mocked.
"""
import ast
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import models.getcomics as gc
from core.database import get_db_connection
from core.download_utils import issue_number_to_int, issue_release_date

APP_PATH = Path(__file__).resolve().parents[2] / "app.py"
PACK = {"title": "Supergirl #1 – 80 (1996-2003)", "link": "https://x.invalid/pack"}
OTHER = {"title": "Supergirl #1 – 80 + Annuals (1996-2003)", "link": "https://x.invalid/other"}


@pytest.fixture
def sweep(db_connection, tmp_path):
    """``run(results, links=..., **kwargs)``: one night. Returns the queued tasks."""
    tree = ast.parse(APP_PATH.read_text(encoding="utf-8"))
    (func,) = [n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name == "scheduled_getcomics_download"]
    app_state = MagicMock()
    namespace = {
        "app": SimpleNamespace(config={}), "app_logger": MagicMock(),
        "app_state": app_state, "os": os, "time": time, "uuid": uuid,
        "datetime": datetime, "MAX_DOWNLOADS_PER_SWEEP": 150,
        "get_list": lambda key: [], "get_setting": lambda key: "pixeldrain",
        "is_download_packs_enabled": lambda: True,
        "match_issues_to_collection": lambda *a: {},
        "is_collected_series": lambda *a: False,
        "issue_number_to_int": issue_number_to_int,
        "issue_release_date": issue_release_date,
    }
    exec(compile(ast.Module([func], []), str(APP_PATH), "exec"), namespace)

    series = {"id": 4, "name": "Supergirl", "mapped_path": str(tmp_path),
              "monitored": 1, "volume": None, "volume_year": 1996}
    issues = [{"number": n, "store_date": "1998-01-01"} for n in ("2", "3", "4")]
    outcomes = []

    def run(results, links=None, **kwargs):
        queue = Queue()
        links = links or {}
        recorder = MagicMock()
        recorder.item.side_effect = lambda s, n, outcome, **k: outcomes.append((n, outcome))
        with patch("core.database.get_all_mapped_series", return_value=[series]), \
                patch("core.database.get_issues_for_series", return_value=issues), \
                patch("core.download_runs.start_run", return_value=recorder), \
                patch("models.download_sources.split_around_getcomics", return_value=([], [])), \
                patch("api.download_queue", queue), patch("api.download_progress", {}), \
                patch.object(gc, "repair_series_tags"), \
                patch.object(gc, "get_series_alias_list", return_value=[]), \
                patch.object(gc, "search_getcomics_for_issue",
                             side_effect=lambda **kw: gc.SearchResults(results(kw["issue_num"]))), \
                patch.object(gc, "get_download_parts", side_effect=lambda link, **kw: [
                    {"label": None, "links": {"pixeldrain": links.get(link, link + "/file")}}]):
            answer = namespace["scheduled_getcomics_download"](**kwargs)
        assert "error" not in answer, answer
        return [queue.get()["page_url"] for _ in range(queue.qsize())]

    run.outcomes = outcomes
    return run


def _pack_only(issue):
    return [PACK]


def _expire(table):
    conn = get_db_connection()
    conn.execute(f"UPDATE {table} SET last_queued_at = datetime('now', '-8 days')")
    conn.commit()
    conn.close()


def test_a_pack_that_never_lands_is_queued_once_a_cooldown(sweep):
    nights = [sweep(_pack_only) for _ in range(4)]
    assert nights == [[PACK["link"]], [], [], []]
    assert ("3", "pack_held") in sweep.outcomes

    _expire("pack_queue_log")
    _expire("wanted_queue_log")
    assert sweep(_pack_only) == [PACK["link"]]


def test_a_single_issue_is_still_taken_while_the_pack_is_held(sweep):
    single = {"title": "Supergirl #3 (1998)", "link": "https://x.invalid/3"}
    sweep(_pack_only)
    assert sweep(lambda n: [PACK, single] if n == "3" else [PACK]) == [single["link"]]


def test_check_for_missing_issues_ignores_the_hold(sweep):
    sweep(_pack_only)
    assert sweep(_pack_only, only_series_id=4) == [PACK["link"]]


def test_a_dead_best_pack_gives_way_to_the_next(sweep):
    queued = sweep(lambda n: [PACK, OTHER], links={PACK["link"]: None})
    assert queued == [OTHER["link"]]
