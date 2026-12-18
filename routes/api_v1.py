"""
v1 JSON API for the offline mobile/desktop client.

All endpoints are mounted under /api/v1/ and require a long-lived bearer
token. Tokens are per-user (api_tokens table, stored hashed) and resolve the
request to that user via g.current_user, so reading progress / favorites /
library scope are per-account. A legacy single global token (user_preferences
key='api_token') still works and maps to the Store Owner. When no token exists
at all, the entire blueprint returns 503 so it cannot be probed.

Identity contract:
- Browse / cover / download endpoints accept file_index.id (integer).
- Reading-progress endpoints accept comic_path (the absolute path the
  server has on disk), matching the existing reading_positions UNIQUE key.
"""

import os

from flask import Blueprint, jsonify, request, Response

from core.app_logging import app_logger
from core.database import (
    clear_stats_cache_prefix,
    compute_volumes_for_paths,
    current_user_id,
    filesystem_browse_issues,
    filesystem_browse_publishers,
    filesystem_browse_series,
    get_api_browse_mode,
    get_api_token_digest,
    get_db_connection,
    has_api_tokens,
    get_favorite_publishers_paginated,
    get_reading_position,
    get_reading_positions_since_paginated,
    get_recent_files_paginated,
    get_to_read_items_paginated,
    mark_issue_read,
    metadata_browse,
    save_reading_position,
)
from core.issue_lookup import (
    authorized_file_row as _authorized_file_row,
    grants_apply as _grants_apply,
    id_for_path as _id_for_path,
    note_page_count,
    progress_map_for_paths as _progress_map_for_paths,
)
from core import comic_pages
from core.path_access import grant_level_filter, resolve_served_path
from core.reading_sessions import note_reading_activity
from core.version import __version__
from helpers import create_thumbnail_streaming, describe_archive_error, serve_comic_file


api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def _api_enabled(legacy_digest):
    """The token API is enabled once any per-user token OR a legacy global
    token exists. Otherwise the whole blueprint returns 503 (probe protection)."""
    return bool(legacy_digest) or has_api_tokens()


@api_v1_bp.before_request
def _require_api_token():
    """Authenticate the bearer token and bind the request to its user.

    A per-user token (api_tokens) resolves to its owning user via
    get_user_by_token_hash; the legacy single global token still works and maps
    to the Store Owner. On success ``g.current_user`` is set so every downstream
    data call (progress, favorites, browse) scopes to that user.
    """
    from flask import g
    from core.auth import bearer_token_from_header, user_for_bearer_token
    from core.auth_throttle import (
        SCOPE_TOKEN, client_address, throttle, token_account_key,
        too_many_attempts_json,
    )

    legacy_digest = get_api_token_digest()

    if not _api_enabled(legacy_digest):
        return jsonify({
            "error": "api_disabled",
            "message": (
                "No API tokens exist. Create one for a user in Settings → Users, "
                "or generate a global token with: python -m flask --app app "
                "rotate-api-token"
            ),
        }), 503

    presented = bearer_token_from_header(request.headers.get("Authorization", ""))
    if presented is None:
        # No credential: an unauthenticated request, not a failed guess.
        return jsonify({"error": "unauthorized"}), 401

    # Refused before the token is checked (core/auth_throttle.py), so a
    # guess made inside the window teaches nothing.
    # Keyed on a digest of the token, so a stale token throttles only itself.
    address = client_address()
    token_key = token_account_key(presented)
    wait = throttle.retry_after(SCOPE_TOKEN, address, token_key)
    if wait:
        return too_many_attempts_json(wait)

    # Per-user token → its user; legacy global token → Store Owner.
    matched, user = user_for_bearer_token(presented, legacy_digest=legacy_digest)
    if matched:
        throttle.record_success(SCOPE_TOKEN, address, token_key)
        g.current_user = user
        return None

    throttle.record_failure(SCOPE_TOKEN, address, token_key)
    return jsonify({"error": "unauthorized"}), 401


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _folder_scope_prefixes():
    """Per-user folder scope for the token user, applied to file_index reads
    (metadata-mode browse, recent files). Returns None when unrestricted (owner
    / global token / single-user install). Filesystem-mode browse applies the
    same grants through ``core.path_access`` instead.
    """
    from flask import g
    from core.auth import accessible_folder_prefixes

    return accessible_folder_prefixes(getattr(g, "current_user", None))


