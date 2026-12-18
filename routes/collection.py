"""
Collection Blueprint

Provides routes for:
- File browsing and collection pages
- Directory listing, search, recursive browse
- Folder thumbnails and CBZ previews
- Browse by metadata (writer, artist, character, publisher)
- To-read page
"""

import os
import re
import threading
import time
import zipfile
import base64
import traceback
from io import BytesIO
from datetime import datetime, timedelta
from flask import (Blueprint, request, jsonify, render_template, redirect,
                   url_for, flash, send_file, current_app)
from PIL import Image
from core.app_logging import app_logger
from core.metadata_normalize import strip_provider_ids
from core import folder_art
from core import folder_thumbnails
from core import app_state
from helpers.paging import (COLLECTION_DEFAULT_PER_PAGE, DEFAULT_PER_PAGE,
                            per_page_from)
from helpers.library import (get_library_roots,
                             get_default_library_root, is_library_root,
                             is_valid_library_path, is_allowed_path)
from core.auth import (
    enforce_path_access,
    filter_paths_for_user,
    accessible_folder_prefixes,
    current_user,
)
from core.database import (
    get_directory_children, get_path_counts_batch, get_recent_files,
    invalidate_browse_cache, add_file_index_entry, delete_file_index_entry,
    search_file_index, get_user_preference, get_files_recursive_paged,
    count_files_recursive, get_new_release_items, get_new_releases_page,
    get_new_release_facets, NEW_RELEASE_SORTS,
    get_user_setting, get_folder_pin, set_folder_pin, delete_folder_pin
)

collection_bp = Blueprint('collection', __name__)


def _badge_issue_number(raw):
    """Normalise a stored ci_number for the grid's issue badge.

    ComicInfo <Number> is free text and ``update_file_index_from_comicinfo``
    stores it verbatim, so ``''`` is a real value -- a file tagged without a
    <Number>. It has to reach the client as null, or the badge renders a bare
    '#' instead of falling back to parsing the filename.

    One helper for both browse routes (/api/browse and /api/browse-recursive):
    the rule belongs at the API boundary, since the two read their rows from
    different queries.
    """
    return (raw or '').strip() or None


# Dashboard section definitions
DASHBOARD_SECTION_DEFS = {
    'favorites': {
        'id': 'favorites',
        'title': 'Favorite Collections',
        'icon': 'bi-bookmark-heart-fill text-danger',
        'swiper_id': 'favoritesSwiper',
        'view_all_type': 'button',
        'view_all_text': 'View All',
    },
    'want_to_read': {
        'id': 'want_to_read',
        'title': 'Want to Read',
        'icon': 'bi-bookmark-star-fill text-warning',
        'swiper_id': 'wantToReadSwiper',
        'view_all_type': 'link',
        'view_all_href': '/to-read',
        'view_all_text': 'View All',
    },
    'continue_reading': {
        'id': 'continue_reading',
        'title': 'Continue Reading',
        'icon': 'bi-book-half text-info',
        'swiper_id': 'continueReadingSwiper',
        'section_html_id': 'continueReadingSection',
        'view_all_type': 'button',
        'view_all_onclick': 'loadContinueReading()',
        'view_all_text': 'View All',
    },
    'on_the_stack': {
        'id': 'on_the_stack',
        'title': 'On the Stack',
        'icon': 'bi-layers-fill text-success',
        'swiper_id': 'onTheStackSwiper',
        'section_html_id': 'onTheStackSection',
        'view_all_type': 'button',
        'view_all_onclick': 'loadOnTheStack()',
        'view_all_text': 'View All',
    },
    'discover': {
        'id': 'discover',
        'title': 'Discover',
        'icon': 'bi-stars text-warning',
        # Longer name for the layout editor, where "Discover" alone doesn't
        # convey that this section is the recommendations feed.
        'settings_label': 'Discover / Recommendations',
        'settings_note': 'Also requires Recommendations enabled',
    },
    'new_releases': {
        'id': 'new_releases',
        'title': 'New Releases',
        'icon': 'bi-calendar-event-fill text-success',
        'swiper_id': 'newReleasesSwiper',
        'view_all_type': 'link',
        'view_all_href': '/recent',
        'view_all_text': 'View All',
        # Store dates only exist for issues of a mapped series.
        'settings_note': 'Issues from mapped series, by store date',
    },
    'recently_added': {
        'id': 'recently_added',
        'title': 'Recently Added',
        'icon': 'bi-clock-history text-primary',
        'swiper_id': 'recentAddedSwiper',
        'view_all_type': 'button',
        'view_all_onclick': 'loadRecentlyAdded()',
        'view_all_text': 'View All',
    },
    'library': {
        'id': 'library',
        'title': 'Library',
        'icon': 'bi-collection-fill text-primary',
    },
}

DEFAULT_DASHBOARD_ORDER = ['favorites', 'want_to_read', 'continue_reading', 'on_the_stack', 'discover', 'new_releases', 'recently_added', 'library']

VALID_DASHBOARD_IDS = frozenset(DASHBOARD_SECTION_DEFS)


def dashboard_section_meta():
    """Section id -> display metadata for the layout editor.

    Derived from DASHBOARD_SECTION_DEFS so the editor can't drift from the
    sections the dashboard actually renders.
    """
    return {
        sid: {
            'name': defn.get('settings_label') or defn['title'],
            'icon': defn['icon'],
            'note': defn.get('settings_note'),
        }
        for sid, defn in DASHBOARD_SECTION_DEFS.items()
    }


def sanitize_dashboard_payload(raw_order, raw_hidden):
    """Validate a dashboard order/hidden payload from the client.

    Accepts either a list or a comma-separated string for each. Unknown ids are
    dropped; sections missing from the order are appended so a client that
    posts a stale list can't silently lose a newly-added section.

    Returns ``(order, hidden)``.
    """
    if isinstance(raw_order, str):
        raw_order = [s.strip() for s in raw_order.split(',') if s.strip()]
    order = [s for s in (raw_order or []) if s in VALID_DASHBOARD_IDS]
    # Append in DEFAULT_DASHBOARD_ORDER order, not set order, so the result is
    # deterministic (and therefore testable).
    for sid in DEFAULT_DASHBOARD_ORDER:
        if sid not in order:
            order.append(sid)

    if isinstance(raw_hidden, str):
        raw_hidden = [s.strip() for s in raw_hidden.split(',') if s.strip()]
    hidden = [s for s in (raw_hidden or []) if s in VALID_DASHBOARD_IDS]

    return order, hidden


def site_default_dashboard_order():
    """The owner-set site default order, ignoring any personal override.

    /config edits the site default, so it must render this rather than
    get_dashboard_order(), which resolves the caller's own override first.
    """
    order = get_user_preference('dashboard_order', default=None)
    if not isinstance(order, list):
        order = []
    order = [s for s in order if s in VALID_DASHBOARD_IDS]
    for section_id in DEFAULT_DASHBOARD_ORDER:
        if section_id not in order:
            order.append(section_id)
    return order


def get_dashboard_order(user_id=None):
    """Return the dashboard order for a user, with missing sections appended.

    Resolves the user's personal override first, then the owner-set site
    default, then DEFAULT_DASHBOARD_ORDER.
    """
    # list(...) matters: the fallback would otherwise hand back the module-level
    # DEFAULT_DASHBOARD_ORDER object, which the backfill below appends to.
    order = get_user_setting(
        'dashboard_order', default=list(DEFAULT_DASHBOARD_ORDER), user_id=user_id
    )
    if not isinstance(order, list):
        order = list(DEFAULT_DASHBOARD_ORDER)
    # Backfill any sections added after the user last saved
    for section_id in DEFAULT_DASHBOARD_ORDER:
        if section_id not in order:
            order.append(section_id)
    return order


def get_dashboard_sections(user_id=None):
    """Build the ordered list of visible dashboard sections for a user."""
    order = get_dashboard_order(user_id)
    hidden = set(get_user_setting('dashboard_hidden', default=[], user_id=user_id) or [])
    # rec_enabled stays GLOBAL: it gates an owner-configured AI service holding a
    # shared API key, not a display preference. A user who just wants Discover
    # gone hides it via dashboard_hidden.
    rec_enabled = get_user_preference('rec_enabled', default=True)

    sections = []
    for section_id in order:
        if section_id in hidden:
            continue
        if section_id == 'discover' and not rec_enabled:
            continue
        if section_id in DASHBOARD_SECTION_DEFS:
            sections.append(DASHBOARD_SECTION_DEFS[section_id])
    return sections


