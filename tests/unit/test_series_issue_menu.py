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
    # failure alike), and on its absence when no rename was started.
    body = _fetch_body()
    assert re.search(r"const renaming = CLU\.maybeRenameAfterMetadata\([^)]*, null, reload\)", body)
    assert "if (!renaming) reload();" in body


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
        body = js[js.index(fn):]
        body = body[:body.index("\n}\n")]
        assert "notifyMetadataContract(filePath, data)" in body, fn
    assert js.count("notifyMetadataContract(filePath, result)") == 2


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