def _paginate_args():
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(200, max(1, int(request.args.get("page_size", 50))))
    except (TypeError, ValueError):
        page_size = 50
    return page, page_size, (page - 1) * page_size


def _paged_response(items, total, page, page_size, **extra):
    """Common envelope for every list endpoint under /api/v1/."""
    total_pages = (total + page_size - 1) // page_size if page_size > 0 else 0
    body = {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_more": page < total_pages,
    }
    body.update(extra)
    return jsonify(body)


def _resolve_mode():
    """Return (mode, error_response_or_None). Honors ?mode= override, falls back to saved preference."""
    raw = request.args.get("mode")
    mode = (raw or get_api_browse_mode()).lower()
    if mode not in ("metadata", "filesystem"):
        return None, (jsonify({"error": "invalid_mode"}), 400)
    return mode, None


def _data_dir():
    """The default library root: where filesystem browsing starts."""
    from helpers.library import get_default_library_root
    return get_default_library_root()


def _library_roots():
    """Every root a filesystem-mode path may resolve under."""
    from helpers.library import get_library_roots
    roots = list(get_library_roots())
    base = _data_dir()
    if base and base not in roots:
        roots.append(base)
    return roots


def _looks_like_traversal(value):
    """Reject anything containing a `..` segment regardless of OS-specific path semantics."""
    if not value:
        return False
    norm = value.replace("\\", "/")
    return any(seg == ".." for seg in norm.split("/"))


def _path_is_known_directory(path):
    """True if `path` exists in file_index as a directory row."""
    if not path:
        return False
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM file_index WHERE path = ? AND type = 'directory' LIMIT 1",
            (path,),
        )
        return c.fetchone() is not None
    finally:
        conn.close()


def _resolve_filesystem_path(*parts):
    """
    Resolve `parts` to a path that the API may safely browse in filesystem mode.

    Strategy (in order):
      1. Reject anything containing `..` outright.
      2. If the joined value is already a known directory in file_index, trust
         it — file_index is server-curated and never contains paths outside the
         user's library. This handles the common case where the client echoes
         back the absolute `path` we returned from the publishers endpoint, but
         the library root's literal string differs from the indexed paths (e.g.
         Docker vs. host, scan with one mount and serve with another).
      3. Otherwise treat the parts as relative to the default library root,
         and accept the result only if it lies under some library root
         (strict `commonpath` check).

    Returns the resolved path on success, or None on rejection.
    """
    base = _data_dir()

    cleaned = [p for p in parts if p]
    app_logger.info(
        f"_resolve_filesystem_path: parts={cleaned!r} data_dir={base!r}"
    )

    if any(_looks_like_traversal(p) for p in cleaned):
        app_logger.warning(
            f"_resolve_filesystem_path: REJECTED (traversal) parts={cleaned!r}"
        )
        return None

    # Step 2: try the literal joined path against file_index first.
    if cleaned:
        candidate = None
        for p in cleaned:
            if os.path.isabs(p):
                candidate = p
            else:
                candidate = os.path.join(candidate or base or "", p)
        app_logger.info(
            f"_resolve_filesystem_path: step2 candidate={candidate!r}"
        )
        if candidate and _path_is_known_directory(candidate):
            app_logger.info(
                f"_resolve_filesystem_path: ACCEPTED via file_index match: {candidate!r}"
            )
            return candidate
        # Try slash-normalised variants too — file_index may have stored
        # the path with the opposite separator.
        if candidate:
            for variant in {
                candidate.replace("\\", "/"),
                candidate.replace("/", "\\"),
            }:
                if variant != candidate and _path_is_known_directory(variant):
                    app_logger.info(
                        f"_resolve_filesystem_path: ACCEPTED via slash-variant: {variant!r}"
                    )
                    return variant

    # Step 3: strict join-under-a-library-root fallback.
    if not base:
        app_logger.warning(
            "_resolve_filesystem_path: REJECTED (no library configured)"
        )
        return None
    candidate = base
    for p in cleaned:
        if os.path.isabs(p):
            candidate = p
        else:
            candidate = os.path.join(candidate, p)
    candidate_abs = os.path.normpath(os.path.abspath(candidate))
    for root in _library_roots():
        root_abs = os.path.abspath(root)
        try:
            cp = os.path.commonpath([candidate_abs, root_abs])
        except ValueError:
            continue
        if cp == root_abs:
            app_logger.info(
                f"_resolve_filesystem_path: ACCEPTED under library root "
                f"{root_abs!r}: {candidate_abs!r}"
            )
            return candidate_abs
    app_logger.warning(
        f"_resolve_filesystem_path: REJECTED (outside every library) "
        f"candidate_abs={candidate_abs!r}"
    )
    return None


