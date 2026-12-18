"""
Public reference docs for /api/v1/*.

This blueprint is intentionally separate from `api_v1_bp` so the bearer-token
gate does not apply -- the docs themselves are reference material; the
endpoints they describe still require a token.
"""

from flask import Blueprint, render_template


api_docs_bp = Blueprint("api_v1_docs", __name__, url_prefix="/api/v1")


# Single source of truth for the endpoint catalog. Edit here when routes
# change and the rendered page updates with no template changes.
ENDPOINTS = [
    {
        "section": "Auth",
        "method": "GET",
        "path": "/api/v1/auth/ping",
        "summary": "Verify bearer token + report server version and saved browse mode.",
        "auth": True,
        "params": [],
        "body": None,
        "example_query": "",
        "response": {
            "ok": True,
            "version": "x.y.z",
            "browse_mode": "metadata",
        },
    },
    {
        "section": "Library",
        "method": "GET",
        "path": "/api/v1/library/publishers",
        "summary": (
            "List publishers. Either ComicInfo metadata facet or top-level "
            "filesystem dirs. Both modes apply the token user's folder grants: "
            "in filesystem mode a restricted user starts at every library root "
            "they can see, and folders they hold no grant in (or on the way "
            "to) are omitted."
        ),
        "auth": True,
        "params": [
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed page number."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Items per page (max 200)."},
            {"name": "mode", "type": "str", "default": "(saved)", "desc": "metadata | filesystem. Falls back to the saved preference."},
            {"name": "sort", "type": "str", "default": "alpha", "desc": "alpha | count (metadata mode only)."},
        ],
        "body": None,
        "example_query": "mode=filesystem&page=1&page_size=20",
        "response": {
            "items": [{"value": "DC Comics", "name": "DC Comics", "path": "/data/DC Comics", "count": 42, "has_thumbnail": True}],
            "total": 12,
            "page": 1,
            "page_size": 50,
            "total_pages": 1,
            "has_more": False,
            "mode": "filesystem",
        },
    },
    {
        "section": "Library",
        "method": "GET",
        "path": "/api/v1/library/series",
        "summary": (
            "List series under a publisher. In metadata mode there is one "
            "item per volume of a series (series, publisher and the "
            "ComicInfo Volume): each carries `volume`, blank for the files "
            "that have none, to send back to /library/issues. In filesystem "
            "mode multi-volume series include a "
            "`volumes` array of subfolder names; single-volume series omit "
            "it. `count` is the recursive total across all volumes. In "
            "filesystem mode the publisher folder must lie inside a library "
            "(400 `invalid_path` otherwise) and be visible to the token user "
            "(404 `not_found` otherwise); child folders they cannot see are "
            "omitted and counts include only comics they may open."
        ),
        "auth": True,
        "params": [
            {"name": "publisher", "type": "str", "default": "—", "desc": "Required in filesystem mode (name or absolute path)."},
            {"name": "q", "type": "str", "default": "—", "desc": "Search filter (metadata mode)."},
            {"name": "sort", "type": "str", "default": "alpha", "desc": "alpha | count | year | recent."},
            {"name": "mode", "type": "str", "default": "(saved)", "desc": "metadata | filesystem."},
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "publisher=DC Comics&page=1&page_size=20",
        "response": {
            "items": [{
                "value": "Sabrina the Teenage Witch",
                "name": "Sabrina the Teenage Witch",
                "path": "/data/Archie Comics/Sabrina the Teenage Witch",
                "count": 92,
                "volumes": ["v1971", "v1997"],
            }],
            "total": 1,
            "page": 1,
            "page_size": 50,
            "total_pages": 1,
            "has_more": False,
            "mode": "filesystem",
        },
    },
    {
        "section": "Library",
        "method": "GET",
        "path": "/api/v1/library/issues",
        "summary": (
            "List issues under a series. Items are progress-enriched. In "
            "filesystem mode the series folder must lie inside a library "
            "(400 `invalid_path`) and be visible to the token user (404 "
            "`not_found`); a folder they can only pass through to a granted "
            "subfolder lists no issues."
        ),
        "auth": True,
        "params": [
            {"name": "series", "type": "str", "default": "—", "desc": "Required."},
            {"name": "publisher", "type": "str", "default": "—", "desc": "Required in filesystem mode."},
            {"name": "volume", "type": "str", "default": "—", "desc": "Filesystem mode: optional volume subfolder for nested series. Metadata mode: the `volume` of a /library/series item; sent (blank included) it lists that volume alone, left out it lists every volume."},
            {"name": "sort", "type": "str", "default": "alpha", "desc": "alpha | year | recent."},
            {"name": "mode", "type": "str", "default": "(saved)", "desc": "metadata | filesystem."},
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "publisher=DC Comics&series=Batman&page=1&page_size=10",
        "response": {
            "items": [{
                "id": 42,
                "name": "Batman 001 (2020).cbz",
                "path": "/data/DC Comics/Batman/Batman 001 (2020).cbz",
                "size": 18234567,
                "has_progress": True,
                "last_page": 5,
            }],
            "total": 1,
            "page": 1,
            "page_size": 50,
            "total_pages": 1,
            "has_more": False,
            "mode": "filesystem",
        },
    },
    {
        "section": "Library — Dashboard",
        "method": "GET",
        "path": "/api/v1/library/favorites",
        "summary": "Favorited publisher folders. `value` echoes back as `?publisher=` for /library/series.",
        "auth": True,
        "params": [
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "page=1&page_size=20",
        "response": {
            "items": [{"value": "DC Comics", "name": "DC Comics", "path": "/data/DC Comics", "type": "publisher", "created_at": "2026-04-25 10:00:00"}],
            "total": 1, "page": 1, "page_size": 50, "total_pages": 1, "has_more": False,
            "scope": "favorites",
        },
    },
    {
        "section": "Library — Dashboard",
        "method": "GET",
        "path": "/api/v1/library/to-read",
        "summary": (
            "User's 'want to read' list. Mixed file/folder rows; files carry "
            "id + progress. Folder rows that point at a multi-volume series "
            "include a `volumes` array (same semantics as /library/series). "
            "Folder rows that point at a volume leaf (e.g. .../Swamp Thing/"
            "v1985) additionally include `series` and `volume` so clients "
            "can render the row and drill in without parsing the path."
        ),
        "auth": True,
        "params": [
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "page=1&page_size=20",
        "response": {
            "items": [
                {"value": "Batman 001", "name": "Batman 001", "path": "/data/.../Batman 001.cbz", "type": "file", "id": 42, "has_progress": True, "last_page": 5, "created_at": "..."},
                {"value": "Swamp Thing", "name": "Swamp Thing", "path": "/data/DC Comics/Swamp Thing", "type": "folder", "volumes": ["v1971", "v1985"], "created_at": "..."},
                {"value": "Swamp Thing v1985", "name": "Swamp Thing v1985", "path": "/data/DC Comics/Swamp Thing/v1985", "type": "folder", "series": "Swamp Thing", "volume": "v1985", "created_at": "..."},
                {"value": "Marvel", "name": "Marvel", "path": "/data/Marvel", "type": "folder", "created_at": "..."},
            ],
            "total": 4, "page": 1, "page_size": 50, "total_pages": 1, "has_more": False,
            "scope": "to_read",
        },
    },
    {
        "section": "Library — Dashboard",
        "method": "GET",
        "path": "/api/v1/library/recent",
        "summary": (
            "CBZ/CBR files indexed in the last 30 days, inside enabled "
            "libraries and the token user's folder grants."
        ),
        "auth": True,
        "params": [
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "page=1&page_size=20",
        "response": {
            "items": [{
                "id": 42, "value": "Batman 001 (2020).cbz", "name": "Batman 001 (2020).cbz",
                "path": "/data/DC Comics/Batman/Batman 001 (2020).cbz",
                "size": 18234567, "added_at": "2026-04-20 09:33:11", "type": "file",
                "has_progress": False, "last_page": None,
            }],
            "total": 1, "page": 1, "page_size": 50, "total_pages": 1, "has_more": False,
            "scope": "recent",
        },
    },
    {
        "section": "Issue",
        "method": "GET",
        "path": "/api/v1/issue/<file_id>",
        "summary": "Full ComicInfo metadata + saved reading position for a file_index row.",
        "auth": True,
        "params": [
            {"name": "file_id", "type": "int", "default": "(path)", "desc": "file_index.id integer."},
        ],
        "body": None,
        "example_path": "/api/v1/issue/42",
        "example_query": "",
        "response": {
            "id": 42, "name": "Batman 001 (2020).cbz", "path": "/data/.../Batman 001 (2020).cbz",
            "size": 18234567, "modified_at": 1700000000, "has_comicinfo": True,
            "metadata": {"title": "Origin", "series": "Batman", "number": "1", "year": "2020", "publisher": "DC Comics",
                         "summary": "Bruce Wayne returns to Gotham."},
            "progress": {"page_number": 5, "total_pages": 32},
        },
    },
    {
        "section": "Issue",
        "method": "GET",
        "path": "/api/v1/issue/<file_id>/cover",
        "summary": "JPEG of the first page (CBZ or CBR). Use ?size=N to clamp the long edge.",
        "auth": True,
        "params": [
            {"name": "file_id", "type": "int", "default": "(path)", "desc": "file_index.id."},
            {"name": "size", "type": "int", "default": "400", "desc": "Max long-edge px (64–2000)."},
        ],
        "body": None,
        "example_path": "/api/v1/issue/42/cover",
        "example_query": "size=400",
        "response": "binary/JPEG (image/jpeg) on success; 404 if cover unavailable.",
    },
    {
        "section": "Issue",
        "method": "GET",
        "path": "/api/v1/issue/<file_id>/download",
        "summary": "Stream the comic file. Supports HTTP Range for partial content.",
        "auth": True,
        "params": [
            {"name": "file_id", "type": "int", "default": "(path)", "desc": "file_index.id."},
            {"name": "Range", "type": "header", "default": "—", "desc": "Optional bytes=START-END for resumable downloads."},
        ],
        "body": None,
        "example_path": "/api/v1/issue/42/download",
        "example_query": "",
        "response": "binary; 200 (full) or 206 (partial, when Range supplied).",
    },
    {
        "section": "Issue",
        "method": "GET",
        "path": "/api/v1/issue/<file_id>/pages",
        "summary": "Page count and the byte size of each page, in reading order. CBZ and CBR.",
        "auth": True,
        "params": [
            {"name": "file_id", "type": "int", "default": "(path)", "desc": "file_index.id."},
        ],
        "body": None,
        "example_path": "/api/v1/issue/42/pages",
        "example_query": "",
        "response": {
            "id": 42,
            "count": 2,
            "pages": [
                {"index": 0, "name": "page_000.jpg", "size": 482113},
                {"index": 1, "name": "page_001.jpg", "size": 501992},
            ],
        },
    },
    {
        "section": "Issue",
        "method": "GET",
        "path": "/api/v1/issue/<file_id>/page/<page_num>",
        "summary": "One page image, so an issue can be read without downloading the file. "
                   "A CBR is decoded on the server. Save the position with PUT /api/v1/progress.",
        "auth": True,
        "params": [
            {"name": "file_id", "type": "int", "default": "(path)", "desc": "file_index.id."},
            {"name": "page_num", "type": "int", "default": "(path)", "desc": "Zero-based page index, below the count from /pages."},
            {"name": "max_width", "type": "int", "default": "—", "desc": "Shrink a wider page to this many px (64–4096). A narrower page is sent unchanged."},
        ],
        "body": None,
        "example_path": "/api/v1/issue/42/page/0",
        "example_query": "max_width=1200",
        "response": "binary image in the page's own type, or image/jpeg when resized; 404 if the page does not exist.",
    },
    {
        "section": "Reading progress",
        "method": "GET",
        "path": "/api/v1/progress",
        "summary": "Saved reading position for a single comic, by absolute path.",
        "auth": True,
        "params": [
            {"name": "path", "type": "str", "default": "—", "desc": "URL-encoded absolute comic_path. Required."},
        ],
        "body": None,
        "example_query": "path=/data/DC Comics/Batman/Batman 001 (2020).cbz",
        "response": {"page_number": 5, "total_pages": 32, "updated_at": "..."},
    },
    {
        "section": "Reading progress",
        "method": "PUT",
        "path": "/api/v1/progress",
        "summary": "Save / update the reading position for a comic.",
        "auth": True,
        "params": [],
        "body": {"path": "/data/DC Comics/Batman/Batman 001 (2020).cbz", "page_number": 5, "total_pages": 32, "time_spent": 120},
        "response": {"page_number": 5, "total_pages": 32, "updated_at": "..."},
    },
    {
        "section": "Reading progress",
        "method": "GET",
        "path": "/api/v1/progress/since",
        "summary": "Reading positions changed at or after a unix timestamp. Paginated for resumable sync.",
        "auth": True,
        "params": [
            {"name": "ts", "type": "int", "default": "0", "desc": "Unix timestamp; rows with updated_at >= ts."},
            {"name": "page", "type": "int", "default": "1", "desc": "1-indexed."},
            {"name": "page_size", "type": "int", "default": "50", "desc": "Max 200."},
        ],
        "body": None,
        "example_query": "ts=1700000000&page=1&page_size=50",
        "response": {
            "items": [{"comic_path": "...", "page_number": 5, "total_pages": 32, "updated_at": "..."}],
            "total": 1, "page": 1, "page_size": 50, "total_pages": 1, "has_more": False,
            "count": 1,
        },
    },
    {
        "section": "Reading progress",
        "method": "POST",
        "path": "/api/v1/issues/read",
        "summary": "Mark an issue as read; records page_count and time_spent.",
        "auth": True,
        "params": [],
        "body": {"path": "/data/DC Comics/Batman/Batman 001 (2020).cbz", "page_count": 32, "time_spent": 1800},
        "response": {"ok": True},
    },
]


@api_docs_bp.route("/docs", methods=["GET"])
def api_v1_docs():
    """Render reference docs for /api/v1/* — public, no token required."""
    return render_template("api_v1_docs.html", endpoints=ENDPOINTS)
