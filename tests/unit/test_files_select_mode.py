"""File Manager select mode and the selection bar's Move buttons (#715).

Multi-select was Ctrl/Shift-click only and moving was drag-and-drop only, so
neither worked on a phone. static/js/files_selection.js adds a tap-to-select
mode and "To Source" / "To Destination" buttons on the bulk bar. The pure
parts run under node; the wiring is checked from source.
"""

import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SELECTION_JS = ROOT / "static" / "js" / "files_selection.js"
FILES_JS = ROOT / "static" / "js" / "files.js"
MENU_JS = ROOT / "static" / "js" / "files_context_menu.js"
TEMPLATE = ROOT / "templates" / "files.html"
NODE = shutil.which("node")


def _read(path):
    return path.read_text(encoding="utf-8")


# A tiny stand-in for the DOM: enough for the selection helpers, which only
# touch classList, attributes, dataset, parentNode and body.classList.
HARNESS = r"""
class ClassList { constructor() { this.s = new Set(); }
  add(c) { this.s.add(c); } remove(c) { this.s.delete(c); }
  contains(c) { return this.s.has(c); }
  toggle(c, on) { (on === undefined ? !this.s.has(c) : on) ? this.s.add(c) : this.s.delete(c); } }
class Li { constructor(path, parent, withCheck = true) {
    this.classList = new ClassList(); this.attrs = { 'data-fullpath': path };
    this.dataset = { type: 'file' }; this.parentNode = parent; this.withCheck = withCheck; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  setAttribute(k, v) { this.attrs[k] = v; } removeAttribute(k) { delete this.attrs[k]; }
  querySelector(sel) { return sel === '.files-select-check' && this.withCheck ? {} : null; } }
class List { constructor() { this.items = []; } querySelectorAll() { return this.items; } }
globalThis.document = { body: { classList: new ClassList() },
  getElementById() { return null; }, querySelector() { return null; }, querySelectorAll() { return []; } };
globalThis.selectedFiles = new Set();
globalThis.lastClickedFile = null;
globalThis.currentSourcePath = '/downloads/processed';
globalThis.currentDestinationPath = '/data/Marvel/X-Men';
let badge = 0; globalThis.updateSelectionBadge = () => { badge++; };
const ev = (o = {}) => Object.assign({ ctrlKey: false, metaKey: false, shiftKey: false, preventDefault() {} }, o);
"""


def _run(body):
    if NODE is None:
        pytest.skip("node is not installed")
    src = HARNESS + _read(SELECTION_JS) + "\n" + body
    out = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_movable_paths_skip_items_already_there_and_virtual_views():
    got = _run(r"""
      const paths = ['/downloads/processed/a.cbz', '/data/X/b.cbz', '/data/X', '/data/Y'];
      console.log(JSON.stringify({
        x: filesMovablePaths(paths, '/data/X'),
        inside: filesMovablePaths(['/data/Y'], '/data/Y/Sub'),
        recent: filesMovablePaths(paths, 'recent-files'),
        trash: filesMovablePaths(paths, 'trash'),
        none: filesMovablePaths(paths, ''),
      }));
    """)
    # b.cbz is already in /data/X, and /data/X is the target itself.
    assert got["x"] == ["/downloads/processed/a.cbz", "/data/Y"]
    # A folder is never moved into its own subfolder.
    assert got["inside"] == []
    assert got["recent"] == [] and got["trash"] == [] and got["none"] == []


def test_a_plain_tap_toggles_only_in_select_mode():
    got = _run(r"""
      const list = new List(); const li = new Li('/p/a.cbz', list); list.items = [li];
      const off = handleFileSelectClick(ev(), li, '/p/a.cbz');
      setFilesSelectMode(true);
      const on1 = handleFileSelectClick(ev(), li, '/p/a.cbz');
      const sel1 = selectedFiles.has('/p/a.cbz') && li.classList.contains('selected');
      const on2 = handleFileSelectClick(ev(), li, '/p/a.cbz');
      const sel2 = selectedFiles.has('/p/a.cbz') || li.classList.contains('selected');
      console.log(JSON.stringify({ off, on1, sel1, on2, sel2,
        mode: document.body.classList.contains('files-select-mode') }));
    """)
    assert got == {"off": False, "on1": True, "sel1": True, "on2": True, "sel2": False, "mode": True}


def test_ctrl_click_toggles_and_shift_click_selects_a_range():
    got = _run(r"""
      const list = new List();
      const lis = ['a', 'b', 'c', 'd'].map(n => new Li('/p/' + n + '.cbz', list));
      const parent = new Li('/', list, false);  // the Parent row has no checkbox
      list.items = [parent, ...lis];
      handleFileSelectClick(ev({ ctrlKey: true }), lis[0], '/p/a.cbz');
      handleFileSelectClick(ev({ shiftKey: true }), lis[2], '/p/c.cbz', { allowRange: true });
      const range = [...selectedFiles].sort();
      // Shift without allowRange (recent files, trash) is not a range gesture.
      const noRange = handleFileSelectClick(ev({ shiftKey: true }), lis[3], '/p/d.cbz');
      console.log(JSON.stringify({ range, noRange }));
    """)
    assert got["range"] == ["/p/a.cbz", "/p/b.cbz", "/p/c.cbz"]
    assert got["noRange"] is False


def test_leaving_select_mode_clears_the_selection():
    got = _run(r"""
      let cleared = 0; globalThis.clearFileSelection = () => { cleared++; selectedFiles.clear(); };
      setFilesSelectMode(true); selectedFiles.add('/p/a.cbz');
      setFilesSelectMode(false);
      console.log(JSON.stringify({ cleared, size: selectedFiles.size,
        mode: document.body.classList.contains('files-select-mode') }));
    """)
    assert got == {"cleared": 1, "size": 0, "mode": False}


def test_every_selectable_list_uses_the_one_click_helper():
    # The Ctrl-click toggle used to be copied into three handlers (main list,
    # recent files, trash); none of them learned about select mode.
    js = _read(FILES_JS)
    assert js.count("handleFileSelectClick(") == 3
    assert "if (e.ctrlKey || e.metaKey)" not in js


def test_movable_rows_get_a_select_checkbox_and_a_type():
    js = _read(FILES_JS)
    body = js[js.index("function createListItem"):]
    body = body[:body.index("\n}\n")]
    assert "li.dataset.type = type;" in body
    assert "if (isDraggable) leftContainer.prepend(createFileSelectCheck(li, fullPath));" in body


def test_page_wires_the_select_toggle_and_move_buttons():
    html = _read(TEMPLATE)
    assert 'id="filesSelectModeBtn"' in html and 'onclick="toggleFilesSelectMode()"' in html
    assert 'data-clu-keep' in html[html.index('id="filesSelectModeBtn"') - 200:]
    bar = html[html.index('id="filesBulkActionBar"'):]
    bar = bar[:bar.index("{% include")]
    assert "moveSelectionTo('source')" in bar and "moveSelectionTo('destination')" in bar
    # files_selection.js reads globals that files.js declares.
    assert html.index("js/files.js") < html.index("js/files_selection.js")
    assert "updateFilesMoveButtons()" in _read(MENU_JS)


def test_move_reuses_the_drop_paths():
    js = _read(SELECTION_JS)
    body = js[js.index("function moveSelectionTo"):]
    assert "moveSingleItem(paths[0], target)" in body
    assert "moveMultipleItems(paths, target, panel, items)" in body
    assert "fetch(" not in js