# =============================================================================
# Pages
# =============================================================================

@collection_bp.route('/files')
def files_page():
    watch = current_app.config.get('WATCH') or "/downloads/temp"
    target_dir = current_app.config.get('TARGET') or "/downloads/processed"
    return render_template('files.html', watch=watch, target_dir=target_dir)


@collection_bp.route('/collection')
@collection_bp.route('/collection/<path:subpath>')
def collection(subpath=''):
    """Render the visual browse page with optional path."""
    # ?path= carries an absolute path verbatim — used for the default-library
    # root and any non-default library, where embedding the absolute path in
    # /collection/<subpath> would produce a double slash.
    query_path = (request.args.get('path') or '').strip()
    if query_path:
        initial_path = query_path
    elif subpath:
        # Legacy clean URL: subpath is relative to the default library root.
        initial_path = f'{get_default_library_root()}/{subpath}'
    else:
        initial_path = ''
    return render_template('collection.html',
                           initial_path=initial_path,
                           default_library_root=get_default_library_root(),
                           rec_enabled=get_user_preference("rec_enabled", default=True),
                           dashboard_sections=get_dashboard_sections())


@collection_bp.route('/to-read')
def to_read_page():
    """Render the 'To Read' page showing all items marked as 'want to read'."""
    return render_template('to_read.html')


@collection_bp.route('/library')
def metadata_browser_page():
    """Render the metadata-driven library browser."""
    return render_template('metadata_browser.html')


# =============================================================================
# Metadata Browser API (faceted)
# =============================================================================

def _parse_metadata_filters(args):
    """Extract drill-down filter dict from a query string."""
    filters = {}
    for key in ("publisher", "series"):
        v = args.get(key)
        if v:
            filters[key] = [v]
    # A blank volume is a value: the files of a series that have none.
    if "volume" in args:
        filters["volume"] = (args.get("volume") or "").strip()
    for key in ("year_from", "year_to"):
        v = args.get(key)
        if v not in (None, ""):
            try:
                filters[key] = int(v)
            except (TypeError, ValueError):
                pass
    search = args.get("search")
    if search:
        filters["search"] = search
    letter = (args.get("letter") or "").strip().upper()
    if letter == "#" or (len(letter) == 1 and "A" <= letter <= "Z"):
        filters["letter"] = letter
    return filters


@collection_bp.route('/api/metadata/browse')
def api_metadata_browse():
    """Return card grid payload for current axis + filters."""
    from core.database import metadata_browse
    axis = request.args.get('axis', 'publisher')
    if axis not in ('publisher', 'series', 'year', 'issue'):
        return jsonify({"error": "Invalid axis"}), 400
    sort = request.args.get('sort', 'alpha')
    if sort not in ('alpha', 'count', 'year', 'recent'):
        sort = 'alpha'
    try:
        offset = max(0, int(request.args.get('offset', 0)))
        limit = min(500, max(1, int(request.args.get('limit', DEFAULT_PER_PAGE))))
    except (TypeError, ValueError):
        offset, limit = 0, DEFAULT_PER_PAGE

    filters = _parse_metadata_filters(request.args)
    prefixes = accessible_folder_prefixes(current_user())
    result = metadata_browse(axis, filters, sort=sort, offset=offset,
                             limit=limit, allowed_prefixes=prefixes)

    for item in result.get('items', []):
        cover_path = item.get('cover_path') or item.get('path')
        if cover_path:
            item['thumbnail_url'] = url_for('get_thumbnail', path=cover_path)

    result['axis'] = axis
    result['offset'] = offset
    result['limit'] = limit
    result['sort'] = sort
    return jsonify(result)


@collection_bp.route('/api/metadata/series-cover')
def api_metadata_series_cover():
    """Return a thumbnail URL for a representative file of a series."""
    from core.database import series_representative_path
    series = request.args.get('series')
    publisher = request.args.get('publisher')
    if not series:
        return jsonify({"error": "Missing series parameter"}), 400
    prefixes = accessible_folder_prefixes(current_user())
    path = series_representative_path(series, publisher, allowed_prefixes=prefixes)
    if not path:
        return jsonify({"path": None, "thumbnail_url": None})
    return jsonify({
        "path": path,
        "thumbnail_url": url_for('get_thumbnail', path=path),
    })


@collection_bp.route('/browse/<category>/<path:name>')
def browse_by_metadata(category, name):
    """
    Browse comics by metadata category (writer, penciller, character, publisher).
    """
    from core.database import get_files_by_metadata_grouped
    from urllib.parse import unquote

    category_mapping = {
        'writer': 'writer',
        'penciller': 'penciller',
        'artist': 'penciller',
        'character': 'characters',
        'characters': 'characters',
        'publisher': 'publisher'
    }

    normalized_category = category_mapping.get(category.lower())
    if not normalized_category:
        flash(f"Invalid browse category: {category}", "error")
        return redirect(url_for('insights.insights_page'))

    # Links from the CBZ Info modal carry the raw XML value, which may still
    # hold a tagger's provider ID ("Ron Lim [3258]"). Show the canonical name.
    decoded_name = strip_provider_ids(unquote(name)) or unquote(name)

    result = get_files_by_metadata_grouped(normalized_category, decoded_name)

    category_labels = {
        'writer': 'Writer',
        'penciller': 'Artist',
        'characters': 'Character',
        'publisher': 'Publisher'
    }

    group_labels = {
        'characters': 'Series',
        'writer': 'Publisher',
        'penciller': 'Publisher',
        'publisher': 'Series'
    }

    return render_template('browse_metadata.html',
                          category=normalized_category,
                          category_label=category_labels.get(normalized_category, 'Unknown'),
                          group_label=group_labels.get(normalized_category, 'Group'),
                          name=decoded_name,
                          groups=result['groups'],
                          total=result['total'],
                          nested=result.get('nested', False))


# =============================================================================
# Browse API
# =============================================================================