# Back-compat alias — older code paths reference the previous name.
_safe_join_under_data_dir = _resolve_filesystem_path


# Filesystem-mode listings are filtered after the (shared, cached) listing is
# built, so they are fetched whole and paginated here.
_WHOLE_LISTING = 10 ** 9


def _gate_browse_folder(path):
    """Decide whether filesystem mode may list ``path`` for the token user.

    Returns ``(level, None)`` on success, where ``level`` is None when the user
    is unrestricted or a ``level(path)`` callable for filtering the listing, or
    ``(None, error_response)``. The folder's realpath must lie inside a library
    root (a symlink is judged by where it points), and a user restricted by
    folder grants needs at least browse ('traverse') access to it -- the same
    grants metadata mode applies. A folder they may not see answers 404, as an
    issue id they may not open does.
    """
    served, refusal = resolve_served_path(path, mode="browse", apply_grants=False)
    if refusal:
        return None, (jsonify({"error": "invalid_path"}), 400)
    if not _grants_apply():
        return None, None
    _granted, refusal = resolve_served_path(path, mode="browse")
    if refusal:
        return None, (jsonify({"error": "not_found"}), 404)
    return grant_level_filter(served), None


def _granted_comic_count(folder):
    """Comics under ``folder`` that lie inside the user's folder grants.

    For a 'traverse'-only folder the plain recursive count would include the
    comics of grant siblings the user cannot see.
    """
    from core.database import _batch_count_comics_under

    norm = os.path.normpath(folder)
    under = sorted(
        os.path.normpath(p) for p in (_folder_scope_prefixes() or [])
        if os.path.normpath(p).startswith(norm + os.sep)
    )
    tops = []
    for p in under:
        if not any(p == t or p.startswith(t + os.sep) for t in tops):
            tops.append(p)
    if not tops:
        return 0
    conn = get_db_connection()
    if not conn:
        return 0
    try:
        return sum(_batch_count_comics_under(conn, tops).values())
    finally:
        conn.close()


def _visible_folders(items, level):
    """Drop child folders the user has no access to; for 'traverse'-only ones,
    count only granted comics and list only visible volumes."""
    out = []
    for it in items:
        path = it.get("path")
        child = level(path)
        if child == "none":
            continue
        if child == "traverse":
            it = dict(it)
            it["count"] = _granted_comic_count(path)
            if it.get("volumes"):
                vols = [
                    v for v in it["volumes"]
                    if level(os.path.join(path, v)) != "none"
                ]
                if vols:
                    it["volumes"] = vols
                else:
                    it.pop("volumes")
        out.append(it)
    return out


def _filtered_page(result, items, page_size, offset):
    """Re-paginate a listing that was fetched whole and then filtered."""
    return {
        "items": items[offset: offset + page_size],
        "total": len(items),
        "level": result.get("level"),
    }


