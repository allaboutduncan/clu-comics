# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Comic Library Utilities (CLU) is a Flask-based web application for managing comic book collections. It provides bulk operations for CBZ/CBR files, metadata editing, file renaming, format conversion, and folder monitoring. Designed to run in Docker, it integrates with comic databases (GCD, ComicVine, Metron) for metadata enrichment.

## Development Commands

```bash
python app.py                       # run locally
python -m py_compile <filename.py>  # syntax check
```

Production runs `gunicorn -w 1 --threads 8 --timeout 120 app:app` (see Dockerfile). **The single worker is load-bearing**: the thumbnail in-flight guard and several in-memory claims/cooldowns assume one process.

## Architecture

### Core Application Flow
- **`api.py`**: Creates the Flask app instance and handles download queue/remote downloads
- **`app.py`**: Main application - imports Flask app from `api.py`, registers the blueprints, starts the scheduler and background services, and still defines a minority of routes (config, schedules, thumbnails, `/stream`, GCD). Most routes live in the blueprints under `routes/`. **app.py cannot be imported in tests**, so a new route goes in a blueprint
- **`monitor.py`**: Standalone file watcher for folder monitoring. It runs as a child process of the gunicorn worker while the `monitor_enabled` setting is on, and `core/monitor_supervisor.py` starts and stops it live. The `MONITOR` env var is no longer read. See `.claude/rules/watch-pipeline.md`.

### API v1 docs

/api/v1/docs documents all token protected API routes. To keep the page in sync with the API, edit the ENDPOINTS list at
  routes/api_v1_docs.py:17 whenever a route changes — the test asserts the catalog stays complete.

### `cbz_ops/rename.py` must never import from `app`

`monitor.py` imports that module at the top level **in a separate process where
app.py is not loaded**, so even a try/except-guarded `from app import
update_index_on_move` would *succeed* there and execute all of `app.py` —
starting a second APScheduler and spawning another monitor. So `rename_files`
returns `(old, new)` pairs and `routes/files.rename_directory` follows them,
`reconcile=False` per file with one coalesced `reconcile_wanted_for_series` per
series at the end (a folder of 300 issues must not fire 300 whole-series
recomputes). `rename_file` gets no hook at all: its callers work on WATCH/TARGET
staging files, which sit outside `/data` and which `update_index_on_move` would
decline anyway.

All of this is asserted structurally in
`tests/unit/test_path_reference_hook_sites.py`, because app.py cannot be
imported in tests.

### Data Flow
1. Comics stored in the configured library roots (`libraries` table; `/data` is
   only the default mount). Never hard-code `/data`: a path-less request starts
   at `helpers.library.get_default_library_root()`, containment is
   `is_valid_library_path` / `get_library_for_path`, deletion guards use
   `get_protected_roots()`. `tests/unit/test_no_hardcoded_data_root.py` is the ratchet.
2. Downloads go to `/downloads/temp` then processed to `/downloads/processed`
   - After files are moved *out* of TARGET, a debounced sweep (`schedule_target_cleanup`
     → `helpers.prune_empty_dirs`) removes the empty wrapper folders left behind.
     It never deletes — or descends into — WATCH, TARGET, TRASH or a library root,
     and refuses to run at all if TARGET resolves inside a library. WATCH nested
     inside TARGET is a supported layout.
3. SQLite database and its backups in `CONFIG_DIR` (`/config`); thumbnails and the trash in `CACHE_DIR` (`/cache`)
4. Settings persisted in the `user_preferences` table (`config.ini` is no longer read)

### Function-local imports

