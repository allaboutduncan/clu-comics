"""
OPDS Feed Blueprint

Provides OPDS (Open Publication Distribution System) catalog feeds for browsing,
downloading and page-streaming comics from OPDS-compatible readers like Panels,
Chunky, etc.

Things that look arbitrary and are not:

- **Every link in a feed points back under ``/opds``.** A reader app sends its
  Basic or Bearer credential and holds no session, and ``/opds`` is the only
  prefix whose requests are authenticated that way (``_opds_auth``). Feeds used
  to link to ``/api/download`` and ``/api/thumbnail``, which sit behind the
  session login gate, so with login required an app could browse but every
  download and cover was refused.
- **Files are addressed by ``file_index.id``, never by path**, and resolved
  through ``core.issue_lookup.authorized_file_row``: a forbidden id is a 404,
  the same as an unknown one. A file on disk that is not indexed yet is listed
  by title with no links; it gains them once the index has it.
- **Pages are numbered by ``core.comic_pages``**, the same owner the web reader
  uses, so page N of the stream is page N of the reader. The stream's page
  number is zero-based and ``pse:lastRead`` is one-based: that is the OPDS-PSE
  1.2 spec, and one-based is also how CLU stores a reading position.
- **Feeds are paged** (``OPDS_PAGE_SIZE`` entries, ``?page=`` from 1, with
  ``rel="next"``/``"previous"`` links). A folder of a thousand issues used to
  be one feed. Paging also bounds the page counting: only the files on the
  page being served are counted.
- **Search is the metadata browser's search** (``metadata_browse``): it matches
  the file name, the series and the title, and applies folder grants in SQL, so
  a result is never dropped after the page was cut.
- **Publishers, series and issues come from ComicInfo, not folders**
  (``metadata_browse``, the same query the web library and the token API's
  metadata mode use). They list ``.cbz``/``.cbr`` only, and a CBR carries no
  metadata until it is converted, because the scanner reads zips. Folder
  browse still lists everything.
- **A series entry is one volume** (series, publisher and the ComicInfo
  ``<Volume>``): "Batman" 1940 and 2016 are two entries. The link to the
  issues carries all three, the volume even when it is blank, because a blank
  one names the files that have no volume and a missing one names every
  volume.
- **Fetching a page records no position.** Reader apps fetch pages ahead of the
  one on screen, so a fetch does not say where the reader is. The feed reports
  the saved position (``pse:lastRead``); it is written only by CLU's reader and
  ``PUT /api/v1/progress``.
- **Finishing an issue is inferred** (``core/opds_completion.py``), because
  OPDS gives an app no way to report it: a fetch at the web reader's finish
  line, at a reading pace, marks the issue read. ``OPDS_MARK_READ`` turns it
  off.
"""

from flask import Blueprint, render_template, request, url_for, Response
from core import comic_pages, opds_completion
from core.comicinfo import read_credits
from core.database import (
    get_to_read_items, get_libraries, clear_stats_cache_prefix, current_user_id,
    delete_reading_position, is_issue_read, mark_issue_read,
)
from core.settings import get_bool
from core.app_logging import app_logger
from core.auth_throttle import (
    SCOPE_OPDS, SCOPE_TOKEN, client_address, throttle as auth_throttle,
    token_account_key,
)
from core.issue_lookup import (
    authorized_file_row, fill_page_counts, note_page_count,
    progress_map_for_paths, rows_for_paths,
)
import os
import hashlib
from datetime import datetime, timezone

opds_bp = Blueprint('opds', __name__, url_prefix='/opds')


def _opds_unauthorized():
    """401 with a Basic-Auth challenge OPDS readers understand."""
    return Response(
        "Authentication required", status=401,
        headers={"WWW-Authenticate": 'Basic realm="CLU OPDS"'},
    )


def _opds_throttled(wait):
    """429 while this address is throttled (core/auth_throttle.py).

    Deliberately no ``WWW-Authenticate``: OPDS readers re-prompt (or resend
    the same stored password) on a challenge, and this is not one.
    """
    return Response(
        "Too many failed sign-in attempts. Try again later.", status=429,
        headers={"Retry-After": str(int(wait))},
        mimetype="text/plain",
    )


@opds_bp.before_request
def _opds_auth():
    """Identify the OPDS client so feeds scope to their account.

    In implicit-owner mode (no account has a password) no auth is required and
    the request runs as the owner — unchanged behaviour. Once login is required
    (any password, even on the only account), OPDS requires a credential:
    either HTTP Basic Auth validated against the users table, or the per-user
    ``Authorization: Bearer <token>`` the token API accepts, so an app never
    has to store the account password.
    """
    from flask import g
    from core.auth import (
        bearer_token_from_header, is_login_required, user_for_bearer_token,
    )
    from core.database import (
        get_api_token_digest, get_owner_user, update_last_login, verify_password,
    )

    if not is_login_required():
        g.current_user = get_owner_user()
        return None

    presented = bearer_token_from_header(request.headers.get("Authorization", ""))
    if presented is not None:
        # Same checks, same throttle scope and key as /api/v1: a token guessed
        # here counts against the token, not against an account name.
        address = client_address()
        token_key = token_account_key(presented)
        wait = auth_throttle.retry_after(SCOPE_TOKEN, address, token_key)
        if wait:
            return _opds_throttled(wait)
        matched, user = user_for_bearer_token(
            presented, legacy_digest=get_api_token_digest())
        if not matched:
            auth_throttle.record_failure(SCOPE_TOKEN, address, token_key)
            return _opds_unauthorized()
        auth_throttle.record_success(SCOPE_TOKEN, address, token_key)
        # The legacy global token is the Store Owner.
        g.current_user = user or get_owner_user()
        return None

    auth = request.authorization
    if not auth or not auth.username:
        # No credential at all is not a failed guess: readers ask without
        # one first and send it after the 401 challenge.
        return _opds_unauthorized()

    address = client_address()
    wait = auth_throttle.retry_after(SCOPE_OPDS, address, auth.username)
    if wait:
        return _opds_throttled(wait)

    user = verify_password(auth.username, auth.password or "")
    if not user:
        auth_throttle.record_failure(SCOPE_OPDS, address, auth.username)
        return _opds_unauthorized()
    auth_throttle.record_success(SCOPE_OPDS, address, auth.username)
    g.current_user = user
    update_last_login(user["id"])
    return None