def _browse_publishers_filesystem(offset, page_size):
    """Filesystem-mode publishers: the children of the browse start.

    An unrestricted user starts at the default library root, as before. A user
    restricted by folder grants starts at every library root they can see, and
    sees only the children they hold a grant for or on the way to one.
    """
    if not _grants_apply():
        return filesystem_browse_publishers(_data_dir(), offset=offset, limit=page_size)
    items, seen = [], set()
    for root in _library_roots():
        level, err = _gate_browse_folder(root)
        if err or level is None:
            continue
        listing = filesystem_browse_publishers(root, offset=0, limit=_WHOLE_LISTING)
        for it in _visible_folders(listing.get("items", []), level):
            if it.get("path") not in seen:
                seen.add(it.get("path"))
                items.append(it)
    items.sort(key=lambda r: (r.get("name") or "").lower())
    return _filtered_page({"level": "publisher"}, items, page_size, offset)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@api_v1_bp.route("/auth/ping", methods=["GET"])
def ping():
    return jsonify({
        "ok": True,
        "version": __version__,
        "browse_mode": get_api_browse_mode(),
    })


@api_v1_bp.route("/library/publishers", methods=["GET"])
def list_publishers():
    page, page_size, offset = _paginate_args()
    mode, err = _resolve_mode()
    if err:
        return err

    if mode == "filesystem":
        result = _browse_publishers_filesystem(offset, page_size)
    else:
        sort = request.args.get("sort", "alpha")
        if sort not in ("alpha", "count"):
            sort = "alpha"
        result = metadata_browse(
            axis="publisher",
            filters={},
            sort=sort,
            offset=offset,
            limit=page_size,
            allowed_prefixes=_folder_scope_prefixes(),
        )

    return _paged_response(
        result.get("items", []),
        result.get("total", 0),
        page,
        page_size,
        mode=mode,
    )


@api_v1_bp.route("/library/series", methods=["GET"])
def list_series():
    page, page_size, offset = _paginate_args()
    mode, err = _resolve_mode()
    if err:
        return err

    publisher = request.args.get("publisher")
    app_logger.info(
        f"/api/v1/library/series mode={mode} publisher={publisher!r} "
        f"args={dict(request.args)} url={request.url!r}"
    )

    if mode == "filesystem":
        if not publisher:
            app_logger.warning(
                "/api/v1/library/series filesystem-mode REJECTED: missing publisher"
            )
            return jsonify({"error": "Missing 'publisher' parameter"}), 400
        publisher_path = _safe_join_under_data_dir(publisher)
        if not publisher_path:
            app_logger.warning(
                f"/api/v1/library/series invalid_path: publisher={publisher!r} "
                f"data_dir={_data_dir()!r}"
            )
            return jsonify({
                "error": "invalid_path",
                "received": publisher,
                "data_dir": _data_dir(),
            }), 400
        level, err = _gate_browse_folder(publisher_path)
        if err:
            return err
        if level is None:
            result = filesystem_browse_series(publisher_path, offset=offset, limit=page_size)
        else:
            whole = filesystem_browse_series(publisher_path, offset=0, limit=_WHOLE_LISTING)
            result = _filtered_page(
                whole, _visible_folders(whole.get("items", []), level),
                page_size, offset,
            )
    else:
        sort = request.args.get("sort", "alpha")
        if sort not in ("alpha", "count", "year", "recent"):
            sort = "alpha"
        filters = {}
        if publisher:
            filters["publisher"] = [publisher]
        search = request.args.get("q") or request.args.get("search")
        if search:
            filters["search"] = search
        result = metadata_browse(
            axis="series",
            filters=filters,
            sort=sort,
            offset=offset,
            limit=page_size,
            allowed_prefixes=_folder_scope_prefixes(),
        )

    return _paged_response(
        result.get("items", []),
        result.get("total", 0),
        page,
        page_size,
        mode=mode,
    )


