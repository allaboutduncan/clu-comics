// ===========================
// File Manager selection: tap-select mode and the selection bar's Move buttons
// ===========================
//
// Multi-select used to be Ctrl/Shift-click only and moving was drag-and-drop
// only, neither of which works on a phone (#715). Select mode makes a plain tap
// toggle a row, shows a checkbox on every folder and file row (folders keep
// navigating on a row tap, so you can still browse while selecting), and the
// bulk bar's "To Source" / "To Destination" buttons move the selection into
// whatever folder the other panel is showing, through the same moveSingleItem /
// moveMultipleItems calls a drop uses.
//
// Loaded after files.js and files_context_menu.js; shares their globals
// (selectedFiles, lastClickedFile, currentSourcePath, currentDestinationPath).

let filesSelectMode = false;

const FILES_SELECT_HINT = "Drag to move • Right-click for options";

// Views that list something other than a real folder: nothing can be moved
// into them, and trash items are restored, never moved.
const FILES_VIRTUAL_PATHS = ['recent-files', 'trash'];

function filesParentDir(path) {
  return path.substring(0, path.lastIndexOf('/'));
}

// The selected paths that a move into targetPath would actually change:
// not already in it, not the target itself, and not a folder that contains it.
function filesMovablePaths(paths, targetPath) {
  if (!targetPath || FILES_VIRTUAL_PATHS.includes(targetPath)) return [];
  return paths.filter(p =>
    p !== targetPath &&
    filesParentDir(p) !== targetPath &&
    !targetPath.startsWith(p + '/'));
}

function filesPanelPath(panel) {
  return panel === 'source' ? currentSourcePath : currentDestinationPath;
}

function setFileItemSelected(li, path, on, hint) {
  if (on) {
    selectedFiles.add(path);
    li.classList.add("selected");
    li.setAttribute("data-selection-hint", hint || FILES_SELECT_HINT);
  } else {
    selectedFiles.delete(path);
    li.classList.remove("selected");
    li.removeAttribute("data-selection-hint");
  }
}

function toggleFileItemSelected(li, path, hint) {
  setFileItemSelected(li, path, !selectedFiles.has(path), hint);
  lastClickedFile = li;
  if (typeof updateSelectionBadge === 'function') updateSelectionBadge();
}

// The one click handler for a selectable row's toggle gestures: Ctrl/Cmd-click,
// Shift-click (range, where the list supports it) and a tap in select mode.
// Returns true when it handled the click, so the caller does nothing else.
function handleFileSelectClick(e, li, path, opts) {
  opts = opts || {};
  if (e.shiftKey && opts.allowRange) {
    const fileItems = Array.from(li.parentNode.querySelectorAll("li.list-group-item"))
      .filter(item => item.getAttribute("data-fullpath") && item.querySelector(".files-select-check"));
    let start = fileItems.indexOf(lastClickedFile || li);
    let end = fileItems.indexOf(li);
    if (start === -1) start = 0;
    if (end === -1) end = 0;
    const [lo, hi] = start < end ? [start, end] : [end, start];
    for (let i = lo; i <= hi; i++) {
      setFileItemSelected(fileItems[i], fileItems[i].getAttribute("data-fullpath"), true, opts.hint);
    }
    if (typeof updateSelectionBadge === 'function') updateSelectionBadge();
    return true;
  }
  if (e.ctrlKey || e.metaKey || filesSelectMode) {
    e.preventDefault();
    toggleFileItemSelected(li, path, opts.hint);
    return true;
  }
  return false;
}

// The checkbox drawn at the start of every movable row. It is visible only in
// select mode, and its checked look follows li.selected in CSS, so the many
// places that add or remove "selected" never have to keep it in sync.
function createFileSelectCheck(li, path) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "files-select-check btn btn-link p-0 me-2";
  btn.setAttribute("aria-label", "Select");
  btn.append(
    Object.assign(document.createElement("i"), { className: "bi bi-square files-select-off" }),
    Object.assign(document.createElement("i"), { className: "bi bi-check-square-fill files-select-on" }));
  btn.addEventListener("click", function (e) {
    e.preventDefault();
    e.stopPropagation();
    toggleFileItemSelected(li, path);
  });
  return btn;
}

function setFilesSelectMode(on) {
  filesSelectMode = !!on;
  document.body.classList.toggle('files-select-mode', filesSelectMode);
  const btn = document.getElementById('filesSelectModeBtn');
  if (btn) {
    btn.setAttribute('aria-pressed', filesSelectMode ? 'true' : 'false');
    btn.classList.toggle('active', filesSelectMode);
    const label = btn.querySelector('.files-select-label');
    if (label) label.textContent = filesSelectMode ? 'Done' : 'Select';
  }
  if (!filesSelectMode && typeof clearFileSelection === 'function') clearFileSelection();
}

function toggleFilesSelectMode() {
  setFilesSelectMode(!filesSelectMode);
}

// True when any selected row sits in a panel that is showing the trash.
function selectionIncludesTrash() {
  return ['source', 'destination'].some(panel =>
    filesPanelPath(panel) === 'trash' &&
    document.querySelector(`#${panel}-list li.selected`));
}

// Refresh the Move buttons' state and tooltips. Called with the bulk bar.
function updateFilesMoveButtons() {
  const paths = Array.from(selectedFiles);
  const fromTrash = selectionIncludesTrash();
  ['source', 'destination'].forEach(panel => {
    const btn = document.getElementById(panel === 'source' ? 'filesBulkMoveSource' : 'filesBulkMoveDestination');
    if (!btn) return;
    const target = filesPanelPath(panel);
    const movable = fromTrash ? [] : filesMovablePaths(paths, target);
    btn.disabled = movable.length === 0;
    btn.title = fromTrash
      ? 'Use Restore to take items out of the trash'
      : (movable.length ? `Move ${movable.length} item${movable.length === 1 ? '' : 's'} to ${target}` : 'Nothing to move to this panel\'s folder');
  });
}

// Move the selection into the folder the given panel is showing.
function moveSelectionTo(panel) {
  const target = filesPanelPath(panel);
  if (selectionIncludesTrash()) {
    CLU.toast('Use Restore to take items out of the trash.', 'warning');
    return;
  }
  const paths = filesMovablePaths(Array.from(selectedFiles), target);
  if (paths.length === 0) {
    CLU.toast('Nothing to move: open a different folder in that panel first.', 'warning');
    return;
  }
  const typeOf = {};
  document.querySelectorAll('li.list-group-item.selected[data-fullpath]').forEach(li => {
    typeOf[li.getAttribute('data-fullpath')] = li.dataset.type || 'file';
  });
  const items = paths.map(p => ({ path: p, type: typeOf[p] || 'file' }));

  if (paths.length === 1 && items[0].type === 'file') {
    moveSingleItem(paths[0], target);
  } else {
    moveMultipleItems(paths, target, panel, items);
  }
  clearFileSelection();
}
