"""The GetComics sweep's skip for issues a queued range pack covers.

Once a pack is queued, the other wanted issues it holds are skipped for the
rest of the run (``downloaded_ranges``). Three things keep that skip honest:

* a title/range is not proof of filing or even a successful download: a
  skipped issue may need a single from the next sweep, so it is not stamped;
* ranges are kept per series id, not per name: "Supergirl" Vol. 4 and Vol. 7
  are both called "Supergirl", and Vol. 4's pack must not hide a Vol. 7 issue;
* a reading-list item has no series id, so it is keyed by its name and the
  year its volume began (``range_volume_year``, tested in
  tests/integration/test_reading_list_wanted.py). Two entries called
  "Supergirl" can be different volumes, so a wrong-volume skip would
  hide a genuine missing issue. An item
  without that year neither reads nor records a range. A second entry that
  resolves to the same file in the same run is caught by
  ``queued_download_urls`` instead.

The simulation's mirror of this is in tests/routes/test_downloads_simulation.py.

app.py cannot be imported in tests (importing it starts the scheduler and
spawns monitor.py), so this is asserted against the parsed AST.
"""

import ast
import os

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
APP_PATH = os.path.join(PROJECT_ROOT, "app.py")

FUNC = "scheduled_getcomics_download"


@pytest.fixture(scope="module")
def func_node():
    with open(APP_PATH, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == FUNC:
            return node
    pytest.fail(f"{FUNC} not found in app.py")


def _range_calls(func_node):
    """Every ``downloaded_ranges.<method>(...)`` call, as (method, key)."""
    return [
        (node.func.attr, ast.unparse(node.args[0]))
        for node in ast.walk(func_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "downloaded_ranges"
        and node.args
    ]


def test_a_range_skip_is_only_for_this_sweep(func_node):
    skips = [node for node in ast.walk(func_node) if isinstance(node, ast.If)
             and ast.unparse(node.test) == "skip_for_range"]
    assert len(skips) == 1
    assert not any(isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_mark_queued"
                   for stmt in skips[0].body for n in ast.walk(stmt))


def test_a_suppressed_duplicate_does_not_consume_the_download_cap(func_node):
    duplicates = [node for node in ast.walk(func_node) if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "claimed_by"]
    assert len(duplicates) == 1
    assert not any(isinstance(n, ast.Name) and n.id == "download_count"
                   and isinstance(n.ctx, ast.Store)
                   for stmt in duplicates[0].body for n in ast.walk(stmt))


def test_ranges_are_kept_per_series_id(func_node):
    calls = _range_calls(func_node)
    methods = {method for method, _ in calls}
    assert {"get", "setdefault"} <= methods, "ranges are no longer read and recorded"
    keys = {key for _, key in calls}
    assert len(keys) == 1, f"ranges are recorded and read under different keys: {keys}"
    (key,) = keys
    assignments = [
        stmt.value for stmt in ast.walk(func_node)
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == key for t in stmt.targets)
    ]
    assert len(assignments) == 1, f"{key} is assigned {len(assignments)} times"
    (value,) = assignments
    # item.get('series_id') or (<reading-list key> if <volume year> else None)
    assert isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or), (
        f"ranges are keyed by {ast.unparse(value)}"
    )
    first, *rest = value.values
    assert ast.unparse(first) == "item.get('series_id')", (
        f"a mapped series is keyed by {ast.unparse(first)}, not its series id"
    )
    assert len(rest) == 1 and isinstance(rest[0], ast.IfExp), (
        f"the fallback {[ast.unparse(r) for r in rest]} is not conditional: "
        "a fallback to the name lets two series with the same name share ranges"
    )
    fallback = rest[0]
    assert "range_volume_year" in ast.unparse(fallback.test), (
        "a reading-list item gets a range key without a volume year"
    )
    assert isinstance(fallback.orelse, ast.Constant) and fallback.orelse.value is None
    parts = [ast.unparse(e) for e in getattr(fallback.body, "elts", [])]
    assert "series_name" in parts and any("range_volume_year" in p for p in parts), (
        f"a reading-list item is keyed by {ast.unparse(fallback.body)}, not "
        "its name and volume year"
    )


def _guarded_by(node, key, parents):
    """True if ``node`` only runs when ``key`` is truthy (an ``if key`` or
    ``... if key else ...`` above it, with ``node`` on the true side)."""
    child = node
    while child in parents:
        parent = parents[child]
        if (isinstance(parent, (ast.If, ast.IfExp))
                and ast.unparse(parent.test) == key):
            body = parent.body if isinstance(parent.body, list) else [parent.body]
            if any(child is b for b in body):
                return True
        child = parent
    return False


def test_an_item_without_a_range_key_keeps_no_ranges(func_node):
    parents = {
        child: parent
        for parent in ast.walk(func_node)
        for child in ast.iter_child_nodes(parent)
    }
    calls = [
        node for node in ast.walk(func_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "downloaded_ranges"
        and node.args
    ]
    assert calls, "ranges are no longer read and recorded"
    unguarded = [
        ast.unparse(call) for call in calls
        if not _guarded_by(call, ast.unparse(call.args[0]), parents)
    ]
    assert not unguarded, (
        "an item without a range key (a reading-list entry with no volume "
        f"year) reads or records ranges: {unguarded}"
    )


# ---------------------------------------------------------------------------
# The hold on a queued pack (pack_queue_log)
# ---------------------------------------------------------------------------


def _calls(node, name):
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)
            and getattr(n.func, "id", None) == name]


def test_only_a_pack_that_was_queued_is_held(func_node):
    """Marked beside the queue put, and only for a pack: a single issue has its
    own stamp."""
    (mark,) = _calls(func_node, "mark_pack_queued")
    guards = [n for n in ast.walk(func_node) if isinstance(n, ast.If)
              and any(mark is c for s in n.body for c in ast.walk(s))]
    assert "is_pack_download(part, tier)" in [ast.unparse(g.test) for g in guards]
    loops = [n for n in ast.walk(func_node) if isinstance(n, ast.For)
             and ast.unparse(n.iter) == "downloads"
             and any(mark is c for c in ast.walk(n))]
    assert any("download_queue.put(" in ast.unparse(loop) for loop in loops)


def test_a_scoped_run_ignores_the_hold(func_node):
    (assign,) = [n for n in ast.walk(func_node) if isinstance(n, ast.Assign)
                 and ast.unparse(n.targets[0]) == "held_packs"]
    assert ast.unparse(assign.value) == (
        "get_recently_queued_packs(QUEUE_COOLDOWN_DAYS) "
        "if only_series_id is None else set()")


def test_a_held_pack_gives_way_to_the_next_fallback_and_is_not_queued(func_node):
    breaks = [n for n in ast.walk(func_node) if isinstance(n, ast.If)
              and any(isinstance(s, ast.Break) for s in n.body)
              and "pack_held" in ast.unparse(n.test)]
    assert [ast.unparse(n.test) for n in breaks] == [
        "downloads and (not pack_skipped) and (not pack_held)"]
    (gate,) = [n for n in ast.walk(func_node) if isinstance(n, ast.If)
               and ast.unparse(n.test) == "pack_held"]
    assert not any("download_queue.put(" in ast.unparse(s) for s in gate.body)
