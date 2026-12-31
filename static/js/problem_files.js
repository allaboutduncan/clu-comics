/**
 * Library Health page.
 *
 * DOM contract (templates/problem_files.html):
 *   #pf-tbody, #pf-summary, #pf-refresh, #pf-search, #pf-show-dismissed,
 *   #pf-source-filter [data-value], #pf-select-all, the selection bar
 *   #pf-bulk-bar (#pf-bulk-count, #pf-bulk-clear, #pf-bulk-actions), the
 *   selection run banner #pf-bulk-run, and the modals
 *   #pf-rebuild-modal / #pf-salvage-modal / #pf-delete-modal / #pf-sources-modal,
 *   plus #editCBZModal from partials/modal_cbz_edit.html.
 *
 * Depends on clu-utils.js (CLU.showToast / showError / showSuccess),
 * clu-streaming.js (CLU.executeStreamingOp), clu-source-search.js
 * (CLU.createSourceSearch) and clu-cbz-edit.js (the page editor) -- all
 * loaded before this file.
 *
 * Rows are addressed by a `data-path` + `data-source` PAIR, never a single
 * joined key. A joined key needs a delimiter, and there is no character a
 * filesystem path cannot contain; worse, the HTML parser rewrites some bytes
 * inside attribute values (a NUL becomes U+FFFD), so the string that comes back
 * out of getAttribute is not always the one that went in. When that happened
 * the row lookup silently missed and every button on the row did nothing.
 *
 * The action set is per-row, driven by the server's classification, not a fixed
 * list: offering Rebuild on a file whose page data is damaged, or Delete on a
 * file whose only problem is cache permissions, is worse than offering nothing.
 */