> **A function-local import binds the name for the whole function.**
> `from datetime import datetime, timedelta` inside a `try` in
> `scheduled_getcomics_download`'s per-issue loop made `datetime` a local, so a
> `datetime.now()` 236 lines earlier raised `UnboundLocalError` and **every**
> scheduled auto-download died before it searched for anything. The same shape
> in `config_page` made saving Metron credentials a silent no-op, swallowed by
> the surrounding `except Exception: pass`. It is invisible to `py_compile` and
> to an unused-import check, so
> `tests/unit/test_no_shadowed_local_imports.py` asserts it over the AST of
> every module: a function must not read a name it later imports locally. The
> rule is deliberately "reads it *first*" rather than "shadows a module-level
> import" — the latter fires on 81 harmless re-imports and would need an
> allow-list that goes green on the next real one.

### Frontend

#### Themes
Bootswatch themes (26), plus **local themes** that Bootswatch does not ship
(`core/themes.py` `LOCAL_THEMES`: Gruvbox Dark and the four Catppuccin
flavours): stock Bootstrap 5.3.8 + one or more stylesheets under
`static/css/themes/` + a preview image under `static/images/themes/`
(Bootswatch's thumbnail layout, 1000×600, rendered from the theme's real CSS).
Catppuccin is a shared `catppuccin.css` of rules that only read `--ctp-*`
variables, plus a palette file per flavour **generated** by
`tools/build_catppuccin_themes.py` (a test fails if one is stale or edited by
hand). Latte is the only light local theme, and the header navbar is
`data-bs-theme="dark"` on every theme, so local-theme rules must never key on
`[data-bs-theme=dark]`; what differs per flavour is a variable.
`theme_stylesheets()` resolves the `<head>` links for every theme
(`partials/theme_css.html`, shared by `base.html` and `login.html`). Every
theme template global (`bootstrap_theme`, `theme_is_dark`, `theme_stylesheets`,
`theme_previews`...) is injected by one context processor on `auth_bp`, so the
test app renders the same head. Static URLs go through `url_for` — CLU runs
behind `ProxyFix(x_prefix=1)`, so a hardcoded `/static/` breaks on a subpath. A local theme
overrides the *text* side of each colour separately from the *fill* side:
Bootstrap drives `.bg-x` and `.text-x` from one variable, and templates put
white text on fills and coloured text on the dark page.

