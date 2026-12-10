/*
 * App Settings (/config): the sidebar, its search, and the per-section Save.
 *
 * The page is one <section class="clu-settings-section"> per sidebar entry
 * (templates/partials/settings_nav.html), one shown at a time. The open one
 * is the URL hash (/config#naming), so a reload, a shared link or a Guided
 * Setup link comes back to it. Hashes of the old tabs still land somewhere.
 *
 * A section's plain settings are inputs tagged data-setting="<key>", saved by
 * saveSettingsSection() through /api/setup/settings, the partial save the
 * Guided Setup uses: only the keys sent are written. The value follows the
 * input, as in static/js/setup-wizard.js: a checkbox is a bool, type=number
 * an int, a radio group the checked radio's value, anything else a string.
 * settingsSectionExtras[id] adds what an input cannot carry (addTo), steps
 * that go to a route of their own (steps), and a hook run after a full
 * success (afterSave). Loaded before config.html's inline script, which
 * fills settingsSectionExtras.
 */
/* exported settingsSectionExtras, saveSettingsSection */
const settingsSectionExtras = {};

(function () {
    'use strict';

    // Tabs this page had before the sidebar, and where their settings went.
    const OLD_HASHES = {
        'download-api': 'direct-downloads',
        'system-perf': 'performance',
        'personalization': 'site-defaults'
    };

    function sections() {
        return Array.from(document.querySelectorAll('.clu-settings-section'));
    }

    function navLinks() {
        return Array.from(document.querySelectorAll('#settingsNav [data-settings-section]'));
    }

    function sectionFromHash() {
        const raw = (window.location.hash || '').slice(1);
        if (!/^[a-z-]+$/.test(raw)) return null;
        const id = OLD_HASHES[raw] || raw;
        const el = document.getElementById(id);
        return el && el.classList.contains('clu-settings-section') ? el : null;
    }

    function show(section, { focus = false } = {}) {
        if (!section) return;
        sections().forEach(s => { s.hidden = s !== section; });
        navLinks().forEach(a => {
            const on = a.dataset.settingsSection === section.id;
            a.classList.toggle('active', on);
            if (on) a.setAttribute('aria-current', 'page');
            else a.removeAttribute('aria-current');
        });
        // replaceState: moving between sections should not fill the Back
        // button's history, and unlike assigning location.hash it does not
        // scroll the page to the section.
        const hash = '#' + section.id;
        if (window.location.hash !== hash) history.replaceState(history.state, '', hash);
        if (focus) {
            const heading = section.querySelector('h2');
            if (heading) {
                heading.setAttribute('tabindex', '-1');
                heading.focus({ preventScroll: true });
            }
            // On a phone the sidebar sits above the section, so bring the
            // section into view; side by side, only scroll back up to it.
            const nav = document.getElementById('settingsNav');
            const content = document.getElementById('settingsContent');
            const stacked = nav && content && content.offsetTop > nav.offsetTop + nav.offsetHeight / 2;
            if (stacked) content.scrollIntoView({ block: 'start' });
            else if (content && content.getBoundingClientRect().top < 0) content.scrollIntoView({ block: 'start' });
        }
        document.dispatchEvent(new CustomEvent('clu:settings-section', { detail: { id: section.id } }));
    }

    // ---- Search: filters the sidebar to the sections whose text matches.

    function sectionText(section) {
        if (!section._searchText) {
            const parts = [section.dataset.sectionTitle || ''];
            section.querySelectorAll('h2, h3, label, .form-text, p').forEach(el => parts.push(el.textContent));
            section._searchText = parts.join(' ').replace(/\s+/g, ' ').toLowerCase();
        }
        return section._searchText;
    }

    function applySearch(query) {
        const q = query.trim().toLowerCase();
        const status = document.getElementById('settingsSearchStatus');
        let shown = 0;
        navLinks().forEach(a => {
            const section = document.getElementById(a.dataset.settingsSection);
            const match = !q || (section && sectionText(section).includes(q));
            a.closest('li').classList.toggle('d-none', !match);
            if (match) shown += 1;
        });
        document.querySelectorAll('#settingsNav [data-nav-group]').forEach(group => {
            const any = group.querySelector('li:not(.d-none) [data-settings-section]');
            group.classList.toggle('d-none', !!q && !any);
        });
        if (!status) return;
        status.classList.toggle('d-none', !q);
        status.textContent = !q ? '' :
            shown === 0 ? 'No section has a setting matching "' + query.trim() + '".' :
            shown === 1 ? '1 section matches.' : shown + ' sections match.';
    }

    // ---- Unsaved changes: a dot on the sidebar entry and a note in the bar.

    function setDirty(section, dirty) {
        const link = document.querySelector('#settingsNav [data-settings-section="' + section.id + '"]');
        const dot = link && link.querySelector('.clu-settings-dirty');
        if (dot) dot.classList.toggle('d-none', !dirty);
        const note = section.querySelector('.clu-settings-save .clu-settings-unsaved');
        if (note) note.classList.toggle('d-none', !dirty);
        section.dataset.dirty = dirty ? '1' : '';
    }

    function watchForEdits(section) {
        // A section without a Save bar saves each record in place.
        if (!section.querySelector('.clu-settings-save')) return;
        const mark = event => {
            if (event.target.closest('.modal')) return;
            setDirty(section, true);
        };
        section.addEventListener('input', mark);
        section.addEventListener('change', mark);
    }

    // ---- The Save of a section.

    function labelFor(section, key) {
        const input = section.querySelector('[data-setting="' + key + '"]');
        if (!input) return key;
        const label = input.id ? section.querySelector('label[for="' + input.id + '"]') : null;
        return label ? label.textContent.replace(/\s+/g, ' ').trim() : key;
    }

    // The section's data-setting values, or { error } for one that cannot be sent.
    function collect(section) {
        const body = {};
        for (const input of section.querySelectorAll('[data-setting]')) {
            const key = input.dataset.setting;
            if (input.type === 'radio') {
                if (input.checked) body[key] = input.value;
            } else if (input.type === 'checkbox') {
                body[key] = input.checked;
            } else if (input.type === 'number') {
                const n = parseInt(input.value, 10);
                if (Number.isNaN(n)) return { error: labelFor(section, key) + ' needs a whole number' };
                body[key] = n;
            } else if (input.tagName === 'TEXTAREA') {
                body[key] = input.value;
            } else {
                body[key] = input.value.trim();
            }
        }
        return { body };
    }

    // The endpoint names the key it refused ("trash_max_size_mb must be...");
    // the reader knows the field by its label.
    function readableError(section, error) {
        const m = /^([a-z_]+) (.*)$/.exec(error || '');
        if (!m) return error;
        const label = labelFor(section, m[1]);
        return label === m[1] ? error : label + ' ' + m[2];
    }

    window.saveSettingsSection = async function (id) {
        const section = document.getElementById(id);
        const layout = document.getElementById('settingsLayout');
        if (!section || !layout) return false;
        const extras = settingsSectionExtras[id] || {};

        const { body, error } = collect(section);
        if (error) {
            CLU.toast('Could not save: ' + error, 'error');
            return false;
        }
        if (extras.addTo) extras.addTo(body);

        const steps = [];
        if (Object.keys(body).length) {
            steps.push([section.dataset.sectionTitle, async () => {
                const failure = await postSettings(layout.dataset.settingsUrl, body);
                return failure ? readableError(section, failure) : null;
            }]);
        }
        if (extras.steps) steps.push(...extras.steps(layout));

        const saved = await runTabSave('save-' + id + '-btn', steps,
            section.dataset.sectionTitle + ' settings saved');
        if (saved && extras.afterSave) extras.afterSave();
        return saved;
    };

    document.addEventListener('DOMContentLoaded', function () {
        if (!document.getElementById('settingsLayout')) return;
        sections().forEach(watchForEdits);
        // Every Save bar goes through runTabSave, which announces a full save.
        document.addEventListener('clu:settings-saved', event => {
            const section = event.target.closest('.clu-settings-section');
            if (section) setDirty(section, false);
        });

        navLinks().forEach(a => a.addEventListener('click', event => {
            event.preventDefault();
            show(document.getElementById(a.dataset.settingsSection), { focus: true });
        }));

        const search = document.getElementById('settingsSearch');
        if (search) {
            search.addEventListener('input', () => applySearch(search.value));
            search.addEventListener('keydown', event => {
                if (event.key === 'Enter') {
                    event.preventDefault();
                    const first = navLinks().find(a => !a.closest('li').classList.contains('d-none'));
                    if (first) show(document.getElementById(first.dataset.settingsSection), { focus: true });
                } else if (event.key === 'Escape') {
                    search.value = '';
                    applySearch('');
                }
            });
        }

        show(sectionFromHash() || sections()[0]);
        // The hash is also the section's id, so on a fresh visit the browser
        // scrolls to it and hides the page header. Keep the top of the page,
        // unless this is a reload (which restores where the reader was) or
        // the reader has started scrolling.
        let readerScrolled = false;
        ['wheel', 'touchstart', 'keydown', 'mousedown'].forEach(type => {
            window.addEventListener(type, () => { readerScrolled = true; }, { once: true, passive: true });
        });
        window.addEventListener('load', () => {
            const nav = performance.getEntriesByType('navigation')[0];
            if (readerScrolled || (nav && nav.type === 'reload') || !sectionFromHash()) return;
            setTimeout(() => { if (!readerScrolled) window.scrollTo(0, 0); }, 0);
        });
    });

    // A link to another section on this page (/config#database) changes only
    // the hash, which does not reload the page.
    window.addEventListener('hashchange', () => show(sectionFromHash()));
})();
