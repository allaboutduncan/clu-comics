"""The Library Health page's selection runs, executed under node.

The functions are cut out of problem_files.js and run against stubs, because
what broke was an order of events: a run that ended before the first status
answer left deleted rows in the table.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "static" / "js" / "problem_files.js"

HARNESS = """
var bulkRunning = null, bulkRunPoll = null;
var log = { refreshed: 0, asked: null, posts: [], polls: 0 };
var CLU = {
    formatCount: String,
    formatFileSize: function (n) { return n + 'B'; },
    showError: function () {},
    startPoll: function () { log.polls++; return setInterval(function () {}, 1e6); },
    confirm: function (ask) { log.asked = ask; return Promise.resolve(true); }
};
function refresh() { log.refreshed++; }
function loadHealth() {}
function clearSelection() {}
function updateBulkBar() {}
function renderBulkRun() {}
function postJson(url) {
    log.posts.push(url);
    if (/delete-check$/.test(url)) {
        return Promise.resolve({ ok: !!OUTLOOK, data: OUTLOOK || {} });
    }
    return Promise.resolve({ ok: true, data: { success: true, started: true, total: 2 } });
}
function fetch() {
    return Promise.resolve({ json: function () {
        return { success: true, running: null, result: { ok: 2, total: 2 } };
    } });
}
"""


def _between(src, start, end):
    return src[src.index(start):src.index(end)]


def _run(act, outlook=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    src = SRC.read_text(encoding="utf-8")
    code = "\n".join([
        f"var OUTLOOK = {json.dumps(outlook)};", HARNESS,
        _between(src, "function plural(", "function bulkWrite("),
        _between(src, "function trashOutlook(", "function runBulk("),
        _between(src, "function stopBulkPoll(", "function bindSelection("),
        f"bulkStart({json.dumps(act)}, [{{path: '/a', source: 's'}}, {{path: '/b', source: 's'}}])"
        ".then(function () { log.polling = !!bulkRunPoll; console.log(JSON.stringify(log)); });",
    ])
    done = subprocess.run([node, "-"], input=code, capture_output=True, text=True,
                          encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _outlook(**kw):
    return {"success": True, "enabled": True, "size": 5, "max_size": 10,
            "permanent": False, **kw}


def test_a_run_over_before_the_first_status_still_refreshes_the_list():
    log = _run("retry")
    assert log["refreshed"] == 1
    assert log["polling"] is False  # nothing left running, nothing left polling


def test_delete_promises_the_trash_only_when_it_has_room():
    ask = _run("delete", _outlook())["asked"]
    assert "moved to the trash" in ask["message"]
    assert "permanently" not in ask["detail"]


def test_delete_says_when_the_trash_has_no_room():
    ask = _run("delete", _outlook(size=50, permanent=True))["asked"]
    assert "does not have room" in ask["message"] and "50B" in ask["message"]
    assert "up to 10B" in ask["detail"] and "permanently deleted" in ask["detail"]


def test_delete_says_when_the_trash_is_off():
    ask = _run("delete", _outlook(enabled=False, permanent=True))["asked"]
    assert "permanently deleted" in ask["message"]
    assert "moved to the trash" not in ask["message"]


def test_delete_still_warns_when_the_check_fails():
    assert "permanently deleted" in _run("delete", None)["asked"]["detail"]