@api_v1_bp.route("/library/issues", methods=["GET"])
def list_issues():
    page, page_size, offset = _paginate_args()
    mode, err = _resolve_mode()
    if err:
        return err

    series = request.args.get("series")
    publisher = request.args.get("publisher")
    volume = request.args.get("volume")
    app_logger.info(
        f"/api/v1/library/issues mode={mode} publisher={publisher!r} "
        f"series={series!r} volume={volume!r} args={dict(request.args)} "
        f"url={request.url!r}"
    )

    if mode == "filesystem":
        if not publisher or not series:
            app_logger.warning(
                "/api/v1/library/issues filesystem-mode REJECTED: missing publisher/series"
            )
            return jsonify({"error": "Missing 'publisher' or 'series' parameter"}), 400
        parts = [publisher, series]
        if volume:
            parts.append(volume)
        series_path = _safe_join_under_data_dir(*parts)
        if not series_path:
            app_logger.warning(
                f"/api/v1/library/issues invalid_path: publisher={publisher!r} "
                f"series={series!r} volume={volume!r} data_dir={_data_dir()!r}"
            )
            return jsonify({
                "error": "invalid_path",
                "received_publisher": publisher,
                "received_series": series,
                "received_volume": volume,
                "data_dir": _data_dir(),
            }), 400
        level, err = _gate_browse_folder(series_path)
        if err:
            return err
        if level is None:
            result = filesystem_browse_issues(series_path, offset=offset, limit=page_size)
        elif resolve_served_path(series_path, mode="full")[1] is None:
            result = filesystem_browse_issues(series_path, offset=offset, limit=page_size)
        else:
            # A 'traverse'-only folder: the user may walk through it to a
            # granted subfolder, but its own files are not theirs to see.
            result = {"items": [], "total": 0, "level": "issue"}

        # Enrich with progress markers (same shape as metadata mode).
        items = result.get("items", [])
        paths = [it.get("path") for it in items if it.get("path")]
        progress_map = _progress_map_for_paths(paths)
        enriched = [
            {
                **it,
                "has_progress": it.get("path") in progress_map,
                "last_page": (progress_map.get(it.get("path")) or {}).get("page_number"),
            }
            for it in items
        ]
        return _paged_response(
            enriched,
            result.get("total", 0),
            page,
            page_size,
            mode=mode,
        )

    sort = request.args.get("sort", "alpha")
    if sort not in ("alpha", "year", "recent"):
        sort = "alpha"

    if not series:
        return jsonify({"error": "Missing 'series' parameter"}), 400

    filters = {"series": [series]}
    if publisher:
        filters["publisher"] = [publisher]
    # A series item names its volume; sent back (blank included) it lists
    # that entry alone. Left out, every volume of the series is listed.
    if "volume" in request.args:
        filters["volume"] = (volume or "").strip()

    result = metadata_browse(
        axis="issue",
        filters=filters,
        sort=sort,
        offset=offset,
        limit=page_size,
        allowed_prefixes=_folder_scope_prefixes(),
    )

    items = result.get("items", [])
    paths = [it.get("path") for it in items if it.get("path")]
    progress_map = _progress_map_for_paths(paths)

    enriched = []
    for it in items:
        path = it.get("path")
        prog = progress_map.get(path) if path else None
        enriched.append({
            **it,
            "id": _id_for_path(path) if path else None,
            "has_progress": prog is not None,
            "last_page": prog["page_number"] if prog else None,
        })

    return _paged_response(
        enriched,
        result.get("total", 0),
        page,
        page_size,
        mode=mode,
    )


# ---------------------------------------------------------------------------
# Dashboard lists — Favorites / Want-to-Read / Recently-Added
# ---------------------------------------------------------------------------


@api_v1_bp.route("/library/favorites", methods=["GET"])
def list_favorites():
    """Favorite publisher folders. Items echo `value` for drill-through into /library/series."""
    page, page_size, offset = _paginate_args()
    rows, total = get_favorite_publishers_paginated(offset=offset, limit=page_size)
    items = [
        {
            "value": r.get("name"),
            "name": r.get("name"),
            "path": r.get("publisher_path"),
            "type": "publisher",
            "created_at": r.get("created_at"),
        }
        for r in rows
    ]
    return _paged_response(items, total, page, page_size, scope="favorites")