#### Static asset URLs — `asset()`, never a hand-made `?v=`
JS and CSS in templates are referenced as `{{ asset('js/files.js') }}`
(`routes/auth.py`, token from `core/static_assets.py`: a content hash, memoised
on mtime+size). Never `url_for('static', …)` with a `?v=` of your own: the old
`| random` suffix re-downloaded every script on every render. Only a URL whose
`v` matches the file's current hash is served `public, max-age=31536000,
immutable` (an `after_app_request` hook on `auth_bp`); everything else keeps
werkzeug's `no-cache`. Do not set `SEND_FILE_MAX_AGE_DEFAULT` — it is the
default for every `send_file` in the app (covers, downloads, page images).
`tests/unit/test_static_asset_urls.py` is the ratchet. Images under
`static/images/` stay unversioned.

#### URLs in page scripts — `CLU.url()`, and never a literal `/static/`

CLU runs behind `ProxyFix(x_prefix=1)`, so it can be served at `/clu`. `url_for`
and `asset()` carry that prefix; a script that writes `fetch('/api/x')` does
not. `static/js/clu-url.js` is the **first script** in `base.html` and
`login.html` and reads the prefix from `<meta name="clu-root">`. With a prefix
it wraps `fetch`, `XMLHttpRequest`, `EventSource`, `sendBeacon` and
`window.open`, and an observer rewrites `src`/`href`/`action`/`poster` on
anything added to the document, so existing call sites need no edit. With no
prefix it installs nothing.

- **A navigation is explicit**: `location.href = CLU.url('/reader?...')`. The
  browser lets nothing intercept a location change.
- **An unversioned image is `CLU.staticUrl('images/loading.svg')`** in a
  script and `url_for('static', filename=...)` in a template.
- **A hot image path calls `CLU.url` itself** (`loadThumbnail`, the reader's
  page images): the observer runs one step late, after the browser has started
  the unprefixed request.
- **A link built from a server-side constant is prefixed in the template**
  (`{{ request.script_root }}{{ section.view_all_href }}`).
- `static/manifest.json` uses relative URLs; a static file cannot know the prefix.

`tests/unit/test_subpath_urls.py` (the ratchets, and the shim run under node)
and `tests/routes/test_subpath_pages.py` (every parameterless page rendered
under `/clu`) pin it.

#### Control characters in static assets — always escapes, never raw bytes

Write a control character in JS/CSS/HTML as an escape (`'\0'`), never as a
literal byte. A raw one is invisible in an editor, review and diff, makes `grep`
report the whole file as "Binary file … matches" so it stops being searchable,
and survives every syntax check. One stray raw NUL — in a string used as a DOM
attribute value, where the HTML parser rewrites it to U+FFFD — made every button
on the Library Health page do nothing, with no error anywhere.
`tests/unit/test_static_assets_are_text.py` pins this across
`static/js`, `static/css` and `templates/`.

#### User Feedback — never use native JS dialogs
**Never** use `alert()`, `confirm()`, or `prompt()`. Always use a Bootstrap **Modal**
(confirmations, anything needing a decision or input) or a **Toast** (success,
error, and status messages).

- Confirmations: `await CLU.confirm({title, message, detail, confirmText})`
  (`static/js/clu-confirm.js`, loaded by `base.html`; text only, resolves
  `true` only on the confirm button). Deleting a file or folder is
  `CLU.showDeleteConfirmation()` / the `window._cluDelete` contract
  (`static/js/clu-delete.js` + `partials/modal_delete_confirm.html`). A
  purpose-built modal is for a confirmation that needs more than text.
- Recurring fetches: `CLU.startPoll(fn, intervalMs)` (`base.html`), passing its
  `signal` to `fetch`. Never a bare `setInterval`;
  `tests/unit/test_pollers_are_guarded.py` allow-lists the timers that fetch
  nothing.
- Messages: `CLU.toast(message, type)`, `CLU.showToast(title, message, type)`,
  `CLU.showSuccess()`, `CLU.showError()` from `static/js/clu-toast.js`.
  `base.html` loads it and renders the one container
  (`partials/toast_container.html`) on every page, so a page never includes the
  container or defines its own `showToast`. Messages are text, not HTML.
- Empty states: `empty_state()` from `partials/empty_state.html`
  (`CLU.emptyState()` in page scripts).
- `tests/unit/test_feedback.py` is the ratchet: no local toast, no page-built
  toast container, no `alert()`, `confirm()` or `prompt()`.

## Configuration

**Every setting lives in the `user_preferences` table. `config.ini` is gone.**
`core/settings.py` is the one table (`SETTINGS_SCHEMA`: legacy key → pref name,
type, default, category) and the one accessor. Key settings:
- `WATCH`/`TARGET`: Folder monitoring paths (`get_watch_dir()` / `get_target_dir()`)
- `AUTOCONVERT`: Auto CBR-to-CBZ conversion
- `BOOTSTRAP_THEME`: UI theme name
- API keys: `PIXELDRAIN_API_KEY` is a setting; `COMICVINE_API_KEY` and Metron
  credentials live in `provider_credentials`

Things that look arbitrary and are not:

- **New settings go in `SETTINGS_SCHEMA`.** Read with `get_setting`/`get_bool`/
  `get_int`/`get_list`, write with `set_setting`. Prefs that predate the schema
  keep their names (`enable_custom_rename`, `bootstrap_theme`, `custom_headers`...).
- **Reads are cached for 5s, as one snapshot of every schema pref.** `monitor.py`
  and `api.py` are separate processes; the old 5s mtime poll of `config.ini` is
  gone, and this TTL gives them the same latency with nothing to watch. A failed
  read is *not* cached (`get_user_preference` swallows its errors, so a failure
  looks like "unset"; caching it would pin the defaults for the TTL, and the
  first reads happen during startup). `load_flask_config` invalidates first.
- **Never read a setting into a module constant.** The cbz_ops modules,
  `core/comicinfo.py` and `missing.py` did (`skippedFiles`, `LARGE_FILE_THRESHOLD`,
  `xml_year`...), freezing whatever was stored at import. Ask per call.
- **The `core.config.config` view, `CONFIG_FILE` and the `config.ini` import
  are deleted.** `TestNoNewIniStyleReads` in `tests/unit/test_settings.py`
  fails if a `config.get("SETTINGS", ...)` or an import of one of those names
  comes back. Use `core.settings`; `/cache` and `/data` come from
  `core.config.get_cache_dir()` / `get_data_dir()` (functions, so tests patch one
  name).
- **`core.config.load_config()` only warns.** `api.py` (not to be edited) and
  `monitor.py` call it at import, so the name stays. Releases 7.0 to 7.3
  imported a legacy `config.ini` and renamed it `config.ini.migrated`; a
  `config.ini` still in `/config` means the install skipped them and is running
  on defaults, and that is logged once per process as a WARNING. The file is
  never read. The `MONITOR` env var is not read either.
- **`app.py` re-runs `load_flask_config(app)` right after `init_db()`.**
  `api.py` fills `app.config` at import, before the database exists, so on a
  fresh volume it would otherwise hold defaults (trash, rename pattern...)
  until the next settings save. Asserted structurally.
- **`/config` and `/cache` are fixed paths, not settings and not env vars.**
  The database and backups live on the `/config` volume and thumbnails/trash on
  `/cache`; users mount volumes onto them (`docker-compose.yaml`).
  `core.config.CACHE_DIR` is a constant. (`CONFIG_DIR` still honours an env
  override, which tests and non-Docker dev runs rely on.)
- Asserted in `tests/unit/test_settings.py` (schema covers every legacy key, no
  module writes the ini) and `tests/unit/test_config.py`.

### Trusted-header single sign-on (`core/sso.py`, #860)

Opt-in (`SSO_*` settings, saved only through `/api/admin/sso`). A request whose
TCP peer is a listed proxy and which carries the user header is that user.

- **The peer is `sso.socket_peer()`, never `request.remote_addr`**: ProxyFix
  takes that from `X-Forwarded-For`, which a direct client can write.
- **A header sign-in never sets a session cookie** (it would work around the
  proxy). `_keep_acting_owner_signed_in` skips header users for that reason.
- **`is_login_required()` is True while it is on**, so nothing falls back to
  the implicit owner. A trusted header wins over a session; a refused one is a
  403, not the session's user.
- **Switching it on is refused unless the new settings recognise the saving
  request**, and that user becomes an owner. `CLU_SSO_DISABLED=1` is the way
  back in.
- `users.auth_source='sso'` marks an account the proxy created; only those
  follow the group map. The last owner is never demoted.
- **Not the `custom_headers` setting.** That one is outbound (`core/url_guard.py`)
  and neither reads the other; `/download` stays login-exempt for the extension.
  `/opds`, `/api/v1/` and `/api/insights` never read the headers.
- Tests: `tests/unit/test_sso.py`, `tests/routes/test_sso_login.py`,
  `tests/routes/test_sso_admin.py`.

## Docker Environment

- Base: `python:3.14-slim-bookworm`
- Uses `tini` as PID 1, `gosu` for user switching
- Web scraping uses `cloudscraper` (pure Python). **Chromium ships only as the
  bundled FlareSolverr's browser** (`/opt/flaresolverr`, its own venv, pinned by
  `FLARESOLVERR_VERSION` in the Dockerfile). A Cloudflare challenge is cleared
  by `core.flaresolverr.clear_challenge(url, session)`, which puts the solver's
  cookies and User-Agent on the caller's session so the caller retries its own
  request. FlareSolverr never fetches a payload. What it cannot pass still ends
  as "download manually" (`manual_url`). Rules:
  - `core/flaresolverr_supervisor.py` starts it **on the first challenge**
    (never at boot), from one long-lived thread, and stops it when idle. It
    binds **127.0.0.1 only**, and its own process group dies with the worker
    through `PR_SET_PDEATHSIG` (`core/flaresolverr_launch.py`).
  - Its port is **18191, deliberately not FlareSolverr's default 8191**
    (`FLARESOLVERR_PORT` overrides it). Under `network_mode: service:<vpn>`
    containers share one loopback, and on 8191 the bundled solver and a
    standalone one for Prowlarr killed whichever started second (#782).
  - `/app/chromedriver` is a build-time **pre-patched** copy of the apt driver.
    FlareSolverr hard-codes that path, and patching at runtime fails as PUID.
  - Do not add Playwright or a second browser, and do not route downloads
    through FlareSolverr.
- `entrypoint.sh` handles PUID/PGID permissions
- **`entrypoint.sh` must print before it does anything slow, and must time
  anything that can be slow.** Its first `echo` was once a hundred lines in,
  after every expensive thing it does, so a slow ownership pass was
  indistinguishable from a container that never started — users read a working
  deploy as a broken one. The opening banner is deliberately variable-free: an
  unset variable there aborts under `set -u` and puts us straight back to
  silence.
- **Every `chown`, `chmod` and `find | xargs` in `entrypoint.sh` must be
  guarded** (`|| echo "  note: …"`, not `|| true` — a real mount problem should
  leave a trace). The script runs under `set -euo pipefail`, so an unguarded one
  ends the container with a bare exit code and no message at all: `find` exits 1
  on a traversal error, `xargs` exits 123 on a failed `chown`, and `chown`
  itself returns `EPERM` on a CIFS/NFS bind mount **even for root**.
- Startup cost belongs off the import thread. Gunicorn binds the socket and then
  imports `app:app` in the worker, inside its own `--timeout 120` budget, so
  module-level work delays every request and can get the worker killed and
  respawned. The startup database backup (`quick_check` + MD5 + full deflate)
  runs on a daemon thread for that reason and reuses the integrity result
  computed just above it — see `backup_database(known_integrity=…)`. Asserted in
  `tests/unit/test_startup_blocking_work.py`.

## Key Patterns

### Logging
Use `app_logger` from `core/app_logging.py` for application logs, `monitor_logger` for folder monitoring.

> **INFO is a per-event budget, not a free channel.** The debug package ships
> the last 5,000 lines of each log, and one support report's `app.log` covered
> **eight minutes** because four sites each logged per item rather than per
> operation: the TARGET dump in `process_incoming_wanted_issues` (930 lines, and
> it runs once per *completed download*, not on a schedule), the sitemap
> candidate line (851), the monitor's config banner (770, saying the same thing
> 385 times) and a corrupt archive retried every five minutes (2,416 lines —
> 48% of `monitor.log`). All are DEBUG now, with one summary line at INFO.
>
> Three rules came out of that: a **per-item** line inside a loop is DEBUG and
> the loop reports a count; a banner repeats only when its content **changes**;
> and a condition that cannot change on its own (memory above threshold, a
> provider rate-limiting) is announced on the **transition**, then occasionally
> — never once per poll. A real failure logged at INFO is the opposite mistake,
> and hid the corrupt-archive loop for the whole of that report.

### Database Access

- **`swap_in_database()` (`core/database.py`) is the only way to replace the database file** - restore, compact and salvage all go through it. See `.claude/rules/database-health.md` before touching that area.

```python
from core.database import get_db_connection, db_conn
conn = get_db_connection()
# Always use WAL mode - concurrent reads supported

