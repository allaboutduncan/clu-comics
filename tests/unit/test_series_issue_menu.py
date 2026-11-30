"""Structural checks for the series page's per-issue "More options" menu.

The menu is rendered twice: server-side in templates/series.html and rebuilt
by refreshCollectionStatus() in static/js/series.js. Both copies must agree.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
COPIES = ("templates/series.html", "static/js/series.js")


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


def test_every_issue_row_dropdown_escapes_the_table_overflow():
    # The issue table sits in .table-responsive (overflow: auto), which clipped
    # an absolutely positioned dropdown on a short list: both the found row's
    # "More options" and the wanted row's "Mark issue" split toggle. A fixed
    # Popper strategy positions the menu against the viewport instead.
    for rel in COPIES:
        src = _read(rel)
        toggles = [
            m.group(0)
            for m in re.finditer(r"<button\b[^>]*>", src, re.S)
            if 'data-bs-toggle="dropdown"' in m.group(0)
        ]
        assert len(toggles) >= 2, rel
        for toggle in toggles:
            assert "data-bs-popper-config='{\"strategy\":\"fixed\"}'" in toggle, (rel, toggle)


def test_menu_offers_fetch_metadata():
    for rel in COPIES:
        src = _read(rel)
        assert "fetchIssueMetadata(this.closest('[data-issue-path]').dataset.issuePath)" in src, rel
        assert "Fetch Metadata" in src, rel


def test_fetch_metadata_uses_the_shared_cascade():
    js = _read("static/js/series.js")
    body = js[js.index("function fetchIssueMetadata"):]
    body = body[:body.index("\n}\n")]
    assert "window._cluMetadata" in body
    assert "CLU.searchMetadata(" in body
    assert "CLU.maybeRenameAfterMetadata(" in body


def test_page_loads_the_shared_metadata_modals_once():
    html = _read("templates/series.html")
    assert "partials/modal_metadata_select.html" in html
    assert "clu-metadata.js" in html
    # The partial owns these ids; an inline copy would duplicate them.
    assert 'id="gcdSeriesModal"' not in html
    assert 'id="comicVineVolumeModal"' not in html


def _fetch_body():
    js = _read("static/js/series.js")
    body = js[js.index("function fetchIssueMetadata"):]
    return body[:body.index("\n}\n")]


def test_fetch_metadata_takes_the_name_from_the_response_path():
    # window._cluMetadata is one global: a fetch on a second issue replaces it
    # before the first answers. Naming the file from the closure renamed issue
    # A from B's name (wrong extension, or a no-op rename that never reloaded).
    body = _fetch_body()
    found = body[body.index("onMetadataFound"):]
    assert "fp.split('/').pop()" in found
    assert "fileName" not in found[:found.index("onBatchComplete")]


def test_fetch_metadata_reloads_even_when_the_rename_fails():
    # The reload rides on the rename's settled callback (fired on success and
    # failure alike), and on its absence when no rename was started. A failed
    # rename reloads late: at 1.5s its error toast was gone before it was read.
    body = _fetch_body()
    assert re.search(r"const renaming = CLU\.maybeRenameAfterMetadata\([^)]*, null, settled\)", body)
    assert "issueMetadataReload.request(ok ? 1500 : ISSUE_RENAME_FAILED_RELOAD_MS)" in body
    assert "if (!renaming) issueMetadataReload.request(1500);" in body
    js = _read("static/js/series.js")
    delay = int(re.search(r"const ISSUE_RENAME_FAILED_RELOAD_MS = (\d+);", js).group(1))
    assert delay >= 5000


def test_fetch_metadata_never_reloads_the_page_directly():
    # A bare reload aborted a second issue's search (tagged, never renamed)
    # and closed its selection modal. Every reload goes through the gate.
    body = _fetch_body()
    assert "location.reload" not in body
    assert body.index("issueMetadataReload.install()") < body.index("CLU.searchMetadata(")


def test_fetch_metadata_skips_files_without_comicinfo_support():
    # ComicInfo readers and writers refuse anything but a zip archive, so a
    # .cbr would spend the provider calls and then fail.
    body = _fetch_body()
    assert r"/\.(cbz|zip)$/i.test(fileName)" in body
    assert body.index("test(fileName)") < body.index("CLU.searchMetadata(")


def test_provider_selection_modals_report_to_the_page_contract():
    # The GCD, GCD API and manga selection modals finish a cascade
    # CLU.searchMetadata started; without the contract the series page never
    # reloaded or renamed. window.refreshCurrentPage is defined nowhere.
    js = _read("static/js/files.js")
    assert "refreshCurrentPage" not in js
    for fn in ("function selectGCDSeries(", "function selectMangaSeries("):
        assert "notifyMetadataContract(filePath, data)" in _files_fn(js, fn), fn
    assert js.count("notifyMetadataContract(filePath, result)") == 2


def _files_fn(js, signature):
    body = js[js.index(signature):]
    return body[:body.index("\n}\n")]


def test_gcd_only_search_does_not_inherit_another_files_contract():
    # "Search GCD Database Only" is not part of the cascade, but its selection
    # modal reports to window._cluMetadata. Left alone, the contract of the
    # last cloud search ran for this file: a rename prompt from another name.
    body = _files_fn(_read("static/js/files.js"), "function searchGCDMetadata(")
    assert "window._cluMetadata = {};" in body
    assert body.index("window._cluMetadata = {};") < body.index("fetch('/search-gcd-metadata'")


def test_a_skipped_gcd_selection_is_not_reported_as_a_write():
    # The server answers success + skipped for a file that already has trusted
    # Notes. Nothing was written, so no "added" toast, reload or rename.
    body = _files_fn(_read("static/js/files.js"), "function selectGCDSeries(")
    skipped = body.index("if (data.success && data.skipped)")
    written = body.index("} else if (data.success) {")
    assert skipped < written < body.index("notifyMetadataContract(filePath, data)")
    assert "notifyMetadataContract" not in body[skipped:written]


NODE = shutil.which("node")

RENAME_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');
const cases = {
  ok: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ success: true }) }),
  refused: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ success: false, error: 'x' }) }),
  http: () => Promise.resolve({ ok: false, json: () => Promise.resolve({ error: 'exists' }) }),
  network: () => Promise.reject(new Error('offline')),
};
(async () => {
  const out = {};
  for (const [name, fetchImpl] of Object.entries(cases)) {
    const win = { CLU: { showToast: () => {} } };
    const ctx = { window: win, fetch: fetchImpl, console: { error: () => {}, log: () => {}, warn: () => {} } };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    out[name] = await new Promise((resolve) => {
      let renamed = false;
      win.CLU.renameAfterMetadata('/lib/a.cbz', 'a.cbz', 'b.cbz',
        () => { renamed = true; }, (ok) => resolve({ ok, renamed }));
      setTimeout(() => resolve(null), 1000);
    });
  }
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_rename_after_metadata_settles_on_every_path(tmp_path):
    harness = tmp_path / "harness.js"
    harness.write_text(RENAME_HARNESS, encoding="utf-8")
    done = subprocess.run([NODE, str(harness), str(ROOT / "static/js/clu-metadata.js")],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out == {
        "ok": {"ok": True, "renamed": True},
        "refused": {"ok": False, "renamed": False},
        "http": {"ok": False, "renamed": False},
        "network": {"ok": False, "renamed": False},
    }


CALLBACK_THROWS_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');
process.on('unhandledRejection', () => {});
(async () => {
  const out = {};
  for (const thrower of ['onRenamed', 'onSettled']) {
    const toasts = [];
    const win = { CLU: { showToast: (title) => toasts.push(title) } };
    const ctx = {
      window: win,
      fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ success: true }) }),
      console: { error: () => {}, log: () => {}, warn: () => {} },
    };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const calls = [];
    win.CLU.renameAfterMetadata('/lib/a.cbz', 'a.cbz', 'b.cbz',
      () => { if (thrower === 'onRenamed') throw new Error('page callback broke'); },
      (ok) => { calls.push(ok); if (thrower === 'onSettled') throw new Error('page callback broke'); });
    await new Promise((resolve) => setTimeout(resolve, 100));
    out[thrower] = { calls, toasts };
  }
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_a_throwing_page_callback_does_not_turn_a_rename_into_a_failure(tmp_path):
    # The callbacks used to run inside the .then the .catch guards, so a throw
    # from the page (the file already renamed on disk) showed "Rename Error"
    # and settled with false, a second time when onSettled itself threw.
    harness = tmp_path / "harness.js"
    harness.write_text(CALLBACK_THROWS_HARNESS, encoding="utf-8")
    done = subprocess.run([NODE, str(harness), str(ROOT / "static/js/clu-metadata.js")],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    expected = {"calls": [True], "toasts": ["File Renamed"]}
    assert json.loads(done.stdout) == {"onRenamed": expected, "onSettled": expected}


RELOAD_GATE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');
const start = src.indexOf('const issueMetadataReload = {');
const end = src.indexOf('\n};\n', start) + 4;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function page() {
  const state = { reloads: 0, modalOpen: false, pending: [], listeners: {} };
  const win = {
    location: { reload: () => { state.reloads += 1; } },
    fetch: () => new Promise((resolve) => state.pending.push(resolve)),
  };
  const doc = {
    querySelector: (sel) => (sel === '.modal.show' && state.modalOpen ? {} : null),
    addEventListener: (name, fn) => { state.listeners[name] = fn; },
  };
  const ctx = { window: win, document: doc, setTimeout, clearTimeout, Math, String };
  vm.createContext(ctx);
  vm.runInContext(src.slice(start, end) + '\nthis.gate = issueMetadataReload;', ctx);
  ctx.gate.install();
  state.gate = ctx.gate;
  state.post = () => win.fetch('/api/search-metadata', { method: 'POST' });
  state.get = () => win.fetch('/api/series/1/check-collection');
  state.answer = () => state.pending.shift()({});
  state.closeModal = () => { state.modalOpen = false; state.listeners['hidden.bs.modal'](); };
  return state;
}

(async () => {
  const out = {};

  // Issue B is still searching when issue A asks for its reload.
  let p = page();
  p.post();
  p.gate.request(20);
  await sleep(60);
  out.heldWhileSearching = p.reloads;
  p.answer();
  await sleep(60);
  out.afterSearchAnswered = p.reloads;

  // A selection modal is open.
  p = page();
  p.modalOpen = true;
  p.gate.request(20);
  await sleep(60);
  out.heldWhileModalOpen = p.reloads;
  p.closeModal();
  await sleep(60);
  out.afterModalClosed = p.reloads;

  // A request that starts during the delay (the rename after a search).
  p = page();
  p.gate.request(40);
  await sleep(10);
  p.post();
  await sleep(80);
  out.heldByLateRequest = p.reloads;
  p.answer();
  await sleep(80);
  out.afterLateRequest = p.reloads;

  // A GET (a poll, a listing) does not hold the reload back.
  p = page();
  p.get();
  p.gate.request(20);
  await sleep(60);
  out.getDoesNotHold = p.reloads;

  // Nothing asked for a reload: an idle page never reloads.
  p = page();
  p.post();
  p.answer();
  await sleep(60);
  out.unrequested = p.reloads;

  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_reload_waits_for_other_fetches_and_open_modals(tmp_path):
    # Fetching a second issue while the first was searching: the first one's
    # reload aborted the second's request and closed its selection modal.
    harness = tmp_path / "harness.js"
    harness.write_text(RELOAD_GATE_HARNESS, encoding="utf-8")
    done = subprocess.run([NODE, str(harness), str(ROOT / "static/js/series.js")],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "heldWhileSearching": 0, "afterSearchAnswered": 1,
        "heldWhileModalOpen": 0, "afterModalClosed": 1,
        "heldByLateRequest": 0, "afterLateRequest": 1,
        "getDoesNotHold": 1,
        "unrequested": 0,
    }