@api_v1_bp.route("/library/to-read", methods=["GET"])
def list_to_read():
    """User's 'want to read' list — mixed file/folder rows.

    Folder rows that point at a series with multiple volume subfolders
    carry a `volumes: [...]` array, mirroring `/library/series` so clients
    can drill in via `/library/issues?...&volume=<name>`.

    Folder rows that point at a volume leaf (e.g. `.../Swamp Thing/v1985`,
    where the parent is a series with volume subdirs) additionally carry
    `series` (parent folder name) and `volume` (this folder's name) so
    clients can render and drill in without parsing the absolute path.
    """
    page, page_size, offset = _paginate_args()
    rows, total = get_to_read_items_paginated(offset=offset, limit=page_size)
    file_paths = [r["path"] for r in rows if r.get("type") == "file"]
    folder_paths = [
        r["path"] for r in rows
        if r.get("type") == "folder" and r.get("path")
    ]
    parent_paths = list({
        os.path.dirname(p.rstrip("/").rstrip("\\")) for p in folder_paths
    } - {""})
    progress_map = _progress_map_for_paths(file_paths)
    # One combined call: results are looked up by both folder path
    # (for the `volumes` field) and parent path (for the volume-leaf check).
    volumes_map = compute_volumes_for_paths(
        list(set(folder_paths) | set(parent_paths))
    )
    items = []
    for r in rows:
        item = {
            "value": r.get("name"),
            "name": r.get("name"),
            "path": r.get("path"),
            "type": r.get("type"),
            "created_at": r.get("created_at"),
        }
        if r.get("type") == "file":
            item["id"] = _id_for_path(r["path"])
            prog = progress_map.get(r["path"])
            item["has_progress"] = prog is not None
            item["last_page"] = prog["page_number"] if prog else None
        elif r.get("type") == "folder":
            path = r.get("path") or ""
            vols = volumes_map.get(path)
            if vols:
                item["volumes"] = vols
            stripped = path.rstrip("/").rstrip("\\")
            parent = os.path.dirname(stripped) if stripped else ""
            leaf_name = os.path.basename(stripped) if stripped else ""
            parent_vols = volumes_map.get(parent) if parent else None
            if parent_vols and leaf_name in parent_vols:
                item["series"] = os.path.basename(parent)
                item["volume"] = leaf_name
        items.append(item)
    return _paged_response(items, total, page, page_size, scope="to_read")


@api_v1_bp.route("/library/recent", methods=["GET"])
def list_recent():
    """Most recently indexed CBZ/CBR files inside enabled library paths."""
    page, page_size, offset = _paginate_args()
    rows, total = get_recent_files_paginated(
        offset=offset, limit=page_size, allowed_prefixes=_folder_scope_prefixes(),
    )
    paths = [r["file_path"] for r in rows if r.get("file_path")]
    progress_map = _progress_map_for_paths(paths)
    items = []
    for r in rows:
        prog = progress_map.get(r.get("file_path"))
        items.append({
            "id": r.get("id"),
            "value": r.get("file_name"),
            "name": r.get("file_name"),
            "path": r.get("file_path"),
            "size": r.get("file_size"),
            "added_at": r.get("added_at"),
            "type": "file",
            "has_progress": prog is not None,
            "last_page": prog["page_number"] if prog else None,
        })
    return _paged_response(items, total, page, page_size, scope="recent")


@api_v1_bp.route("/issue/<int:file_id>", methods=["GET"])
def get_issue(file_id):
    row = _authorized_file_row(file_id)
    if not row:
        return jsonify({"error": "not_found"}), 404

    progress = get_reading_position(row["path"])
    return jsonify({
        "id": row["id"],
        "name": row["name"],
        "path": row["path"],
        "size": row.get("size") or 0,
        "modified_at": row.get("modified_at"),
        "has_comicinfo": row.get("has_comicinfo"),
        "metadata": {
            "title": row.get("ci_title") or "",
            "series": row.get("ci_series") or "",
            "number": row.get("ci_number") or "",
            "count": row.get("ci_count") or "",
            "volume": row.get("ci_volume") or "",
            "year": row.get("ci_year") or "",
            "writer": row.get("ci_writer") or "",
            "penciller": row.get("ci_penciller") or "",
            "inker": row.get("ci_inker") or "",
            "colorist": row.get("ci_colorist") or "",
            "letterer": row.get("ci_letterer") or "",
            "coverartist": row.get("ci_coverartist") or "",
            "publisher": row.get("ci_publisher") or "",
            "genre": row.get("ci_genre") or "",
            "characters": row.get("ci_characters") or "",
            "summary": row.get("ci_summary") or "",
        },
        "progress": progress,
    })


