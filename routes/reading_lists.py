from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash, current_app, Response
import requests
import re as re_module
import os
import json
import uuid
import hashlib
import threading
import contextlib
import functools
import time as time_module
from urllib.parse import urlparse
from helpers.paging import DEFAULT_PER_PAGE, PAGE_SIZES, per_page_from
from core.database import (
    create_reading_list,
    add_reading_list_entry,
    add_reading_list_entries,
    get_reading_lists,
    get_reading_lists_page,
    get_reading_list_matching_ids,
    count_reading_lists,
    READING_LIST_DEFAULT_SORT,
    get_reading_list,
    update_reading_list_entry_match,
    delete_reading_list,
    delete_reading_list_entry,
    reorder_reading_list_entries,
    get_user_reading_lists_summary,
    get_file_metadata_for_reading_list,
    search_file_index,
    search_file_index_all_words,
    update_reading_list_thumbnail,
    clear_thumbnail_if_matches_entry,
    update_reading_list_name,
    update_reading_list_description,
    update_reading_list_tags,
    get_all_reading_list_tags,
    update_reading_list_source_version,
    get_reading_lists_with_source,
    set_reading_list_entry_auto_match,
    set_reading_list_track_wanted,
    set_reading_list_exclude_auto_sync,
)
from models.cbl import CBLLoader
from core.metadata_dates import year_of
# Source classification, change tokens and the entry builders live in core so
# the scheduled sweep in app.py -- which tests cannot import -- shares them.
# Imported under their original names: they were defined here first.
from core.reading_list_sync import (
    _convert_github_blob_to_raw,
    _sanitize_html,
    comicvine_issue_to_entry,
    metron_issue_to_entry,
)
import core.reading_list_sync as reading_list_sync
from core.reading_list_match import rematch_entries
import core.cbl_repos as cbl_repos
from models.metron import (
    is_metron_configured,
    get_flask_api,
    fetch_reading_lists,
    fetch_reading_list_detail,
    fetch_reading_list_items,
    fetch_arcs,
    fetch_arc_detail,
    fetch_arc_issues,
    purge_reading_list_cache,
    purge_arc_issues_cache,
)
from models.comicvine import (
    is_comicvine_configured,
    get_cv_api_key,
    fetch_cv_arcs,
    fetch_cv_arc_detail,
    fetch_cv_arc_issues,
)
from core import url_guard
from core.app_logging import app_logger
import core.app_state as app_state
from core.task_registry import TaskRegistry
from core.version import CLU_USER_AGENT

reading_lists_bp = Blueprint('reading_lists', __name__)


@reading_lists_bp.app_template_filter('sanitize_description')
def sanitize_description_filter(value):
    """Render a reading-list description as allow-listed HTML.

    The only way a description reaches a template as markup: the result is
    the sanitizer's output wrapped in ``Markup``, so templates never need (and
    must not use) ``|safe`` on a description. Sanitizing on read as well as on
    write covers rows stored by older versions.
    """
    from markupsafe import Markup
    from core.description_html import sanitize_description_html
    # The argument is the allow-list sanitizer's own output (rebuilt tag by
    # tag, all text escaped), never the stored value itself.
    return Markup(sanitize_description_html(value))  # nosec B704

# In-memory store for background import tasks. Finished tasks are dropped an
# hour after their last poll; it used to keep every task for the process's life.
import_tasks = TaskRegistry()

# GitHub tree cache per repo spec (memory + disk-backed with TTL):
# {spec: {"tree": [...], "fetched_at": float, "truncated": bool}}
_github_tree_cache = {}
_GITHUB_TREE_TTL = 86400  # 24 hours (disk-backed, so safe to keep longer)
# One lock per spec, so a slow repo never holds up a request for another.
_github_tree_locks = {}
_github_tree_locks_guard = threading.Lock()

# Semaphore to limit concurrent batch imports
_import_semaphore = threading.Semaphore(5)

# One import of a given source at a time. Every importer looks for the list
# already imported from its source and creates one only when there is none;
# two imports of one source running together (Import clicked twice) both saw
# "none" and made two lists. The second now waits, finds the first one's list
# and re-syncs it. In-memory, like the semaphore: CLU runs one worker.
# {key: [lock, holders + waiters]}; an entry goes when nobody wants it.
_source_locks = {}
_source_locks_guard = threading.Lock()


@contextlib.contextmanager
def _source_lock(key):
    with _source_locks_guard:
        slot = _source_locks.setdefault(key, [threading.Lock(), 0])
        slot[1] += 1
    try:
        with slot[0]:
            yield
    finally:
        with _source_locks_guard:
            slot[1] -= 1
            if not slot[1]:
                _source_locks.pop(key, None)


def _one_import_per_source(key_of):
    """Run an import worker under the ``_source_lock`` of the source it names.

    ``key_of`` gets the worker's own arguments. Never taken while waiting for
    ``_import_semaphore`` (workers take the semaphore first), so the two
    cannot deadlock.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with _source_lock(key_of(*args, **kwargs)):
                return fn(*args, **kwargs)
        return wrapper
    return decorator


def _cbl_import_key(task_id, content, filename, source, rename_pattern=None):
    """The source's identity, or name + content for an upload (which has none)."""
    identity = reading_list_sync.source_identity(source)
    if identity:
        return identity
    return f"upload:{source}:{hashlib.sha256(content.encode()).hexdigest()}"


def _save_import_entries(list_id, entries):
    """Write an import's matched entries in one transaction.

    Every importer matches first and writes once (#722): a connection per
    issue, five imports at a time, turned one held write lock into a wait of
    30s per issue. Raises on failure so the importer's own handler marks the
    task failed and the change token is never stamped on a list with no
    entries.
    """
    if add_reading_list_entries(list_id, entries) is None:
        raise RuntimeError("Failed to save reading list entries")


# The app's one set of page sizes (helpers/paging.py): each fills whole rows
# of cards at 2, 3, 4 and 6 columns.
READING_LIST_PAGE_SIZES = PAGE_SIZES
READING_LIST_DEFAULT_PER_PAGE = DEFAULT_PER_PAGE
# The size last picked in the select; used when the URL does not say.
READING_LIST_PER_PAGE_COOKIE = 'clu_per_page_reading_lists'