@collection_bp.route('/api/browse')
def api_browse():
    """
    Get directory listing for the browse page.
    Reads directly from file_index database for instant results.
    """
    request_start = time.time()

    path = request.args.get('path')
    if not path:
        path = get_default_library_root()

    denied = enforce_path_access(path, mode='browse')
    if denied:
        return denied

    try:
        app_logger.info(f"/api/browse request for path: {path}")

        directories, files = get_directory_children(path)

        # Folder-scope: keep navigable ancestor dirs (allow_traverse) so a user
        # can walk down to a granted subfolder, but hide files/dirs outside their
        # grants. No-op for owners / single-user installs.
        user = current_user()
        directories = filter_paths_for_user(
            user, directories, key='path', allow_traverse=True)
        files = filter_paths_for_user(user, files, key='path')

        # Cached art for every listed folder in one query; only folders the
        # index flags as having art but which are not cached touch the disk.
        cached_art = folder_art.get_art_batch([d['path'] for d in directories])

        processed_directories = []
        for d in directories:
            dir_info = {
                'name': d['name'],
                'has_thumbnail': d.get('has_thumbnail', False),
                'has_files': None,
                'folder_count': None,
                'file_count': None
            }

            # core.folder_art, not a local lookup: the indexer sets
            # has_thumbnail from the same module, so a narrower check here
            # would report "has art" while never producing a URL for it, and
            # the client only re-checks folders it was told have none.
            rec = cached_art.get(d['path'])
            if rec is None and d.get('has_thumbnail'):
                rec = folder_art.find_art(d['path'], 'folder')
            if rec:
                dir_info['has_thumbnail'] = True
                dir_info['thumbnail_url'] = folder_art.art_url(d['path'], 'folder', record=rec)
            elif d.get('has_thumbnail'):
                # Indexed flag is stale (art deleted since the last scan).
                dir_info['has_thumbnail'] = False

            processed_directories.append(dir_info)

        excluded_filenames = {"cvinfo"}

        processed_files = []
        for f in files:
            filename = f['name']
            if filename.lower() in excluded_filenames:
                continue
            file_path = f['path']

            # 'path' is the indexed absolute path. The browser must use it
            # verbatim rather than re-joining current_path + name: reading
            # positions are keyed on an exact path string, so any divergence
            # between the two spellings orphans a user's saved bookmark.
            file_info = {
                'name': filename,
                'path': file_path,
                'size': f.get('size', 0)
            }

            if filename.lower().endswith(('.cbz', '.cbr', '.zip')):
                file_info['has_thumbnail'] = True
                file_info['thumbnail_url'] = url_for('get_thumbnail', path=file_path)
            else:
                file_info['has_thumbnail'] = False

            file_info['has_comicinfo'] = f.get('has_comicinfo')
            # ComicInfo <Number> for the grid's issue badge. This is the same
            # value the renamer, the sorter and the wanted-issue matcher use, so
            # the badge cannot disagree with the rest of the app about a tagged
            # file. The client's filename parser is only the fallback for a row
            # without one (has_comicinfo 0 = confirmed missing, NULL = not yet
            # scanned, and a tagged file can still carry an empty <Number>).
            file_info['ci_number'] = _badge_issue_number(f.get('ci_number'))

            processed_files.append(file_info)

        result = {
            "current_path": path,
            "directories": processed_directories,
            "files": processed_files,
            "parent": None if is_library_root(path) else os.path.dirname(path),
            # Which file (if any) is pinned as this folder's cover. The grid
            # needs it to label the three-dots item "Set" vs "Unset" — one
            # indexed lookup, not one per file.
            "pinned_cover": get_folder_pin(path),
        }

        # Header banner and page overlay: cached first, legacy header.* /
        # overlay.png in the folder otherwise (core.folder_art).
        header_url = folder_art.art_url(path, 'header')
        if header_url:
            result['header_image_url'] = header_url
        overlay_url = folder_art.art_url(path, 'overlay')
        if overlay_url:
            result['overlay_image_url'] = overlay_url

        elapsed = time.time() - request_start
        app_logger.info(f"/api/browse returned {len(directories)} dirs, {len(files)} files for {path} in {elapsed:.3f}s")

        return jsonify(result)
    except Exception as e:
        app_logger.error(f"Error browsing {path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/api/missing-xml')
def api_missing_xml():
    """Get all comic files missing ComicInfo.xml."""
    from core.database import get_files_missing_comicinfo

    path = request.args.get('path')

    files = get_files_missing_comicinfo(path)

    # Per-user: drop files outside the user's folder grants.
    files = filter_paths_for_user(current_user(), files, key='path')

    processed = []
    for f in files:
        file_info = {
            'name': f['name'],
            'path': f['path'],
            'size': f['size'],
            'has_comicinfo': f['has_comicinfo'],
            'has_thumbnail': f['has_thumbnail'],
            'type': 'file'
        }
        if f['has_thumbnail'] or f['name'].lower().endswith(('.cbz', '.cbr', '.zip')):
            file_info['has_thumbnail'] = True
            file_info['thumbnail_url'] = url_for('get_thumbnail', path=f['path'])

        processed.append(file_info)

    return jsonify({"files": processed, "total": len(processed)})


@collection_bp.route('/api/issues-read-paths')
def api_issues_read_paths():
    """Return list of all read issue paths for client-side caching."""
    from core.database import get_issues_read
    issues = get_issues_read()
    paths = [issue['issue_path'] for issue in issues]
    return jsonify({"paths": paths})


@collection_bp.route('/api/scan-directory', methods=['POST'])
def api_scan_directory():
    """
    Recursively scan a directory and update the file_index.
    """
    data = request.get_json()
    path = data.get('path')

    if not path:
        return jsonify({"error": "Missing path parameter"}), 400

    if not is_valid_library_path(path):
        return jsonify({"error": "Access denied"}), 403

    if not os.path.exists(path):
        return jsonify({"error": "Directory not found"}), 404

    if not os.path.isdir(path):
        return jsonify({"error": "Path is not a directory"}), 400

    try:
        app_logger.info(f"Starting recursive scan of: {path}")
        scan_start = time.time()

        excluded_extensions = {".png", ".jpg", ".jpeg", ".gif", ".html", ".css", ".ds_store", ".json", ".db", ".xml", ".webp"}
        excluded_files = {"cvinfo"}
        allowed_files = {"missing.txt"}

        # A re-scan, not a deletion: the subtree is dropped and immediately
        # re-added below. delete_file_index_entry, NOT forget_deleted_path --
        # clearing reading-list mappings here would wipe every match under this
        # folder every time someone rescans it.
        delete_file_index_entry(path)

        dir_count = 0
        file_count = 0

        def check_has_thumbnail(folder_path):
            return 1 if folder_art.has_art(folder_path, 'folder') else 0

        parent_dir = os.path.dirname(path)
        add_file_index_entry(
            name=os.path.basename(path),
            path=path,
            entry_type='directory',
            parent=parent_dir,
            has_thumbnail=check_has_thumbnail(path)
        )
        dir_count += 1

        # WATCH/TARGET nested under the scanned folder are not library.
        from helpers.library import staging_matcher
        _staging = staging_matcher()

        for root, dirs, files in os.walk(path):
            dirs[:] = [
                d for d in dirs
                if not d.startswith(('.', '_'))
                and not _staging(os.path.join(root, d), is_dir=True)
            ]
            files = [f for f in files if not _staging(os.path.join(root, f))]

            for d in dirs:
                full_path = os.path.join(root, d)
                add_file_index_entry(
                    name=d,
                    path=full_path,
                    entry_type='directory',
                    parent=root,
                    has_thumbnail=check_has_thumbnail(full_path)
                )
                dir_count += 1

            for f in files:
                if f.startswith(('.', '_')):
                    continue

                if f.lower() in excluded_files:
                    continue

                _, ext = os.path.splitext(f.lower())
                if f.lower() not in allowed_files and ext in excluded_extensions:
                    continue

                full_path = os.path.join(root, f)
                try:
                    size = os.path.getsize(full_path)
                except (OSError, IOError):
                    size = 0

                add_file_index_entry(
                    name=f,
                    path=full_path,
                    entry_type='file',
                    parent=root,
                    size=size
                )
                file_count += 1

        elapsed = time.time() - scan_start
        app_logger.info(f"Scan complete: {path} - {dir_count} directories, {file_count} files in {elapsed:.2f}s")

        return jsonify({
            "success": True,
            "message": f"Scanned {path}",
            "directories": dir_count,
            "files": file_count,
            "elapsed": round(elapsed, 2)
        })

    except Exception as e:
        app_logger.error(f"Error scanning directory {path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/api/browse-metadata', methods=['POST'])
def api_browse_metadata():
    """
    Batch fetch metadata (counts) for multiple paths.
    """
    data = request.get_json()
    paths = data.get('paths', [])

    if not paths:
        return jsonify({"error": "No paths provided"}), 400

    if len(paths) > 100:
        return jsonify({"error": "Too many paths (max 100)"}), 400

    # Folder-scope: only report on paths the user may see (no-op for owners).
    paths = filter_paths_for_user(current_user(), paths, allow_traverse=True)
    if not paths:
        return jsonify({"metadata": {}})

    try:
        counts = get_path_counts_batch(paths)

        results = {}
        for path, (folder_count, file_count) in counts.items():
            results[path] = {
                'folder_count': folder_count,
                'file_count': file_count,
                'has_files': file_count > 0
            }

        # Guarantee a key for every requested path so the frontend never has
        # to guess whether a missing key means "still loading" or "no data".
        for p in paths:
            if p not in results:
                results[p] = {
                    'folder_count': 0,
                    'file_count': 0,
                    'has_files': False,
                }

        return jsonify({"metadata": results})

    except Exception as e:
        app_logger.error(
            f"Error fetching browse metadata for {paths[:3]}: {e}",
            exc_info=True,
        )
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/api/browse-thumbnails', methods=['POST'])
def api_browse_thumbnails():
    """
    Batch fetch folder thumbnails for multiple paths.
    """
    data = request.get_json()
    paths = data.get('paths', [])

    if not paths:
        return jsonify({"error": "No paths provided"}), 400

    if len(paths) > 50:
        return jsonify({"error": "Too many paths (max 50)"}), 400

    # Folder-scope: only report on paths the user may see (no-op for owners).
    paths = filter_paths_for_user(current_user(), paths, allow_traverse=True)
    if not paths:
        return jsonify({"thumbnails": {}})

    try:
        folder_thumbs = folder_art.find_art_batch(paths, 'folder')

        results = {}
        missing = []
        for path, rec in folder_thumbs.items():
            if rec:
                results[path] = {
                    'has_thumbnail': True,
                    'thumbnail_url': folder_art.art_url(path, 'folder', record=rec)
                }
            else:
                results[path] = {
                    'has_thumbnail': False,
                    'thumbnail_url': None
                }
                missing.append(path)

        # Browsing is the trigger for auto-generation: these are exactly the
        # folders the grid is about to draw a bare icon for. The queue dedupes,
        # skips folders that recently failed, and never overwrites existing art,
        # so re-visiting a folder costs nothing. The client polls this endpoint
        # again shortly to pick up whatever finished.
        try:
            queued = folder_thumbnails.enqueue_many(missing)
            if queued:
                app_logger.debug(f"Queued {queued} folder thumbnail(s) for generation")
        except Exception as e:
            # Generation is a nicety layered on top of the lookup. Losing it
            # must never cost the caller the thumbnail data it actually asked
            # for, which is what an escaping exception here would do.
            app_logger.warning(f"Could not queue folder thumbnails: {e}")

        return jsonify({"thumbnails": results})

    except Exception as e:
        app_logger.error(f"Error fetching browse thumbnails: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/api/clear-browse-cache', methods=['POST'])
def api_clear_browse_cache():
    """Clear the browse cache to force refresh on next load."""
    from app import clear_browse_cache

    try:
        data = request.get_json() or {}
        path = data.get('path')

        if path:
            invalidate_browse_cache(path)
            app_logger.info(f"Cleared browse cache for: {path}")
            return jsonify({
                "success": True,
                "message": f"Browse cache cleared for {path}"
            })
        else:
            clear_browse_cache()
            app_logger.info("Cleared all browse cache")
            return jsonify({
                "success": True,
                "message": "All browse cache cleared"
            })
    except Exception as e:
        app_logger.error(f"Error clearing browse cache: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@collection_bp.route('/api/browse-recursive')
def api_browse_recursive():
    """
    Paginated recursive file listing for the "All Books" view.

    Query params:
        path:   Directory path to list under (defaults to the default library).
        offset: Pagination offset (default 0, clamped >= 0).
        limit:  Page size (default 24, clamped 1-500).
        letter: Optional first-letter filter ('A'-'Z' or '#').
        search: Optional case-insensitive substring against name/ci_series.

    Backed by the file_index SQLite table (kept in sync by file_watcher /
    metadata_scanner) with sort/filter/paginate pushed into SQL — replaces
    the previous os.walk-per-request implementation that timed out behind
    Cloudflare on large libraries.

    Response:
        {
          current_path, files, total, offset, limit, letters
        }
    """
    request_start = time.time()

    path = request.args.get('path') or get_default_library_root()

    # Path-traversal guard: only paths within an enabled library are allowed.
    abs_path = os.path.abspath(path)
    if not is_valid_library_path(abs_path):
        return jsonify({"error": "Invalid path"}), 400
    if not os.path.isdir(abs_path):
        return jsonify({"error": "Invalid path"}), 400

    denied = enforce_path_access(path, mode='browse')
    if denied:
        return denied

    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(500, int(request.args.get('limit', COLLECTION_DEFAULT_PER_PAGE))))
    except (TypeError, ValueError):
        limit = COLLECTION_DEFAULT_PER_PAGE

    letter = request.args.get('letter') or None
    if letter:
        letter = letter.strip()
        if not (letter == '#' or (len(letter) == 1 and letter.isalpha())):
            letter = None

    search = request.args.get('search') or None

    prefixes = accessible_folder_prefixes(current_user())
    rows, total, letters = get_files_recursive_paged(
        path, offset=offset, limit=limit, letter=letter, search=search,
        allowed_prefixes=prefixes
    )
    # The total before the search and letter narrowed it, for "Showing 3 of
    # 1,204 files". Only worth a second count when something narrowed.
    all_total = total
    if search or letter:
        all_total = count_files_recursive(path, allowed_prefixes=prefixes)

    excluded_extensions = {".png", ".jpg", ".jpeg", ".gif", ".html", ".css",
                           ".ds_store", ".json", ".db", ".xml"}
    excluded_files = {"cvinfo"}
    allowed_files = {"missing.txt"}

    files = []
    for row in rows:
        filename = row['name']
        fn_lower = filename.lower()

        if fn_lower in excluded_files:
            continue
        if filename.startswith(('.', '-', '_')):
            continue
        _, ext = os.path.splitext(fn_lower)
        if fn_lower not in allowed_files and ext in excluded_extensions:
            continue

        file_path = row['path']
        file_info = {
            "name": filename,
            # Absolute, as indexed: reading positions are keyed on the exact
            # path string, and a path relative to one root is ambiguous once
            # there is more than one library.
            "path": file_path,
            "size": row['size'] or 0,
            "modified": row['modified_at'],
            "type": "file",
            "has_comicinfo": row['has_comicinfo'],
            # Already selected by get_files_recursive_paged; see
            # _badge_issue_number for why blank reads as absent.
            "ci_number": _badge_issue_number(row['ci_number']),
        }

        if fn_lower.endswith(('.cbz', '.cbr', '.zip')):
            file_info['has_thumbnail'] = True
            file_info['thumbnail_url'] = url_for('get_thumbnail', path=file_path)
        else:
            file_info['has_thumbnail'] = bool(row['has_thumbnail']) if row['has_thumbnail'] else False

        files.append(file_info)

    elapsed = time.time() - request_start
    app_logger.info(
        f"/api/browse-recursive returned {len(files)} of {total} files "
        f"for {path} (offset={offset}, limit={limit}) in {elapsed:.3f}s"
    )

    return jsonify({
        "current_path": path,
        "files": files,
        "total": total,
        "all_total": all_total,
        "offset": offset,
        "limit": limit,
        "letters": letters,
    })


@collection_bp.route('/api/browse/<category>/<path:name>')
def api_browse_by_metadata(category, name):
    """
    API endpoint for paginated browse results.
    """
    from core.database import get_files_by_metadata
    from urllib.parse import unquote

    category_mapping = {
        'writer': 'writer',
        'penciller': 'penciller',
        'artist': 'penciller',
        'character': 'characters',
        'characters': 'characters',
        'publisher': 'publisher'
    }

    normalized_category = category_mapping.get(category.lower())
    if not normalized_category:
        return jsonify({"error": "Invalid category"}), 400

    decoded_name = strip_provider_ids(unquote(name)) or unquote(name)
    limit = request.args.get('limit', 50, type=int)
    offset = request.args.get('offset', 0, type=int)

    result = get_files_by_metadata(normalized_category, decoded_name, limit=limit, offset=offset)

    for file_info in result['files']:
        file_info['thumbnail_url'] = url_for('get_thumbnail', path=file_info['path'])

    return jsonify(result)


# The mimetype served for each folder-art extension -- core.folder_art owns
# the list, so the set this route will serve cannot drift from the set the rest
# of the app produces. There is deliberately no default: the old
# ``mime_types.get(ext, 'image/jpeg')`` served a file of *any* type, just
# relabelled as a JPEG, which turned a wrong path into a silent success.
FOLDER_THUMBNAIL_MIME_TYPES = folder_art.MIME_TYPES

# The folder-level art this route serves, by stem: the cover, the header
# banner and the page overlay. Leaving the last two off once made both render
# broken.
FOLDER_ART_STEMS = folder_art.KINDS


def _send_art_file(image_path):
    ext = os.path.splitext(image_path)[1].lower()
    mimetype = FOLDER_THUMBNAIL_MIME_TYPES.get(ext)
    if not mimetype or not os.path.isfile(image_path):
        return send_file('static/images/error.svg', mimetype='image/svg+xml')
    try:
        return send_file(image_path, mimetype=mimetype)
    except Exception as e:
        app_logger.error(f"Error serving folder thumbnail {image_path}: {e}")
        app_logger.error(traceback.format_exc())
        return send_file('static/images/error.svg', mimetype='image/svg+xml')


def _serve_folder_art(folder):
    """The ``?folder=&kind=`` form: the art is resolved here, never named by the client.

    Confined exactly like the legacy form -- library containment on the
    realpath, then the per-user grant on the folder in ``'browse'`` mode -- and
    both run before anything is looked up, so a denied folder cannot be told
    apart from one without art. The cache path never comes from the request:
    the client can only name a folder and one of ``folder_art.KINDS``.

    Legacy art found on disk is copied into the cache on this first serve
    (``import_disk_art``), so every later view of the folder reads the cache
    volume instead of waking the data disk (#720).
    """
    kind = request.args.get('kind', 'folder')
    real_folder = os.path.normpath(os.path.realpath(folder))

    if not is_allowed_path(real_folder):
        app_logger.warning(
            f"Folder art denied, folder is outside every library: {folder}")
        return jsonify({"error": "Access denied - path not in any library"}), 403

    denied = enforce_path_access(real_folder, mode='browse')
    if denied:
        return denied

    if kind not in folder_art.KINDS:
        return jsonify({"error": "Access denied - not a folder thumbnail"}), 403

    # Rows are keyed on the folder path byte-exact, as the grid sends it.
    rec = folder_art.find_art(folder, kind)
    if rec is None and real_folder != folder:
        rec = folder_art.find_art(real_folder, kind)
    if rec is None:
        return send_file('static/images/error.svg', mimetype='image/svg+xml')

    if rec['location'] == 'disk':
        imported = folder_art.import_disk_art(rec['folder_path'], kind, rec['path'])
        if imported:
            rec = imported
    return _send_art_file(rec['path'])


@collection_bp.route('/api/folder-thumbnail')
def serve_folder_thumbnail():
    """Serve a folder's cover art, header banner or overlay.

    Two forms. ``?folder=<dir>&kind=folder|header|overlay`` is what every
    producer in the app now emits (``core.folder_art.art_url``); see
    :func:`_serve_folder_art`. ``?path=<file>`` is the legacy form, kept so
    OPDS readers and bookmarks holding an old URL still work; it serves only a
    ``folder.*`` / ``header.*`` / ``overlay.*`` file inside a library.

    The legacy form takes a caller-supplied file path, so it is confined
    before anything is opened. ``os.path.normpath`` normalises a path; it does
    not confine one, and this route once applied nothing else -- any logged-in
    user, down to a Reader scoped to a single folder, could read any file the
    process could read, including ``/config`` and the provider credentials in
    it (GHSA-vhvw-93fg-whm8).

    Three checks, and none of them is interchangeable with the others:

    * ``is_allowed_path`` confines the path to a library / WATCH / TARGET root.
      It ``realpath``s first, so a symlink pointing out of a library is refused
      too -- which a ``normpath`` prefix test would miss.
    * the per-user folder grant, asked of the **containing folder** rather than
      of the image, in ``'browse'`` mode rather than the ``'full'`` a file-serve
      route would normally take. Both departures are the same fact: the grid
      draws art for a *traverse*-only ancestor on the way down to a grant
      (``/api/browse`` and ``/api/browse-thumbnails`` both pass
      ``allow_traverse=True``), and an ancestor's ``folder.png`` is never itself
      under a grant, so the strict form would 403 art the user is looking at.
    * the name, which must be folder-level art (``FOLDER_ART_STEMS``). That
      stops the route being a reader for arbitrary images sitting in a
      traversable ancestor.

    All three run **before** the existence checks, so a denied path cannot be
    told apart from a missing one.
    """
    folder = request.args.get('folder')
    if folder:
        return _serve_folder_art(folder)

    requested = request.args.get('path')

    if not requested:
        app_logger.error("No path provided for folder thumbnail")
        return send_file('static/images/error.svg', mimetype='image/svg+xml')

    # Serve the resolved path, not the requested one: is_allowed_path decides on
    # the realpath, so anything else would validate one file and send another.
    image_path = os.path.normpath(os.path.realpath(requested))

    if not is_allowed_path(image_path):
        app_logger.warning(
            f"Folder thumbnail denied, path is outside every library: {requested}")
        return jsonify({"error": "Access denied - path not in any library"}), 403

    denied = enforce_path_access(os.path.dirname(image_path), mode='browse')
    if denied:
        return denied

    stem, ext = os.path.splitext(os.path.basename(image_path))
    ext = ext.lower()
    if stem.lower() not in FOLDER_ART_STEMS or ext not in FOLDER_THUMBNAIL_MIME_TYPES:
        app_logger.warning(
            f"Folder thumbnail denied, not folder cover art: {requested}")
        return jsonify({"error": "Access denied - not a folder thumbnail"}), 403

    if not os.path.isfile(image_path):
        app_logger.error(f"Folder thumbnail path is not a file: {image_path}")
        return send_file('static/images/error.svg', mimetype='image/svg+xml')

    return _send_art_file(image_path)


# =============================================================================
# Custom Folder Covers (clu-custom-covers)
# =============================================================================
#
# The folder menu's "Choose custom cover…" picker. core/custom_covers.py owns
# the repository index and the download; these routes gate the folder, proxy
# previews (the browser never talks to GitHub) and store the pick through
# core.folder_art as source='custom'.

_COVERS_UNAVAILABLE = "Could not reach the custom covers repository on GitHub. Try again later."


def _covers_folder_refusal(folder):
    """A JSON error response for a folder the picker may not look at, else None."""
    if not folder:
        return jsonify({"error": "Missing folder"}), 400
    if not is_valid_library_path(folder):
        return jsonify({"error": "Access denied - path not in any library"}), 403
    return enforce_path_access(folder, mode='browse')


@collection_bp.route('/api/custom-covers/match')
def custom_covers_match():
    """The publisher a folder is named after, with its covers and headers."""
    from core import custom_covers

    folder = request.args.get('folder', '')
    refused = _covers_folder_refusal(folder)
    if refused:
        return refused

    index = custom_covers.get_index()
    if index is None:
        return jsonify({"available": False, "error": _COVERS_UNAVAILABLE}), 503

    name = os.path.basename(os.path.normpath(folder))
    return jsonify({
        "available": True,
        "folder_name": name,
        "match": custom_covers.match(name, index),
    })


@collection_bp.route('/api/custom-covers/search')
def custom_covers_search():
    """One page of the publishers whose name contains ``q``.

    ``offset``/``limit`` page through the hits; the picker asks for the next
    page as the user scrolls. ``next_offset`` is null on the last page.
    """
    from core import custom_covers

    index = custom_covers.get_index()
    if index is None:
        return jsonify({"available": False, "error": _COVERS_UNAVAILABLE}), 503
    offset = max(0, request.args.get('offset', 0, type=int) or 0)
    limit = request.args.get('limit', custom_covers.MAX_SEARCH_RESULTS, type=int)
    limit = min(max(1, limit or 1), custom_covers.MAX_SEARCH_RESULTS)
    publishers, total = custom_covers.search_page(
        request.args.get('q', ''), index, offset, limit)
    end = offset + len(publishers)
    return jsonify({
        "available": True,
        "publishers": publishers,
        "total": total,
        "next_offset": end if end < total else None,
    })


@collection_bp.route('/api/custom-covers/preview')
def custom_covers_preview():
    """Proxy one repository image. Only paths the index lists are fetched."""
    from core import custom_covers

    path = request.args.get('path', '')
    index = custom_covers.get_index()
    if not custom_covers.is_known_path(path, index):
        return jsonify({"error": "Unknown image"}), 404
    try:
        data, ext = custom_covers.download(path, index)
    except custom_covers.CustomCoverError as e:
        return jsonify({"error": str(e)}), 502

    resp = send_file(BytesIO(data), mimetype=folder_art.MIME_TYPES.get(ext, 'application/octet-stream'))
    # The repository changes rarely; a re-opened picker should not re-download.
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


@collection_bp.route('/api/custom-covers/apply', methods=['POST'])
def custom_covers_apply():
    """Use a repository image as a folder's cover or header banner.

    The kind comes from the index (a ``header`` file is a banner), never from
    the client. Replaces the folder's current art of that kind: picking one is
    an explicit choice, like an upload.
    """
    from core import custom_covers
    from core.auth import file_op_refusal
    from core.database import set_directory_has_thumbnail

    data = request.get_json(silent=True) or {}
    folder = data.get('folder') or ''
    path = data.get('path') or ''

    refused = _covers_folder_refusal(folder)
    if refused:
        return refused
    refusal = file_op_refusal(folder)
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]
    if not os.path.isdir(folder):
        return jsonify({"error": "Folder not found"}), 404

    index = custom_covers.get_index()
    if index is None:
        return jsonify({"error": _COVERS_UNAVAILABLE}), 503
    kind = custom_covers.kind_of(path, index)
    if not kind:
        return jsonify({"error": "That image is not in the custom covers repository"}), 400

    try:
        image, ext = custom_covers.download(path, index)
    except custom_covers.CustomCoverError as e:
        return jsonify({"error": str(e)}), 502

    if ext not in folder_art.KIND_EXTENSIONS[kind]:
        return jsonify({"error": f"A {kind} image cannot be {ext}"}), 400

    rec = folder_art.put_art(folder, kind, image, ext, 'custom')
    if not rec:
        return jsonify({"error": "Could not write to the cache volume"}), 500
    if kind == 'folder':
        set_directory_has_thumbnail(folder, True)

    app_logger.info(f"Applied custom {kind} art {path} to {folder}")
    return jsonify({
        "success": True,
        "kind": kind,
        "url": folder_art.art_url(folder, kind, record=rec),
    })


# =============================================================================
# Directory Listing
# =============================================================================

@collection_bp.route('/list-directories', methods=['GET'])
def list_directories():
    """List directories and files in the given path."""
    from app import (directory_cache, cache_lock, cache_timestamps,
                     cache_stats, MAX_CACHE_SIZE, cleanup_cache, is_cache_valid,
                     get_directory_listing)

    current_path = request.args.get('path', '')

    if not current_path:
        current_path = get_default_library_root()

    target_dir = current_app.config.get('TARGET', '/downloads/processed')
    normalized_path = os.path.normpath(current_path)
    normalized_target = os.path.normpath(target_dir)
    is_in_target = normalized_path == normalized_target or normalized_path.startswith(normalized_target + os.sep)

    if not is_valid_library_path(current_path) and not is_in_target:
        return jsonify({"error": "Access denied - path not in any library"}), 403

    if not os.path.exists(current_path):
        return jsonify({"error": "Directory not found"}), 404

    library_roots = get_library_roots()
    all_roots = [os.path.normpath(r) for r in library_roots]
    all_roots.append(normalized_target)

    def get_parent_dir(path):
        normalized = os.path.normpath(path)
        if normalized in all_roots:
            return None
        return os.path.dirname(path)

    try:
        cleanup_cache()

        if is_cache_valid(current_path):
            cached_data = directory_cache[current_path]
            parent_dir = get_parent_dir(current_path)

            return jsonify({
                "current_path": current_path,
                "directories": cached_data["directories"],
                "files": cached_data["files"],
                "parent": parent_dir,
                "cached": True
            })

        listing_data = get_directory_listing(current_path)

        with cache_lock:
            cache_stats['misses'] += 1
            directory_cache[current_path] = listing_data
            cache_timestamps[current_path] = time.time()

            if len(directory_cache) > MAX_CACHE_SIZE:
                cleanup_cache()

        parent_dir = get_parent_dir(current_path)

        return jsonify({
            "current_path": current_path,
            "directories": listing_data["directories"],
            "files": listing_data["files"],
            "parent": parent_dir,
            "cached": False
        })
    except Exception as e:
        app_logger.error(f"Error in list_directories for {current_path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/list-new-files', methods=['GET'])
def list_new_files():
    """List files created in the past N days."""
    import time as time_module

    from core.path_access import resolve_served_path, walk_visible

    requested = request.args.get('path') or get_default_library_root()
    days = int(request.args.get('days', 7))
    max_results = int(request.args.get('max_results', 500))

    # Libraries only, in browse mode: a traverse-only ancestor may be scanned,
    # but walk_visible withholds everything outside the user's grants.
    served, refusal = resolve_served_path(requested, mode='browse')
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]
    current_path = served.path

    if not os.path.isdir(current_path):
        return jsonify({"error": "Directory not found"}), 404

    try:
        cutoff_time = datetime.now() - timedelta(days=days)
        cutoff_timestamp = cutoff_time.timestamp()

        new_files = []
        excluded_extensions = {".png", ".jpg", ".jpeg", ".gif", ".txt", ".html", ".css", ".ds_store", "cvinfo", ".json", ".db"}

        files_scanned = 0
        dirs_scanned = 0
        start_time = time_module.time()
        max_scan_time = 30

        def scan_for_new_files():
            nonlocal files_scanned, dirs_scanned

            def _prune_hidden(dirs):
                dirs[:] = [d for d in dirs if not d.startswith(('.', '_'))]

            for root, dirs, files in walk_visible(served, prune=_prune_hidden):
                if time_module.time() - start_time > max_scan_time:
                    app_logger.warning(f"New files scan timed out after {max_scan_time}s")
                    break

                dirs_scanned += 1

                for filename in files:
                    files_scanned += 1

                    if filename.startswith(('.', '_')):
                        continue

                    if any(filename.lower().endswith(ext) for ext in excluded_extensions):
                        continue

                    full_path = os.path.join(root, filename)

                    try:
                        stat = os.lstat(full_path)

                        if stat.st_ctime >= cutoff_timestamp:
                            yield {
                                "name": filename,
                                "size": stat.st_size,
                                "path": full_path,
                                "created": datetime.fromtimestamp(stat.st_ctime).isoformat(),
                                "created_ts": stat.st_ctime
                            }
                    except (OSError, IOError):
                        continue

        for file_info in scan_for_new_files():
            new_files.append(file_info)
            if len(new_files) >= max_results:
                app_logger.info(f"Reached max_results limit of {max_results}")
                break

        new_files.sort(key=lambda f: f["created_ts"], reverse=True)

        for file_info in new_files:
            del file_info["created_ts"]

        elapsed_time = time_module.time() - start_time
        app_logger.info(f"New files scan completed: {len(new_files)} found, {files_scanned} files scanned, {dirs_scanned} dirs, {elapsed_time:.2f}s")

        return jsonify({
            "current_path": current_path,
            "files": new_files,
            "total_count": len(new_files),
            "days": days,
            "cutoff_date": cutoff_time.isoformat(),
            "limited": len(new_files) >= max_results,
            "max_results": max_results,
            "scan_stats": {
                "files_scanned": files_scanned,
                "dirs_scanned": dirs_scanned,
                "elapsed_seconds": round(elapsed_time, 2)
            }
        })

    except Exception as e:
        app_logger.error(f"Error in list_new_files for {current_path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/list-downloads', methods=['GET'])
def list_downloads():
    """List directories and files in the downloads/target path."""
    from app import (get_target_dir_live, directory_cache, cache_lock, cache_timestamps,
                     cache_stats, MAX_CACHE_SIZE, cleanup_cache, is_cache_valid,
                     get_directory_listing)

    from core.path_access import (resolve_served_path, STAGING_TARGET,
                                  STAGING_WATCH)

    target_dir = get_target_dir_live()
    requested = request.args.get('path') or target_dir
    staging = (STAGING_TARGET, STAGING_WATCH)

    # A File Manager listing (a Clerk route by policy). It serves WATCH and
    # TARGET, and the library roots too: files.js reloads whatever folder the
    # panel shows through here after a bulk rename, usually a library folder.
    # Realpath-contained, and everything outside those roots is refused.
    #
    # Not folder-grant scoped, deliberately: /list-directories lists the same
    # library folders without a grant check (test_file_manager_not_folder_scoped),
    # and two listings of one folder must not disagree. Reading a file's
    # content or metadata (/cbz-metadata, /get-image-data, ...) is still
    # grant-checked.
    served, refusal = resolve_served_path(
        requested, staging=staging, mode='browse', apply_grants=False)
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]
    current_path = served.path

    if not os.path.isdir(current_path):
        return jsonify({"error": "Directory not found"}), 404

    def _parent(path):
        # No "Parent" above a served root, unless that root is itself inside
        # another one (WATCH nested in TARGET is a supported layout).
        if os.path.normpath(path) != os.path.normpath(served.root):
            return os.path.dirname(path)
        parent = os.path.dirname(path)
        if parent == path:
            return None
        _ok, outside = resolve_served_path(
            parent, staging=staging, mode='browse', apply_grants=False)
        return None if outside else parent

    try:
        cleanup_cache()

        if is_cache_valid(current_path):
            cached_data = directory_cache[current_path]
            parent_dir = _parent(current_path)

            return jsonify({
                "current_path": current_path,
                "directories": cached_data["directories"],
                "files": cached_data["files"],
                "parent": parent_dir,
                "cached": True
            })

        listing_data = get_directory_listing(current_path)

        with cache_lock:
            cache_stats['misses'] += 1
            directory_cache[current_path] = listing_data
            cache_timestamps[current_path] = time.time()

            if len(directory_cache) > MAX_CACHE_SIZE:
                cleanup_cache()

        parent_dir = _parent(current_path)

        return jsonify({
            "current_path": current_path,
            "directories": listing_data["directories"],
            "files": listing_data["files"],
            "parent": parent_dir,
            "cached": False
        })
    except Exception as e:
        app_logger.error(f"Error in list_downloads for {current_path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/list-recent-files', methods=['GET'])
def list_recent_files():
    """Get the last 100 files added to the /data directory."""
    try:
        limit = request.args.get('limit', 100, type=int)
        if limit > 100:
            limit = 100

        recent_files = get_recent_files(limit=limit)

        # Per-user: drop files in libraries the user hasn't been granted.
        recent_files = filter_paths_for_user(current_user(), recent_files, key='file_path')

        date_range = None
        if recent_files:
            oldest_date = recent_files[-1]['added_at']
            newest_date = recent_files[0]['added_at']
            date_range = {
                'oldest': oldest_date,
                'newest': newest_date
            }

        return jsonify({
            "success": True,
            "files": recent_files,
            "total_count": len(recent_files),
            "date_range": date_range
        })

    except Exception as e:
        app_logger.error(f"Error in list_recent_files: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/api/new-releases', methods=['GET'])
def api_new_releases():
    """Owned issues of mapped series, newest store date first."""
    try:
        limit = request.args.get('limit', 10, type=int) or 10
        limit = max(1, min(limit, 100))

        # Folder scope goes into the query, so the limit is applied to what
        # this user may actually see.
        items = get_new_release_items(
            limit=limit,
            allowed_prefixes=accessible_folder_prefixes(current_user()),
        )
        return jsonify({
            "success": True,
            "items": items,
            "total_count": len(items),
        })
    except Exception as e:
        app_logger.error(f"Error in api_new_releases: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# The size last picked on /recent; used when the URL does not say.
NEW_RELEASES_PER_PAGE_COOKIE = 'clu_per_page_recent'


def _new_releases_args():
    """Search, filters, sort, page and size from the query string. Anything
    the page does not offer falls back to its default."""
    args = request.args
    try:
        publisher_id = int(args.get('publisher') or '')
    except ValueError:
        publisher_id = None
    year = (args.get('year') or '').strip()
    if not (len(year) == 4 and year.isdigit()):
        year = ''
    sort = args.get('sort') or ''
    if sort not in NEW_RELEASE_SORTS:
        sort = NEW_RELEASE_SORTS[0]
    try:
        page = max(1, int(args.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    per_page = per_page_from(args.get('per_page'),
                             request.cookies.get(NEW_RELEASES_PER_PAGE_COOKIE))
    return {
        'q': (args.get('q') or '').strip(),
        'publisher_id': publisher_id,
        'year': year,
        'sort': sort,
        'page': page,
        'per_page': per_page,
    }


@collection_bp.route('/recent')
def new_releases_page():
    """New Releases: owned issues grouped by store date. recent.js fills the
    page from /api/new-releases/page."""
    a = _new_releases_args()
    facets = get_new_release_facets(
        allowed_prefixes=accessible_folder_prefixes(current_user()))
    return render_template(
        'recent.html',
        query=a['q'], publisher_id=a['publisher_id'], year=a['year'],
        sort=a['sort'], page=a['page'], per_page=a['per_page'],
        publishers=facets['publishers'], years=facets['years'],
        per_page_cookie=NEW_RELEASES_PER_PAGE_COOKIE,
    )


@collection_bp.route('/api/new-releases/page', methods=['GET'])
def api_new_releases_page():
    """One page of New Releases for the /recent pager."""
    try:
        a = _new_releases_args()
        prefixes = accessible_folder_prefixes(current_user())
        filters = dict(allowed_prefixes=prefixes, search=a['q'],
                       publisher_id=a['publisher_id'], year=a['year'],
                       sort=a['sort'])
        page, per_page = a['page'], a['per_page']
        items, total = get_new_releases_page(
            offset=(page - 1) * per_page, limit=per_page, **filters)
        total_pages = max(1, -(-total // per_page))
        if page > total_pages:
            # A page past the end (a filter shrank the list): show the last.
            page = total_pages
            items, total = get_new_releases_page(
                offset=(page - 1) * per_page, limit=per_page, **filters)
        for item in items:
            item['thumbnail_url'] = url_for('get_thumbnail', path=item['file_path'])
        return jsonify({
            "success": True,
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "sort": a['sort'],
        })
    except Exception as e:
        app_logger.error(f"Error in api_new_releases_page: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@collection_bp.route('/search-files', methods=['GET'])
def search_files():
    """Search for files and directories using file_index table"""
    from app import index_built

    query = request.args.get('query', '').strip()

    if not query:
        return jsonify({"error": "No search query provided"}), 400

    if len(query) < 2:
        return jsonify({"error": "Search query must be at least 2 characters"}), 400

    try:
        results = search_file_index(query, limit=100)

        # Per-user: drop hits in libraries the user hasn't been granted.
        results = filter_paths_for_user(current_user(), results, key='path')

        return jsonify({
            "success": True,
            "results": results,
            "total_found": len(results),
            "query": query,
            "index_ready": index_built
        })

    except Exception as e:
        app_logger.error(f"Error searching files: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/count-files', methods=['GET'])
def count_files():
    """Count the total number of files in a directory (recursive)"""
    from core.path_access import resolve_served_path, walk_visible

    requested = request.args.get('path')
    if not requested:
        return jsonify({"error": "Invalid path"}), 400

    # Libraries only; a traverse-only ancestor counts just the granted files.
    served, refusal = resolve_served_path(requested, mode='browse')
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]
    path = served.path
    if not os.path.exists(path):
        return jsonify({"error": "Invalid path"}), 400

    try:
        file_count = 0
        for root, _, files in walk_visible(served):
            file_count += len(files)

        return jsonify({
            "file_count": file_count,
            "path": path
        })
    except Exception as e:
        app_logger.error(f"Error counting files in {path}: {e}")
        return jsonify({"error": str(e)}), 500


@collection_bp.route('/cbz-preview', methods=['GET'])
def cbz_preview():
    """Extract and return the first image from a CBZ file as base64"""
    file_path = request.args.get('path')
    size = request.args.get('size', 'large')

    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "Invalid file path"}), 400

    denied = enforce_path_access(file_path)
    if denied:
        return denied

    if not file_path.lower().endswith(('.cbz', '.zip')):
        return jsonify({"error": "File is not a CBZ"}), 400

    try:
        with zipfile.ZipFile(file_path, 'r') as zf:
            file_list = zf.namelist()

            image_extensions = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'}
            image_files = []

            for file_name in file_list:
                ext = os.path.splitext(file_name.lower())[1]
                if ext in image_extensions:
                    image_files.append(file_name)

            if not image_files:
                return jsonify({"error": "No image files found in CBZ"}), 404

            image_files.sort()
            first_image = image_files[0]

            with zf.open(first_image) as image_file:
                img = Image.open(image_file)

                if img.mode in ('RGBA', 'LA', 'P'):
                    img = img.convert('RGB')

                original_width, original_height = img.width, img.height

                if size == 'small':
                    max_size = 300
                else:
                    max_size = 1200

                if img.width > max_size or img.height > max_size:
                    img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

                buffer = BytesIO()
                img.save(buffer, format='JPEG', quality=90)
                img_base64 = base64.b64encode(buffer.getvalue()).decode('utf-8')

                return jsonify({
                    "success": True,
                    "preview": f"data:image/jpeg;base64,{img_base64}",
                    "original_size": {"width": original_width, "height": original_height},
                    "display_size": {"width": img.width, "height": img.height},
                    "file_name": first_image,
                    "total_images": len(image_files)
                })

    except Exception as e:
        app_logger.error(f"Error previewing CBZ {file_path}: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Folder Thumbnail Pins & Bulk Regeneration
# =============================================================================
#
# generate_folder_thumbnail_internal lives in app.py (it needs the Flask app's
# static folder and the thumbnail cache), and app.py imports this blueprint, so
# every call below late-imports it — the same circular-import dodge
# core/folder_thumbnails.py already uses for its background worker.


def _regenerate(folder_path):
    """Rebuild one folder's art, overwriting whatever is there. Never raises."""
    from app import generate_folder_thumbnail_internal

    try:
        return generate_folder_thumbnail_internal(folder_path, overwrite=True)
    except Exception as e:
        app_logger.error(f"Error regenerating folder thumbnail for {folder_path}: {e}")
        return False


def _thumbnail_url(folder_path):
    """URL for a folder's freshly written art, or None if nothing was written."""
    return folder_art.art_url(folder_path, 'folder')


@collection_bp.route('/api/config/thumbnails', methods=['POST'])
def save_thumbnail_config():
    """Persist the site-wide folder-thumbnail style settings.

    Owner-only by path: core.auth puts every ``/api/config/`` route behind the
    owner role, so this needs no decorator of its own. It sits in the blueprint
    rather than app.py for the same reason routes/notifications.py does —
    routes defined in app.py have to be hand-mirrored in the test fixture.

    Site-wide, not per user: the art is a real ``folder.png`` on disk shared by
    every viewer, so there is nothing a per-user override could change.
    """
    from core.database import set_user_preference

    try:
        data = request.get_json(silent=True)
        # An empty body is rejected rather than treated as "save the defaults":
        # this endpoint rewrites a site-wide setting, and a malformed request
        # should not quietly reset it for everyone.
        if not isinstance(data, dict) or not data:
            return jsonify({"success": False, "error": "No data provided"}), 400

        style = data.get('folderThumbnailStyle', folder_thumbnails.DEFAULT_STYLE)
        if style not in folder_thumbnails.STYLES:
            return jsonify(
                {"success": False, "error": f"Unknown thumbnail style: {style}"}
            ), 400

        set_user_preference(
            'folder_thumbnail_style', style, category='personalization'
        )
        set_user_preference(
            'folder_thumbnail_nested_overlay',
            bool(data.get('folderThumbnailNestedOverlay', True)),
            category='personalization',
        )

        return jsonify({"success": True, "message": "Thumbnail settings saved"})
    except Exception as e:
        app_logger.error(f"Error saving thumbnail config: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@collection_bp.route('/api/folder-thumbnail/pin', methods=['POST'])
def pin_folder_thumbnail():
    """Pin one comic as its folder's cover, and rebuild the art immediately."""
    data = request.get_json() or {}
    comic_path = data.get('comic_path')

    if not comic_path or not os.path.isfile(comic_path):
        return jsonify({"success": False, "error": "Invalid comic path"}), 400

    # Only a comic has a cover to pin. Without this a stray .txt could be
    # stored as the pin and then quietly occupy a cover slot on every future
    # regeneration -- and in Single Image mode it is the *only* slot, leaving
    # the folder unable to build art at all.
    if not comic_path.lower().endswith(folder_thumbnails.COMIC_EXTENSIONS):
        return jsonify(
            {"success": False, "error": "Only comic files can be pinned"}
        ), 400

    # Containment on the realpath as well as the grant: the comic is read to
    # build the cover and the folder's art is written, so both must lie in a
    # library (or TARGET, which the grid also browses). The pin is stored
    # with the paths exactly as given -- they are joined on file_index.path.
    from core.path_access import (folder_art_write_refusal, resolve_served_path,
                                  STAGING_TARGET)
    _served, refusal = resolve_served_path(comic_path, staging=(STAGING_TARGET,), mode="full")
    folder_path = os.path.dirname(comic_path)
    refusal = refusal or folder_art_write_refusal(folder_path)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]

    if not set_folder_pin(folder_path, comic_path):
        return jsonify({"success": False, "error": "Could not save pin"}), 500

    _regenerate(folder_path)

    return jsonify({
        "success": True,
        "folder_path": folder_path,
        "comic_path": comic_path,
        "thumbnail_url": _thumbnail_url(folder_path),
    })


@collection_bp.route('/api/folder-thumbnail/unpin', methods=['POST'])
def unpin_folder_thumbnail():
    """Drop a folder's pin and rebuild from the automatic cover selection."""
    data = request.get_json() or {}
    folder_path = data.get('folder_path')

    # The grid knows the file it is un-pinning, not always the folder, so accept
    # either and derive one from the other.
    if not folder_path and data.get('comic_path'):
        folder_path = os.path.dirname(data['comic_path'])

    if not folder_path or not os.path.isdir(folder_path):
        return jsonify({"success": False, "error": "Invalid folder path"}), 400

    # Rebuilding writes the folder's art: library (or TARGET) containment on
    # the realpath, plus a 'full' grant, as /api/generate-folder-thumbnail.
    from core.path_access import folder_art_write_refusal
    refusal = folder_art_write_refusal(folder_path)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]

    delete_folder_pin(folder_path)
    _regenerate(folder_path)

    return jsonify({
        "success": True,
        "folder_path": folder_path,
        "thumbnail_url": _thumbnail_url(folder_path),
    })


def _thumbnail_sweep_roots(root_path):
    """Directories a sweep should visit, given an optional starting path.

    With no path the sweep covers every configured library — that is what the
    /config "Regenerate All" button means by "all".
    """
    if root_path:
        return [root_path] if os.path.isdir(root_path) else []
    return [p for p in get_library_roots() if os.path.isdir(p)]


def _walk_folders(roots):
    """Every non-hidden subfolder under ``roots``, excluding the roots themselves.

    **The folder a sweep is invoked on keeps its own art.** Running "Regenerate
    All Thumbnails" on ``/data/DC Comics`` rebuilds every series inside it and
    leaves ``/data/DC Comics/folder.png`` alone — that publisher image is
    usually hand-picked, and it is not what the user is trying to replace. The
    same rule covers the all-libraries sweep from /config, where the roots are
    the library roots themselves.

    This exclusion is a promise the confirmation modal makes to the user, not an
    implementation detail: see partials/modal_regenerate_thumbnails.html.
    """
    found = []
    for root in roots:
        for dirpath, dirnames, _ in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith((".", "_"))]
            if dirpath == root:
                continue
            found.append(dirpath)
    return found


def _run_thumbnail_sweep(op_id, folders, regenerate_all):
    """Worker body for both sweeps. Reports progress, never raises."""
    generated = errors = skipped = 0

    try:
        for i, dirpath in enumerate(folders):
            # "Missing" mode leaves any existing art alone; "regenerate all"
            # replaces every image, including ones the user uploaded — which is
            # exactly why the UI puts a confirmation in front of it.
            if not regenerate_all and folder_art.has_art(dirpath, 'folder'):
                skipped += 1
            elif _regenerate(dirpath):
                generated += 1
            else:
                errors += 1

            app_state.update_operation(
                op_id, current=i + 1, detail=os.path.basename(dirpath)
            )
    finally:
        app_state.complete_operation(op_id)

    # A sweep is the natural moment to drop art left behind by folders that
    # were deleted or renamed outside CLU. Positive evidence only; never raises.
    folder_art.prune_orphans()

    app_logger.info(
        f"Thumbnail sweep finished: {generated} generated, "
        f"{skipped} skipped, {errors} errors"
    )


def _start_thumbnail_sweep(regenerate_all):
    """Register the sweep as a background operation and return its JSON reply.

    Both sweeps run off-request: walking a full library and rebuilding every
    folder takes far longer than gunicorn's 120s timeout, so the request only
    hands back an operation id for the progress UI to poll.
    """
    from core.path_access import folder_art_write_refusal, keep_writable

    data = request.get_json(silent=True) or {}
    requested = data.get('path')
    if requested:
        refusal = folder_art_write_refusal(requested)
        if refusal:
            return jsonify({"success": False, "error": refusal[0]}), refusal[1]
    roots = _thumbnail_sweep_roots(requested)

    if not roots:
        return jsonify({"success": False, "error": "Invalid path"}), 400

    # The walk happens here, in the request, and is narrowed to the folders
    # the requester may write; the sweep thread only gets this list.
    folders = keep_writable(requested, _walk_folders(roots))
    if not folders:
        return jsonify({
            "success": True,
            "operation_id": None,
            "total": 0,
            "message": "No folders to process",
        })

    label = "Regenerate all thumbnails" if regenerate_all else "Generate missing thumbnails"
    op_id = app_state.register_operation("thumbnails", label, total=len(folders))

    threading.Thread(
        target=_run_thumbnail_sweep,
        args=(op_id, folders, regenerate_all),
        daemon=True,
        name="thumbnail-sweep",
    ).start()

    return jsonify({
        "success": True,
        "operation_id": op_id,
        "total": len(folders),
        "message": f"{label} started for {len(folders)} folders",
    })


@collection_bp.route('/api/generate-all-missing-thumbnails', methods=['POST'])
def generate_all_missing_thumbnails():
    """Generate art for every subfolder that has none (recursive, background)."""
    return _start_thumbnail_sweep(regenerate_all=False)


@collection_bp.route('/api/regenerate-all-thumbnails', methods=['POST'])
def regenerate_all_thumbnails():
    """Rebuild art for every subfolder, destroying any existing folder image."""
    return _start_thumbnail_sweep(regenerate_all=True)