@api_v1_bp.route("/issue/<int:file_id>/cover", methods=["GET"])
def get_issue_cover(file_id):
    row = _authorized_file_row(file_id)
    if not row:
        return jsonify({"error": "not_found"}), 404
    file_path = row["path"]
    if not os.path.exists(file_path):
        return jsonify({"error": "not_found"}), 404

    try:
        max_size = int(request.args.get("size", 400))
    except (TypeError, ValueError):
        max_size = 400
    max_size = max(64, min(2000, max_size))

    # The cover is page 0 of the shared page listing, so it is the same image
    # the reader and the page endpoints call the first page.
    try:
        data, mimetype = comic_pages.read_page(file_path, 0)
    except (comic_pages.UnsupportedFormat, comic_pages.PageOutOfRange,
            comic_pages.PageUnreadable):
        return jsonify({"error": "cover_unavailable"}), 404
    except Exception as e:
        app_logger.error(f"cover extraction failed for {file_path}: {describe_archive_error(e)}")
        return jsonify({"error": "cover_failed"}), 500

    try:
        from PIL import Image
        import io
        with Image.open(io.BytesIO(data)) as img:
            img.thumbnail((max_size, max_size), Image.LANCZOS)
            buf = io.BytesIO()
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=85, optimize=True)
            return Response(buf.getvalue(), mimetype="image/jpeg")
    except Exception as e:
        app_logger.error(f"cover extraction failed for {file_path}: {e}")
        return jsonify({"error": "cover_failed"}), 500


@api_v1_bp.route("/issue/<int:file_id>/download", methods=["GET"])
def download_issue(file_id):
    row = _authorized_file_row(file_id)
    if not row:
        return jsonify({"error": "not_found"}), 404
    return serve_comic_file(
        row["path"],
        range_header=request.headers.get("Range"),
        as_attachment=True,
    )


# ---------------------------------------------------------------------------
# Pages -- read an issue one page at a time instead of downloading the file
# ---------------------------------------------------------------------------


def _page_error(exc, file_path):
    """The JSON error for a page request that failed, by exception type."""
    if isinstance(exc, comic_pages.UnsupportedFormat):
        return jsonify({"error": "pages_unavailable"}), 404
    if isinstance(exc, comic_pages.PageOutOfRange):
        return jsonify({"error": "page_not_found"}), 404
    if isinstance(exc, comic_pages.PageUnreadable):
        return jsonify({"error": "page_unreadable"}), 500
    app_logger.warning(
        f"Cannot read pages of {file_path}: {describe_archive_error(exc)}"
    )
    return jsonify({"error": "archive_unreadable"}), 500


@api_v1_bp.route("/issue/<int:file_id>/pages", methods=["GET"])
def list_issue_pages(file_id):
    """Page count and the byte size of each page, in reading order."""
    row = _authorized_file_row(file_id)
    if not row or not os.path.exists(row["path"]):
        return jsonify({"error": "not_found"}), 404
    try:
        entries = comic_pages.page_entries(row["path"])
    except Exception as e:
        return _page_error(e, row["path"])
    note_page_count(row, len(entries))
    return jsonify({
        "id": row["id"],
        "count": len(entries),
        "pages": [
            {"index": e["index"], "name": os.path.basename(e["name"]), "size": e["size"]}
            for e in entries
        ],
    })