def _reading_list_grid_args():
    """The grid's search, filter, sort and page from the query string.
    Anything the page does not offer falls back to its default."""
    args = request.args
    query = (args.get('q') or '').strip()
    tags = [t for t in args.getlist('tag') if t and t != 'all']
    sort = args.get('sort') or READING_LIST_DEFAULT_SORT
    try:
        page = max(1, int(args.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    # A size saved under the old set (20, 40, 80...) snaps to the nearest one.
    per_page = per_page_from(args.get('per_page'),
                             request.cookies.get(READING_LIST_PER_PAGE_COOKIE),
                             default=READING_LIST_DEFAULT_PER_PAGE)
    return query, tags, sort, page, per_page


@reading_lists_bp.route('/reading-lists')
def index():
    """View all reading lists, one page at a time.

    Every role (including readers) sees lists an admin/clerk imported;
    management actions stay clerk-gated in the template and at the route
    layer. The tag filter, sort and page come from the query string, and
    later changes fetch /api/reading-lists/page.
    """
    query, tags, sort, page, per_page = _reading_list_grid_args()
    total_lists = count_reading_lists()
    all_tags = sorted(get_all_reading_list_tags(), key=lambda t: (t.lower(), t))
    # A tag no list carries any more would filter on something invisible.
    tags = [t for t in tags if t in all_tags]
    result = get_reading_lists_page(tags=tags, sort=sort, page=page, per_page=per_page,
                                    query=query)
    return render_template(
        'reading_lists.html',
        lists=result['lists'],
        grid=result,
        grid_query=query,
        grid_filtered=bool(tags),
        total_lists=total_lists,
        all_tags=all_tags,
        active_tags=tags,
        active_sort=sort,
        page_sizes=READING_LIST_PAGE_SIZES,
        default_per_page=READING_LIST_DEFAULT_PER_PAGE,
        per_page_cookie=READING_LIST_PER_PAGE_COOKIE,
    )


@reading_lists_bp.route('/api/reading-lists/page')
def grid_page():
    """One page of reading-list cards as HTML, for a filter/sort/page change.

    Rendered from the same partial as the full page so the two cannot drift.
    """
    query, tags, sort, page, per_page = _reading_list_grid_args()
    result = get_reading_lists_page(tags=tags, sort=sort, page=page, per_page=per_page,
                                    query=query)
    html = render_template('partials/reading_list_cards.html', lists=result['lists'],
                           grid_query=query, grid_filtered=bool(tags))
    return jsonify({
        'success': True,
        'html': html,
        'total': result['total'],
        # Every list, unnarrowed: the count's "of N" and Delete All. Sent with
        # each page so a create or delete since the page loaded is reflected.
        'all_total': count_reading_lists(),
        'page': result['page'],
        'per_page': result['per_page'],
        'total_pages': result['total_pages'],
    })


@reading_lists_bp.route('/api/reading-lists/ids')
def grid_ids():
    """Every list id matching the search and tag filter, on every page:
    "Select All"."""
    query, tags, _sort, _page, _per_page = _reading_list_grid_args()
    return jsonify({'success': True, 'ids': get_reading_list_matching_ids(tags, query=query)})

@reading_lists_bp.route('/reading-lists/<int:list_id>')
def view_list(list_id):
    """View details of a specific reading list."""
    reading_list = get_reading_list(list_id)
    if not reading_list:
        flash('Reading list not found', 'error')
        return redirect(url_for('reading_lists.index'))

    # Whether Sync has anything to talk to. Computed here rather than in the
    # template so only one place knows the four source schemes.
    syncable = reading_list_sync.is_syncable(reading_list.get('source'))

    return render_template('reading_list_view.html', reading_list=reading_list,
                           syncable=syncable)

@_one_import_per_source(_cbl_import_key)
def process_cbl_import(task_id, content, filename, source, rename_pattern=None):
    """Background worker to process CBL import."""
    op_id = None
    try:
        app_logger.info(f"[Import {task_id[:8]}] Starting import for: {filename}")
        import_tasks[task_id]['status'] = 'processing'
        import_tasks[task_id]['message'] = 'Parsing CBL file...'

        content_hash = hashlib.sha256(content.encode()).hexdigest()
        kind, ident = reading_list_sync.parse_source(source)
        if _reimport_into_existing(
                task_id, source, rename_pattern, kind, ident,
                {"content": content, "filename": filename},
                content_hash, content_hash=content_hash):
            return

        loader = CBLLoader(content, filename=filename, rename_pattern=rename_pattern)

        # Parse entries first (fast - just XML parsing)
        entries = loader.parse_entries()
        loader.prefetch_ids(entries)
        total = len(entries)

        # Extract clean display name from filename
        display_name = filename
        if display_name.endswith('.cbl'):
            display_name = display_name[:-4]

        op_id = app_state.register_operation("import", f"Import: {display_name}", total=total)

        app_logger.info(f"[Import {task_id[:8]}] Parsed {total} entries from CBL")
        import_tasks[task_id]['message'] = f'Matching {total} issues to library...'
        import_tasks[task_id]['total'] = total
        import_tasks[task_id]['processed'] = 0

        # Create reading list
        list_id = create_reading_list(loader.name, source=source, source_hash=content_hash)
        if not list_id:
            app_logger.error(f"[Import {task_id[:8]}] Failed to create reading list")
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Failed to create reading list'
            if op_id:
                app_state.complete_operation(op_id, error=True)
            return

        app_logger.info(f"[Import {task_id[:8]}] Created reading list: {loader.name} (id={list_id})")

        # Match each entry (this is the slow part), then write them all at once
        for i, entry in enumerate(entries):
            entry['matched_file_path'] = loader.match_file(
                entry['series'], entry['issue_number'], entry['volume'], entry['year'],
                **loader.entry_ids(entry)
            )

            # Update progress
            import_tasks[task_id]['processed'] = i + 1
            app_state.update_operation(
                op_id, current=i + 1,
                detail=f"{entry.get('series', '')} #{entry.get('issue_number', '')}"
            )
            if (i + 1) % 10 == 0:
                app_logger.info(f"[Import {task_id[:8]}] Progress: {i + 1}/{total} issues")

        _save_import_entries(list_id, entries)

        # The change token a later sync compares against. Same value as
        # source_hash for a CBL, but it is source_version that gets read.
        # Stamped only once the entries are in, like every other importer.
        update_reading_list_source_version(list_id, content_hash)

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['message'] = f'Imported {total} issues'
        import_tasks[task_id]['list_id'] = list_id
        import_tasks[task_id]['list_name'] = loader.name
        app_state.complete_operation(op_id)
        app_logger.info(f"[Import {task_id[:8]}] Complete: {total} issues imported to '{loader.name}'")

    except Exception as e:
        app_logger.error(f"[Import {task_id[:8]}] Error: {str(e)}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


@reading_lists_bp.route('/api/reading-lists/upload', methods=['POST'])
def upload_list():
    """Upload and parse a CBL file (runs in background)."""
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': 'No file part'})

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': 'No selected file'})

    if file:
        try:
            content = file.read().decode('utf-8')
            filename = file.filename
            app_logger.info(f"Received CBL upload: {filename}")

            # Get rename pattern for matching
            rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')

            # Create task and start background processing
            task_id = str(uuid.uuid4())
            import_tasks[task_id] = {
                'status': 'pending',
                'message': 'Starting import...',
                'processed': 0,
                'total': 0
            }
            app_logger.info(f"Created import task: {task_id[:8]} for {filename}")

            thread = threading.Thread(
                target=process_cbl_import,
                args=(task_id, content, filename, filename, rename_pattern)
            )
            thread.daemon = True
            thread.start()

            return jsonify({
                'success': True,
                'background': True,
                'task_id': task_id,
                'message': 'Import started in background'
            })

        except Exception as e:
            app_logger.error(f"Error starting upload: {str(e)}")
            return jsonify({'success': False, 'message': f'Error: {str(e)}'})

    return jsonify({'success': False, 'message': 'Unknown error'})

@reading_lists_bp.route('/api/reading-lists/import', methods=['POST'])
def import_list():
    """Import a CBL file from a URL (runs in background)."""
    data = request.json
    url = data.get('url')

    if not url:
        return jsonify({'success': False, 'message': 'URL is required'})

    try:
        app_logger.info(f"Importing CBL from URL: {url}")

        # Handle GitHub blob URLs by converting to raw
        converted = _convert_github_blob_to_raw(url)
        if converted != url:
            url = converted
            app_logger.info(f"Converted to raw URL: {url}")

        # The URL is the caller's, so it and every redirect hop must be public.
        with url_guard.guard_session(requests.Session()) as session:
            response = session.get(url, headers={"User-Agent": CLU_USER_AGENT}, timeout=30)
        response.raise_for_status()

        content = response.text
        import_filename = url.split('/')[-1]
        app_logger.info(f"Downloaded CBL file: {import_filename} ({len(content)} bytes)")

        # Get rename pattern for matching
        rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')

        # Create task and start background processing
        task_id = str(uuid.uuid4())
        import_tasks[task_id] = {
            'status': 'pending',
            'message': 'Starting import...',
            'processed': 0,
            'total': 0
        }
        app_logger.info(f"Created import task: {task_id[:8]} for {import_filename}")

        thread = threading.Thread(
            target=process_cbl_import,
            args=(task_id, content, import_filename, url, rename_pattern)
        )
        thread.daemon = True
        thread.start()

        return jsonify({
            'success': True,
            'background': True,
            'task_id': task_id,
            'message': 'Import started in background'
        })

    except url_guard.BlockedURLError as e:
        app_logger.warning(f"Refused to import from URL: {e}")
        return jsonify({'success': False, 'message': f'Error importing from URL: {e}'})
    except requests.RequestException as e:
        # One message for every failure: the status or socket error would tell
        # the caller what is listening at an address only this server can reach.
        app_logger.error(f"Error importing from URL: {e}")
        return jsonify({'success': False,
                        'message': 'Could not download a reading list from that URL. '
                                   'Check the address; the log has the details.'})
    except Exception as e:
        app_logger.error(f"Error importing from URL: {str(e)}")
        return jsonify({'success': False, 'message': f'Error importing from URL: {str(e)}'})

@reading_lists_bp.route('/api/reading-lists/<int:list_id>/map', methods=['POST'])
def map_entry(list_id):
    """Map a reading list entry to a specific file."""
    data = request.json
    entry_id = data.get('entry_id')
    file_path = data.get('file_path')

    if not entry_id:
        return jsonify({'success': False, 'message': 'Entry ID is required'})

    # If clearing mapping, also clear thumbnail if it matches this entry
    if file_path is None:
        clear_thumbnail_if_matches_entry(list_id, entry_id)

    if update_reading_list_entry_match(entry_id, file_path):
        return jsonify({'success': True, 'message': 'Entry mapped successfully'})
    else:
        return jsonify({'success': False, 'message': 'Failed to map entry'})

@reading_lists_bp.route('/api/reading-lists/<int:list_id>/track-wanted', methods=['POST'])
def set_track_wanted(list_id):
    """Opt a reading list into (or out of) the wanted list.

    When on, the list's unmatched entries show on the Wanted page and the
    nightly GetComics sweep searches for them. Off by default: importing a
    300-issue arc must not silently start 300 searches.

    Unlike Want to Read -- which is personal data every role may write -- this
    spends bandwidth and disk, so it sits behind the same clerk/owner gate as
    the rest of this blueprint's mutations (core/auth.py routes a POST under
    /api/reading-lists/ to the "mutation -> clerk" default).
    """
    reading_list = get_reading_list(list_id)
    if not reading_list:
        return jsonify({'success': False, 'message': 'Reading list not found'}), 404

    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled'))

    if not set_reading_list_track_wanted(list_id, enabled):
        return jsonify({'success': False, 'message': 'Failed to update list'}), 500

    return jsonify({
        'success': True,
        'enabled': enabled,
        'message': ('Unmatched issues will be added to your Wanted list'
                    if enabled else 'Removed from your Wanted list'),
    })

@reading_lists_bp.route('/api/reading-lists/<int:list_id>/auto-sync', methods=['POST'])
def set_exclude_auto_sync(list_id):
    """Exclude a reading list from (or return it to) the scheduled sync.

    Users who edit a list by hand had every edit overwritten by the next
    scheduled sync. An excluded list is skipped by ``sync_all``; the manual
    Sync button still works on it. Clerk/owner only, like the other list
    mutations here.
    """
    reading_list = get_reading_list(list_id)
    if not reading_list:
        return jsonify({'success': False, 'message': 'Reading list not found'}), 404

    data = request.get_json(silent=True) or {}
    excluded = bool(data.get('excluded'))

    if not set_reading_list_exclude_auto_sync(list_id, excluded):
        return jsonify({'success': False, 'message': 'Failed to update list'}), 500

    return jsonify({
        'success': True,
        'excluded': excluded,
        'message': ('Excluded from scheduled sync -- your edits will be kept'
                    if excluded else 'Included in scheduled sync'),
    })

@reading_lists_bp.route('/api/reading-lists/<int:list_id>', methods=['DELETE'])
def delete_list(list_id):
    """Delete a reading list."""
    if delete_reading_list(list_id):
        return jsonify({'success': True, 'message': 'Reading list deleted'})
    else:
        return jsonify({'success': False, 'message': 'Failed to delete reading list'})

@reading_lists_bp.route('/api/reading-lists/bulk-delete', methods=['POST'])
def bulk_delete_lists():
    """Delete multiple reading lists. Body: {"ids": [1,2,3]} or {"all": true}."""
    data = request.get_json(silent=True) or {}
    if data.get('all') is True:
        ids = [row['id'] for row in get_reading_lists()]
    else:
        ids = data.get('ids') or []
    if not ids:
        return jsonify({'success': False, 'message': 'No lists specified'}), 400

    deleted, failed = [], []
    for list_id in ids:
        try:
            list_id_int = int(list_id)
        except (TypeError, ValueError):
            failed.append(list_id)
            continue
        if delete_reading_list(list_id_int):
            deleted.append(list_id_int)
        else:
            failed.append(list_id_int)

    return jsonify({
        'success': len(failed) == 0,
        'deleted': deleted,
        'failed': failed,
        'message': f'Deleted {len(deleted)} of {len(ids)} reading lists'
    })

@reading_lists_bp.route('/api/reading-lists/import-status/<task_id>')
def import_status(task_id):
    """Check the status of a background import task."""
    task = import_tasks.get(task_id)
    if not task:
        return jsonify({'success': False, 'message': 'Task not found'})
    import_tasks.touch(task_id)

    return jsonify({
        'success': True,
        'status': task.get('status', 'unknown'),
        'message': task.get('message', ''),
        'processed': task.get('processed', 0),
        'total': task.get('total', 0),
        'list_id': task.get('list_id'),
        'list_name': task.get('list_name'),
        # True when the import found the list already there and updated it.
        'existing': bool(task.get('existing')),
    })

@reading_lists_bp.route('/api/reading-lists/search-file')
def search_file():
    """Search for files to map."""
    query = request.args.get('q', '')
    if not query:
        return jsonify([])

    # The exact text first, then every word in any order -- merged, not one
    # or the other, so a file that keeps a ':' its search term spells ' -'
    # still turns up. Words are split on punctuation for the same reason.
    import re as _re
    words = " ".join(_re.findall(r"\w+", query))
    results = {}
    for row in (search_file_index(query, limit=50) or []) + (
            search_file_index_all_words(words, limit=50) if words else []):
        results.setdefault(row['path'], row)
    results = list(results.values())

    # With the entry's own hints, rank by what the automatic matcher checks:
    # this issue of this series first, a contradicting year last and flagged.
    series = request.args.get('series') or ''
    number = request.args.get('number') or ''
    if series and number:
        results = _rank_map_candidates(
            results, series, number,
            request.args.get('volume') or None, request.args.get('year') or None,
            request.args.get('issue_year') or None,
        )
    return jsonify(results[:20])


def _rank_map_candidates(results, series, number, volume, year, issue_year=None):
    """Order Map Issue search results for one entry, tagging each with
    ``fit``: ``match`` (series, issue and year agree), ``year_mismatch`` (the
    issue, but a different volume's year) or ``None``.

    The years are read exactly as the automatic matcher reads a stored entry
    (``CBLLoader.entry_year_hints``): ``year`` is the issue's year in a CBL but
    the volume's start year in a Metron or ComicVine import, which keep the
    issue's own year in ``issue_year``.
    """
    from models.cbl import (
        CBLLoader, VERDICT_NONE, VERDICT_SCORES, filename_issue_matches,
        year_verdict,
    )
    loader = CBLLoader("<ReadingList><Name>x</Name><Books/></ReadingList>")
    volume_year, issue_years = CBLLoader.entry_year_hints(
        {'volume': volume, 'year': year, 'issue_year': issue_year})

    def rank(row):
        if row.get('type') == 'directory':
            row['fit'] = None
            return (3, 0)
        if not filename_issue_matches(row['name'], series, number):
            row['fit'] = None
            return (2, 0)
        verdict = year_verdict(
            loader._candidate_years(row['path'], number), volume_year, issue_years)
        if verdict == VERDICT_NONE:
            row['fit'] = 'year_mismatch'
            return (1, 0)
        row['fit'] = 'match'
        return (0, -VERDICT_SCORES[verdict])

    return sorted(results, key=rank)


@reading_lists_bp.route('/api/reading-lists/search-term')
def search_term():
    """The Map Issue modal's starting query, built by the same code the
    automatic matcher uses, so the two cannot disagree (#588)."""
    from models.cbl import format_search_term

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN') or '{series_name} {issue_number}'
    term = format_search_term(
        rename_pattern,
        request.args.get('series', ''),
        request.args.get('number', ''),
        request.args.get('volume') or None,
        request.args.get('year') or None,
    )
    return jsonify({'term': term})

@reading_lists_bp.route('/api/reading-lists/<int:list_id>/thumbnail', methods=['POST'])
def set_thumbnail(list_id):
    """Set the thumbnail for a reading list."""
    data = request.json
    file_path = data.get('file_path')

    if not file_path:
        return jsonify({'success': False, 'message': 'File path is required'})

    if update_reading_list_thumbnail(list_id, file_path):
        return jsonify({'success': True, 'message': 'Thumbnail updated'})
    else:
        return jsonify({'success': False, 'message': 'Failed to update thumbnail'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/name', methods=['POST'])
def update_name(list_id):
    """Update the name of a reading list."""
    data = request.json
    name = data.get('name', '').strip()

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})

    if update_reading_list_name(list_id, name):
        return jsonify({'success': True, 'message': 'Name updated'})
    else:
        return jsonify({'success': False, 'message': 'Failed to update name'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/tags', methods=['POST'])
def update_tags(list_id):
    """Update the tags for a reading list."""
    data = request.json
    tags = data.get('tags', [])

    # Ensure tags is a list of strings
    if not isinstance(tags, list):
        return jsonify({'success': False, 'message': 'Tags must be a list'})

    # Clean tags - strip whitespace and remove empty
    tags = [t.strip() for t in tags if isinstance(t, str) and t.strip()]

    if update_reading_list_tags(list_id, tags):
        return jsonify({'success': True, 'message': 'Tags updated'})
    else:
        return jsonify({'success': False, 'message': 'Failed to update tags'})


@reading_lists_bp.route('/api/reading-lists/tags')
def get_tags():
    """Get all unique tags across all reading lists for autocomplete."""
    tags = get_all_reading_list_tags()
    return jsonify({'tags': tags})


@reading_lists_bp.route('/api/reading-lists/create', methods=['POST'])
def create_list():
    """Create an empty reading list."""
    data = request.json
    name = data.get('name', '').strip() if data else ''

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})

    list_id = create_reading_list(name)
    if list_id:
        return jsonify({'success': True, 'list_id': list_id, 'message': 'Reading list created'})
    else:
        return jsonify({'success': False, 'message': 'Failed to create reading list'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/add-entry', methods=['POST'])
def add_entry(list_id):
    """Add an issue to a reading list from a file path, auto-filling metadata from file_index."""
    data = request.json
    file_path = data.get('file_path', '').strip() if data else ''

    if not file_path:
        return jsonify({'success': False, 'message': 'file_path is required'})

    # Look up metadata from file_index
    meta = get_file_metadata_for_reading_list(file_path)

    entry_data = {
        'series': meta.get('ci_series') if meta else None,
        'issue_number': meta.get('ci_number') if meta else None,
        'volume': meta.get('ci_volume') if meta else None,
        'year': meta.get('ci_year') if meta else None,
        # ComicInfo <Year> is the year THIS issue came out, which is exactly
        # what issue_year means -- so record it as such too.
        'issue_year': year_of(meta.get('ci_year')) if meta else None,
        'matched_file_path': file_path,
    }

    # Fallback: extract from filename if no metadata
    if not entry_data['series']:
        basename = os.path.splitext(os.path.basename(file_path))[0]
        entry_data['series'] = basename

    entry_id = add_reading_list_entry(list_id, entry_data)
    if entry_id:
        return jsonify({'success': True, 'entry_id': entry_id, 'message': 'Entry added'})
    else:
        return jsonify({'success': False, 'message': 'Failed to add entry'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/entry/<int:entry_id>', methods=['DELETE'])
def remove_entry(list_id, entry_id):
    """Remove a single entry from a reading list."""
    if delete_reading_list_entry(entry_id):
        return jsonify({'success': True, 'message': 'Entry removed'})
    else:
        return jsonify({'success': False, 'message': 'Failed to remove entry'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/reorder', methods=['POST'])
def reorder_entries(list_id):
    """Reorder entries in a reading list."""
    data = request.json
    entry_ids = data.get('entry_ids', []) if data else []

    if not entry_ids:
        return jsonify({'success': False, 'message': 'entry_ids is required'})

    if reorder_reading_list_entries(list_id, entry_ids):
        return jsonify({'success': True, 'message': 'Entries reordered'})
    else:
        return jsonify({'success': False, 'message': 'Failed to reorder entries'})


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/export')
def export_cbl(list_id):
    """Export a reading list as a CBL XML file."""
    reading_list = get_reading_list(list_id)
    if not reading_list:
        return jsonify({'success': False, 'message': 'Reading list not found'}), 404

    import xml.etree.ElementTree as ET

    root = ET.Element('ReadingList')
    name_el = ET.SubElement(root, 'Name')
    name_el.text = reading_list['name']

    books_el = ET.SubElement(root, 'Books')
    for entry in reading_list.get('entries', []):
        attrs = {}
        if entry.get('series'):
            attrs['Series'] = str(entry['series'])
        if entry.get('issue_number'):
            attrs['Number'] = str(entry['issue_number'])
        if entry.get('volume'):
            attrs['Volume'] = str(entry['volume'])
        if entry.get('year'):
            attrs['Year'] = str(entry['year'])
        ET.SubElement(books_el, 'Book', **attrs)

    xml_str = '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding='unicode')

    safe_name = reading_list['name'].replace(' ', '_').replace('/', '_')
    return Response(
        xml_str,
        mimetype='application/xml',
        headers={'Content-Disposition': f'attachment; filename="{safe_name}.cbl"'}
    )


def _github_cache_dir():
    return current_app.config.get("CACHE_DIR", "/cache") if current_app else "/cache"


def _get_github_tree_cache_path(spec):
    """Disk cache file for one repo spec's tree.

    The readable slug folds every odd character to '_', so ``o/r@dev`` and
    ``o/r_dev`` would share a file; the hash of the spec keeps names unique.
    """
    slug = re_module.sub(r"[^A-Za-z0-9._-]+", "_", spec.lower())
    digest = hashlib.sha256(spec.encode()).hexdigest()[:10]
    return os.path.join(_github_cache_dir(), "github_trees", f"{slug}-{digest}.json")


def _tree_lock(spec):
    with _github_tree_locks_guard:
        return _github_tree_locks.setdefault(spec, threading.Lock())


def _cached_tree(spec, max_age=_GITHUB_TREE_TTL):
    """The cache entry ``{tree, fetched_at, truncated}`` from memory or disk if
    younger than ``max_age`` seconds (None: any age), else None."""
    now = time_module.time()

    def fresh(entry):
        return max_age is None or now - entry.get("fetched_at", 0) < max_age

    entry = _github_tree_cache.get(spec)
    if entry and fresh(entry):
        return entry
    try:
        cache_path = _get_github_tree_cache_path(spec)
        if os.path.exists(cache_path):
            with open(cache_path, "r") as f:
                data = json.load(f)
            # The file records its spec: never serve one repo's tree as another's.
            if data.get("spec") == spec and fresh(data):
                entry = {"tree": data["tree"], "fetched_at": data["fetched_at"],
                         "truncated": bool(data.get("truncated"))}
                _github_tree_cache[spec] = entry
                return entry
    except Exception as e:
        app_logger.debug(f"GitHub tree disk cache read failed for {spec}: {e}")
    return None


def _save_disk_cache(spec, entry):
    try:
        cache_path = _get_github_tree_cache_path(spec)
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w") as f:
            json.dump({"spec": spec, **entry}, f)
    except Exception as e:
        app_logger.debug(f"GitHub tree disk cache write failed for {spec}: {e}")


def _forget_tree(spec):
    _github_tree_cache.pop(spec, None)
    try:
        os.remove(_get_github_tree_cache_path(spec))
    except OSError:
        pass


class GithubTreeError(Exception):
    """A tree fetch failed with a message fit to show the user."""


def _fetch_github_tree(spec):
    """Fetch and filter one repo's tree. Returns (tree, fetched_at, truncated); raises GithubTreeError."""
    try:
        resp = requests.get(
            cbl_repos.tree_api_url(spec),
            timeout=30,
            headers={
                "Accept": "application/vnd.github.v3+json",
                "User-Agent": CLU_USER_AGENT,
            },
        )
    except requests.RequestException as e:
        raise GithubTreeError(f"Could not reach GitHub: {e}") from e
    if resp.status_code == 404:
        raise GithubTreeError(f"{spec}: repository or branch not found (or private)")
    if resp.status_code == 429 or (
            resp.status_code == 403 and str(resp.headers.get("X-RateLimit-Remaining")) == "0"):
        raise GithubTreeError("GitHub rate limit reached; try again later")
    if resp.status_code == 403:
        raise GithubTreeError(f"{spec}: GitHub refused access to this repository")
    if not resp.ok:
        raise GithubTreeError(f"GitHub returned HTTP {resp.status_code}")

    # A 200 can still be a proxy or captive-portal page, or a shape we do not
    # expect; that is a readable failure, not a 500 or a dead prefetch thread.
    try:
        data = resp.json()
        cbl_files = []
        folder_paths = set()
        for item in data.get("tree", []):
            if item["type"] == "blob" and item["path"].lower().endswith(".cbl"):
                cbl_files.append({"path": item["path"], "type": "blob"})
                parts = item["path"].split("/")
                for i in range(1, len(parts)):
                    folder_paths.add("/".join(parts[:i]))
        truncated = bool(data.get("truncated"))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise GithubTreeError(f"{spec}: GitHub sent a response that is not a repository tree") from e

    folders = [{"path": p, "type": "tree"} for p in sorted(folder_paths)]
    tree = folders + sorted(cbl_files, key=lambda x: x["path"])
    return tree, time_module.time(), truncated


def _refresh_github_tree_cache(spec, force=False):
    """Fetch ``spec``'s tree into the memory and disk caches. Thread-safe.

    Returns the cache entry ``{tree, fetched_at, truncated}``; raises GithubTreeError.
    """
    with _tree_lock(spec):
        if not force:
            # Double-check after acquiring lock
            entry = _cached_tree(spec)
            if entry is not None:
                return entry
        tree, fetched_at, truncated = _fetch_github_tree(spec)
        entry = {"tree": tree, "fetched_at": fetched_at, "truncated": truncated}
        _github_tree_cache[spec] = entry
        _save_disk_cache(spec, entry)
        app_logger.info(f"GitHub tree for {spec} refreshed: {len(tree)} items")
        return entry


def prefetch_github_tree(app):
    """Warm every configured repo's tree cache in a background thread at startup."""
    def _worker():
        with app.app_context():
            # Single-repo releases kept one file here; per-repo files replaced it.
            try:
                os.remove(os.path.join(_github_cache_dir(), "github_tree_cache.json"))
            except OSError:
                pass
            for spec in cbl_repos.get_repos():
                try:
                    _refresh_github_tree_cache(spec)
                except Exception as e:  # one bad repo must not stop the rest
                    app_logger.warning(f"GitHub tree prefetch failed for {spec}: {e}")

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()


def _repo_payload(spec):
    name, ref = cbl_repos.split_repo(spec)
    entry = _github_tree_cache.get(spec) or {}
    return {
        "spec": spec,
        "name": name,
        "branch": None if ref == "HEAD" else ref,
        "url": cbl_repos.html_url(spec),
        "fetched_at": entry.get("fetched_at"),
    }


def _requested_repo(value):
    """The configured spec ``value`` names (case-insensitive), the first one
    when ``value`` is blank, or None. Only configured repos are fetched, so
    these endpoints are not a general GitHub proxy."""
    repos = cbl_repos.get_repos()
    if not value:
        return repos[0] if repos else None
    wanted = cbl_repos.normalize_repo(value)
    for spec in repos:
        if wanted and spec.lower() == wanted.lower():
            return spec
    return None


@reading_lists_bp.route('/api/reading-lists/github-repos', methods=['GET'])
def github_repos():
    """The repositories the GitHub browser offers."""
    return jsonify({"success": True,
                    "repos": [_repo_payload(s) for s in cbl_repos.get_repos()],
                    "default": cbl_repos.DEFAULT_REPO})


@reading_lists_bp.route('/api/reading-lists/github-repos', methods=['POST'])
def save_github_repos():
    """Replace the repo list. Body: ``{"repos": ["owner/repo[@branch]" | url, ...]}``."""
    data = request.get_json(silent=True) or {}
    raw = data.get("repos")
    if not isinstance(raw, list):
        return jsonify({"success": False, "message": "repos must be a list"}), 400
    specs = []
    for item in raw:
        spec = cbl_repos.normalize_repo(item if isinstance(item, str) else "")
        if not spec:
            return jsonify({"success": False,
                            "message": f"Not a GitHub repository: {item!r}. "
                                       "Use owner/repo, owner/repo@branch or a github.com URL."}), 400
        if spec.lower() not in (s.lower() for s in specs):
            specs.append(spec)
    before = set(cbl_repos.get_repos())
    if not cbl_repos.set_repos(specs):
        return jsonify({"success": False, "message": "Could not save the repository list"}), 500
    for gone in before - set(specs):
        _forget_tree(gone)
    return jsonify({"success": True, "repos": [_repo_payload(s) for s in specs]})


@reading_lists_bp.route('/api/reading-lists/github-tree')
def github_tree():
    """Proxy endpoint to browse a configured repo's tree.

    ``?repo=owner/repo[@branch]`` picks the repo (default: the first one);
    ``?refresh=1`` bypasses the cache.
    """
    spec = _requested_repo(request.args.get("repo", ""))
    if not spec:
        message = ("No GitHub repositories configured" if not cbl_repos.get_repos()
                   else "Unknown repository")
        return jsonify({"success": False, "message": message}), 404
    force = request.args.get("refresh") in ("1", "true")

    def payload(entry, **extra):
        return jsonify({"success": True, "repo": spec, "tree": entry["tree"],
                        "fetched_at": entry["fetched_at"],
                        "truncated": bool(entry.get("truncated")), **extra})

    if not force:
        entry = _cached_tree(spec)
        if entry is not None:
            return payload(entry)

    try:
        entry = _refresh_github_tree_cache(spec, force=force)
    except GithubTreeError as e:
        app_logger.warning(f"GitHub tree fetch failed for {spec}: {e}")
        # A failed fetch (most often the unauthenticated rate limit) still has
        # the tree it was meant to replace, however old; hand that back with
        # the error. Not only for Refresh: a plain load after the TTL fails
        # the same way, and an old tree beats a repo that cannot be browsed.
        stale = _cached_tree(spec, max_age=None)
        if stale is not None:
            return payload(stale, refresh_error=str(e))
        return jsonify({"success": False, "repo": spec, "message": str(e)}), 502
    return payload(entry)


def _is_repo_cbl_path(path):
    """A relative ``.cbl`` path inside a repo: no empty, '.' or '..' segment."""
    if not isinstance(path, str) or not path.lower().endswith(".cbl") or "\\" in path:
        return False
    return all(seg not in ("", ".", "..") for seg in path.split("/"))


@reading_lists_bp.route('/api/reading-lists/import-batch', methods=['POST'])
def import_batch():
    """Import multiple CBL files from a configured GitHub repo.

    Body: ``{"repo": "owner/repo[@branch]", "files": [path, ...]}``; ``repo``
    defaults to the first configured one.
    """
    data = request.get_json(silent=True) or {}
    files = data.get('files', [])

    if not files:
        return jsonify({'success': False, 'message': 'No files selected'})
    if not isinstance(files, list):
        return jsonify({'success': False, 'message': 'files must be a list'}), 400

    repo = data.get('repo') or ''
    spec = _requested_repo(repo) if isinstance(repo, str) else None
    if not spec:
        return jsonify({'success': False, 'message': 'Unknown repository'}), 400

    # Check every path before starting any thread. A '..' segment would
    # survive quoting and be normalised away by urllib3, reaching another
    # repo on the raw host.
    bad = [p for p in files if not _is_repo_cbl_path(p)]
    if bad:
        return jsonify({'success': False,
                        'message': f'Not a reading list path: {bad[0]!r}'}), 400

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    tasks = []

    # One task per file: the same path twice would be two imports of one list.
    for file_path in dict.fromkeys(files):
        # raw_file_url quotes the path: CBL names carry '#' ("Part #01"),
        # which an unquoted URL reads as a fragment.
        raw_url = cbl_repos.raw_file_url(spec, file_path)
        filename = file_path.split('/')[-1]
        task_id = str(uuid.uuid4())
        import_tasks[task_id] = {
            'status': 'pending',
            'message': 'Queued...',
            'processed': 0,
            'total': 0,
        }

        thread = threading.Thread(
            target=_batch_import_worker,
            args=(task_id, raw_url, filename, rename_pattern),
        )
        thread.daemon = True
        thread.start()

        tasks.append({'task_id': task_id, 'filename': filename})

    return jsonify({'success': True, 'tasks': tasks})


def _batch_import_worker(task_id, url, filename, rename_pattern):
    """Worker that acquires semaphore then downloads and imports a CBL file."""
    _import_semaphore.acquire()
    try:
        import_tasks[task_id]['message'] = 'Downloading...'
        resp = requests.get(url, headers={"User-Agent": CLU_USER_AGENT}, timeout=30)
        resp.raise_for_status()
        content = resp.text
        process_cbl_import(task_id, content, filename, url, rename_pattern)
    except Exception as e:
        app_logger.error(f"[Batch import {task_id[:8]}] Error: {e}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
    finally:
        _import_semaphore.release()


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/sync', methods=['POST'])
def sync_list(list_id):
    """Re-check a reading list against the source it was imported from.

    Every imported source is supported -- a GitHub CBL, a Metron reading list,
    a Metron arc, a ComicVine arc -- through ``core.reading_list_sync``, which
    knows how to ask each one the cheap question "has this moved?".

    The probe runs **in the request** because it is one call and answering "no
    changes" instantly is worth far more than a task id. The rebuild that
    follows a real change does not: resolving a ComicVine arc is one request
    per issue, which would outlast gunicorn's 120s timeout on a long arc. So a
    changed list comes back as a background task, like /rematch.

    POST ``{"force": true}`` to re-sync a list whose token has not moved.
    """
    reading_list = get_reading_list(list_id)
    if not reading_list:
        return jsonify({'success': False, 'message': 'Reading list not found'}), 404

    data = request.get_json(silent=True) or {}
    force = bool(data.get('force'))

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    if not rename_pattern:
        rename_pattern = '{series_name} {issue_number}'

    result = reading_list_sync.probe(reading_list, force=force)
    if not result.ok:
        status = 400 if result.kind is None else 502
        return jsonify({'success': False, 'message': result.error}), status

    if not result.changed:
        # One probe is enough to learn the token of a list imported before the
        # column existed; stamping it now keeps the next sweep cheap.
        if result.token and result.token != result.stored:
            update_reading_list_source_version(list_id, result.token)
        return jsonify({'success': True, 'changed': False, 'message': 'No changes detected'})

    task_id = str(uuid.uuid4())
    import_tasks[task_id] = {
        'status': 'pending',
        'message': 'Queued',
        'processed': 0,
        'total': 0,
    }

    threading.Thread(
        target=process_sync,
        args=(task_id, reading_list, result, rename_pattern),
        daemon=True,
    ).start()

    return jsonify({
        'success': True,
        'changed': True,
        'background': True,
        'task_id': task_id,
    })


def process_sync(task_id, reading_list, result, rename_pattern):
    """Background worker applying a probed change to a reading list."""
    _import_semaphore.acquire()
    try:
        _run_sync(task_id, reading_list, result, rename_pattern)
    finally:
        _import_semaphore.release()


def _run_sync(task_id, reading_list, result, rename_pattern, reimport=False):
    """Apply a probed change to a reading list, reporting through ``task_id``.

    Takes no semaphore itself, because ``_import_semaphore`` is not
    re-entrant and most callers hold it: ``process_sync`` and the batch,
    Metron and ComicVine import workers. A single upload or URL import
    (``upload_list``, ``import_list``) reaches this on its own thread with no
    slot, one thread per request, exactly as its first import runs.
    """
    op_id = None
    try:
        import_tasks[task_id]['status'] = 'processing'
        list_name = reading_list.get('name') or f"List {reading_list['id']}"
        import_tasks[task_id]['message'] = 'Fetching updated list...'
        op_id = app_state.register_operation("import", f"Sync: {list_name}")

        def progress(current, total, detail):
            import_tasks[task_id]['processed'] = current
            import_tasks[task_id]['total'] = total
            import_tasks[task_id]['message'] = f'Matching {total} issues to library...'
            app_state.update_operation(op_id, current=current, total=total, detail=detail)

        outcome = reading_list_sync.apply(reading_list, result, rename_pattern, progress)
        if outcome is None:
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Failed to sync entries'
            app_state.complete_operation(op_id, error=True)
            return

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['list_id'] = reading_list['id']
        import_tasks[task_id]['list_name'] = list_name
        import_tasks[task_id]['added'] = outcome['added']
        import_tasks[task_id]['removed'] = outcome['removed']
        import_tasks[task_id]['existing'] = reimport
        import_tasks[task_id]['message'] = (
            f"Synced: {outcome['added']} added, {outcome['removed']} removed"
        )
        app_state.complete_operation(op_id)
        app_logger.info(
            f"[Sync {task_id[:8]}] '{list_name}': {outcome['added']} added, "
            f"{outcome['removed']} removed"
        )

    except Exception as e:
        app_logger.error(f"[Sync {task_id[:8]}] Error: {e}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


def _reimport_into_existing(task_id, source, rename_pattern, kind, ident, payload,
                            token, content_hash=None):
    """Re-sync the list already imported from ``source`` instead of adding a
    duplicate. Returns True when one existed and the task is finished.

    Every importer calls this once it has made the cheap fetch the sync probe
    would make, and hands that over as the probe's ``payload`` and ``token``,
    so nothing is fetched twice. The sync is forced: a re-import is an
    explicit request, and it is also what repairs a list whose first import
    was cut short (an empty list left by a restart). Hand-mapped entries and
    the list's name are kept, exactly as for the Sync button.
    """
    existing = reading_list_sync.find_existing_list(source, content_hash=content_hash)
    if not existing:
        return False

    app_logger.info(
        f"[Import {task_id[:8]}] '{existing['name']}' (id={existing['id']}) was "
        f"already imported from this source; updating it instead"
    )
    if kind is None:
        if existing.get('source_version'):
            # The same file uploaded twice: nothing to sync, nothing to add.
            import_tasks[task_id].update({
                'status': 'complete', 'existing': True,
                'list_id': existing['id'], 'list_name': existing['name'],
                'message': 'Already imported, unchanged',
            })
            return True
        # source_hash is written with the row and source_version only after
        # the entries: this upload was cut short (or predates the column).
        # Fill it from the uploaded content, which a CBL sync knows how to do.
        kind = reading_list_sync.GITHUB

    result = reading_list_sync.ProbeResult(
        kind=kind, ident=ident, token=token,
        stored=reading_list_sync.stored_token(existing),
        payload=payload, changed=True,
    )
    _run_sync(task_id, existing, result, rename_pattern, reimport=True)
    return True


@reading_lists_bp.route('/api/reading-lists/<int:list_id>/rematch', methods=['POST'])
def rematch_list(list_id):
    """Re-run file matching for every entry in a list.

    The matcher gets stricter over time, but a reading list stores the path it
    picked, so a fix corrects nothing that is already imported. Sync only ever
    covered GitHub sources, which left a Metron list with no way to be
    corrected at all short of deleting and re-importing it -- this is that way.
    """
    reading_list = get_reading_list(list_id)
    if not reading_list:
        return jsonify({'success': False, 'message': 'Reading list not found'}), 404

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    if not rename_pattern:
        rename_pattern = '{series_name} {issue_number}'

    task_id = str(uuid.uuid4())
    import_tasks[task_id] = {
        'status': 'pending',
        'message': 'Queued',
        'processed': 0,
        'total': len(reading_list.get('entries') or []),
    }

    # Off-request: walking the library for every entry of a long list far
    # outlasts gunicorn's 120s timeout.
    threading.Thread(
        target=process_rematch,
        args=(task_id, list_id, rename_pattern),
        daemon=True,
    ).start()

    return jsonify({'success': True, 'background': True, 'task_id': task_id})


def process_rematch(task_id, list_id, rename_pattern):
    """Background worker re-matching every auto-matched entry in a list."""
    op_id = None
    try:
        import_tasks[task_id]['status'] = 'processing'
        reading_list = get_reading_list(list_id)
        if not reading_list:
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Reading list not found'
            return

        list_name = reading_list.get('name') or f'List {list_id}'
        entries = reading_list.get('entries') or []
        total = len(entries)
        op_id = app_state.register_operation("import", f"Re-match: {list_name}", total=total)
        import_tasks[task_id]['total'] = total

        # The matching loop itself lives in core so the nightly sweep, which
        # re-matches tracked lists before deciding what is still wanted, runs
        # the identical pass. app.py cannot be imported in tests.
        def _report(i, _total, entry):
            import_tasks[task_id]['processed'] = i + 1
            app_state.update_operation(
                op_id, current=i + 1,
                detail=f"{entry.get('series')} #{entry.get('issue_number')}"
            )

        counts = rematch_entries(entries, rename_pattern, progress_cb=_report)
        matched = counts['matched']
        cleared = counts['cleared']
        skipped = counts['skipped']

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['list_id'] = list_id
        import_tasks[task_id]['list_name'] = list_name
        import_tasks[task_id]['matched'] = matched
        import_tasks[task_id]['cleared'] = cleared
        import_tasks[task_id]['message'] = (
            f'{matched} matched, {cleared} cleared, {skipped} manual kept'
        )
        app_state.complete_operation(op_id)
        app_logger.info(
            f"[Re-match {task_id[:8]}] '{list_name}': {matched} matched, "
            f"{cleared} cleared, {skipped} manual overrides kept"
        )

    except Exception as e:
        app_logger.error(f"[Re-match {task_id[:8]}] Error: {str(e)}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


@reading_lists_bp.route('/api/reading-lists/metron-browse')
def metron_browse():
    """Browse reading lists from Metron API."""
    if not is_metron_configured():
        return jsonify({
            'success': False,
            'message': 'Metron credentials not configured. Go to Settings to add your Metron API token.'
        })

    api = get_flask_api()
    if not api:
        return jsonify({'success': False, 'message': 'Failed to connect to Metron API'})

    search = request.args.get('search', '').strip()
    params = {"name": search} if search else None

    lists = fetch_reading_lists(api, params)
    return jsonify({'success': True, 'lists': lists})


@reading_lists_bp.route('/api/reading-lists/metron-import', methods=['POST'])
def metron_import():
    """Import reading lists from Metron API."""
    if not is_metron_configured():
        return jsonify({
            'success': False,
            'message': 'Metron credentials not configured.'
        })

    data = request.json
    list_ids = data.get('list_ids', []) if data else []

    if not list_ids:
        return jsonify({'success': False, 'message': 'No lists selected'})

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    app = current_app._get_current_object()
    tasks = []

    for list_id in list_ids:
        task_id = str(uuid.uuid4())
        import_tasks[task_id] = {
            'status': 'pending',
            'message': 'Queued...',
            'processed': 0,
            'total': 0,
        }

        thread = threading.Thread(
            target=_metron_import_worker,
            args=(task_id, list_id, rename_pattern, app),
        )
        thread.daemon = True
        thread.start()

        tasks.append({'task_id': task_id, 'list_id': list_id})

    return jsonify({'success': True, 'tasks': tasks})


def _metron_import_worker(task_id, list_id, rename_pattern, app):
    """Worker that acquires semaphore then imports a Metron reading list."""
    _import_semaphore.acquire()
    try:
        with app.app_context():
            api = get_flask_api(app)
            if not api:
                import_tasks[task_id]['status'] = 'error'
                import_tasks[task_id]['message'] = 'Failed to connect to Metron API'
                return
            process_metron_import(task_id, api, list_id, rename_pattern)
    except Exception as e:
        app_logger.error(f"[Metron import {task_id[:8]}] Error: {e}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
    finally:
        _import_semaphore.release()


@_one_import_per_source(lambda task_id, api, list_id, *a, **k: f"metron-list:{list_id}")
def process_metron_import(task_id, api, list_id, rename_pattern):
    """Background worker to import a reading list from Metron."""
    op_id = None
    try:
        app_logger.info(f"[Metron import {task_id[:8]}] Starting import for list {list_id}")
        import_tasks[task_id]['status'] = 'processing'
        import_tasks[task_id]['message'] = 'Fetching reading list details...'

        source = f"metron://reading-list/{list_id}"
        if reading_list_sync.find_existing_list(source):
            # This will be a re-sync, so it must not be answered from
            # mokkari's 1-day cache (see reading_list_sync.probe). The purge
            # takes the detail and the items the sync reads next.
            purge_reading_list_cache(api=api)

        # Fetch list detail
        detail = fetch_reading_list_detail(api, list_id)
        if not detail:
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = f'Failed to fetch reading list {list_id}'
            return

        if _reimport_into_existing(
                task_id, source, rename_pattern, reading_list_sync.METRON_LIST,
                int(list_id), {"api": api, "detail": detail},
                reading_list_sync.metron_list_token(detail)):
            return

        list_name = detail.get('name', f'Metron List {list_id}')

        # Fetch items
        import_tasks[task_id]['message'] = 'Fetching reading list items...'
        items = fetch_reading_list_items(api, list_id)

        total = len(items)
        op_id = app_state.register_operation("import", f"Import: {list_name}", total=total)

        import_tasks[task_id]['message'] = f'Matching {total} issues to library...'
        import_tasks[task_id]['total'] = total
        import_tasks[task_id]['processed'] = 0

        # Create reading list
        db_list_id = create_reading_list(list_name, source=source)
        if not db_list_id:
            app_logger.error(f"[Metron import {task_id[:8]}] Failed to create reading list")
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Failed to create reading list'
            if op_id:
                app_state.complete_operation(op_id, error=True)
            return

        app_logger.info(f"[Metron import {task_id[:8]}] Created reading list: {list_name} (id={db_list_id})")

        # Store description if available
        description = detail.get('desc') or detail.get('description')
        if description:
            update_reading_list_description(db_list_id, _sanitize_html(description))

        # Create a CBLLoader for match_file() reuse
        loader = CBLLoader(
            "<ReadingList><Name>x</Name><Books/></ReadingList>",
            rename_pattern=rename_pattern,
        )

        # Sort items by order if present
        items.sort(key=lambda x: x.get('order', 0))

        # One batched lookup for the whole list: any issue whose file was
        # tagged from Metron matches on id alone, with no name guessing.
        loader.prefetch_metron_ids([
            (item.get('issue') or {}).get('id') for item in items
        ])

        # Match each entry, then write them all at once
        new_entries = []
        for i, item in enumerate(items):
            issue = item.get('issue', {}) or {}
            entry_data = metron_issue_to_entry(issue, loader)
            new_entries.append(entry_data)

            import_tasks[task_id]['processed'] = i + 1
            app_state.update_operation(
                op_id, current=i + 1,
                detail=f"{entry_data['series']} #{entry_data['issue_number']}"
            )
            if (i + 1) % 10 == 0:
                app_logger.info(f"[Metron import {task_id[:8]}] Progress: {i + 1}/{total} issues")

        _save_import_entries(db_list_id, new_entries)

        # Baseline for the next sync: without it the first check would report
        # every list as changed.
        update_reading_list_source_version(
            db_list_id, reading_list_sync.metron_list_token(detail)
        )

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['message'] = f'Imported {total} issues'
        import_tasks[task_id]['list_id'] = db_list_id
        import_tasks[task_id]['list_name'] = list_name
        app_state.complete_operation(op_id)
        app_logger.info(f"[Metron import {task_id[:8]}] Complete: {total} issues imported to '{list_name}'")

    except Exception as e:
        app_logger.error(f"[Metron import {task_id[:8]}] Error: {str(e)}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


@reading_lists_bp.route('/api/reading-lists/metron-browse-arcs')
def metron_browse_arcs():
    """Browse story arcs from Metron API."""
    if not is_metron_configured():
        return jsonify({
            'success': False,
            'message': 'Metron credentials not configured. Go to Settings to add your Metron API token.'
        })

    api = get_flask_api()
    if not api:
        return jsonify({'success': False, 'message': 'Failed to connect to Metron API'})

    search = request.args.get('search', '').strip()
    page = request.args.get('page', 1, type=int)
    params = {"name": search} if search else None

    result = api.arcs_page(params, page=page)
    return jsonify({'success': True, **result})


@reading_lists_bp.route('/api/reading-lists/metron-import-arcs', methods=['POST'])
def metron_import_arcs():
    """Import story arcs from Metron API as reading lists."""
    if not is_metron_configured():
        return jsonify({
            'success': False,
            'message': 'Metron credentials not configured.'
        })

    data = request.json
    arc_ids = data.get('arc_ids', []) if data else []

    if not arc_ids:
        return jsonify({'success': False, 'message': 'No arcs selected'})

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    app = current_app._get_current_object()
    tasks = []

    for arc_id in arc_ids:
        task_id = str(uuid.uuid4())
        import_tasks[task_id] = {
            'status': 'pending',
            'message': 'Queued...',
            'processed': 0,
            'total': 0,
        }

        thread = threading.Thread(
            target=_metron_arc_import_worker,
            args=(task_id, arc_id, rename_pattern, app),
        )
        thread.daemon = True
        thread.start()

        tasks.append({'task_id': task_id, 'arc_id': arc_id})

    return jsonify({'success': True, 'tasks': tasks})


def _metron_arc_import_worker(task_id, arc_id, rename_pattern, app):
    """Worker that acquires semaphore then imports a Metron story arc."""
    _import_semaphore.acquire()
    try:
        with app.app_context():
            api = get_flask_api(app)
            if not api:
                import_tasks[task_id]['status'] = 'error'
                import_tasks[task_id]['message'] = 'Failed to connect to Metron API'
                return
            process_metron_arc_import(task_id, api, arc_id, rename_pattern)
    except Exception as e:
        app_logger.error(f"[Metron arc import {task_id[:8]}] Error: {e}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
    finally:
        _import_semaphore.release()


@_one_import_per_source(lambda task_id, api, arc_id, *a, **k: f"metron-arc:{arc_id}")
def process_metron_arc_import(task_id, api, arc_id, rename_pattern):
    """Background worker to import a story arc from Metron."""
    op_id = None
    try:
        app_logger.info(f"[Metron arc import {task_id[:8]}] Starting import for arc {arc_id}")
        import_tasks[task_id]['status'] = 'processing'
        import_tasks[task_id]['message'] = 'Fetching story arc details...'

        # Fetch arc detail
        detail = fetch_arc_detail(api, arc_id)
        if not detail:
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = f'Failed to fetch story arc {arc_id}'
            return

        arc_name = detail.get('name', f'Metron Arc {arc_id}')

        source = f"metron://arc/{arc_id}"
        if reading_list_sync.find_existing_list(source):
            # A re-sync must see the arc as it is now, not mokkari's cached copy.
            purge_arc_issues_cache(arc_id, api=api)

        # Fetch issues
        import_tasks[task_id]['message'] = 'Fetching story arc issues...'
        issues = fetch_arc_issues(api, arc_id)

        if _reimport_into_existing(
                task_id, source, rename_pattern, reading_list_sync.METRON_ARC,
                int(arc_id), {"api": api, "issues": issues},
                reading_list_sync.metron_arc_token(issues)):
            return

        total = len(issues)
        op_id = app_state.register_operation("import", f"Import: {arc_name}", total=total)

        import_tasks[task_id]['message'] = f'Matching {total} issues to library...'
        import_tasks[task_id]['total'] = total
        import_tasks[task_id]['processed'] = 0

        # Create reading list
        db_list_id = create_reading_list(arc_name, source=source)
        if not db_list_id:
            app_logger.error(f"[Metron arc import {task_id[:8]}] Failed to create reading list")
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Failed to create reading list'
            if op_id:
                app_state.complete_operation(op_id, error=True)
            return

        app_logger.info(f"[Metron arc import {task_id[:8]}] Created reading list: {arc_name} (id={db_list_id})")

        # Store description if available
        description = detail.get('desc') or detail.get('description')
        if description:
            update_reading_list_description(db_list_id, _sanitize_html(description))

        # Create a CBLLoader for match_file() reuse
        loader = CBLLoader(
            "<ReadingList><Name>x</Name><Books/></ReadingList>",
            rename_pattern=rename_pattern,
        )

        # One batched id lookup for the whole arc (see process_metron_import).
        loader.prefetch_metron_ids([issue.get('id') for issue in issues])

        # Match each entry — arc issues are BaseIssue objects directly
        new_entries = []
        for i, issue in enumerate(issues):
            entry_data = metron_issue_to_entry(issue, loader)
            new_entries.append(entry_data)

            import_tasks[task_id]['processed'] = i + 1
            app_state.update_operation(
                op_id, current=i + 1,
                detail=f"{entry_data['series']} #{entry_data['issue_number']}"
            )
            if (i + 1) % 10 == 0:
                app_logger.info(f"[Metron arc import {task_id[:8]}] Progress: {i + 1}/{total} issues")

        _save_import_entries(db_list_id, new_entries)

        # An arc's own `modified` does not move when an issue joins it, so the
        # baseline is a fingerprint of the membership instead.
        update_reading_list_source_version(
            db_list_id, reading_list_sync.metron_arc_token(issues)
        )

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['message'] = f'Imported {total} issues'
        import_tasks[task_id]['list_id'] = db_list_id
        import_tasks[task_id]['list_name'] = arc_name
        app_state.complete_operation(op_id)
        app_logger.info(f"[Metron arc import {task_id[:8]}] Complete: {total} issues imported to '{arc_name}'")

    except Exception as e:
        app_logger.error(f"[Metron arc import {task_id[:8]}] Error: {str(e)}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


@reading_lists_bp.route('/api/reading-lists/cv-browse-arcs')
def cv_browse_arcs():
    """Browse or search story arcs from ComicVine API."""
    if not is_comicvine_configured():
        return jsonify({
            'success': False,
            'message': 'ComicVine API key not configured. Go to Settings to add your ComicVine API key.'
        })

    api_key = get_cv_api_key()
    if not api_key:
        return jsonify({'success': False, 'message': 'ComicVine API key not found'})

    search = request.args.get('search', '').strip()
    arcs = fetch_cv_arcs(api_key, search=search if search else None)
    return jsonify({'success': True, 'arcs': arcs})


@reading_lists_bp.route('/api/reading-lists/cv-import-arcs', methods=['POST'])
def cv_import_arcs():
    """Import story arcs from ComicVine API as reading lists."""
    if not is_comicvine_configured():
        return jsonify({
            'success': False,
            'message': 'ComicVine API key not configured.'
        })

    data = request.json
    arc_ids = data.get('arc_ids', []) if data else []

    if not arc_ids:
        return jsonify({'success': False, 'message': 'No arcs selected'})

    rename_pattern = current_app.config.get('CUSTOM_RENAME_PATTERN', '{series_name} {issue_number}')
    app = current_app._get_current_object()
    tasks = []

    for arc_id in arc_ids:
        task_id = str(uuid.uuid4())
        import_tasks[task_id] = {
            'status': 'pending',
            'message': 'Queued...',
            'processed': 0,
            'total': 0,
        }

        thread = threading.Thread(
            target=_cv_arc_import_worker,
            args=(task_id, arc_id, rename_pattern, app),
        )
        thread.daemon = True
        thread.start()

        tasks.append({'task_id': task_id, 'arc_id': arc_id})

    return jsonify({'success': True, 'tasks': tasks})


def _cv_arc_import_worker(task_id, arc_id, rename_pattern, app):
    """Worker that acquires semaphore then imports a ComicVine story arc."""
    _import_semaphore.acquire()
    try:
        with app.app_context():
            api_key = get_cv_api_key(app)
            if not api_key:
                import_tasks[task_id]['status'] = 'error'
                import_tasks[task_id]['message'] = 'ComicVine API key not found'
                return
            process_cv_arc_import(task_id, api_key, arc_id, rename_pattern)
    except Exception as e:
        app_logger.error(f"[CV arc import {task_id[:8]}] Error: {e}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
    finally:
        _import_semaphore.release()


@_one_import_per_source(lambda task_id, api_key, arc_id, *a, **k: f"comicvine-arc:{arc_id}")
def process_cv_arc_import(task_id, api_key, arc_id, rename_pattern):
    """Background worker to import a story arc from ComicVine."""
    op_id = None
    try:
        app_logger.info(f"[CV arc import {task_id[:8]}] Starting import for arc {arc_id}")
        import_tasks[task_id]['status'] = 'processing'
        import_tasks[task_id]['message'] = 'Fetching story arc details...'

        # Fetch arc detail
        detail = fetch_cv_arc_detail(api_key, arc_id)
        if not detail:
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = f'Failed to fetch story arc {arc_id}'
            return

        source = f"comicvine://arc/{arc_id}"
        if _reimport_into_existing(
                task_id, source, rename_pattern, reading_list_sync.COMICVINE_ARC,
                int(arc_id), {"api_key": api_key, "detail": detail},
                reading_list_sync.comicvine_arc_token(detail)):
            return

        arc_name = detail.get('name', f'ComicVine Arc {arc_id}')

        # Fetch resolved issues
        import_tasks[task_id]['message'] = 'Fetching and resolving story arc issues...'
        issues = fetch_cv_arc_issues(api_key, arc_id)

        total = len(issues)
        op_id = app_state.register_operation("import", f"Import: {arc_name}", total=total)

        import_tasks[task_id]['message'] = f'Matching {total} issues to library...'
        import_tasks[task_id]['total'] = total
        import_tasks[task_id]['processed'] = 0

        # Create reading list
        db_list_id = create_reading_list(arc_name, source=source)
        if not db_list_id:
            app_logger.error(f"[CV arc import {task_id[:8]}] Failed to create reading list")
            import_tasks[task_id]['status'] = 'error'
            import_tasks[task_id]['message'] = 'Failed to create reading list'
            if op_id:
                app_state.complete_operation(op_id, error=True)
            return

        app_logger.info(f"[CV arc import {task_id[:8]}] Created reading list: {arc_name} (id={db_list_id})")

        # Store description if available
        description = detail.get('description')
        if description:
            update_reading_list_description(db_list_id, _sanitize_html(description))

        # Create a CBLLoader for match_file() reuse
        loader = CBLLoader(
            "<ReadingList><Name>x</Name><Books/></ReadingList>",
            rename_pattern=rename_pattern,
        )

        # One batched id lookup for the whole arc.
        loader.prefetch_cv_ids([issue.get('issue_id') for issue in issues])

        # Match each entry, then write them all at once
        new_entries = []
        for i, issue in enumerate(issues):
            entry_data = comicvine_issue_to_entry(issue, loader)
            new_entries.append(entry_data)

            import_tasks[task_id]['processed'] = i + 1
            app_state.update_operation(
                op_id, current=i + 1,
                detail=f"{entry_data['series']} #{entry_data['issue_number']}"
            )
            if (i + 1) % 10 == 0:
                app_logger.info(f"[CV arc import {task_id[:8]}] Progress: {i + 1}/{total} issues")

        _save_import_entries(db_list_id, new_entries)

        # Baseline from the one call that already knows the arc membership; a
        # later sync re-reads it without paying per issue again.
        update_reading_list_source_version(
            db_list_id, reading_list_sync.comicvine_arc_token(detail)
        )

        import_tasks[task_id]['status'] = 'complete'
        import_tasks[task_id]['message'] = f'Imported {total} issues'
        import_tasks[task_id]['list_id'] = db_list_id
        import_tasks[task_id]['list_name'] = arc_name
        app_state.complete_operation(op_id)
        app_logger.info(f"[CV arc import {task_id[:8]}] Complete: {total} issues imported to '{arc_name}'")

    except Exception as e:
        app_logger.error(f"[CV arc import {task_id[:8]}] Error: {str(e)}")
        import_tasks[task_id]['status'] = 'error'
        import_tasks[task_id]['message'] = str(e)
        if op_id:
            app_state.complete_operation(op_id, error=True)


@reading_lists_bp.route('/api/reading-lists/summary')
def summary():
    """Get a lightweight list of all reading lists for picker modals."""
    lists = get_user_reading_lists_summary()
    return jsonify(lists)