def get_library_roots():
    """Get list of all enabled library root paths."""
    libraries = get_libraries(enabled_only=True)
    if libraries:
        return [lib['path'] for lib in libraries]
    # Fallback for backwards compatibility
    from core.config import get_data_dir
    data_dir = get_data_dir()
    return [data_dir] if os.path.exists(data_dir) else []


def is_valid_library_path(path):
    """Check if a path is within any enabled library.

    Realpath and separator-bounded (``helpers.library.is_within_roots``), so
    a symlink out of a library is refused.
    """
    from helpers.library import is_within_roots

    if not path:
        return False
    return is_within_roots(path, get_library_roots())

# MIME types for comic files
COMIC_MIME_TYPES = {
    '.cbz': 'application/vnd.comicbook+zip',
    '.cbr': 'application/vnd.comicbook-rar',
    '.pdf': 'application/pdf',
    '.epub': 'application/epub+zip',
}

# Extensions to include as comics
COMIC_EXTENSIONS = {'.cbz', '.cbr', '.pdf', '.epub'}

# Extensions to exclude from listing
EXCLUDED_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.html', '.css', '.ds_store', 'cvinfo', '.json', '.db', '.xml'}

# OPDS MIME types. A feed that lists files is an acquisition feed; one that
# only leads to other feeds is a navigation feed.
OPDS_MIME = 'application/atom+xml;profile=opds-catalog;kind=navigation'
OPDS_ACQUISITION_MIME = 'application/atom+xml;profile=opds-catalog;kind=acquisition'

# OPDS-PSE 1.2 allows a streamed page to be one of these three types only; any
# other page (WebP, BMP) is re-encoded as JPEG on the way out.
PSE_IMAGE_TYPES = frozenset({'image/jpeg', 'image/png', 'image/gif'})

# The most time one feed spends counting pages for files that have no stored
# count yet. Files past the budget are listed without a stream link this time
# and counted on a later request.
PAGE_COUNT_BUDGET_SECONDS = 8

# Entries per feed page.
OPDS_PAGE_SIZE = 100

# The shortest search worth running, as on the web UI's file search.
MIN_SEARCH_LENGTH = 2

OPENSEARCH_MIME = 'application/opensearchdescription+xml'


def generate_feed_id(path):
    """Generate a stable UUID-like ID from a path."""
    hash_val = hashlib.md5(path.encode(), usedforsecurity=False).hexdigest()
    return f"urn:uuid:{hash_val[:8]}-{hash_val[8:12]}-{hash_val[12:16]}-{hash_val[16:20]}-{hash_val[20:32]}"


