/**
 * Duplicate Files review page.
 *
 * DOM contract (templates/library_duplicates.html):
 *   #dup-groups, #dup-summary, #dup-show-dismissed, and the modal
 *   #dup-confirm-modal with #dup-confirm-keep / #dup-confirm-trash /
 *   #dup-confirm-go. The row and "Compare" buttons open #cbzDupeModal
 *   (partials/modal_cbz_dupe.html, static/js/clu-cbz-dupe.js).
 *
 * Groups and their members are looked up by index into state.groups, never by
 * a path stored in an attribute: the HTML parser rewrites some bytes inside
 * attribute values, so a path read back out of the DOM is not always the one
 * that went in (see static/js/problem_files.js). The server re-derives and
 * validates the group on every resolve, so a stale page cannot trash a file
 * that is no longer a duplicate.
 */
(function () {
    'use strict';

    var state = { groups: [], includeDismissed: false, pending: null, reloadOnClose: false };

    function formatSize(bytes) {
        var n = Number(bytes || 0);
        var units = ['B', 'KB', 'MB', 'GB', 'TB'];
        var i = 0;
        while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
        return (i === 0 ? n : n.toFixed(1)) + ' ' + units[i];
    }

    function formatDate(epoch) {
        if (!epoch) return '';
        return new Date(epoch * 1000).toLocaleDateString();
    }

    function postJson(url, body) {
        return fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {})
        }).then(function (res) {
            return res.json().catch(function () { return {}; }).then(function (data) {
                return { ok: res.ok, status: res.status, data: data };
            });
        });
    }

    function showModal(id) {
        var el = document.getElementById(id);
        if (el) bootstrap.Modal.getOrCreateInstance(el).show();
    }

    function hideModal(id) {
        var el = document.getElementById(id);
        if (el) bootstrap.Modal.getOrCreateInstance(el).hide();
    }

    function badges(m) {
        var out = '';
        if (m.status === 'damaged') out += ' <span class="badge bg-danger">Damaged</span>';
        out += m.has_comicinfo
            ? ' <span class="badge bg-success">Tagged</span>'
            : ' <span class="badge bg-secondary">No ComicInfo</span>';
        if (m.provider) out += ' <span class="badge bg-light text-dark border">' + CLU.escapeHtml(m.provider) + '</span>';
        // How this copy compares with the one suggested to keep (likely groups).
        if (m.match === 'different') {
            out += ' <span class="badge bg-info text-dark" title="Its cover differs from the suggested copy' +
                ' and they share no pages">Different cover</span>';
        }
        return out;
    }

    // What the library health scan found when it compared the copies' pages
    // and covers. A likely group only; an exact group is identical bytes.
    function verificationBadge(g) {
        if (g.kind !== 'likely') return '';
        if (g.verification === 'verified') {
            return '<span class="badge bg-success me-2" title="The copies share pages, or have the same' +
                ' cover and length">Verified</span>';
        }
        if (g.verification === 'different_covers') {
            return '<span class="badge bg-info text-dark me-2" title="The covers differ and no page is shared.' +
                ' These may be different comics, or variant covers of one issue.">' +
                (String(g.key || '').indexOf('name:') === 0 ? 'Same name' : 'Same tags') +
                ', different covers</span>';
        }
        return '<span class="badge bg-secondary me-2" title="The content of these copies has not been' +
            ' compared">Not verified</span>';
    }

    function evidenceLine(g) {
        var text = g.evidence && g.evidence.summary;
        if (g.kind !== 'likely' || !text) return '';
        return '<div class="card-body py-2 small text-muted border-bottom">' +
            '<i class="bi bi-search me-1"></i>' + CLU.escapeHtml(text) + '</div>';
    }

    // "Trash the rest" is only the obvious next step when the content agrees.
    function isDifferent(g) { return g.verification === 'different_covers'; }

    // A pair opens side by side in #cbzDupeModal; a larger group shows the one
    // file. Every format gets the button: pages and file facts work for a .cbr
    // too, only its ComicInfo cannot be read.
    function infoButton(gi, mi, m, pair) {
        return '<button class="btn btn-sm btn-outline-secondary" data-act="info"' +
            ' data-group="' + gi + '" data-member="' + mi + '"' +
            ' title="' + (pair ? 'Compare these copies' : 'View file details') + '">' +
            '<i class="bi ' + (pair ? 'bi-layout-split' : 'bi-info-circle') + '"></i></button>';
    }

    // "Same pages": every page image is identical, the files are not (one
    // copy is tagged, or was repacked). As certain as an exact group.
    function tierBadge(g) {
        var label = g.kind === 'exact' ? 'Exact' : (g.kind === 'pages' ? 'Same pages' : 'Likely');
        var cls = g.kind === 'likely' ? 'bg-warning text-dark' : 'bg-danger';
        return '<span class="badge ' + cls + ' me-2">' + label + '</span>';
    }

    function renderGroup(g, gi) {
        var pair = g.members.length === 2;
        var rows = g.members.map(function (m, mi) {
            // Nothing is pre-selected when the copies look like different
            // comics: there is no copy to prefer.
            var suggested = m.path === g.keep_suggestion && !isDifferent(g);
            var checked = suggested ? ' checked' : '';
            var why = suggested && g.keep_reason
                ? '<div class="small text-success"><i class="bi bi-check2 me-1"></i>Suggested: ' +
                    CLU.escapeHtml(g.keep_reason) + '</div>'
                : '';
            return '<tr>' +
                '<td class="text-center" style="width:1%;">' +
                    '<input class="form-check-input" type="radio" name="keep-' + gi + '"' +
                    ' data-group="' + gi + '" data-member="' + mi + '"' + checked +
                    ' title="Keep this copy"></td>' +
                '<td><div class="text-break"><strong>' + CLU.escapeHtml(m.name) + '</strong>' +
                    badges(m) + '</div>' +
                    '<div class="small text-muted text-break">' + CLU.escapeHtml(m.folder) + '</div>' + why + '</td>' +
                '<td class="text-nowrap text-end">' + formatSize(m.size) + '</td>' +
                '<td class="text-nowrap">' + formatDate(m.modified_at) + '</td>' +
                '<td class="text-nowrap">' + infoButton(gi, mi, m, pair) + '</td>' +
                '</tr>';
        }).join('');

        var dismissedBadge = '';
        if (g.dismissed) {
            dismissedBadge = g.dismiss_mode === 'scan'
                ? '<span class="badge bg-secondary ms-2" title="Comes back if the next library health scan still finds it">' +
                    'Dismissed until next scan</span>'
                : '<span class="badge bg-secondary ms-2">Marked not duplicates</span>';
        }

        return '<div class="card mb-3" id="dup-card-' + gi + '">' +
            '<div class="card-header d-flex justify-content-between align-items-center flex-wrap gap-2">' +
                '<span>' + tierBadge(g) +
                    verificationBadge(g) +
                    CLU.escapeHtml(g.reason) + dismissedBadge + '</span>' +
                (isDifferent(g) ? '' :
                    '<span class="small text-muted">' + formatSize(g.wasted_bytes) + ' reclaimable</span>') +
            '</div>' +
            evidenceLine(g) +
            '<div class="table-responsive"><table class="table table-sm align-middle mb-0">' +
                '<thead><tr><th>Keep</th><th>File</th><th class="text-end">Size</th><th>Modified</th><th></th></tr></thead>' +
                '<tbody>' + rows + '</tbody></table></div>' +
            '<div class="card-footer d-flex flex-wrap gap-2 justify-content-end">' +
                (pair
                    ? '<button class="btn btn-sm btn-outline-primary me-auto" data-act="compare" data-group="' + gi + '">' +
                        '<i class="bi bi-layout-split me-1"></i>Compare</button>'
                    : '') +
                (g.dismissed
                    ? '<button class="btn btn-sm btn-outline-secondary" data-act="restore" data-group="' + gi + '">' +
                        '<i class="bi bi-eye me-1"></i>Restore</button>'
                    : '<button class="btn btn-sm btn-outline-secondary" data-act="dismiss-scan" data-group="' + gi + '"' +
                        ' title="Already sorted out elsewhere (e.g. the File Manager). Hidden until the next' +
                        ' library health scan, and shown again only if that scan still finds it.">' +
                        '<i class="bi bi-clock-history me-1"></i>Dismiss</button>' +
                      '<button class="btn btn-sm ' + (isDifferent(g) ? 'btn-primary' : 'btn-outline-secondary') +
                        '" data-act="dismiss" data-group="' + gi + '"' +
                        ' title="These are different comics. Hidden for good, unless another copy turns up.">' +
                        '<i class="bi bi-eye-slash me-1"></i>Not duplicates</button>') +
                '<button class="btn btn-sm ' + (isDifferent(g) ? 'btn-outline-danger' : 'btn-danger') +
                    '" data-act="resolve" data-group="' + gi + '">' +
                    '<i class="bi bi-trash me-1"></i>Keep selected, trash the rest</button>' +
            '</div></div>';
    }

    var EMPTY_HTML = '<div class="text-center text-muted py-4"><i class="bi bi-check-circle me-2"></i>Nothing to review.</div>';
    // total: every group the server has; wasted: its figure for all exact
    // groups, loaded or not. Both are adjusted as cards are removed, so the
    // summary stays right without asking the server to regroup.
    var totals = { total: 0, wasted: 0, different: 0 };
    var PAGE_SIZE = 100;

    // Computed from what is still on screen, so a card removed optimistically
    // is reflected without asking the server to re-derive every group.
    function updateSummary() {
        var summary = document.getElementById('dup-summary');
        if (!summary) return;
        var shown = liveCount();
        var more = Math.max(0, totals.total - shown);
        summary.className = 'alert alert-secondary py-2 small';
        summary.textContent = totals.total
            ? (totals.total + ' groups' + (more ? ' (showing ' + shown + ')' : '') +
               ' · ' + formatSize(totals.wasted) + ' in exact and same-pages duplicates' +
               (totals.different ? ' · ' + totals.different + ' with different covers' : ''))
            : 'No duplicates found among the files the health scan has checked so far.';
        var moreBtn = document.getElementById('dup-more');
        if (moreBtn) {
            moreBtn.classList.toggle('d-none', more === 0);
            moreBtn.textContent = 'Show more (' + more + ' left)';
        }
    }

    // The groups on screen that the server still lists. It is also the offset
    // of the next page: a resolved or dismissed group has left the server's
    // list, so counting it would skip one.
    function liveCount() {
        return state.groups.filter(function (g) { return !g.removed; }).length;
    }

    function render(data, append) {
        var host = document.getElementById('dup-groups');
        if (!host) return;
        var page = (data.exact || []).concat(data.likely || []);
        totals = {
            total: Number(data.total_groups || 0),
            wasted: Number(data.wasted_bytes || 0),
            different: Number(data.total_different || 0)
        };
        if (!append) {
            state.groups = page;
            host.innerHTML = page.length ? page.map(renderGroup).join('') : EMPTY_HTML;
        } else {
            var known = {};
            state.groups.forEach(function (g) { if (!g.removed) known[g.id] = true; });
            page = page.filter(function (g) { return !known[g.id]; });
            var base = state.groups.length;
            state.groups = state.groups.concat(page);
            host.insertAdjacentHTML('beforeend', page.map(function (g, i) {
                return renderGroup(g, base + i);
            }).join(''));
        }
        updateSummary();
    }

    function cardEl(gi) { return document.getElementById('dup-card-' + gi); }

    function removeCard(gi) {
        var g = state.groups[gi];
        if (!g.removed) {
            g.removed = true;
            totals.total = Math.max(0, totals.total - 1);
            if (g.kind !== 'likely') totals.wasted = Math.max(0, totals.wasted - Number(g.wasted_bytes || 0));
            if (isDifferent(g)) totals.different = Math.max(0, totals.different - 1);
        }
        var el = cardEl(gi);
        if (el) el.remove();
        updateSummary();
        if (!liveCount()) {
            // Nothing left on screen: the next page, or the empty state.
            if (totals.total > 0) loadMore();
            else document.getElementById('dup-groups').innerHTML = EMPTY_HTML;
        }
    }

    // While a request is in flight the card is dimmed and inert, so a second
    // click cannot send the same group twice.
    function setBusy(gi, busy) {
        var el = cardEl(gi);
        if (!el) return;
        el.style.opacity = busy ? '0.5' : '';
        el.style.pointerEvents = busy ? 'none' : '';
    }

    function fetchPage(offset) {
        var qs = '?offset=' + offset + '&limit=' + PAGE_SIZE +
            (state.includeDismissed ? '&include_dismissed=1' : '');
        return fetch('/api/problem-files/duplicates' + qs)
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (!data.success) throw new Error(data.error || 'Request failed');
                return data;
            });
    }

    // A failed read must not look like "nothing to review": the list is left
    // as it was and the summary says the groups could not be loaded.
    function loadFailed(e) {
        var summary = document.getElementById('dup-summary');
        if (summary) {
            summary.className = 'alert alert-danger py-2 small';
            summary.textContent = 'The duplicate groups could not be loaded. Reload the page to try again.';
        }
        CLU.showError('Could not load duplicates: ' + e.message);
    }

    function load() {
        return fetchPage(0)
            .then(function (data) { render(data, false); })
            .catch(loadFailed);
    }

    function loadMore() {
        var btn = document.getElementById('dup-more');
        if (btn) btn.disabled = true;
        return fetchPage(liveCount())
            .then(function (data) { render(data, true); })
            .catch(loadFailed)
            .then(function () { if (btn) btn.disabled = false; });
    }

    function selectedKeep(gi) {
        var checked = document.querySelector('input[type=radio][data-group="' + gi + '"]:checked');
        return checked ? parseInt(checked.getAttribute('data-member'), 10) : -1;
    }

    // With the trash on, trashing is undoable -- unless the copies outgrow the
    // trash, when move_to_trash evicts them (or older items) for good. So the
    // confirmation is skipped only when every size is known and the copies fit
    // under TRASH_MAX_SIZE_MB together.
    function canSkipConfirm(members) {
        var app = document.getElementById('duplicates-app');
        if (!app || app.getAttribute('data-trash-enabled') !== '1') return false;
        var max = Number(app.getAttribute('data-trash-max-bytes') || 0);
        var total = 0;
        for (var i = 0; i < members.length; i++) {
            var size = Number(members[i].size);
            if (!(size > 0)) return false;
            total += size;
        }
        return max > 0 && total <= max;
    }

    function confirmResolve(gi) {
        var g = state.groups[gi];
        var keepIdx = selectedKeep(gi);
        if (!g || keepIdx < 0) {
            CLU.showError('Choose the copy to keep first.');
            return;
        }
        var keep = g.members[keepIdx].path;
        var trash = g.members.filter(function (m, i) { return i !== keepIdx; })
                             .map(function (m) { return m.path; });
        state.pending = { gi: gi, body: { id: g.id, keep: keep, trash: trash } };
        // The confirmation is never skipped when the scan could not say every
        // copy being trashed is the same comic as the one kept.
        var doubtful = isDifferent(g) || g.members.some(function (m, i) {
            return i !== keepIdx && m.match === 'different';
        });
        if (!doubtful && canSkipConfirm(g.members.filter(function (m, i) { return i !== keepIdx; }))) {
            doResolve();
            return;
        }
        document.getElementById('dup-confirm-keep').textContent = keep;
        var list = document.getElementById('dup-confirm-trash');
        list.innerHTML = trash.map(function (p) { return '<li>' + CLU.escapeHtml(p) + '</li>'; }).join('');
        showModal('dup-confirm-modal');
    }

    function doResolve() {
        var p = state.pending;
        state.pending = null;
        hideModal('dup-confirm-modal');
        if (!p) return;
        var gi = p.gi;
        setBusy(gi, true);
        postJson('/api/problem-files/duplicates/resolve', p.body).then(function (res) {
            var d = res.data || {};
            if (d.success) {
                removeCard(gi);
                CLU.showSuccess('Moved ' + p.body.trash.length + ' file(s) to the trash.');
                return;
            }
            // Anything short of full success: the group may have changed on the
            // server, so show what is really left.
            if (d.error) {
                CLU.showError(d.error);
            } else {
                var failed = (d.results || []).filter(function (r) { return !r.success; });
                CLU.showError(failed.length + ' file(s) could not be trashed: ' +
                              failed.map(function (r) { return r.error; }).join('; '));
            }
            return load();
        }).catch(function () {
            setBusy(gi, false);
            CLU.showError('Could not reach the server.');
        });
    }

    // untilScan: "Dismiss" (resolved elsewhere; back if the next scan still
    // finds it) rather than "Not duplicates" (hidden for good).
    function doDismiss(gi, dismissed, untilScan) {
        var g = state.groups[gi];
        if (!g) return;
        // Update the page now; the server write happens in the background.
        var el = cardEl(gi);
        if (state.includeDismissed) {
            // The group stays listed, so flip it in place (Restore <-> Dismiss).
            g.dismissed = dismissed;
            g.dismiss_mode = dismissed ? (untilScan ? 'scan' : 'not_duplicate') : null;
            if (el) el.outerHTML = renderGroup(g, gi);
        } else {
            removeCard(gi);
        }
        // The paths the user was shown, from state rather than the DOM, so the
        // server can refuse to hide a copy that turned up after the page loaded.
        var seen = g.members.map(function (m) { return m.path; });
        postJson('/api/problem-files/duplicates/dismiss',
                 { id: g.id, dismissed: dismissed, until_scan: !!untilScan, members: seen })
            .then(function (res) {
                var d = res.data || {};
                if (!res.ok || !d.success) {
                    if (d.changed) {
                        CLU.showToast('Group changed',
                            'Another copy has turned up since this page loaded, so it was not dismissed. ' +
                            'The list has been refreshed.', 'warning');
                    } else {
                        CLU.showError(d.error || 'Could not update this group');
                    }
                    return load();
                }
                if (d.gone) {
                    // Fixed elsewhere (e.g. the File Manager) before the click:
                    // nothing left to hide, so the card simply goes.
                    removeCard(gi);
                    CLU.showSuccess('Already resolved: these files are no longer duplicates.');
                } else if (dismissed && untilScan) {
                    CLU.showSuccess('Dismissed. It comes back only if the next library health scan still finds it.');
                }
            })
            .catch(function () {
                CLU.showError('Could not reach the server.');
                return load();
            });
    }

    // A pair is shown side by side (columns in member order); a larger group
    // shows only the clicked file. The only change the viewer can make is a
    // rename, and only for a likely group: those are different comics whose
    // names collide, and the right name is what stops them being found. An
    // exact group is identical bytes, which no rename can change.
    function openInfo(gi, mi) {
        var g = state.groups[gi];
        var m = g && g.members[mi];
        if (!m) return;
        if (!window.CLU || typeof CLU.showCBZDupe !== 'function') {
            CLU.showError('The file comparison viewer is unavailable.');
            return;
        }
        var memberIdx = g.members.length === 2 ? [0, 1] : [mi];
        var keep = selectedKeep(gi);
        var opts = {
            keepIndex: memberIdx.indexOf(keep),
            onKeep: function (col) { keepFromModal(gi, memberIdx[col]); }
        };
        if (g.kind === 'likely') {
            opts.onRename = function (col, name) { return renameMember(gi, memberIdx[col], name); };
            // Two different copies of one issue: build one from the best pages
            // of both. An exact group is identical bytes, so there is nothing to merge.
            var cbz = memberIdx.every(function (i) { return /\.cbz$/i.test(g.members[i].path); });
            if (memberIdx.length === 2 && cbz && typeof CLU.showCBZMerge === 'function') {
                opts.onMerge = function () {
                    CLU.showCBZMerge(g.members[0].path, g.members[1].path, {
                        onComplete: function () { load(); }
                    });
                };
            }
        }
        CLU.showCBZDupe(memberIdx.map(function (i) { return g.members[i]; }), opts);
    }

    // The path comes from state, never the DOM. A rename that clears the group
    // closes the viewer and drops the card; one that does not leaves the viewer
    // open and re-reads the list once it closes, since the group may have changed.
    function renameMember(gi, mi, name) {
        var g = state.groups[gi];
        var m = g && g.members[mi];
        if (!m) return Promise.resolve({ ok: false, error: 'This group is no longer on the page.' });
        return postJson('/api/problem-files/duplicates/rename', { id: g.id, path: m.path, name: name })
            .then(function (res) {
                var d = res.data || {};
                if (!res.ok || !d.success) return { ok: false, error: d.error || 'Could not rename the file.' };
                m.path = d.new_path;
                m.name = d.new_name;
                var modal = document.getElementById('cbzDupeModal');
                if (d.group_gone) {
                    CLU.showSuccess('Renamed to ' + d.new_name + ' — no longer flagged as duplicates.');
                    hideModal('cbzDupeModal');
                    removeCard(gi);
                } else {
                    CLU.showToast('Renamed',
                        'Renamed to ' + d.new_name + ', but these are still flagged as likely duplicates.',
                        'warning');
                    if (modal && !state.reloadOnClose) {
                        state.reloadOnClose = true;
                        modal.addEventListener('hidden.bs.modal', function () {
                            state.reloadOnClose = false;
                            load();
                        }, { once: true });
                    }
                }
                return { ok: true, path: d.new_path, name: d.new_name };
            })
            .catch(function () { return { ok: false, error: 'Could not reach the server.' }; });
    }

    // Select the copy, close the viewer, then ask for the usual confirmation
    // (if one is needed) -- only once the viewer has gone, so two modals never stack.
    function keepFromModal(gi, mi) {
        var radio = document.querySelector('input[type=radio][data-group="' + gi + '"][data-member="' + mi + '"]');
        if (radio) radio.checked = true;
        var el = document.getElementById('cbzDupeModal');
        if (!el || !el.classList.contains('show')) { confirmResolve(gi); return; }
        el.addEventListener('hidden.bs.modal', function () { confirmResolve(gi); }, { once: true });
        hideModal('cbzDupeModal');
    }

    function init() {
        if (!document.getElementById('duplicates-app')) return;
        var host = document.getElementById('dup-groups');
        host.addEventListener('click', function (ev) {
            var btn = ev.target.closest('[data-act]');
            if (!btn) return;
            var gi = parseInt(btn.getAttribute('data-group'), 10);
            if (btn.getAttribute('data-act') === 'info') openInfo(gi, parseInt(btn.getAttribute('data-member'), 10));
            else if (btn.getAttribute('data-act') === 'compare') openInfo(gi, 0);
            else if (btn.getAttribute('data-act') === 'resolve') confirmResolve(gi);
            else if (btn.getAttribute('data-act') === 'dismiss-scan') doDismiss(gi, true, true);
            else if (btn.getAttribute('data-act') === 'dismiss') doDismiss(gi, true, false);
            else if (btn.getAttribute('data-act') === 'restore') doDismiss(gi, false, false);
        });
        var toggle = document.getElementById('dup-show-dismissed');
        if (toggle) {
            toggle.addEventListener('change', function () {
                state.includeDismissed = toggle.checked;
                load();
            });
        }
        var go = document.getElementById('dup-confirm-go');
        if (go) go.addEventListener('click', doResolve);
        var more = document.getElementById('dup-more');
        if (more) more.addEventListener('click', loadMore);
        load();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