(function () {
    'use strict';

    var state = { source: '', query: '', includeDismissed: false, rows: [],
                  counts: {}, replacements: [] };
    var replacementPoll = null;
    var pending = null;         // row awaiting a modal confirmation
    var sourceSearch = null;    // lazily built CLU.createSourceSearch instance

    function postJson(url, body, signal) {
        return fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {}),
            signal: signal
        }).then(function (res) {
            return res.json().catch(function () { return {}; }).then(function (data) {
                return { ok: res.ok, status: res.status, data: data };
            });
        });
    }

    // ---------------------------------------------------------------------
    // Selection
    // ---------------------------------------------------------------------
    //
    // Keyed on the (path, source) pair like everything else here. The key is
    // built from the row object and never written to or read back from the
    // DOM, so the attribute round trip the addressing note warns about cannot
    // touch it: a checkbox finds its row through findRow, as the buttons do.
    var selected = new Map();   // selKey -> true
    var bulkRunning = null;     // the server's running selection run, or null

    // The row actions a selection can take, with the wording used when the
    // selected rows do not agree on one (a thumbnail row says "Retry", a
    // series.json row "Re-check"). Search, Edit and Info are not here: each
    // needs its own dialog, one file at a time.
    var BULK = {
        'refresh-sj': { label: 'Refresh', icon: 'cloud-download', background: true,
                        title: 'Rewrite the selected series.json files from Metron or ComicVine' },
        'retry':      { label: 'Re-check', icon: 'arrow-clockwise', background: true,
                        title: 'Run the failed operation again, or look again, for each selected entry' },
        'salvage':    { label: 'Salvage rebuild', icon: 'bandaid', background: true,
                        title: 'Keep each damaged page that still decodes, and rewrite the selected archives' },
        'rebuild':    { label: 'Rebuild', icon: 'hammer', background: true,
                        title: 'Unpack and repack each selected file as a valid CBZ' },
        'delete':     { label: 'Delete', icon: 'trash', background: true,
                        title: 'Move the selected files and folders to the trash' },
        'dismiss':    { label: 'Dismiss', icon: 'eye-slash',
                        title: 'Hide the selected entries until their files change' },
        'undismiss':  { label: 'Restore', icon: 'eye',
                        title: 'Show the selected entries again' },
        'remove':     { label: 'Remove', icon: 'x-lg',
                        title: 'Remove the selected entries from this list (leaves the files alone)' }
    };

    function selKey(row) { return JSON.stringify([row.path, row.source]); }

    function selectedRows() {
        return state.rows.filter(function (row) { return selected.has(selKey(row)); });
    }

    /**
     * What the bar offers for this selection: the selected rows' own actions
     * (actionsFor), in the order the rows list them. A selection of one source
     * therefore gets exactly that source's buttons, with its labels and its
     * primary action; a mixed one gets each action once, for the rows that
     * have it, under the shared wording in BULK.
     */
    function bulkActions() {
        var order = [], byAct = {};
        selectedRows().forEach(function (row) {
            actionsFor(row).forEach(function (a) {
                if (!BULK[a.act]) return;
                var e = byAct[a.act];
                if (!e) {
                    e = byAct[a.act] = { act: a.act, rows: [], label: a.label, title: a.title,
                                         sameLabel: true, sameTitle: true, primary: true };
                    order.push(a.act);
                }
                e.rows.push(row);
                if (a.label !== e.label) e.sameLabel = false;
                if (a.title !== e.title) e.sameTitle = false;
                // Primary only if it is every such row's primary action.
                if (a.cls !== 'btn-primary') e.primary = false;
            });
        });
        // Rows of one source list their actions in one order; across sources
        // the first row would decide, so a mixed selection uses BULK's.
        var sources = {};
        selectedRows().forEach(function (row) { sources[row.source] = true; });
        if (Object.keys(sources).length > 1) {
            order = Object.keys(BULK).filter(function (act) { return byAct[act]; });
        }
        return order.map(function (act) {
            var e = byAct[act];
            if (!e.sameLabel) e.label = BULK[act].label;
            if (!e.sameTitle || e.rows.length > 1) e.title = BULK[act].title;
            return e;
        });
    }

    function bulkRowsFor(act) {
        var found = bulkActions().filter(function (e) { return e.act === act; })[0];
        return found ? found.rows : [];
    }

    /** A row that left the list (fixed, filtered out, dismissed) is no longer
     *  selected: an action must never reach a row the user cannot see. */
    function pruneSelection() {
        var kept = new Map();
        state.rows.forEach(function (row) {
            var key = selKey(row);
            if (selected.has(key)) kept.set(key, true);
        });
        selected = kept;
    }

    function clearSelection() {
        selected = new Map();
        var boxes = document.querySelectorAll('#pf-tbody .pf-select');
        for (var i = 0; i < boxes.length; i++) {
            boxes[i].checked = false;
            var tr = boxes[i].closest('tr');
            if (tr) tr.classList.remove('table-active');
        }
        updateBulkBar();
    }

    /** The bar, its buttons and the header checkbox. */
    function updateBulkBar() {
        var n = selected.size;
        var master = document.getElementById('pf-select-all');
        if (master) {
            master.disabled = !state.rows.length;
            master.checked = n > 0 && n === state.rows.length;
            master.indeterminate = n > 0 && n < state.rows.length;
        }

        var bar = document.getElementById('pf-bulk-bar');
        if (!bar) return;
        bar.style.display = n ? '' : 'none';
        document.body.classList.toggle('pf-bulkbar-open', n > 0);
        if (!n) return;

        var count = document.getElementById('pf-bulk-count');
        if (count) count.textContent = n + (n === 1 ? ' entry' : ' entries') + ' selected';

        var host = document.getElementById('pf-bulk-actions');
        if (!host) return;
        host.innerHTML = bulkActions().map(function (e) {
            // The bar is a filled strip, so the row's outline styles become a
            // light button; what carries over is which action is the primary.
            var cls = e.act === 'delete' ? 'btn-danger' : (e.primary ? 'btn-primary' : 'btn-light');
            // One selection run at a time on the server.
            var blocked = BULK[e.act].background && bulkRunning;
            return '<button type="button" class="btn btn-sm ' + cls + '" data-bulk="' + e.act + '"' +
                (blocked ? ' disabled' : '') +
                ' title="' + CLU.escapeHtml(blocked
                    ? 'Another selection is still being processed' : e.title) + '">' +
                '<i class="bi bi-' + BULK[e.act].icon + ' me-1" aria-hidden="true"></i>' +
                CLU.escapeHtml(e.label) +
                ' <span class="badge ' + (cls === 'btn-light' ? 'text-bg-secondary' : 'text-bg-light') +
                ' ms-1">' + e.rows.length + '</span></button>';
        }).join('');
    }

    function formatWhen(value) {
        if (!value) return '';
        // SQLite CURRENT_TIMESTAMP is UTC without a zone marker.
        var d = new Date(String(value).replace(' ', 'T') + 'Z');
        if (isNaN(d.getTime())) return String(value);
        return d.toLocaleString();
    }

    function findRow(path, source) {
        for (var i = 0; i < state.rows.length; i++) {
            if (state.rows[i].path === path && state.rows[i].source === source) {
                return state.rows[i];
            }
        }
        return null;
    }

    // ComicInfo.xml lives inside a zip, so only a .cbz/.zip has anything to show.
    function hasComicInfoViewer(row) {
        return row.reachable && row.source !== 'series-json' &&
            row.source !== 'empty-folder' &&
            /\.(cbz|zip)$/i.test(row.filename || '');
    }

    /** Which buttons this row actually earns. */
    function actionsFor(row) {
        var out = baseActionsFor(row);
        if (hasComicInfoViewer(row)) {
            out.unshift({ act: 'info', label: 'Info', icon: 'info-circle',
                          cls: 'btn-outline-secondary',
                          title: 'View or edit the ComicInfo.xml and pages of this file' });
        }
        return out;
    }

    function baseActionsFor(row) {
        var c = row.classification || {};
        var out = [];

        if (!row.reachable) {
            // The library is probably unmounted. Every file action would fail,
            // so offer only the one that cannot.
            out.push({ act: 'remove', label: 'Remove', icon: 'x-lg', cls: 'btn-outline-secondary',
                       title: 'Remove from this list (leaves the file alone)' });
            return out;
        }

        if (row.source === 'series-json') {
            // A sidecar, not a comic: none of Rebuild / Search / Delete apply.
            out.push({ act: 'refresh-sj', label: 'Refresh', icon: 'cloud-download',
                       cls: 'btn-primary',
                       title: 'Rewrite series.json from Metron or ComicVine' });
            out.push({ act: 'retry', label: 'Re-check', icon: 'arrow-clockwise',
                       cls: 'btn-outline-primary',
                       title: 'Read the file again (after editing it by hand)' });
            out.push(row.dismissed
                ? { act: 'undismiss', label: 'Restore', icon: 'eye', cls: 'btn-outline-secondary',
                    title: 'Show this entry again' }
                : { act: 'dismiss', label: 'Dismiss', icon: 'eye-slash', cls: 'btn-outline-secondary',
                    title: 'Hide this entry until the file changes' });
            out.push({ act: 'remove', label: 'Remove', icon: 'x-lg', cls: 'btn-outline-secondary',
                       title: 'Remove from this list (leaves the file alone)' });
            return out;
        }

        if (row.source === 'empty-folder') {
            // A folder with no comics in it. Delete is the point of the row;
            // the server checks again that it is still empty before trashing.
            out.push({ act: 'retry', label: 'Re-check', icon: 'arrow-clockwise',
                       cls: 'btn-outline-primary',
                       title: 'Look in this folder again' });
            out.push({ act: 'delete', label: 'Delete', icon: 'trash', cls: 'btn-outline-danger',
                       title: 'Move the folder and its leftover files to the trash' });
            out.push(row.dismissed
                ? { act: 'undismiss', label: 'Restore', icon: 'eye', cls: 'btn-outline-secondary',
                    title: 'Show this entry again' }
                : { act: 'dismiss', label: 'Dismiss', icon: 'eye-slash', cls: 'btn-outline-secondary',
                    title: 'Hide this entry until the folder changes' });
            out.push({ act: 'remove', label: 'Remove', icon: 'x-lg', cls: 'btn-outline-secondary',
                       title: 'Remove from this list (leaves the folder alone)' });
            return out;
        }

        if (row.is_release_folder) {
            // A multi-part release folder in WATCH that would not unpack. It
            // is a folder of archive parts, so Rebuild, Edit and Search (which
            // files a replacement onto the row's path) do not apply. The
            // folder monitor retries by itself.
            out.push({ act: 'delete', label: 'Delete', icon: 'trash', cls: 'btn-outline-danger',
                       title: 'Move the release folder and its parts to the trash' });
            out.push(row.dismissed
                ? { act: 'undismiss', label: 'Restore', icon: 'eye', cls: 'btn-outline-secondary',
                    title: 'Show this entry again' }
                : { act: 'dismiss', label: 'Dismiss', icon: 'eye-slash', cls: 'btn-outline-secondary',
                    title: 'Hide this entry until the folder changes' });
            out.push({ act: 'remove', label: 'Remove', icon: 'x-lg', cls: 'btn-outline-secondary',
                       title: 'Remove from this list (leaves the folder alone)' });
            return out;
        }

        if (row.source === 'orphan') {
            // Not damage and not a failed operation: Rebuild and Search do not
            // apply. Delete is offered only where the classification says the
            // file itself is the surplus (a .cbr beside its .cbz).
            out.push({ act: 'retry', label: 'Re-check', icon: 'arrow-clockwise',
                       cls: 'btn-outline-primary',
                       title: 'Look at this entry again' });
            if (!c.healthy_file) {
                out.push({ act: 'delete', label: 'Delete', icon: 'trash', cls: 'btn-outline-danger',
                           title: 'Move the file to the trash' });
            }
            out.push(row.dismissed
                ? { act: 'undismiss', label: 'Restore', icon: 'eye', cls: 'btn-outline-secondary',
                    title: 'Show this entry again' }
                : { act: 'dismiss', label: 'Dismiss', icon: 'eye-slash', cls: 'btn-outline-secondary',
                    title: 'Hide this entry until the file changes' });
            out.push({ act: 'remove', label: 'Remove', icon: 'x-lg', cls: 'btn-outline-secondary',
                       title: 'Remove from this list (leaves the file alone)' });
            return out;
        }

        if (row.can_retry) {
            out.push({ act: 'retry', label: 'Retry', icon: 'arrow-clockwise',
                       cls: c.action === 'config' ? 'btn-primary' : 'btn-outline-primary',
                       title: 'Run the failed operation again' });
        }

        // "Replace the file" is the advice for most real damage, so when the
        // classification says so, finding a replacement is the primary action.
        var replacing = row.replacement && row.replacement.status === 'pending';
        if (row.search && row.search.query && !replacing) {
            out.push({
                act: 'sources', label: 'Search', icon: 'search',
                cls: c.action === 'replace' ? 'btn-primary' : 'btn-outline-primary',
                title: 'Search your download sources for a replacement copy'
            });
        }

        // A bad CRC is the one damage a rebuild can sometimes undo, but only
        // by reading past the checksum -- plain Rebuild is guaranteed to abort
        // on the same page, so it is replaced rather than offered alongside.
        var isArchive = /\.(cbz|zip)$/i.test(row.filename || '');
        if (c.salvageable && isArchive) {
            out.push({
                act: 'salvage', label: 'Salvage rebuild', icon: 'bandaid',
                cls: 'btn-primary',
                title: 'Keep the damaged page if it still decodes, and rewrite the archive'
            });
        } else {
            var rebuildPrimary = c.action === 'rebuild';
            out.push({
                act: 'rebuild', label: 'Rebuild', icon: 'hammer',
                cls: rebuildPrimary ? 'btn-primary' : 'btn-outline-secondary',
                title: rebuildPrimary
                    ? 'Unpack and repack as a valid CBZ'
                    : 'Unlikely to help — the page data itself is damaged'
            });
        }

        // Page-level damage: Edit opens the archive entry by entry, flags the
        // damaged page, and saving without it clears this row.
        if (isArchive && c.action === 'replace') {
            out.push({
                act: 'edit', label: 'Edit pages', icon: 'pencil-square',
                cls: 'btn-outline-primary',
                title: 'Open the pages, remove the damaged one, and save'
            });
        }

        // A file whose only fault is that CLU could not write to its cache is
        // not a candidate for deletion.
        if (!c.healthy_file) {
            out.push({ act: 'delete', label: 'Delete', icon: 'trash', cls: 'btn-outline-danger',
                       title: 'Move the file to the trash' });
        }

        out.push(row.dismissed
            ? { act: 'undismiss', label: 'Restore', icon: 'eye', cls: 'btn-outline-secondary',
                title: 'Show this entry again' }
            : { act: 'dismiss', label: 'Dismiss', icon: 'eye-slash', cls: 'btn-outline-secondary',
                title: 'Hide this entry until the file changes' });

        return out;
    }

    function renderRow(row) {
        var c = row.classification || {};
        var addr = ' data-path="' + CLU.escapeHtml(row.path) + '"' +
                   ' data-source="' + CLU.escapeHtml(row.source) + '"';

        var buttons = actionsFor(row).map(function (b) {
            return '<button class="btn btn-sm text-nowrap ' + b.cls + '" data-act="' + b.act + '"' +
                addr + ' title="' + CLU.escapeHtml(b.title) + '">' +
                '<i class="bi bi-' + b.icon + '"></i><span class="d-none d-xl-inline ms-1">' +
                CLU.escapeHtml(b.label) + '</span></button>';
        }).join('');

        var badges = '';
        if (row.dismissed) {
            badges += ' <span class="badge bg-secondary">Dismissed</span>';
        }
        if (!row.reachable) {
            badges += ' <span class="badge bg-warning text-dark">Unreachable</span>';
        }
        var rep = row.replacement;
        if (rep && rep.status === 'pending') {
            badges += ' <span class="badge bg-info text-dark">' +
                '<span class="spinner-border spinner-border-sm me-1" ' +
                'style="width:.6rem;height:.6rem;"></span>Replacing</span>';
        } else if (rep && rep.status === 'failed') {
            badges += ' <span class="badge bg-danger">Replacement failed</span>';
        }

        // Every series.json is called series.json, so the folder is the name
        // that tells rows apart.
        var title = row.source === 'series-json'
            ? (row.folder || '').split(/[\\/]/).filter(Boolean).pop() || row.filename
            : row.filename;

        // The full folder path is always shown, wrapped rather than truncated:
        // two comics with the same name in different folders are told apart
        // only by it.
        var isSelected = selected.has(selKey(row));
        var trClass = [];
        if (row.dismissed || !row.reachable) trClass.push('opacity-50');
        if (isSelected) trClass.push('table-active');
        return '<tr' + addr + (trClass.length ? ' class="' + trClass.join(' ') + '"' : '') + '>' +
            '<td class="ps-3"><input type="checkbox" class="form-check-input pf-select"' + addr +
                (isSelected ? ' checked' : '') +
                ' aria-label="Select ' + CLU.escapeHtml(title) + '"></td>' +
            '<td><div class="text-break"><strong>' + CLU.escapeHtml(title) + '</strong></div>' +
                '<div class="small text-muted text-break">' +
                CLU.escapeHtml(row.folder) + '</div>' + badges + '</td>' +
            '<td><span class="badge bg-light text-dark border">' +
                CLU.escapeHtml(row.source_label) + '</span></td>' +
            '<td><div>' + CLU.escapeHtml(c.cause || '') + '</div>' +
                '<div class="small text-muted">' + CLU.escapeHtml(c.advice || '') + '</div></td>' +
            '<td class="text-nowrap small">' + (row.occurrences > 1
                    ? '<span class="badge bg-secondary">' + row.occurrences + '×</span><br>'
                    : '') +
                '<span class="text-muted">' + CLU.escapeHtml(formatWhen(row.last_seen)) + '</span></td>' +
            '<td class="text-end"><div class="pf-actions">' + buttons + '</div></td>' +
            '</tr>';
    }

    function render() {
        var tbody = document.getElementById('pf-tbody');
        var summary = document.getElementById('pf-summary');
        if (!tbody) return;

        pruneSelection();
        updateBulkBar();

        if (!state.rows.length) {
            // "Nothing has failed" is a claim, so only make it when the counts
            // agree. A summary that reports open entries while the table is
            // empty means the listing could not be read, not that the library
            // is clean -- saying otherwise is how this page lied about 56 rows.
            var openCount = (state.counts && state.counts.open) || 0;
            var filtered = state.query || state.source;
            var message;
            if (!filtered && openCount > 0) {
                message = '<i class="bi bi-exclamation-triangle me-2 text-warning"></i>' +
                    openCount + ' entries are recorded but could not be listed. ' +
                    'Check the logs, and the database status under Settings.';
            } else if (filtered) {
                message = null;
            } else {
                message = '<i class="bi bi-check-circle me-2"></i>' +
                    'Nothing has failed. Files appear here when an operation cannot read them.';
            }
            if (message === null) {
                var cell = document.createElement('td');
                cell.colSpan = 6;
                cell.className = 'border-0';
                cell.appendChild(CLU.noMatches({
                    noun: 'entries', query: state.query, filtered: !!state.source,
                    onClear: clearListFilters
                }));
                var emptyRow = document.createElement('tr');
                emptyRow.appendChild(cell);
                tbody.replaceChildren(emptyRow);
            } else {
                tbody.innerHTML = '<tr><td colspan="6" class="text-center text-muted py-4">' +
                    message + '</td></tr>';
            }
        } else {
            tbody.innerHTML = state.rows.map(renderRow).join('');
        }

        // The toolbar's result count. counts are page-wide (not filtered),
        // so a filter or the listing cap reads "Showing a of N".
        if (summary) {
            var c = state.counts || {};
            var total = (c.open || 0) + (state.includeDismissed ? (c.dismissed || 0) : 0);
            var shown = state.rows.length;
            var text = CLU.countText({
                total: total, noun: 'entries', one: 'entry', shown: shown
            });
            if (!state.includeDismissed && c.dismissed) {
                text += ' \u00b7 ' + CLU.formatCount(c.dismissed) + ' dismissed';
            }
            summary.textContent = text;
        }
    }

    /** "Clear search" / "Clear filters": the box, and the source back to All. */
    function clearListFilters() {
        var search = document.getElementById('pf-search');
        state.query = '';
        if (search) search.value = '';
        state.source = '';
        CLU.setFilterValue(document.getElementById('pf-source-filter'), '');
        writeUrl();
        refresh();
    }

    // Rows per request. The server checks each listed file on disk (up to two
    // stat calls a row, on what is often a network mount), so the page asks for
    // a screenful and "Show more" raises the limit, rather than 500 up front.
    var LIST_PAGE = 100;
    var listLimit = LIST_PAGE;
    var listKey = null;

    function showMore() {
        listLimit += LIST_PAGE;
        refresh();
    }

    function refresh() {
        var params = new URLSearchParams();
        if (state.source) params.set('source', state.source);
        if (state.query) params.set('q', state.query);
        if (state.includeDismissed) params.set('include_dismissed', '1');
        // A different filter is a different list: back to the first screenful.
        var key = params.toString();
        if (key !== listKey) {
            listKey = key;
            listLimit = LIST_PAGE;
        }
        params.set('limit', String(listLimit));

        return fetch('/api/problem-files?' + params.toString())
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data.success) throw new Error(data.error || 'Request failed');

                state.rows = data.problems || [];
                var more = document.getElementById('pf-more');
                // A full page may have more behind it; a short one is the end.
                if (more) more.classList.toggle('d-none', state.rows.length < listLimit);
                state.counts = data.counts || {};
                state.replacements = data.replacements || [];
                render();
                updateSjBulkButton();
                renderReplacements();
                if (hasPendingReplacement()) { startReplacementPoll(); }
                else { stopReplacementPoll(); }
            })
            .catch(function (e) {
                CLU.showError('Could not load Library Health: ' + e.message);
            });
    }


    // ---------------------------------------------------------------------
    // Replacement banner
    // ---------------------------------------------------------------------
    //
    // A successful swap deletes the problem row -- the file is fixed, and this
    // table is a worklist, not a history -- so the row cannot carry the result.
    // The banner is where "this got replaced" is reported, and it stays until
    // the user dismisses it.

    function replacementCard(r) {
        var addr = ' data-path="' + CLU.escapeHtml(r.target_path) + '"';
        if (r.status === 'applied') {
            return '<div class="alert alert-success d-flex align-items-start py-2" role="alert">' +
                '<i class="bi bi-check-circle-fill me-2 mt-1"></i>' +
                '<div class="flex-grow-1 small">' +
                '<strong>Replaced ' + CLU.escapeHtml(r.filename) + '</strong>' +
                (r.new_filename ? ' with <span class="font-monospace">' +
                    CLU.escapeHtml(r.new_filename) + '</span>' : '') + '.' +
                (r.trashed_path ? ' The damaged copy is in the trash.' : '') +
                '</div>' +
                '<button class="btn btn-sm btn-outline-success ms-2" data-ack="1"' + addr +
                '>Dismiss</button></div>';
        }
        if (r.status === 'failed') {
            return '<div class="alert alert-danger d-flex align-items-start py-2" role="alert">' +
                '<i class="bi bi-exclamation-octagon-fill me-2 mt-1"></i>' +
                '<div class="flex-grow-1 small">' +
                '<strong>Could not replace ' + CLU.escapeHtml(r.filename) + '</strong> — ' +
                CLU.escapeHtml(r.detail || 'unknown reason') + '. ' +
                'The original is untouched.' +
                '</div>' +
                '<button class="btn btn-sm btn-outline-danger ms-2" data-ack="1"' + addr +
                '>Dismiss</button></div>';
        }
        return '<div class="alert alert-info d-flex align-items-start py-2" role="alert">' +
            '<span class="spinner-border spinner-border-sm me-2 mt-1"></span>' +
            '<div class="flex-grow-1 small">' +
            '<strong>Replacement on the way for ' + CLU.escapeHtml(r.filename) + '</strong>' +
            ' — it will be moved into place automatically when the download finishes.' +
            '</div>' +
            '<button class="btn btn-sm btn-outline-secondary ms-2" data-cancel="1"' + addr +
            '>Cancel</button></div>';
    }

    function renderReplacements() {
        var el = document.getElementById('pf-replacements');
        if (!el) return;
        el.innerHTML = (state.replacements || []).map(replacementCard).join('');
    }

    function hasPendingReplacement() {
        return (state.replacements || []).some(function (r) { return r.status === 'pending'; });
    }

    function startReplacementPoll() {
        if (replacementPoll) return;
        // The pass also runs server-side from the download pipeline; this is
        // what makes the page react promptly while it is open.
        // Not immediate: the claim was made a moment ago and nothing has
        // landed yet. The pass moves files, so it gets a long timeout; a
        // second request while one is running would only stand down.
        replacementPoll = CLU.startPoll(function (signal) {
            return postJson('/api/problem-files/replacements/apply', null, signal).then(function (res) {
                if (!res.ok || !res.data.success) return;
                state.replacements = res.data.replacements || [];
                renderReplacements();
                (res.data.changed || []).forEach(function (c) {
                    if (c.status === 'applied') {
                        CLU.showSuccess('Replaced ' + c.filename + '.');
                    } else if (c.status === 'failed') {
                        CLU.showError('Could not replace ' + c.filename + ' — ' +
                            (c.detail || 'unknown reason'));
                    }
                });
                if (res.data.changed && res.data.changed.length) refresh();
                if (!hasPendingReplacement()) stopReplacementPoll();
            });
        }, 10000, { immediate: false, timeout: 60000 });
    }

    function stopReplacementPoll() {
        if (replacementPoll) { clearInterval(replacementPoll); replacementPoll = null; }
    }

    function showModal(id) {
        var el = document.getElementById(id);
        if (el) bootstrap.Modal.getOrCreateInstance(el).show();
    }

    function hideModal(id) {
        var el = document.getElementById(id);
        var m = el && bootstrap.Modal.getInstance(el);
        if (m) m.hide();
    }

    // ---------------------------------------------------------------------
    // Source search -- find a replacement copy
    // ---------------------------------------------------------------------
    //
    // Reuses CLU.createSourceSearch, the same fan-out (GetComics + Usenet +
    // DC++, stacked in the user's source-priority order) the Wanted and Series
    // pages use. The series/issue/year context is parsed server-side by
    // cbz_ops.rename.parse_comic_filename, so this page cannot drift from the
    // parser the rest of the app renames and matches with.

    function getSourceSearch() {
        if (!sourceSearch) {
            if (!CLU.createSourceSearch) return null;
            sourceSearch = CLU.createSourceSearch({
                resultsEl: document.getElementById('pf-sources-results'),
                getContext: function () {
                    var s = (pending && pending.search) || {};
                    return { series: s.series, issue: s.issue, year: s.year };
                },
                toast: function (message, type) { CLU.showToast('Download', message, type); },
                onQueued: function (payload) {
                    if (!payload.keepOpen) {
                        setTimeout(function () { hideModal('pf-sources-modal'); }, 500);
                    }
                    // Claim the damaged file's own path as this download's
                    // destination. Without the claim the finished file just
                    // sits in TARGET: the issue is not "missing" (the corrupt
                    // file is still there), so the wanted sweep ignores it.
                    var row = pending;
                    if (!row) return;
                    var s = row.search || {};
                    postJson('/api/problem-files/replace', {
                        path: row.path,
                        series: s.series,
                        issue: s.issue,
                        query: s.query,
                        download_source: payload.source
                    }).then(function () {
                        CLU.showToast('Replacement queued',
                            'It will be moved onto ' + row.filename + ' when it finishes.',
                            'info');
                        refresh();
                        startReplacementPoll();
                    });
                }
            });
        }
        return sourceSearch;
    }

    function openSourceSearch(row) {
        pending = row;
        var search = getSourceSearch();
        var input = document.getElementById('pf-sources-query');
        var results = document.getElementById('pf-sources-results');
        if (!search || !input || !results) {
            CLU.showError('Source search is unavailable on this page');
            return;
        }

        var s = row.search || {};
        document.getElementById('pf-sources-file').textContent = row.filename;
        input.value = s.query || '';
        results.innerHTML = '<div class="text-center text-muted py-4">' +
            '<div class="spinner-border spinner-border-sm me-2"></div>Searching&hellip;</div>';
        showModal('pf-sources-modal');
        search.run(input.value);
    }

    function runSourceSearch() {
        var search = getSourceSearch();
        var input = document.getElementById('pf-sources-query');
        if (!search || !input || !input.value.trim()) return;
        document.getElementById('pf-sources-results').innerHTML =
            '<div class="text-center text-muted py-4">' +
            '<div class="spinner-border spinner-border-sm me-2"></div>Searching&hellip;</div>';
        search.run(input.value.trim());
    }

    // ---------------------------------------------------------------------
    // Row actions
    // ---------------------------------------------------------------------

    /** The <tr> for a row. Compared as strings, never through a selector: see
     *  the addressing note at the top of this file. */
    function findTr(path, source) {
        var trs = document.querySelectorAll('#pf-tbody tr[data-path]');
        for (var i = 0; i < trs.length; i++) {
            if (trs[i].getAttribute('data-path') === path &&
                trs[i].getAttribute('data-source') === source) {
                return trs[i];
            }
        }
        return null;
    }

    /** Flash the corrected row green, then fade it out. Resolves when done so
     *  the caller reloads the list only after the animation has played. */
    function celebrateFixed(row) {
        var tr = findTr(row.path, row.source);
        var reduced = window.matchMedia &&
            window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (!tr || reduced) return Promise.resolve();
        tr.classList.add('pf-fixed');
        return new Promise(function (resolve) {
            setTimeout(function () {
                tr.classList.add('pf-fading');
                setTimeout(resolve, 650);
            }, 900);
        });
    }

    function doRetry(row) {
        return postJson('/api/problem-files/retry', { path: row.path, source: row.source })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError(res.data.error || 'Retry failed');
                    return;
                }
                if (res.data.fixed) {
                    CLU.showSuccess(row.filename + ' is fixed.');
                    return celebrateFixed(row).then(refresh);
                }
                CLU.showToast('Still failing', res.data.message || '', 'warning');
                // Reload first (the error text may have changed), then flash
                // the re-rendered row: it stays in the list.
                return refresh().then(function () { warnStillFailing(row); });
            });
    }

    /** Highlight a row yellow that is still broken after a fix attempt. Unlike
     *  celebrateFixed this never removes it; the highlight fades back out. */
    function warnStillFailing(row) {
        var tr = findTr(row.path, row.source);
        if (!tr) return;
        tr.classList.add('pf-warn');
        setTimeout(function () { tr.classList.remove('pf-warn'); }, 2500);
    }

    // Refresh rewrites series.json from a provider, then re-checks that one
    // file so the row clears (or stays, with the new reason) without a rescan.
    function doRefreshSeriesJson(row) {
        CLU.showToast('series.json', 'Refreshing ' + row.folder + '…', 'info');
        return postJson('/api/series-json/refresh', { path: row.folder })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError((res.data && res.data.error) || 'Could not refresh series.json');
                    return;
                }
                return doRetry(row);
            });
    }

    /** Highlight one source filter button and show that source. */
    function showSource(source) {
        state.source = source;
        CLU.setFilterValue(document.getElementById('pf-source-filter'), source);
        writeUrl();
    }

    /** `source` and `q` live in the query string, so reload and Back keep them. */
    function writeUrl() {
        var url = new URL(window.location.href);
        if (state.source) url.searchParams.set('source', state.source);
        else url.searchParams.delete('source');
        if (state.query) url.searchParams.set('q', state.query);
        else url.searchParams.delete('q');
        if (url.href !== window.location.href) history.replaceState(history.state, '', url);
    }

    /** Take the source and search from the URL, before the first load. */
    function readUrl() {
        var params = new URLSearchParams(window.location.search);
        var filter = document.getElementById('pf-source-filter');
        var source = params.get('source') || '';
        if (filter && source && filter.querySelector('[data-value="' + CSS.escape(source) + '"]')) {
            state.source = source;
            CLU.setFilterValue(filter, source);
        }
        var search = document.getElementById('pf-search');
        state.query = (params.get('q') || '').trim();
        if (search) search.value = state.query;
    }

    /**
     * Start a background scan, follow its operation, then show its rows.
     * Shared by "Scan series.json" and "Scan empty folders".
     */
    function runScan(opts) {
        var btn = document.getElementById(opts.buttonId);
        if (btn) btn.disabled = true;
        postJson(opts.url).then(function (res) {
            if (!res.ok || !res.data.success) {
                if (btn) btn.disabled = false;
                CLU.showError((res.data && res.data.error) || 'Could not start the scan');
                return;
            }
            CLU.showToast(opts.label, 'Scanning your libraries…', 'info');
            var opId = res.data.op_id;
            // /api/operation/<id>, never /api/operations (see base.html).
            var timer = CLU.startPoll(function (signal) {
                return fetch('/api/operation/' + encodeURIComponent(opId), { signal: signal })
                    .then(function (r) { return r.json(); })
                    .then(function (data) {
                        var op = data.operation || null;
                        // A finished op is pruned after a TTL: missing means done.
                        if (op && (op.status === 'running' || op.status === 'queued')) return;
                        clearInterval(timer);
                        if (btn) btn.disabled = false;
                        if (op && op.status === 'error') {
                            CLU.showError(opts.label + ' scan failed');
                        } else {
                            CLU.showSuccess(opts.label + ' scan complete');
                        }
                        showSource(opts.source);
                        return refresh();
                    });
            }, 2000);
        });
    }

    function scanSeriesJson() {
        runScan({ url: '/api/problem-files/scan-series-json', buttonId: 'pf-scan-seriesjson',
                  label: 'series.json', source: 'series-json' });
    }

    function scanEmptyFolders() {
        runScan({ url: '/api/problem-files/scan-empty-folders', buttonId: 'pf-scan-empty',
                  label: 'Empty folder', source: 'empty-folder' });
    }

    // ---------------------------------------------------------------------
    // Refresh all series.json
    // ---------------------------------------------------------------------
    var sjResultHidden = false;

    function openSjCount() {
        return (state.counts && state.counts.by_source && state.counts.by_source['series-json']) || 0;
    }

    /** The bulk button earns its place only while series.json rows are open. */
    function updateSjBulkButton() {
        var btn = document.getElementById('pf-refresh-sj-all');
        if (!btn) return;
        var n = openSjCount();
        btn.classList.toggle('d-none', n === 0);
        var badge = document.getElementById('pf-refresh-sj-count');
        if (badge) badge.textContent = n;
    }

    function renderSjResult(result) {
        var host = document.getElementById('pf-sj-result');
        if (!host) return;
        if (!result || sjResultHidden) { host.innerHTML = ''; return; }
        var failed = result.failed || [];
        var when = result.finished_at ? new Date(result.finished_at * 1000).toLocaleString() : '';
        var tone = failed.length ? 'warning' : 'success';
        var list = failed.length
            ? '<ul class="small mb-0 mt-2">' + failed.map(function (f) {
                return '<li class="text-break"><strong>' + CLU.escapeHtml(f.folder) + '</strong> &mdash; ' +
                    CLU.escapeHtml(f.reason) + '</li>';
            }).join('') + '</ul>'
            : '';
        host.innerHTML =
            '<div class="alert alert-' + tone + ' alert-dismissible mb-3" role="alert">' +
            '<div><i class="bi bi-cloud-download me-2"></i><strong>series.json refresh</strong>' +
            (when ? ' <span class="text-muted small">' + CLU.escapeHtml(when) + '</span>' : '') + '</div>' +
            '<div>' + result.fixed + ' of ' + result.total + ' corrected' +
            (failed.length ? ', <strong>' + failed.length + ' still need attention</strong>' : '.') +
            (result.error ? ' (' + CLU.escapeHtml(result.error) + ')' : '') + '</div>' +
            list +
            '<button type="button" class="btn-close" id="pf-sj-result-close" aria-label="Dismiss"></button>' +
            '</div>';
        var close = document.getElementById('pf-sj-result-close');
        if (close) close.addEventListener('click', function () {
            sjResultHidden = true;
            host.innerHTML = '';
        });
    }

    function loadSjResult() {
        return fetch('/api/problem-files/refresh-series-json-all/result')
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.success) { sjResultHidden = false; renderSjResult(data.result); }
            })
            .catch(function () { /* advisory */ });
    }

    function confirmRefreshAllSj() {
        var n = openSjCount();
        if (!n) { CLU.showError('There are no series.json entries to refresh.'); return; }
        document.getElementById('pf-sj-all-count').textContent =
            n + ' series.json file' + (n === 1 ? '' : 's');
        showModal('pf-sj-all-modal');
    }

    function startRefreshAllSj() {
        hideModal('pf-sj-all-modal');
        var btn = document.getElementById('pf-refresh-sj-all');
        if (btn) btn.disabled = true;
        postJson('/api/problem-files/refresh-series-json-all').then(function (res) {
            if (!res.ok || !res.data.success) {
                if (btn) btn.disabled = false;
                CLU.showError((res.data && res.data.error) || 'Could not start the refresh');
                return;
            }
            CLU.showToast('series.json', 'Refreshing series.json files\u2026', 'info');
            var opId = res.data.op_id;
            // /api/operation/<id>, never /api/operations (see base.html).
            var timer = CLU.startPoll(function (signal) {
                return fetch('/api/operation/' + encodeURIComponent(opId), { signal: signal })
                    .then(function (r) { return r.json(); })
                    .then(function (data) {
                        var op = data.operation || null;
                        if (op && (op.status === 'running' || op.status === 'queued')) return;
                        clearInterval(timer);
                        if (btn) btn.disabled = false;
                        if (op && op.status === 'error') {
                            CLU.showError('series.json refresh failed');
                        }
                        return loadSjResult().then(function () {
                            showSource('series-json');
                            return refresh();
                        });
                    });
            }, 2000);
        });
    }

    function doDismiss(row, dismissed) {
        return postJson('/api/problem-files/dismiss',
                        { path: row.path, source: row.source, dismissed: dismissed })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError(res.data.error || 'Could not update this entry');
                    return;
                }
                return refresh();
            });
    }

    function doRemove(row) {
        return postJson('/api/problem-files/remove', { path: row.path, source: row.source })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError(res.data.error || 'Could not remove this entry');
                    return;
                }
                return refresh();
            });
    }

    // The viewer can edit or clear ComicInfo.xml, which rewrites the archive. Any
    // such change is a reason to re-read this list (the file may now pass), but
    // not while the modal is open: that would redraw rows under the user's hands.
    var infoChanged = false;

    function openInfo(row) {
        if (!window.CLU || typeof CLU.showCBZInfo !== 'function') {
            CLU.showError('The file information viewer is unavailable.');
            return;
        }
        infoChanged = false;
        CLU.showCBZInfo(row.path, row.filename);
    }

    function bindInfoModal() {
        window._cluCbzInfo = window._cluCbzInfo || {};
        window._cluCbzInfo.onClearComplete = function () { infoChanged = true; };
        window._cluCbzInfo.onMetadataSaved = function () { infoChanged = true; };
        var modal = document.getElementById('cbzInfoModal');
        if (modal) {
            modal.addEventListener('hidden.bs.modal', function () {
                if (infoChanged) { infoChanged = false; refresh(); }
            });
        }
    }

    function confirmRebuild(row) {
        pending = row;
        var c = row.classification || {};
        document.getElementById('pf-rebuild-name').textContent = row.filename;
        document.getElementById('pf-rebuild-warning').innerHTML = c.repairable
            ? 'This is the case rebuild is good at — a RAR archive with a ' +
              '<code>.cbz</code> name. It should come back as a working comic.'
            : 'Rebuilding is <strong>unlikely to fix this</strong>. ' +
              CLU.escapeHtml(c.advice || '') +
              ' If it fails, the file is left exactly as it is now.';
        showModal('pf-rebuild-modal');
    }

    function confirmSalvage(row) {
        pending = row;
        document.getElementById('pf-salvage-name').textContent = row.filename;
        showModal('pf-salvage-modal');
    }

    function pageList(entries) {
        return (entries || []).map(function (e) {
            return e.page ? 'page ' + e.page : e.name;
        }).join(', ');
    }

    function doSalvage(row) {
        CLU.showToast('Salvage rebuild', 'Checking ' + row.filename + '…', 'info');
        return postJson('/api/problem-files/salvage', { path: row.path, source: row.source })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError(res.data.error || 'Salvage rebuild failed');
                    return;
                }
                if (res.data.fixed) {
                    CLU.showSuccess(res.data.message || (row.filename + ' is fixed.'));
                    return celebrateFixed(row).then(refresh);
                }
                var msg = res.data.message || 'The file was left as it was.';
                if (res.data.failed && res.data.failed.length) {
                    msg = 'Could not salvage ' + pageList(res.data.failed) +
                          ' — it does not decode. Use Edit pages to remove it, or ' +
                          'replace the file. The file was left as it was.';
                }
                CLU.showToast('Not salvaged', msg, 'warning');
                return refresh().then(function () { warnStillFailing(row); });
            });
    }

    // The shared CBZ editor (clu-cbz-edit.js). Saving re-checks a listed file
    // server-side, so a re-read afterwards shows whether the row cleared.
    function openEdit(row) {
        var modalEl = document.getElementById('editCBZModal');
        var container = document.getElementById('editInlineContainer');
        if (!modalEl || !container || typeof CLU.sortInlineEditCards !== 'function') {
            CLU.showError('The page editor is unavailable.');
            return;
        }
        container.innerHTML = '<div class="d-flex justify-content-center my-3">' +
            '<span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>' +
            'Unpacking ' + CLU.escapeHtml(row.filename) + '…</div>';
        document.getElementById('editCBZModalText').textContent = 'Editing ' + row.filename;
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
        if (typeof CLU.setupEditModalDropZone === 'function') CLU.setupEditModalDropZone();

        fetch('/edit', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ file_path: row.path })
        })
            .then(function (res) {
                return res.json().catch(function () { return {}; }).then(function (data) {
                    if (!res.ok) throw new Error(data.error || 'Could not open the file for editing.');
                    return data;
                });
            })
            .then(function (data) {
                container.innerHTML = data.modal_body;
                document.getElementById('editInlineFolderName').value = data.folder_name;
                document.getElementById('editInlineZipFilePath').value = data.zip_file_path;
                document.getElementById('editInlineOriginalFilePath').value = data.original_file_path;
                CLU.sortInlineEditCards();
                CLU.initEditModalReorder();
            })
            .catch(function (err) {
                container.innerHTML = '<div class="alert alert-danger" role="alert"><strong>Error:</strong> ' +
                    CLU.escapeHtml(err.message) + '</div>';
                CLU.showError(err.message);
                // A failed open puts the file back, but it may have changed.
                refresh();
            });
    }

    function bindEditModal() {
        window._cluCbzEdit = window._cluCbzEdit || {};
        window._cluCbzEdit.onSaveComplete = function () { refresh(); };
    }

    function confirmDelete(row) {
        // An empty folder holds nothing a rescan or refresh cannot recreate
        // (cvinfo, series.json, folder art), and the server re-checks it is
        // still empty before removing it -- so no confirmation.
        if (row.source === 'empty-folder') {
            doDelete(row);
            return;
        }
        pending = row;
        document.getElementById('pf-delete-name').textContent = row.filename;
        showModal('pf-delete-modal');
    }

    /** Fade out a row already marked table-danger. Resolves when done so the
     *  list is reloaded only after the animation has played. */
    function fadeDeleted(tr) {
        var reduced = window.matchMedia &&
            window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (!tr || reduced) return Promise.resolve();
        tr.classList.add('pf-deleting');
        return new Promise(function (resolve) { setTimeout(resolve, 650); });
    }

    function doDelete(row) {
        // Red at once, so the click visibly landed while the request runs.
        var tr = findTr(row.path, row.source);
        if (tr) tr.classList.add('table-danger');
        return postJson('/api/problem-files/delete', { path: row.path })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    if (tr) tr.classList.remove('table-danger');
                    CLU.showError(res.data.error || 'Delete failed');
                    // A folder that filled up since the scan is
                    // dropped from the list server-side.
                    if (res.status === 409) refresh();
                    return;
                }
                // An empty or cvinfo-only folder is removed outright
                // (helpers/trash.move_to_trash), not trashed.
                CLU.showSuccess(row.filename +
                    (res.data.trashed ? ' moved to trash.' : ' deleted.'));
                return fadeDeleted(tr).then(refresh);
            });
    }

    // ---------------------------------------------------------------------
    // Selection actions
    // ---------------------------------------------------------------------
    //
    // Dismiss, Restore and Remove are database writes: one request, done.
    // Re-check, Refresh and Delete read or move files, so the server runs
    // them as one background job (core/problem_bulk.py) and this page only
    // starts it and follows /api/problem-files/bulk/status. Nothing here
    // depends on the page staying open: a reloaded page finds the run through
    // the same endpoint, and the report stays until it is dismissed.

    var RUN_TEXT = {
        'retry':      { title: 'Re-check', running: 'Re-checking', ok: 'fixed',
                        unchanged: 'still failing', failed: 'could not be checked' },
        'refresh-sj': { title: 'series.json refresh', running: 'Refreshing series.json',
                        ok: 'corrected', unchanged: 'still need attention',
                        failed: 'could not be refreshed' },
        'rebuild':    { title: 'Rebuild', running: 'Rebuilding', ok: 'fixed',
                        unchanged: 'still failing', failed: 'could not be rebuilt' },
        'salvage':    { title: 'Salvage rebuild', running: 'Salvaging', ok: 'fixed',
                        unchanged: 'left as they were', failed: 'could not be salvaged' },
        'delete':     { title: 'Delete', running: 'Deleting', ok: 'deleted',
                        unchanged: 'left as they were', failed: 'could not be deleted' }
    };
    var bulkRunPoll = null;

    function plural(n, one, many) {
        return CLU.formatCount(n) + ' ' + (n === 1 ? one : many);
    }

    function selectionItems(rows) {
        return rows.map(function (row) { return { path: row.path, source: row.source }; });
    }

    function bulkWrite(act, rows) {
        return postJson('/api/problem-files/bulk', { action: act, items: selectionItems(rows) })
            .then(function (res) {
                if (!res.ok || !res.data.success) {
                    CLU.showError((res.data && res.data.error) ||
                        'Could not update the selected entries');
                    return;
                }
                var done = { dismiss: 'dismissed', undismiss: 'restored', remove: 'removed' }[act];
                CLU.showSuccess(plural(res.data.changed, 'entry', 'entries') + ' ' + done + '.');
                clearSelection();
            })
            .catch(function () { CLU.showError('Could not update the selected entries'); })
            .then(refresh);
    }

    /**
     * What the trash would do with these rows (see trash_outlook in
     * helpers/trash.py), or null when the server could not say.
     */
    function trashOutlook(rows) {
        return postJson('/api/problem-files/bulk/delete-check', { items: selectionItems(rows) })
            .then(function (res) { return res.ok && res.data.success ? res.data : null; })
            .catch(function () { return null; });
    }

    /** What to ask before a background action, or null to just start it. */
    function bulkConfirmation(act, rows, outlook) {
        if (act === 'delete') {
            var paths = {};
            rows.forEach(function (row) { paths[row.path] = true; });
            var count = plural(Object.keys(paths).length, 'file or folder', 'files and folders');
            var message = count + ' will be moved to the trash.';
            var note = '';
            if (!outlook) {
                note = 'Anything the trash has no room for is permanently deleted. ';
            } else if (!outlook.enabled) {
                message = count + ' will be permanently deleted. The trash is turned off.';
            } else if (outlook.permanent) {
                message = count + ' (' + CLU.formatFileSize(outlook.size) + ') will be deleted, ' +
                    'and the trash does not have room for all of it.';
                note = 'The trash keeps up to ' + CLU.formatFileSize(outlook.max_size) +
                    '. Items beyond that, from this selection or already in the trash, ' +
                    'are permanently deleted. ';
            }
            return {
                title: 'Delete the selected entries?',
                message: message,
                detail: note +
                    'An empty folder is removed outright, after checking it is still empty. ' +
                    'This runs in the background.',
                confirmText: 'Delete', variant: 'danger'
            };
        }
        if (act === 'refresh-sj') {
            return {
                title: 'Refresh the selected series.json files?',
                message: plural(rows.length, 'series.json file', 'series.json files') +
                    ' will be rewritten from your metadata providers, in the background.',
                detail: 'Fields you edited by hand are kept; only blank ones are filled. ' +
                    'This uses your provider rate limits.',
                confirmText: 'Refresh'
            };
        }
        if (act === 'rebuild' || act === 'salvage') {
            var files = {};
            rows.forEach(function (row) { files[row.path] = true; });
            var n = plural(Object.keys(files).length, 'file', 'files');
            return act === 'rebuild' ? {
                title: 'Rebuild the selected files?',
                message: n + ' will be unpacked and repacked as CBZ, one after another, in the background.',
                detail: 'A file that cannot be rebuilt is left exactly as it is now. ' +
                    'Rebuilding rarely helps where the page data itself is damaged.',
                confirmText: 'Rebuild'
            } : {
                title: 'Salvage the selected files?',
                message: n + ' will be rewritten keeping every damaged page that still decodes, in the background.',
                detail: 'A file with a page that does not decode is left exactly as it is now.',
                confirmText: 'Salvage rebuild'
            };
        }
        return null;
    }

    function bulkStart(act, rows) {
        return (act === 'delete' ? trashOutlook(rows) : Promise.resolve(null)).then(function (outlook) {
            var ask = bulkConfirmation(act, rows, outlook);
            return ask ? CLU.confirm(ask) : true;
        }).then(function (ok) {
            if (!ok) return;
            return postJson('/api/problem-files/bulk', { action: act, items: selectionItems(rows) })
                .then(function (res) {
                    if (!res.ok || !res.data.success) {
                        CLU.showError((res.data && res.data.error) || 'Could not start');
                        return;
                    }
                    clearSelection();
                    // Shown as running before asking: a short run is over by
                    // the first answer, and the list is only re-read when a
                    // run was known to be going.
                    applyBulkStatus({ running: { action: act, total: res.data.total, current: 0 } });
                    return loadBulkStatus();
                })
                .catch(function () { CLU.showError('Could not start'); });
        });
    }

    function runBulk(act) {
        var rows = bulkRowsFor(act);
        if (!rows.length || !BULK[act]) return;
        if (BULK[act].background) bulkStart(act, rows);
        else bulkWrite(act, rows);
    }

    function renderBulkRun(data) {
        var host = document.getElementById('pf-bulk-run');
        if (!host) return;
        var run = data.running, result = data.result;
        if (run) {
            var rt = RUN_TEXT[run.action] || RUN_TEXT.retry;
            host.innerHTML =
                '<div class="alert alert-info d-flex align-items-center py-2 mb-3" role="status">' +
                '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>' +
                '<div class="flex-grow-1">' + CLU.escapeHtml(rt.running) + ' ' +
                CLU.formatCount(Math.min(run.current + 1, run.total)) + ' of ' +
                CLU.formatCount(run.total) + '… ' +
                '<span class="small text-muted">Runs on the server; you can leave this page.</span></div>' +
                '<button type="button" class="btn btn-sm btn-outline-secondary ms-2" id="pf-bulk-stop"' +
                (run.stopping ? ' disabled' : '') + '>' +
                (run.stopping ? 'Stopping…' : 'Stop') + '</button></div>';
            return;
        }
        if (!result) { host.innerHTML = ''; return; }

        var t = RUN_TEXT[result.action] || RUN_TEXT.retry;
        var unchanged = result.unchanged || [], failed = result.failed || [];
        var rest = unchanged.concat(failed);
        var parts = [CLU.formatCount(result.ok) + ' of ' + CLU.formatCount(result.total) + ' ' + t.ok];
        if (unchanged.length) parts.push(CLU.formatCount(unchanged.length) + ' ' + t.unchanged);
        if (failed.length) parts.push(CLU.formatCount(failed.length) + ' ' + t.failed);
        var skipped = result.total - result.done;
        var lost = result.not_in_trash || 0;
        if (lost) parts.push(CLU.formatCount(lost) + ' permanently deleted (not kept in the trash)');
        if (result.stopped && skipped > 0) parts.push(CLU.formatCount(skipped) + ' not reached (stopped)');
        var when = result.finished_at ? new Date(result.finished_at * 1000).toLocaleString() : '';
        var SHOWN = 20;
        var list = rest.length
            ? '<ul class="small mb-0 mt-2">' + rest.slice(0, SHOWN).map(function (f) {
                return '<li class="text-break"><strong>' + CLU.escapeHtml(f.path) + '</strong>' +
                    (f.reason ? ' &mdash; ' + CLU.escapeHtml(f.reason) : '') + '</li>';
            }).join('') +
            (rest.length > SHOWN ? '<li>and ' + CLU.formatCount(rest.length - SHOWN) + ' more</li>' : '') +
            '</ul>'
            : '';
        var tone = result.error || failed.length ? 'danger' : (rest.length || skipped > 0 || lost ? 'warning' : 'success');
        host.innerHTML =
            '<div class="alert alert-' + tone + ' alert-dismissible mb-3" role="alert">' +
            '<div><strong>' + CLU.escapeHtml(t.title) + ' of a selection</strong>' +
            (when ? ' <span class="text-muted small">' + CLU.escapeHtml(when) + '</span>' : '') + '</div>' +
            '<div>' + parts.join(', ') + '.' +
            (result.error ? ' (' + CLU.escapeHtml(result.error) + ')' : '') + '</div>' + list +
            '<button type="button" class="btn-close" id="pf-bulk-run-close" aria-label="Dismiss"></button>' +
            '</div>';
    }

    function stopBulkPoll() {
        if (bulkRunPoll) { clearInterval(bulkRunPoll); bulkRunPoll = null; }
    }

    function applyBulkStatus(data) {
        var was = bulkRunning;
        bulkRunning = data.running || null;
        renderBulkRun(data);
        updateBulkBar();
        if (bulkRunning) {
            if (!bulkRunPoll) {
                bulkRunPoll = CLU.startPoll(function (signal) {
                    return fetch('/api/problem-files/bulk/status', { signal: signal })
                        .then(function (r) { return r.json(); })
                        .then(function (d) { if (d.success) return applyBulkStatus(d); });
                }, 2000, { immediate: false });
            }
            return;
        }
        stopBulkPoll();
        // The run just ended: its rows were fixed, deleted or re-described.
        if (was) return Promise.all([refresh(), loadHealth()]);
    }

    function loadBulkStatus() {
        return fetch('/api/problem-files/bulk/status')
            .then(function (r) { return r.json(); })
            .then(function (d) { if (d.success) return applyBulkStatus(d); })
            .catch(function () { /* the list still works without the banner */ });
    }

    function bindSelection() {
        var tbody = document.getElementById('pf-tbody');
        if (tbody) {
            tbody.addEventListener('change', function (ev) {
                var box = ev.target.closest('.pf-select');
                if (!box) return;
                var row = findRow(box.getAttribute('data-path'),
                                  box.getAttribute('data-source'));
                if (!row) return;
                if (box.checked) selected.set(selKey(row), true);
                else selected.delete(selKey(row));
                var tr = box.closest('tr');
                if (tr) tr.classList.toggle('table-active', box.checked);
                updateBulkBar();
            });
        }

        // Every listed row: what "Show more" has not loaded is not selected.
        var master = document.getElementById('pf-select-all');
        if (master) {
            master.addEventListener('change', function () {
                if (!master.checked) { clearSelection(); return; }
                state.rows.forEach(function (row) { selected.set(selKey(row), true); });
                var boxes = document.querySelectorAll('#pf-tbody .pf-select');
                for (var i = 0; i < boxes.length; i++) {
                    boxes[i].checked = true;
                    var tr = boxes[i].closest('tr');
                    if (tr) tr.classList.add('table-active');
                }
                updateBulkBar();
            });
        }

        var clear = document.getElementById('pf-bulk-clear');
        if (clear) clear.addEventListener('click', clearSelection);

        var bar = document.getElementById('pf-bulk-bar');
        if (bar) {
            bar.addEventListener('click', function (ev) {
                var btn = ev.target.closest('[data-bulk]');
                if (btn && !btn.disabled) runBulk(btn.getAttribute('data-bulk'));
            });
        }

        var runHost = document.getElementById('pf-bulk-run');
        if (runHost) {
            runHost.addEventListener('click', function (ev) {
                if (ev.target.closest('#pf-bulk-stop')) {
                    postJson('/api/problem-files/bulk/stop').then(loadBulkStatus);
                } else if (ev.target.closest('#pf-bulk-run-close')) {
                    runHost.innerHTML = '';
                    postJson('/api/problem-files/bulk/ack');
                }
            });
        }
    }

    function bind() {
        var tbody = document.getElementById('pf-tbody');
        if (tbody) {
            tbody.addEventListener('click', function (ev) {
                var btn = ev.target.closest('[data-act]');
                if (!btn) return;
                var row = findRow(btn.getAttribute('data-path'),
                                  btn.getAttribute('data-source'));
                if (!row) return;
                switch (btn.getAttribute('data-act')) {
                    case 'info':      openInfo(row); break;
                    case 'retry':     doRetry(row); break;
                    case 'refresh-sj': doRefreshSeriesJson(row); break;
                    case 'sources':   openSourceSearch(row); break;
                    case 'dismiss':   doDismiss(row, true); break;
                    case 'undismiss': doDismiss(row, false); break;
                    case 'remove':    doRemove(row); break;
                    case 'rebuild':   confirmRebuild(row); break;
                    case 'salvage':   confirmSalvage(row); break;
                    case 'edit':      openEdit(row); break;
                    case 'delete':    confirmDelete(row); break;
                }
            });
        }

        var banner = document.getElementById('pf-replacements');
        if (banner) {
            banner.addEventListener('click', function (ev) {
                var btn = ev.target.closest('[data-ack],[data-cancel]');
                if (!btn) return;
                postJson('/api/problem-files/replacements/ack', {
                    path: btn.getAttribute('data-path'),
                    cancel: btn.hasAttribute('data-cancel')
                }).then(refresh);
            });
        }

        readUrl();
        CLU.filterBar(document.getElementById('pf-source-filter'), {
            onChange: function (source) {
                state.source = source;
                writeUrl();
                refresh();
            }
        });
        CLU.bindSearch(document.getElementById('pf-search'), function (q) {
            state.query = q;
            writeUrl();
            refresh();
        });

        var dismissed = document.getElementById('pf-show-dismissed');
        if (dismissed) {
            dismissed.addEventListener('change', function () {
                state.includeDismissed = dismissed.checked;
                refresh();
            });
        }

        var refreshBtn = document.getElementById('pf-refresh');
        if (refreshBtn) refreshBtn.addEventListener('click', function () { refresh(); });

        var scanBtn = document.getElementById('pf-scan-seriesjson');
        if (scanBtn) scanBtn.addEventListener('click', scanSeriesJson);
        var emptyBtn = document.getElementById('pf-scan-empty');
        if (emptyBtn) emptyBtn.addEventListener('click', scanEmptyFolders);

        var sjAllBtn = document.getElementById('pf-refresh-sj-all');
        if (sjAllBtn) sjAllBtn.addEventListener('click', confirmRefreshAllSj);
        var sjAllGo = document.getElementById('pf-sj-all-confirm');
        if (sjAllGo) sjAllGo.addEventListener('click', startRefreshAllSj);

        var sourcesGo = document.getElementById('pf-sources-go');
        if (sourcesGo) sourcesGo.addEventListener('click', runSourceSearch);

        var sourcesQuery = document.getElementById('pf-sources-query');
        if (sourcesQuery) {
            sourcesQuery.addEventListener('keydown', function (ev) {
                if (ev.key === 'Enter') { ev.preventDefault(); runSourceSearch(); }
            });
        }

        var rebuildBtn = document.getElementById('pf-rebuild-confirm');
        if (rebuildBtn) {
            rebuildBtn.addEventListener('click', function () {
                hideModal('pf-rebuild-modal');
                if (!pending) return;
                // Same streaming op the File Manager drives, so progress shows
                // up in the header indicator like any other job.
                CLU.executeStreamingOp('single_file', pending.path);
                pending = null;
                // The subprocess records or clears its own row; give it a
                // moment, then re-read rather than guessing the outcome.
                setTimeout(refresh, 4000);
            });
        }

        var salvageBtn = document.getElementById('pf-salvage-confirm');
        if (salvageBtn) {
            salvageBtn.addEventListener('click', function () {
                hideModal('pf-salvage-modal');
                if (!pending) return;
                var row = pending;
                pending = null;
                doSalvage(row);
            });
        }

        var deleteBtn = document.getElementById('pf-delete-confirm');
        if (deleteBtn) {
            deleteBtn.addEventListener('click', function () {
                hideModal('pf-delete-modal');
                if (!pending) return;
                var row = pending;
                pending = null;
                doDelete(row);
            });
        }
    }

    // ---------------------------------------------------------------------
    // Health scan card
    // ---------------------------------------------------------------------
    var healthPoll = null;

    function fmtNumber(n) {
        return Number(n || 0).toLocaleString();
    }

    function renderHealth(h) {
        var line = document.getElementById('pf-health-line');
        if (!line) return;
        var cov = h.coverage || {};
        var dups = h.duplicates || {};
        var parts = [];
        if (!h.last_run_at) {
            // The page subtitle already says what an empty list means.
            parts.push('No scan has run yet');
        } else {
            parts.push('Last scan ' + new Date(h.last_run_at * 1000).toLocaleString());
            parts.push('Checked ' + fmtNumber(cov.checked) + ' of ' + fmtNumber(cov.total) +
                       ' files (' + (cov.pct || 0) + '%)');
            parts.push(fmtNumber(h.integrity_open) + ' damaged');
            parts.push(fmtNumber(dups.exact) + ' exact / ' + fmtNumber(dups.likely) +
                       ' likely duplicate groups');
            parts.push(fmtNumber(h.orphans_open) + ' .cbr beside a .cbz');
            parts.push(fmtNumber(h.empty_folders_open) + ' empty folders');
            if (h.comicinfo && h.comicinfo.total) {
                parts.push(fmtNumber(h.comicinfo.missing) + ' of ' + fmtNumber(h.comicinfo.total) +
                           ' without ComicInfo.xml');
            }
        }
        line.textContent = parts.join(' · ');

        var score = document.getElementById('pf-health-score');
        if (score) {
            if (h.last_run_at) {
                var colour = { green: 'success', amber: 'warning', red: 'danger' }[h.level] || 'secondary';
                score.className = 'badge ms-2 bg-' + colour + (colour === 'warning' ? ' text-dark' : '');
                score.textContent = h.score + '/100';
            } else {
                score.className = 'badge ms-2 d-none';
            }
        }
        var bar = document.getElementById('pf-health-bar');
        if (bar) bar.style.width = (cov.pct || 0) + '%';

        var dupBadge = document.getElementById('pf-health-dups');
        if (dupBadge) {
            var total = (dups.exact || 0) + (dups.likely || 0);
            dupBadge.textContent = total;
            dupBadge.classList.toggle('d-none', !total);
        }

        var enabled = document.getElementById('pf-health-enabled');
        if (enabled) enabled.checked = !!h.enabled;
        var interval = document.getElementById('pf-health-interval');
        if (interval && h.interval_hours) interval.value = String(h.interval_hours);
        var scanBtn = document.getElementById('pf-health-scan');
        if (scanBtn) scanBtn.disabled = !!h.running;
        var stopBtn = document.getElementById('pf-health-stop');
        if (stopBtn) {
            stopBtn.classList.toggle('d-none', !h.running);
            stopBtn.disabled = !!h.stopping;
        }
        healthState.lastRunAt = h.last_run_at || null;
        if (h.running) {
            if (!healthPoll) followHealthScan(null);
        } else if (!healthPoll) {
            setHealthProgress('');
        }
    }

    // What the last summary said, so the end of a scan can be told from a
    // scan that died: last_run_at only moves when a scan finishes.
    var healthState = { lastRunAt: null };

    function setHealthProgress(text) {
        var el = document.getElementById('pf-health-progress');
        if (!el) return;
        el.textContent = text || '';
        el.classList.toggle('d-none', !text);
    }

    function stopHealthPoll() {
        if (healthPoll) clearInterval(healthPoll);
        healthPoll = null;
    }

    // Follow a running scan to its end. opId is the operation to read progress
    // from, or null for a scan this page did not start (the schedule, another
    // tab), which is followed through the summary alone.
    //
    // The operations registry is in memory, so after a restart the operation
    // is simply gone. That used to fall into the success branch: a scan the
    // restart killed was announced as "complete". Now a missing operation is
    // settled by the summary, whose last_run_at moves only when a scan really
    // finishes.
    function followHealthScan(opId) {
        stopHealthPoll();
        var before = healthState.lastRunAt;
        setHealthProgress('Scanning\u2026');

        function finish(op) {
            stopHealthPoll();
            setHealthProgress('');
            return fetch('/api/problem-files/health/summary')
                .then(function (r) { return r.json(); })
                .then(function (h) {
                    if (h.success) renderHealth(h);
                    var finished = h.success && h.last_run_at && h.last_run_at !== before;
                    if (op && op.status === 'error') {
                        CLU.showError('Library health scan failed');
                    } else if (!finished) {
                        CLU.showError('The library health scan was interrupted before it finished. ' +
                            'What it had checked is kept; run it again to continue.');
                    } else if (h.last_batch && h.last_batch.stopped) {
                        CLU.showToast('Library health', 'Scan stopped. Results so far are kept.', 'info');
                    } else {
                        CLU.showSuccess('Library health scan complete');
                    }
                    return refresh();
                });
        }

        healthPoll = CLU.startPoll(function (signal) {
            if (!opId) {
                return fetch('/api/problem-files/health/summary', { signal: signal })
                    .then(function (r) { return r.json(); })
                    .then(function (h) {
                        if (h.success && h.running) return;
                        return finish(null);
                    });
            }
            // /api/operation/<id>, never /api/operations (see base.html).
            return fetch('/api/operation/' + encodeURIComponent(opId), { signal: signal })
                .then(function (r) { return r.json(); })
                .then(function (data) {
                    var op = data.operation || null;
                    if (op && (op.status === 'running' || op.status === 'queued')) {
                        setHealthProgress(op.detail || 'Scanning\u2026');
                        return;
                    }
                    return finish(op);
                });
        }, 2000);
    }

    function stopHealthScan() {
        var btn = document.getElementById('pf-health-stop');
        if (btn) btn.disabled = true;
        postJson('/api/problem-files/health/scan/stop').then(function (res) {
            if (!res.ok || !res.data.success) {
                if (btn) btn.disabled = false;
                CLU.showError((res.data && res.data.error) || 'Could not stop the scan');
                return;
            }
            setHealthProgress('Stopping after the current file\u2026');
        });
    }

    function loadHealth() {
        return fetch('/api/problem-files/health/summary')
            .then(function (r) { return r.json(); })
            .then(function (h) { if (h.success) renderHealth(h); })
            .catch(function () { /* the card is advisory; the list still works */ });
    }

    function loadHealthSettings() {
        return fetch('/api/problem-files/health/settings')
            .then(function (r) { return r.json(); })
            .then(function (s) {
                if (!s.success) return;
                var batch = document.getElementById('pf-health-batch');
                if (batch) {
                    if (!batch.querySelector('option[value="' + s.batch + '"]')) {
                        var opt = document.createElement('option');
                        opt.value = String(s.batch);
                        opt.textContent = String(s.batch);
                        batch.appendChild(opt);
                    }
                    batch.value = String(s.batch);
                }
                var note = document.getElementById('pf-health-note');
                if (note) {
                    note.textContent = 'Reads every comic once, then again every ' +
                        s.recheck_days + ' days. Off by default.';
                }
            })
            .catch(function () {});
    }

    function saveHealthSettings(patch) {
        return postJson('/api/problem-files/health/settings', patch).then(function (res) {
            if (!res.ok || !res.data.success) {
                CLU.showError((res.data && res.data.error) || 'Could not save the setting');
            }
            return loadHealth();
        });
    }

    function runHealthScan() {
        var btn = document.getElementById('pf-health-scan');
        if (btn) btn.disabled = true;
        postJson('/api/problem-files/health/scan').then(function (res) {
            if (!res.ok || !res.data.success) {
                if (btn) btn.disabled = false;
                CLU.showError((res.data && res.data.error) || 'Could not start the scan');
                return;
            }
            var stopBtn = document.getElementById('pf-health-stop');
            if (stopBtn) {
                stopBtn.classList.remove('d-none');
                stopBtn.disabled = false;
            }
            followHealthScan(res.data.op_id);
        });
    }

    function rebuildFileIndex() {
        var btn = document.getElementById('pf-index-rebuild');
        if (btn) btn.disabled = true;
        CLU.showToast('File index', 'Re-reading your library folders…', 'info');
        // Off-request on the server (the walk outlasts the request timeout on a
        // big library), so this follows the operation it started.
        postJson('/api/rebuild-file-index').then(function (res) {
            if (!res.ok || !res.data.success) {
                if (btn) btn.disabled = false;
                CLU.showError((res.data && (res.data.error || res.data.message)) ||
                    'Could not rebuild the file index');
                return;
            }
            var opId = res.data.op_id;
            var poll = CLU.startPoll(function (signal) {
                return fetch('/api/operation/' + encodeURIComponent(opId), { signal: signal })
                    .then(function (r) { return r.json(); })
                    .then(function (data) {
                        var op = data.operation || null;
                        if (op && (op.status === 'running' || op.status === 'queued')) return;
                        clearInterval(poll);
                        if (btn) btn.disabled = false;
                        if (!op) {
                            CLU.showError('The file index rebuild was interrupted before it finished');
                        } else if (op.status === 'error') {
                            CLU.showError('Could not rebuild the file index');
                        } else {
                            CLU.showSuccess('File index rebuilt' + (op.detail ? ': ' + op.detail : ''));
                        }
                        return Promise.all([loadHealth(), refresh()]);
                    });
            }, 2000);
        }).catch(function () {
            if (btn) btn.disabled = false;
            CLU.showError('Could not rebuild the file index');
        });
    }

    function bindHealth() {
        var scanBtn = document.getElementById('pf-health-scan');
        if (scanBtn) scanBtn.addEventListener('click', runHealthScan);
        var moreBtn = document.getElementById('pf-more');
        if (moreBtn) moreBtn.addEventListener('click', showMore);
        var stopBtn = document.getElementById('pf-health-stop');
        if (stopBtn) stopBtn.addEventListener('click', stopHealthScan);
        var rebuildBtn = document.getElementById('pf-index-rebuild');
        if (rebuildBtn) rebuildBtn.addEventListener('click', rebuildFileIndex);
        var enabled = document.getElementById('pf-health-enabled');
        if (enabled) {
            enabled.addEventListener('change', function () {
                saveHealthSettings({ enabled: enabled.checked });
            });
        }
        var interval = document.getElementById('pf-health-interval');
        if (interval) {
            interval.addEventListener('change', function () {
                saveHealthSettings({ interval_hours: parseInt(interval.value, 10) });
            });
        }
        var batch = document.getElementById('pf-health-batch');
        if (batch) {
            batch.addEventListener('change', function () {
                saveHealthSettings({ batch: parseInt(batch.value, 10) });
            });
        }
    }

    function init() {
        if (!document.getElementById('problem-files-app')) return;  // not this page
        bind();
        bindSelection();
        bindInfoModal();
        bindEditModal();
        bindHealth();
        refresh();
        loadSjResult();
        loadBulkStatus();
        loadHealth();
        loadHealthSettings();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