def get_timestamp():
    """Get current timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def atom_date(value):
    """A stored timestamp as an Atom (RFC 3339) date, or None.

    SQLite's ``CURRENT_TIMESTAMP`` is ``YYYY-MM-DD HH:MM:SS`` in UTC.
    """
    if not value:
        return None
    text = str(value).strip()
    if 'T' in text:
        return text if text.endswith('Z') or '+' in text[10:] else text + 'Z'
    try:
        parsed = datetime.strptime(text[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    return parsed.strftime('%Y-%m-%dT%H:%M:%SZ')


def get_directory_listing_for_opds(path):
    """Get directory listing optimized for OPDS (directories and comic files only)."""
    directories = []
    files = []

    try:
        entries = os.listdir(path)

        for entry in entries:
            # Skip hidden files and directories
            if entry.startswith(('.', '_')):
                continue

            full_path = os.path.join(path, entry)
            try:
                stat = os.stat(full_path)
                if stat.st_mode & 0o40000:  # Directory
                    directories.append({
                        'name': entry,
                        'path': full_path
                    })
                else:  # File
                    ext = os.path.splitext(entry)[1].lower()
                    if ext in COMIC_EXTENSIONS:
                        files.append({
                            'name': entry,
                            'path': full_path,
                            'size': stat.st_size,
                            'mime_type': COMIC_MIME_TYPES.get(ext, 'application/octet-stream')
                        })
            except (OSError, IOError):
                continue

        # Sort alphabetically
        directories.sort(key=lambda d: d['name'].lower())
        files.sort(key=lambda f: f['name'].lower())

    except Exception as e:
        app_logger.error(f"Error listing directory {path}: {e}")

    return directories, files


def folder_thumbnail_link(folder_path):
    """``(url, mimetype)`` for a folder's cover art, or ``(None, None)``.

    Goes through ``core.folder_art`` like the web grid: cached art first
    (#720), a legacy ``folder.*`` on disk otherwise, and every extension the
    grid accepts. The URL names the folder and the kind, never a file, and is
    served by this blueprint so the reader's own credential reaches it.
    """
    from core import folder_art

    record = folder_art.find_art(folder_path, 'folder')
    if not record:
        return None, None
    url = url_for(
        'opds.folder_art',
        folder=folder_path,
        kind='folder',
        v=int(record.get('updated_at') or 0),
        _external=True,
    )
    ext = os.path.splitext(record.get('path') or '')[1].lower()
    return url, folder_art.MIME_TYPES.get(ext, 'image/jpeg')


def folder_thumbnail_url(folder_path):
    """Absolute URL for a folder's cover art, or None when it has none."""
    return folder_thumbnail_link(folder_path)[0]


def _folder_entry(path, title, updated=None):
    thumbnail_url, thumbnail_type = folder_thumbnail_link(path)
    return {
        'id': generate_feed_id(path),
        'title': title,
        'updated': updated or get_timestamp(),
        'type': 'navigation',
        'href': url_for('opds.browse', path=path, _external=True),
        'thumbnail_url': thumbnail_url,
        'thumbnail_type': thumbnail_type,
    }


def _file_entries(files):
    """Feed entries for a list of ``{'name', 'path', 'size', 'mime_type'}``.

    Ids, page counts and the user's reading positions are each one batched
    lookup for the whole list. A file the index does not hold yet has no id to
    link to and is listed by title only.
    """
    import time
    from core.thumbnail_cache import can_thumbnail

    paths = [f['path'] for f in files]
    indexed = rows_for_paths(paths)
    rows = [
        {'id': row['id'], 'path': path, 'page_count': row['page_count']}
        for path, row in indexed.items()
    ]
    fill_page_counts(rows, deadline=time.monotonic() + PAGE_COUNT_BUDGET_SECONDS)
    page_counts = {row['path']: row['page_count'] for row in rows}
    progress = progress_map_for_paths(paths)

    entries = []
    for file_info in files:
        path = file_info['path']
        entry = {
            'id': generate_feed_id(path),
            'title': file_info.get('title') or file_info['name'],
            'updated': file_info.get('updated') or get_timestamp(),
            'type': 'acquisition',
            'mime_type': file_info['mime_type'],
            'size': file_info.get('size'),
            # Present only for entries built from ComicInfo (_issue_files).
            'summary': file_info.get('summary'),
            'issued': file_info.get('issued'),
            'publisher': file_info.get('publisher'),
            'authors': file_info.get('authors') or [],
            'content': file_info.get('content'),
        }
        row = indexed.get(path)
        if row is None:
            entries.append(entry)
            continue

        file_id = row['id']
        entry['download_url'] = url_for('opds.download', file_id=file_id, _external=True)
        if can_thumbnail(path):
            entry['thumbnail_url'] = url_for('opds.cover', file_id=file_id, _external=True)
            entry['thumbnail_type'] = 'image/jpeg'

        count = page_counts.get(path)
        if count:
            stream = url_for('opds.stream', file_id=file_id, _external=True)
            # The placeholders are appended, not passed to url_for, which
            # would percent-encode the braces the reader has to find.
            entry['stream_url'] = stream + '?page={pageNumber}&width={maxWidth}'
            entry['image_url'] = stream + '?page=0'
            entry['page_count'] = count
            position = progress.get(path)
            if position and position.get('page_number'):
                # One-based in both the spec and reading_positions.
                entry['last_read'] = max(1, min(count, int(position['page_number'])))
                entry['last_read_date'] = atom_date(position.get('updated_at'))
        entries.append(entry)
    return entries


def issue_title(item):
    """``Series #Number: Title`` from ComicInfo, or the file name without it.

    The number is the stored ``<Number>`` verbatim: it is free text ("1.MU",
    "-1"), and a blank one is simply left out rather than shown as a bare ``#``.
    """
    series = (item.get('series') or '').strip()
    if not series:
        return item.get('name') or os.path.basename(item.get('path') or '')
    title = series
    number = str(item.get('number') or '').strip()
    if number:
        title += f' #{number}'
    subtitle = (item.get('title') or '').strip()
    if subtitle and subtitle.lower() != series.lower():
        title += f': {subtitle}'
    return title


def series_title(name, volume='', year=''):
    """A series entry's title: ``Batman (2016)`` for a volume that is a year,
    ``Batman Vol. 3`` for any other. With no volume, the start year of the
    files tells it apart (``static/js/metadata_browser.js`` ``seriesLabel``
    is the web library's copy of the volume half).
    """
    volume = str(volume or '').strip()
    if volume.isdigit() and len(volume) == 4:
        return f'{name} ({volume})'
    if volume:
        return f'{name} Vol. {volume}'
    return f'{name} ({year})' if year else name


def _issue_files(items):
    """``metadata_browse`` issue rows as the dicts ``_file_entries`` takes."""
    listed = []
    for item in items:
        path = item.get('path') or ''
        ext = os.path.splitext(path)[1].lower()
        year = str(item.get('year') or '').strip()
        writers = [w.strip() for w in str(item.get('writer') or '').split(',')]
        listed.append({
            'name': item.get('name') or os.path.basename(path),
            'path': path,
            'size': item.get('size'),
            'mime_type': COMIC_MIME_TYPES.get(ext, 'application/octet-stream'),
            'title': issue_title(item),
            'summary': (item.get('summary') or '').strip() or None,
            'issued': year if year.isdigit() and len(year) == 4 else None,
            'publisher': (item.get('publisher') or '').strip() or None,
            'authors': [w for w in writers if w],
        })
    return listed


def _group_entries(items, href_for, title_for):
    """Navigation entries for publisher or series rows of ``metadata_browse``.

    Each row names one comic as its cover (``cover_path``); the ids for a whole
    page of them are one lookup.
    """
    from core.thumbnail_cache import can_thumbnail

    covers = rows_for_paths([i['cover_path'] for i in items if i.get('cover_path')])
    entries = []
    for item in items:
        href = href_for(item)
        count = item.get('count') or 0
        entry = {
            'id': generate_feed_id(href),
            'title': title_for(item),
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': href,
            'content': f"{count} issue{'' if count == 1 else 's'}",
        }
        cover = covers.get(item.get('cover_path'))
        if cover and can_thumbnail(item['cover_path']):
            entry['thumbnail_url'] = url_for('opds.cover', file_id=cover['id'], _external=True)
            entry['thumbnail_type'] = 'image/jpeg'
        entries.append(entry)
    return entries


def _user_prefixes():
    """The requesting user's folder scope for ``metadata_browse``."""
    from flask import g
    from core.auth import accessible_folder_prefixes

    return accessible_folder_prefixes(getattr(g, 'current_user', None))


def _page_arg():
    """The requested feed page, from 1. Anything unusable is page 1."""
    try:
        return max(1, int(request.args.get('page', 1)))
    except (TypeError, ValueError):
        return 1


def _page_slice(items, page):
    """The slice of *items* that is feed page *page*."""
    start = (page - 1) * OPDS_PAGE_SIZE
    return items[start:start + OPDS_PAGE_SIZE]


def _paging(total, page, endpoint, **args):
    """Template context for a paged feed: totals and the neighbouring pages.

    Page 1 carries no ``page`` argument, so the first page of a feed has one
    URL whether or not it was reached through a link.
    """
    def url(number):
        extra = dict(args)
        if number > 1:
            extra['page'] = number
        return url_for(endpoint, _external=True, **extra)

    last = max(1, -(-total // OPDS_PAGE_SIZE))
    return {
        'total': total,
        'per_page': OPDS_PAGE_SIZE,
        'start_index': (page - 1) * OPDS_PAGE_SIZE + 1,
        'self_url': url(page),
        'first_url': url(1) if page > 1 else None,
        'previous_url': url(page - 1) if page > 1 else None,
        'next_url': url(page + 1) if page < last else None,
    }


def _feed_response(entries, paging=None, **context):
    """Render a feed, typed by what it lists."""
    has_files = any(e['type'] == 'acquisition' for e in entries)
    if paging:
        context['self_url'] = paging['self_url']
    xml = render_template(
        'opds_feed.xml', entries=entries, paging=paging,
        search_url=url_for('opds.opensearch', _external=True), **context)
    return Response(xml, mimetype=OPDS_ACQUISITION_MIME if has_files else OPDS_MIME)


@opds_bp.route('/')
def root():
    """Root OPDS catalog: publishers and series from ComicInfo, the folder
    tree, and the user's reading list."""
    entries = [
        {
            'id': generate_feed_id('/opds/publishers'),
            'title': 'Publishers',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.publishers', _external=True),
            'content': 'Browse by publisher, then series',
        },
        {
            'id': generate_feed_id('/opds/series'),
            'title': 'Series',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.series', _external=True),
            'content': 'Every series, A to Z',
        },
        {
            'id': generate_feed_id('/opds/browse'),
            'title': 'Folders',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.browse', _external=True),
            'content': 'Browse the library folders',
        },
        {
            'id': generate_feed_id('/opds/to-read'),
            'title': 'Want to Read',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.to_read', _external=True),
            'content': 'Issues and folders you marked to read',
        },
        {
            'id': generate_feed_id('/opds/reading-lists'),
            'title': 'Reading Lists',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.reading_lists', _external=True),
            'content': 'Curated lists of issues, in reading order',
        },
        {
            'id': generate_feed_id('/opds/on-the-stack'),
            'title': 'On the Stack',
            'updated': get_timestamp(),
            'type': 'navigation',
            'href': url_for('opds.on_the_stack', _external=True),
            'content': 'The next unread issue of each series and reading list you follow',
        },
    ]

    return _feed_response(
        entries,
        feed_id=generate_feed_id('/opds'),
        feed_title='Comic Library',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.root', _external=True),
        parent_url=None,
    )


@opds_bp.route('/browse')
def browse():
    """Browse library directories and comics."""
    current_path = request.args.get('path', None)
    library_roots = get_library_roots()

    # If no path specified, show all libraries at root level
    if not current_path:
        from flask import g
        from core.auth import is_login_required, accessible_library_ids

        entries = []
        libraries = get_libraries(enabled_only=True)
        allowed = accessible_library_ids(g.current_user) if is_login_required() else None

        for lib in libraries:
            if allowed is not None and lib['id'] not in allowed:
                continue  # library not granted to this user
            if os.path.exists(lib['path']):
                entries.append(_folder_entry(lib['path'], lib['name']))

        return _feed_response(
            entries,
            feed_id=generate_feed_id('/opds/browse'),
            feed_title='Libraries',
            updated=get_timestamp(),
            start_url=url_for('opds.root', _external=True),
            self_url=url_for('opds.browse', _external=True),
            parent_url=url_for('opds.root', _external=True),
        )

    # Security check - ensure path is within any configured library
    if not is_valid_library_path(current_path):
        return Response("Access denied", status=403)

    # Per-user folder scope: deny paths the user can't reach; allow 'traverse'
    # ancestors so they can navigate down to a granted subfolder.
    from flask import g
    from core.auth import is_login_required, folder_access_level, filter_paths_for_user
    _opds_user = getattr(g, 'current_user', None)
    if is_login_required() and folder_access_level(_opds_user, current_path) == 'none':
        return Response("Access denied", status=403)

    if not os.path.exists(current_path):
        return Response("Directory not found", status=404)

    directories, files = get_directory_listing_for_opds(current_path)
    # Hide out-of-grant entries; keep navigable ancestor directories.
    directories = filter_paths_for_user(_opds_user, directories, key='path', allow_traverse=True)
    files = filter_paths_for_user(_opds_user, files, key='path')

    # Folders first, then files, cut to one page before anything is looked
    # up: ids, page counts and positions are resolved for this page only.
    page = _page_arg()
    listed = [('dir', d) for d in directories] + [('file', f) for f in files]
    shown = _page_slice(listed, page)
    entries = [_folder_entry(d['path'], d['name']) for kind, d in shown if kind == 'dir']
    entries.extend(_file_entries([f for kind, f in shown if kind == 'file']))

    # Determine parent URL - check if we're at a library root
    parent_url = None
    normalized_path = os.path.normpath(current_path)
    is_library_root = normalized_path in [os.path.normpath(r) for r in library_roots]

    if is_library_root:
        # At library root, parent is the browse root (library listing)
        parent_url = url_for('opds.browse', _external=True)
    else:
        parent_path = os.path.dirname(current_path)
        parent_url = url_for('opds.browse', path=parent_path, _external=True)

    # Feed title is the folder name or library name for root
    feed_title = os.path.basename(current_path) or 'Library'

    return _feed_response(
        entries,
        feed_id=generate_feed_id(current_path),
        feed_title=feed_title,
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.browse', path=current_path, _external=True),
        parent_url=parent_url,
        paging=_paging(len(listed), page, 'opds.browse', path=current_path),
    )


@opds_bp.route('/to-read')
def to_read():
    """List items marked as 'Want to Read'."""
    try:
        items = get_to_read_items()
    except Exception as e:
        app_logger.error(f"Error getting to-read items: {e}")
        items = []

    # A to-read list can name something the user has since lost access to;
    # its name is not shown either.
    from flask import g
    from core.auth import filter_paths_for_user
    user = getattr(g, 'current_user', None)
    folders = [i for i in items if i.get('type', 'file') == 'folder']
    files = [i for i in items if i.get('type', 'file') != 'folder']
    folders = filter_paths_for_user(user, folders, key='path', allow_traverse=True)
    files = filter_paths_for_user(user, files, key='path')

    page = _page_arg()
    total = len(folders) + len(files)
    shown = _page_slice(folders + files, page)
    folders = [i for i in shown if i.get('type', 'file') == 'folder']
    files = [i for i in shown if i.get('type', 'file') != 'folder']

    entries = []
    for item in folders:
        item_path = item.get('path', '')
        entries.append(_folder_entry(
            item_path, os.path.basename(item_path), atom_date(item.get('created_at'))))

    listed = []
    for item in files:
        item_path = item.get('path', '')
        ext = os.path.splitext(item_path)[1].lower()
        try:
            size = os.path.getsize(item_path)
        except (OSError, IOError):
            size = 0
        listed.append({
            'name': os.path.basename(item_path),
            'path': item_path,
            'size': size,
            'mime_type': COMIC_MIME_TYPES.get(ext, 'application/octet-stream'),
            'updated': atom_date(item.get('created_at')),
        })
    entries.extend(_file_entries(listed))

    return _feed_response(
        entries,
        feed_id=generate_feed_id('/opds/to-read'),
        feed_title='Want to Read',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.to_read', _external=True),
        parent_url=url_for('opds.root', _external=True),
        paging=_paging(total, page, 'opds.to_read'),
    )


# The most stack entries one user is shown, as on the web's full-page view.
STACK_LIMIT = 100


@opds_bp.route('/on-the-stack')
def on_the_stack():
    """On the Stack: the next unread issue of each subscribed series and each
    bookmarked reading list, most recently read first."""
    from flask import g
    from core.auth import filter_paths_for_user
    from core.database import get_stack_items

    try:
        items = get_stack_items(limit=STACK_LIMIT)
    except Exception as e:
        app_logger.error(f"Error getting on-the-stack items: {e}")
        items = []
    # A next-up issue in a folder the user cannot read is not named.
    items = filter_paths_for_user(getattr(g, 'current_user', None), items, key='file_path')

    page = _page_arg()
    listed = []
    for item in _page_slice(items, page):
        path = item.get('file_path') or ''
        ext = os.path.splitext(path)[1].lower()
        try:
            size = os.path.getsize(path)
        except (OSError, IOError):
            size = 0
        list_name = item.get('reading_list_name')
        listed.append({
            'name': item.get('file_name') or os.path.basename(path),
            'path': path,
            'size': size,
            'mime_type': COMIC_MIME_TYPES.get(ext, 'application/octet-stream'),
            'title': issue_title({
                'series': item.get('series_name'),
                'number': item.get('issue_number'),
                'name': item.get('file_name'),
                'path': path,
            }),
            'content': f'Next in {list_name}' if list_name else 'Next in this series',
            'updated': atom_date(item.get('last_read_at') or item.get('added_at')),
        })

    response = _feed_response(
        _file_entries(listed),
        feed_id=generate_feed_id('/opds/on-the-stack'),
        feed_title='On the Stack',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.on_the_stack', _external=True),
        parent_url=url_for('opds.root', _external=True),
        paging=_paging(len(items), page, 'opds.on_the_stack'),
    )
    # A list of issues even when it is empty.
    response.mimetype = OPDS_ACQUISITION_MIME
    return response


# ---------------------------------------------------------------------------
# Reading lists
# ---------------------------------------------------------------------------

def _entry_path(entry):
    """The file a reading-list entry points at: a hand-picked one wins."""
    return entry.get('manual_override_path') or entry.get('matched_file_path')


@opds_bp.route('/reading-lists')
def reading_lists():
    """Every reading list, newest first, as the Reading Lists page shows them.

    Lists are shared: every user sees every list, and the read count is the
    viewer's own.
    """
    from flask import g
    from core.auth import filter_paths_for_user
    from core.database import get_reading_list_matched_counts, get_reading_lists_page
    from core.thumbnail_cache import can_thumbnail

    page = _page_arg()
    result = get_reading_lists_page(page=page, per_page=OPDS_PAGE_SIZE)
    # get_reading_lists_page clamps a page past the end to the last one; here
    # a page past the end is an empty feed, like every other feed.
    lists = result['lists'] if page == result['page'] else []
    matched = get_reading_list_matched_counts([lst['id'] for lst in lists])

    # The card's cover is a comic, and a comic in a folder the user cannot read
    # would 404 at /opds/cover: take the first cover they can.
    user = getattr(g, 'current_user', None)
    wanted = [{'path': p} for lst in lists for p in lst.get('covers') or []]
    allowed = {i['path'] for i in filter_paths_for_user(user, wanted, key='path')}
    cover_rows = rows_for_paths(sorted(allowed))

    entries = []
    for lst in lists:
        total = lst.get('entry_count') or 0
        href = url_for('opds.reading_list', list_id=lst['id'], _external=True)
        entry = {
            'id': generate_feed_id(f"/opds/reading-lists/{lst['id']}"),
            'title': lst.get('name') or f"Reading list {lst['id']}",
            'updated': atom_date(lst.get('created_at')) or get_timestamp(),
            'type': 'navigation',
            'href': href,
            # The feed it opens lists issues, not more folders.
            'link_kind': 'acquisition',
            'content': (f"{lst.get('read_count') or 0} of {total} read"
                        f" \u00b7 {matched.get(lst['id'], 0)} in library"),
        }
        for path in lst.get('covers') or []:
            row = cover_rows.get(path)
            if row and can_thumbnail(path):
                entry['thumbnail_url'] = url_for('opds.cover', file_id=row['id'], _external=True)
                entry['thumbnail_type'] = 'image/jpeg'
                break
        entries.append(entry)

    return _feed_response(
        entries,
        feed_id=generate_feed_id('/opds/reading-lists'),
        feed_title='Reading Lists',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.reading_lists', _external=True),
        parent_url=url_for('opds.root', _external=True),
        paging=_paging(result['total'], page, 'opds.reading_lists'),
    )


@opds_bp.route('/reading-lists/<int:list_id>')
def reading_list(list_id):
    """One reading list's issues, in the list's own order.

    An entry with no file in the library is left out (a reader app has nothing
    to open), and so is one in a folder the user cannot read.
    """
    from flask import g
    from core.auth import filter_paths_for_user
    from core.database import get_reading_list

    lst = get_reading_list(list_id)
    if not lst:
        return Response("Reading list not found", status=404)

    total = len(lst.get('entries') or [])
    items, seen = [], set()
    for position, entry in enumerate(lst.get('entries') or [], start=1):
        path = _entry_path(entry)
        # The same file twice would be two Atom entries with one id.
        if not path or path in seen:
            continue
        seen.add(path)
        items.append({'path': path, 'position': position, 'entry': entry})
    items = filter_paths_for_user(getattr(g, 'current_user', None), items, key='path')

    page = _page_arg()
    listed = []
    for item in _page_slice(items, page):
        path, entry = item['path'], item['entry']
        ext = os.path.splitext(path)[1].lower()
        try:
            size = os.path.getsize(path)
        except (OSError, IOError):
            size = 0
        name = os.path.basename(path.replace('\\', '/'))
        listed.append({
            'name': name,
            'path': path,
            'size': size,
            'mime_type': COMIC_MIME_TYPES.get(ext, 'application/octet-stream'),
            'title': issue_title({
                'series': entry.get('series'),
                'number': entry.get('issue_number'),
                'name': name,
                'path': path,
            }),
            'content': f"{item['position']} of {total} in {lst.get('name') or 'this list'}",
        })

    response = _feed_response(
        _file_entries(listed),
        feed_id=generate_feed_id(f'/opds/reading-lists/{list_id}'),
        feed_title=lst.get('name') or 'Reading List',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.reading_list', list_id=list_id, _external=True),
        parent_url=url_for('opds.reading_lists', _external=True),
        paging=_paging(len(items), page, 'opds.reading_list', list_id=list_id),
    )
    # A list of issues even when it is empty.
    response.mimetype = OPDS_ACQUISITION_MIME
    return response


# ---------------------------------------------------------------------------
# Search (OpenSearch)
# ---------------------------------------------------------------------------


@opds_bp.route('/opensearch.xml')
def opensearch():
    """The OpenSearch description every feed links to with ``rel="search"``."""
    # Appended, not passed to url_for, which would percent-encode the braces.
    template = url_for('opds.search', _external=True) + '?q={searchTerms}'
    xml = render_template('opds_opensearch.xml', template_url=template)
    return Response(xml, mimetype=OPENSEARCH_MIME)


@opds_bp.route('/search')
def search():
    """Issues whose file name, series or title contains ``q``."""
    from core.database import metadata_browse

    query = (request.args.get('q') or '').strip()
    page = _page_arg()
    items, total = [], 0
    if len(query) >= MIN_SEARCH_LENGTH:
        result = metadata_browse(
            'issue', {'search': query},
            offset=(page - 1) * OPDS_PAGE_SIZE, limit=OPDS_PAGE_SIZE,
            allowed_prefixes=_user_prefixes(),
        )
        items, total = result.get('items') or [], result.get('total') or 0

    xml_context = dict(
        feed_id=generate_feed_id('/opds/search?q=' + query),
        feed_title=f'Search: {query}' if query else 'Search',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.search', q=query, _external=True),
        parent_url=url_for('opds.root', _external=True),
        paging=_paging(total, page, 'opds.search', q=query),
    )
    response = _feed_response(_file_entries(_issue_files(items)), **xml_context)
    # A result feed lists files even when it is empty.
    response.mimetype = OPDS_ACQUISITION_MIME
    return response


# ---------------------------------------------------------------------------
# Publishers, series and issues, from ComicInfo
# ---------------------------------------------------------------------------


def _browse_page(axis, filters, page):
    """One feed page of ``metadata_browse`` for the requesting user."""
    from core.database import metadata_browse

    result = metadata_browse(
        axis, filters,
        offset=(page - 1) * OPDS_PAGE_SIZE, limit=OPDS_PAGE_SIZE,
        allowed_prefixes=_user_prefixes(),
    )
    return result.get('items') or [], result.get('total') or 0


@opds_bp.route('/publishers')
def publishers():
    """Every publisher named in the library's ComicInfo."""
    page = _page_arg()
    items, total = _browse_page('publisher', {}, page)
    entries = _group_entries(
        items,
        href_for=lambda i: url_for('opds.series', publisher=i['value'], _external=True),
        title_for=lambda i: i['name'],
    )
    return _feed_response(
        entries,
        feed_id=generate_feed_id('/opds/publishers'),
        feed_title='Publishers',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.publishers', _external=True),
        parent_url=url_for('opds.root', _external=True),
        paging=_paging(total, page, 'opds.publishers'),
    )


@opds_bp.route('/series')
def series():
    """Series, for one publisher (``?publisher=``) or for the whole library.
    One entry per volume of a series."""
    publisher = (request.args.get('publisher') or '').strip()
    page = _page_arg()
    filters = {'publisher': [publisher]} if publisher else {}
    items, total = _browse_page('series', filters, page)

    def href_for(item):
        # The volume always: blank means the files that have none.
        args = {'series': item['value'], 'volume': item.get('volume') or ''}
        if item.get('publisher'):
            args['publisher'] = item['publisher']
        return url_for('opds.issues', _external=True, **args)

    def title_for(item):
        return series_title(item['name'], item.get('volume'), item.get('year'))

    args = {'publisher': publisher} if publisher else {}
    return _feed_response(
        _group_entries(items, href_for, title_for),
        feed_id=generate_feed_id('/opds/series?publisher=' + publisher),
        feed_title=publisher or 'Series',
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.series', _external=True, **args),
        parent_url=url_for('opds.publishers' if publisher else 'opds.root', _external=True),
        paging=_paging(total, page, 'opds.series', **args),
    )


@opds_bp.route('/issues')
def issues():
    """The issues of one series (``?series=``, optionally ``&publisher=`` and
    ``&volume=``), in issue order. A blank ``volume`` lists the files with no
    volume; without the argument every volume is listed."""
    series_name = (request.args.get('series') or '').strip()
    publisher = (request.args.get('publisher') or '').strip()
    if not series_name:
        return Response("Missing series", status=400, mimetype="text/plain")

    page = _page_arg()
    filters = {'series': [series_name]}
    args = {'series': series_name}
    if publisher:
        filters['publisher'] = [publisher]
        args['publisher'] = publisher
    volume = None
    if 'volume' in request.args:
        volume = request.args['volume'].strip()
        filters['volume'] = volume
        args['volume'] = volume
    items, total = _browse_page('issue', filters, page)

    parent_args = {'publisher': publisher} if publisher else {}
    response = _feed_response(
        _file_entries(_issue_files(items)),
        feed_id=generate_feed_id(
            '/opds/issues?' + publisher + '/' + series_name
            + ('' if volume is None else '/' + volume)),
        feed_title=series_title(series_name, volume),
        updated=get_timestamp(),
        start_url=url_for('opds.root', _external=True),
        self_url=url_for('opds.issues', _external=True, **args),
        parent_url=url_for('opds.series', _external=True, **parent_args),
        paging=_paging(total, page, 'opds.issues', **args),
    )
    response.mimetype = OPDS_ACQUISITION_MIME
    return response


# ---------------------------------------------------------------------------
# Files: page stream, download, cover and folder art
# ---------------------------------------------------------------------------
# All addressed by file_index.id and all behind _opds_auth, so the credential
# that fetched the feed also fetches everything the feed links to.


def _not_found():
    return Response("Not found", status=404, mimetype="text/plain")


def _served_row(file_id):
    """The row for an id the requesting user may read and that is on disk."""
    row = authorized_file_row(file_id)
    if not row or not os.path.isfile(row['path']):
        return None
    return row


def _note_stream_fetch(path, page, page_count):
    """Mark the issue read when this fetch means the user finished it.

    The decision is ``core.opds_completion``'s. The bookkeeping is the web
    reader's for a finished comic (the read with its credits, the user's
    Insights caches, the bookmark), without a session, a time or a Metron
    scrobble: those would be invented. An issue already read is left alone, so
    re-reading does not move its date. Nothing here may fail the page.
    """
    try:
        if not get_bool("OPDS_MARK_READ"):
            return
        user_id = current_user_id()
        if not opds_completion.note_fetch(user_id, path, page, page_count):
            return
    except Exception as e:
        app_logger.warning(f"OPDS: could not track the stream of {path}: {e}")
        return

    # The tracker reports a finish once. If the read is not recorded, hand it
    # back, so the next fetch past the finish line tries again.
    try:
        if is_issue_read(path):
            return
        credits, _ = read_credits(path)
        if not mark_issue_read(path, page_count=page_count, **credits):
            opds_completion.retry(user_id, path)
            return
        clear_stats_cache_prefix(f"u{user_id}:")
        delete_reading_position(path)
        # mark_issue_read logs the read itself at INFO; this says why.
        app_logger.debug(f"OPDS: {path} was streamed to the end by user {user_id}")
    except Exception as e:
        opds_completion.retry(user_id, path)
        app_logger.warning(f"OPDS: could not mark {path} as read: {e}")


@opds_bp.route('/stream/<int:file_id>')
def stream(file_id):
    """One page of a comic (OPDS-PSE). ``page`` is zero-based; ``width`` is the
    widest image the reader wants, and a narrower page is sent as it is."""
    row = _served_row(file_id)
    if not row:
        return _not_found()

    try:
        page = int(request.args.get('page', 0))
    except (TypeError, ValueError):
        return Response("Invalid page", status=400, mimetype="text/plain")

    path = row['path']
    try:
        data, mimetype = comic_pages.read_page(path, page)
        page_count = comic_pages.page_count(path)
        note_page_count(row, page_count)
    except (comic_pages.UnsupportedFormat, comic_pages.PageOutOfRange):
        return _not_found()
    except comic_pages.PageUnreadable:
        return Response("Page could not be read", status=500, mimetype="text/plain")
    except Exception as e:
        from helpers import describe_archive_error
        app_logger.warning(
            f"OPDS stream cannot read page {page} of {path}: {describe_archive_error(e)}")
        return Response("Archive could not be read", status=500, mimetype="text/plain")

    data, mimetype = comic_pages.fit_page(
        data, mimetype,
        max_width=comic_pages.clamp_width(request.args.get('width')),
        allowed_types=PSE_IMAGE_TYPES,
    )
    _note_stream_fetch(path, page, page_count)
    response = Response(data, mimetype=mimetype)
    response.headers['Cache-Control'] = f'private, max-age={comic_pages.PAGE_MAX_AGE}'
    return response


@opds_bp.route('/download/<int:file_id>')
def download(file_id):
    """The whole file, with Range support."""
    from helpers import serve_comic_file

    row = _served_row(file_id)
    if not row:
        return _not_found()
    return serve_comic_file(
        row['path'], range_header=request.headers.get('Range'), as_attachment=True)


@opds_bp.route('/cover/<int:file_id>')
def cover(file_id):
    """The comic's cached thumbnail, made now if there is none yet.

    ``core.thumbnail_cache`` owns the cache; this only serves from it. A stale
    or missing thumbnail is regenerated in the request: a reader app shows the
    image it is given and does not poll a placeholder the way the web grid does.
    """
    from flask import send_from_directory
    from werkzeug.exceptions import NotFound
    from core import thumbnail_cache

    row = _served_row(file_id)
    if not row or not thumbnail_cache.can_thumbnail(row['path']):
        return _not_found()

    path = row['path']
    cache_path = thumbnail_cache.thumbnail_cache_path(path)
    if not os.path.exists(cache_path) or thumbnail_cache.is_thumbnail_stale(path, cache_path):
        thumbnail_cache.regenerate_thumbnail(path, cache_path)

    try:
        response = send_from_directory(
            os.path.dirname(cache_path), os.path.basename(cache_path),
            mimetype='image/jpeg')
        return thumbnail_cache.apply_cache_hit_headers(response)
    except (OSError, NotFound):
        # Unreadable or never produced: nothing to serve.
        return _not_found()


@opds_bp.route('/folder-art', endpoint='folder_art')
def serve_folder_art():
    """A folder's cover art, by folder and kind.

    The same body as ``/api/folder-thumbnail?folder=&kind=``, so the
    confinement (library containment on the realpath, then the user's grant on
    the folder) cannot drift between the two.
    """
    from routes.collection import _serve_folder_art

    folder = request.args.get('folder')
    if not folder:
        return _not_found()
    # Stricter than the shared body, which also admits WATCH, TARGET and the
    # system temp directory: a feed only ever links to library folders.
    if not is_valid_library_path(folder):
        return Response("Access denied", status=403)
    return _serve_folder_art(folder)