@api_v1_bp.route("/issue/<int:file_id>/page/<int:page_num>", methods=["GET"])
def get_issue_page(file_id, page_num):
    """One page image (zero-based). ``?max_width=`` shrinks a wider page."""
    row = _authorized_file_row(file_id)
    if not row or not os.path.exists(row["path"]):
        return jsonify({"error": "not_found"}), 404
    try:
        data, mimetype = comic_pages.read_page(row["path"], page_num)
    except Exception as e:
        return _page_error(e, row["path"])
    data, mimetype = comic_pages.fit_page(
        data, mimetype, max_width=comic_pages.clamp_width(request.args.get("max_width"))
    )
    resp = Response(data, mimetype=mimetype)
    resp.headers["Cache-Control"] = f"private, max-age={comic_pages.PAGE_MAX_AGE}"
    return resp


# ---------------------------------------------------------------------------
# Reading progress
# ---------------------------------------------------------------------------


@api_v1_bp.route("/progress", methods=["GET"])
def get_progress():
    path = request.args.get("path")
    if not path:
        return jsonify({"error": "Missing 'path' parameter"}), 400
    # No unquote(): Flask has already percent-decoded request.args. A second
    # decode corrupts any path containing a literal '%' or '+' and makes GET
    # disagree with PUT, which stores the raw JSON value.
    progress = get_reading_position(path)
    return jsonify(progress if progress is not None else None)


@api_v1_bp.route("/progress", methods=["PUT"])
def put_progress():
    body = request.get_json(silent=True) or {}
    path = body.get("path")
    page_number = body.get("page_number")
    if not path or page_number is None:
        return jsonify({"error": "Missing 'path' or 'page_number'"}), 400
    try:
        page_number = int(page_number)
    except (TypeError, ValueError):
        return jsonify({"error": "page_number must be an integer"}), 400

    total_pages = body.get("total_pages")
    if total_pages is not None:
        try:
            total_pages = int(total_pages)
        except (TypeError, ValueError):
            return jsonify({"error": "total_pages must be an integer"}), 400

    try:
        time_spent = int(body.get("time_spent", 0))
    except (TypeError, ValueError):
        time_spent = 0

    ok = save_reading_position(
        comic_path=path,
        page_number=page_number,
        total_pages=total_pages,
        time_spent=time_spent,
    )
    if not ok:
        return jsonify({"error": "save_failed"}), 500
    # Progress from an API client is a sitting too. It sends no session id, so
    # saves on one comic within the session gap are one session.
    if page_number > 1:
        note_reading_activity(path, page_number, total_pages, source="api")

    return jsonify(get_reading_position(path))


@api_v1_bp.route("/progress/since", methods=["GET"])
def progress_since():
    try:
        ts = int(request.args.get("ts", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "ts must be an integer unix timestamp"}), 400
    page, page_size, offset = _paginate_args()
    rows, total = get_reading_positions_since_paginated(
        ts, offset=offset, limit=page_size
    )
    # `count` retained for back-compat with earlier clients that expected it.
    return _paged_response(rows, total, page, page_size, count=len(rows))


@api_v1_bp.route("/issues/read", methods=["POST"])
def post_issue_read():
    body = request.get_json(silent=True) or {}
    path = body.get("path")
    if not path:
        return jsonify({"error": "Missing 'path'"}), 400
    try:
        page_count = int(body.get("page_count", 0))
    except (TypeError, ValueError):
        page_count = 0
    try:
        time_spent = int(body.get("time_spent", 0))
    except (TypeError, ValueError):
        time_spent = 0

    ok = mark_issue_read(
        issue_path=path,
        page_count=page_count,
        time_spent=time_spent,
    )
    if not ok:
        return jsonify({"error": "save_failed"}), 500
    # Same invalidation as the web reader's mark-read: without it a read from
    # an API client left Insights on its cached counts.
    clear_stats_cache_prefix(f"u{current_user_id()}:")
    # Closes a session this client already has open on the comic. It never
    # opens one: this route is also how a client imports read history.
    note_reading_activity(
        path, page_count or None, page_count or None, finished=True, source="api"
    )
    return jsonify({"ok": True})