# Prefer db_conn() in new code -- it closes on every path:
with db_conn() as conn:
    if conn:
        ...
```

The dominant pattern in `core/database.py` puts `conn.close()` *inside* the
`try`, so every swallowed exception leaks a connection to the garbage
collector. That is not cosmetic: a leaked read connection pins a WAL read mark,
which blocks auto-checkpoint, which lets the `-wal` grow without bound. During a
corruption episode *every* call throws, so every call leaks — a feedback loop.
`db_conn()` exists so new code cannot add to it. The ~290 existing sites are
being converted where they are hot, not all at once.

A leaked *write* connection is worse: if the exception lands after Python's
sqlite3 opened its implicit transaction (a UNIQUE violation, say), the
abandoned connection survives the function in a reference cycle **holding the
WAL write lock** until the cyclic GC happens to run. Every other writer burns
its 30s `busy_timeout` and fails. One `UNIQUE constraint failed:
file_index.path` in `update_file_index_entry` produced 93 "database is locked"
failures in twelve minutes (#723). `tests/unit/test_db_write_connection_leaks.py`
is a ratchet on writers that commit without closing in a
`finally`/`db_conn()`: a `BASELINE` for `core/database.py` (lower it when you
convert one) and **zero** in every other module.

## Subsystem notes (`.claude/rules/`)

Detailed design notes for each subsystem live in path-scoped rule files that load automatically when you work on matching files. If a change touches a subsystem below without opening one of its listed files, read its rule file first.

- `.claude/rules/getcomics-sweep.md` - GetComics sweep, split posts and scoring
- `.claude/rules/file-job-queue.md` - File job queue
- `.claude/rules/reading-lists.md` - Reading list sync and reading-list gaps on the Wanted list
- `.claude/rules/target-scan.md` - TARGET scan, series identity and filename matching
- `.claude/rules/series-name-matching.md` - Series-name matching: the three systems, and the one table of filing rules (`core/series_names.py`)
- `.claude/rules/filename-chars.md` - Filesystem-hostile characters (the one sanitizer)
- `.claude/rules/path-references.md` - Path references and deletion hooks
- `.claude/rules/notifications.md` - Notification hook sites and the status page stores
- `.claude/rules/watch-pipeline.md` - WATCH pipeline: archives, name claims, orphan sweep, moves, conversion
- `.claude/rules/scheduled-times.md` - Scheduled job times (UTC everywhere)
- `.claude/rules/issue-badge.md` - Collection grid issue badge and read-status wiring
- `.claude/rules/database-health.md` - Database health, maintenance and repair
- `.claude/rules/problem-files.md` - Library Health, damaged-file replacement and the library health scan
- `.claude/rules/thumbnails.md` - Per-comic thumbnail cache and folder thumbnails
- `.claude/rules/comicvine-db-update.md` - Local ComicVine DB auto-update
- `.claude/rules/metadata.md` - Metadata: Metron auth, collected editions, provenance, series.json, ComicInfo writes
- `.claude/rules/provider-clients.md` - Provider call layer: pace per HTTP send, `GuardedClient`, auth lockout, quota latch
- `.claude/rules/opds.md` - OPDS feeds, page streaming (OPDS-PSE) and the shared page helper

## Project Rules

- **Deleting directories:** any code that removes a directory it did not create must
  first consult `helpers.library.get_protected_roots()` (automated/background work) or
  `is_critical_path()` (user-initiated routes). A sweep that only checks its own root
  is not enough — `is_hidden()` treats any name starting with `.` or `_` as junk, so a
  configured folder can be destroyed via its *parent* without ever being visited.

- Every new route in `routes/` must have a corresponding test in `tests/routes/`.
- Any modification to `cbz_ops/` or file operations must include a pytest fixture check.
- **Verification:** Before finishing any task, run `pytest -n auto -q` and ensure 100% pass rate.
  Parallel (`pytest-xdist`) the full suite takes about 2 minutes; serial it takes about 25. While
  iterating, run only the test files for the area you changed and save the full run for the end.
  A test that walks the repo must skip `.claude` (agent worktrees are full copies of the repo).
- **Maintenance:** If a feature is updated, the corresponding test file MUST be updated in the same PR.
