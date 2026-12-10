"""Looking a comic up by its ``file_index.id``, for the surfaces that address
issues by id instead of by path: the token API (``/api/v1``) and OPDS.

An id in a URL says nothing about where the file lives, so every lookup that
ends in serving a file goes through ``authorized_file_row``: the row comes back
only when the requesting user may read that file, and a forbidden id is
indistinguishable from an unknown one.

Reading progress and page counts for a *list* of paths live here too, because
both surfaces decorate a listing with them and must do it in a fixed number of
queries, not one per entry.
"""
import os

from core.app_logging import app_logger
from core.database import current_user_id, db_conn
from core.path_access import resolve_served_path

# SQLite's default limit on bound parameters is 999; stay well under it.
_MAX_IN_PARAMS = 500

_ROW_COLUMNS = """
    id, name, path, size, modified_at, has_comicinfo, page_count,
    ci_title, ci_series, ci_number, ci_count, ci_volume,
    ci_year, ci_writer, ci_penciller, ci_inker, ci_colorist,
    ci_letterer, ci_coverartist, ci_publisher, ci_genre,
    ci_characters, ci_summary
"""


def _chunks(items, size=_MAX_IN_PARAMS):
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def file_row_by_id(file_id):
    """The ``file_index`` row of a *file* with this id, as a dict, or None.

    A directory row has an id too; it is not an issue and never resolves.
    """
    with db_conn() as conn:
        if not conn:
            return None
        row = conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM file_index WHERE id = ? AND type = 'file'",
            (file_id,),
        ).fetchone()
        return dict(row) if row else None


def grants_apply():
    """True when folder grants restrict the requesting user.

    False for the owner, the legacy global token (which maps to the owner) and
    single-user installs, which see everything.
    """
    from flask import g
    from core.auth import is_login_required

    if not is_login_required():
        return False
    user = getattr(g, "current_user", None)
    return not (user and user.get("role") == "owner")


def authorized_file_row(file_id):
    """``file_row_by_id``, but only if the requesting user may read the file.

    Returns None (a 404 to the caller) when forbidden, so a file's existence is
    not leaked across grants.
    """
    row = file_row_by_id(file_id)
    if not row:
        return None
    if grants_apply():
        # Containment on the realpath plus a 'full' grant on both the indexed
        # path and where it really points, so a symlinked comic inside a
        # granted folder cannot serve a file from an ungranted one.
        _served, refusal = resolve_served_path(row["path"], mode="full")
        if refusal:
            return None
    return row


def id_for_path(path):
    """The ``file_index.id`` of *path*, or None when it is not indexed."""
    with db_conn() as conn:
        if not conn:
            return None
        row = conn.execute(
            "SELECT id FROM file_index WHERE path = ?", (path,)
        ).fetchone()
        return row["id"] if row else None


def rows_for_paths(paths):
    """``{path: {"id", "page_count"}}`` for every indexed file among *paths*.

    Paths are matched byte-exact, as they are stored.
    """
    found = {}
    if not paths:
        return found
    with db_conn() as conn:
        if not conn:
            return found
        for chunk in _chunks(paths):
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                f"SELECT id, path, page_count FROM file_index "
                f"WHERE type = 'file' AND path IN ({placeholders})",
                chunk,
            ):
                found[row["path"]] = {"id": row["id"], "page_count": row["page_count"]}
    return found


def progress_map_for_paths(paths):
    """``{path: {"page_number", "total_pages", "updated_at"}}`` for the
    *current* user.

    Must stay user-scoped: reading_positions is keyed (user_id, comic_path), so
    without the user_id predicate a listing would surface whichever user's row
    SQLite happened to return first.
    """
    progress = {}
    if not paths:
        return progress
    user_id = current_user_id()
    with db_conn() as conn:
        if not conn:
            return progress
        for chunk in _chunks(paths):
            placeholders = ",".join("?" * len(chunk))
            for row in conn.execute(
                f"SELECT comic_path, page_number, total_pages, updated_at "
                f"FROM reading_positions "
                f"WHERE user_id = ? AND comic_path IN ({placeholders})",
                [user_id] + chunk,
            ):
                progress[row["comic_path"]] = {
                    "page_number": row["page_number"],
                    "total_pages": row["total_pages"],
                    "updated_at": row["updated_at"],
                }
    return progress


def store_page_counts(counts):
    """Record ``{file_index.id: page_count}``. Returns the number written.

    One short transaction; the caller counts pages with no connection open.
    """
    if not counts:
        return 0
    try:
        with db_conn() as conn:
            if not conn:
                return 0
            conn.executemany(
                "UPDATE file_index SET page_count = ? WHERE id = ?",
                [(count, file_id) for file_id, count in counts.items()],
            )
            conn.commit()
            return len(counts)
    except Exception as exc:
        # A busy database costs a recount on the next listing, nothing more.
        app_logger.debug(f"Could not store page counts: {exc}")
        return 0


def note_page_count(row, actual):
    """Correct a stored page count the archive has just contradicted.

    The count is stored per path and nothing clears it when a comic is
    rewritten with a page added or removed, so every route that lists an
    archive's pages hands the real number back through here.
    """
    if row.get("page_count") != actual:
        store_page_counts({row["id"]: actual})
        row["page_count"] = actual


def fill_page_counts(rows, deadline=None):
    """Count pages for the rows that have no stored count, and store them.

    *rows* is a list of dicts with ``id``, ``path`` and ``page_count``; each is
    updated in place. A file with no page reader, or one that cannot be opened,
    keeps ``None`` and is not stored, so it is tried again later. *deadline* is
    a ``time.monotonic()`` value after which no further archive is opened: a
    folder of a thousand uncounted comics on a slow disk must not hold one
    request, and the rest are counted by later ones. Returns how many archives
    were counted.
    """
    import time
    from core import comic_pages

    counted = {}
    for row in rows:
        if row.get("page_count") is not None or row.get("id") is None:
            continue
        if deadline is not None and time.monotonic() > deadline:
            break
        path = row["path"]
        if not comic_pages.is_supported(path):
            continue
        try:
            count = comic_pages.page_count(path)
        except Exception as exc:
            app_logger.debug(
                f"Could not count pages of {os.path.basename(path)}: "
                f"{type(exc).__name__}"
            )
            continue
        row["page_count"] = count
        counted[row["id"]] = count
    store_page_counts(counted)
    return len(counted)
