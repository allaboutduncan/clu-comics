"""The Library Health page and its API.

A blueprint rather than routes in ``app.py`` so the logic is directly testable:
``app.py`` cannot be imported in tests, and anything left there is only
reachable through AST assertions.

Owner-only, enforced centrally — ``/problem-files`` and ``/api/problem-files``
are both in ``core.auth._OWNER_PREFIXES``, so there are no decorators here.

Heavy imports are done inside the views, matching ``routes/download_clients.py``,
so the module stays cheap to import and the symbols stay patchable in tests.
"""

import os
import threading

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for

from core.app_logging import app_logger

problem_files_bp = Blueprint("problem_files", __name__)


@problem_files_bp.route("/library-health")
def page():
    """The Library Health page."""
    return render_template("problem_files.html", current_page="/library-health")


@problem_files_bp.route("/problem-files")
def legacy_page():
    """The page's old name; kept so bookmarks keep working."""
    return redirect(url_for("problem_files.page"), code=301)


@problem_files_bp.route("/api/problem-files", methods=["GET"])
def api_list():
    """List recorded problems, newest failure first."""
    from core.problem_files import KNOWN_SOURCES, count_problems, list_problems

    source = request.args.get("source") or None
    if source and source not in KNOWN_SOURCES:
        return jsonify({"success": False, "error": f"Unknown source: {source}"}), 400

    include_dismissed = request.args.get("include_dismissed") in ("1", "true", "yes")
    query = request.args.get("q") or None
    try:
        limit = min(int(request.args.get("limit", 500)), 1000)
        offset = max(int(request.args.get("offset", 0)), 0)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid limit or offset"}), 400

    problems = list_problems(
        source=source,
        include_dismissed=include_dismissed,
        query=query,
        limit=limit,
        offset=offset,
    )
    if problems is None:
        # Not the same as "nothing is wrong". Saying so lets the page show an
        # error instead of asserting "Nothing has failed" over a database it
        # could not read.
        return jsonify({
            "success": False,
            "error": "Could not read the Library Health list",
        }), 500

    from core.problem_replacements import list_replacements

    _attach_search_context(problems)
    replacements = list_replacements()
    by_path = {r["target_path"]: r for r in replacements}
    for row in problems:
        row["replacement"] = by_path.get(row["path"])

    return jsonify(
        {
            "success": True,
            "problems": problems,
            "counts": count_problems(),
            # Carried separately as well: an applied swap deletes the problem
            # row (the file is fixed), so the only place left to report it is
            # the page's own banner.
            "replacements": replacements,
        }
    )


def _attach_search_context(problems):
    """Give each row the series/issue/year a source search needs.

    Parsed here rather than in the browser, and through
    `cbz_ops.rename.parse_comic_filename` rather than a regex of this page's
    own, so "search for a replacement" cannot disagree with the parser the rest
    of the app renames and matches files with. Best-effort: an unparseable name
    still gets a query (the bare filename), because a search the user can edit
    beats no button at all.
    """
    try:
        from cbz_ops.rename import parse_comic_filename

        custom_pattern = current_app.config.get("CUSTOM_RENAME_PATTERN", "")
    except Exception as e:
        app_logger.error(f"Could not load the filename parser: {e}")
        return

    for row in problems:
        # A sidecar or a folder is not a comic: there is nothing to search for,
        # and parsing "series.json" as a comic name only logs a fallback per row.
        if row.get("source") in ("series-json", "empty-folder"):
            continue
        # A release folder in WATCH: a replacement cannot be filed onto it.
        if row.get("is_release_folder"):
            continue
        filename = row.get("filename") or ""
        series, issue, year = "", "", None
        try:
            parsed = parse_comic_filename(filename, custom_pattern=custom_pattern or None)
            series = (parsed.get("series_name") or "").strip()
            issue = (parsed.get("issue_number") or "").strip()
            year = parsed.get("year")
        except Exception as e:
            app_logger.warning(f"Could not parse {filename} for search: {e}")

        if series:
            query = f"{series} {issue}".strip()
        else:
            # No parse: fall back to the stem, which is still a better starting
            # point than an empty box.
            query = os.path.splitext(filename)[0]

        row["search"] = {
            "series": series,
            "issue": issue,
            "year": year,
            "query": query,
        }


def _path_and_source(require_source=True):
    """Pull and validate ``path``/``source`` from a JSON body.

    Returns ``(path, source, error_response)``; the caller returns the error if
    it is not None.
    """
    from core.problem_files import KNOWN_SOURCES

    data = request.get_json(silent=True) or {}
    path = data.get("path")
    source = data.get("source")

    if not path:
        return None, None, (jsonify({"success": False, "error": "Missing path"}), 400)
    if require_source and not source:
        return None, None, (jsonify({"success": False, "error": "Missing source"}), 400)
    if source and source not in KNOWN_SOURCES:
        return None, None, (
            jsonify({"success": False, "error": f"Unknown source: {source}"}),
            400,
        )
    return path, source, None


@problem_files_bp.route("/api/problem-files/retry", methods=["POST"])
def api_retry():
    """Re-run the operation that recorded this problem.

    Synchronous: one file, one fast read. See ``core.problem_files.retry_problem``
    for why this does not go through the operations registry.
    """
    from core.problem_files import get_problem, retry_problem

    path, source, error = _path_and_source()
    if error:
        return error

    ok, message = retry_problem(path, source)
    # The retried operation records or clears its own row, so the row's current
    # state is the answer -- never a guess from the return value.
    remaining = get_problem(path, source)
    return jsonify(
        {
            "success": True,
            "fixed": ok and remaining is None,
            "message": message,
            "problem": remaining,
        }
    )


@problem_files_bp.route("/api/problem-files/salvage", methods=["POST"])
def api_salvage():
    """Salvage rebuild: rewrite a CBZ whose damaged pages still decode.

    Synchronous, like Retry: one archive, and the original is untouched unless
    every damaged entry decodes (``cbz_ops.salvage.salvage_cbz``). The archive
    is rewritten, so every entry for it is cleared once the integrity re-check
    agrees, the same as a successful Rebuild.
    """
    path, source, error = _path_and_source()
    if error:
        return error
    payload, status = _salvage_listed(path, source)
    return jsonify(payload), status


def _salvage_listed(path, source):
    """Salvage one listed archive. Returns ``(payload, http_status)``.

    The whole of Salvage rebuild, for the row's own button and for a selection
    (``_start_background``) alike.
    """
    from helpers.library import is_critical_path
    from core.problem_files import clear_problem, get_problem, has_problem

    if not has_problem(path):
        return {"success": False, "error": "Not a listed problem file"}, 404
    if not path.lower().endswith((".cbz", ".zip")) or not os.path.isfile(path):
        return {"success": False, "error": "Only a CBZ archive can be salvaged"}, 400
    if is_critical_path(path):
        return {"success": False, "error": "That path is protected"}, 403

    from cbz_ops.salvage import salvage_cbz

    result = salvage_cbz(path)
    if result["ok"]:
        try:
            from core.thumbnail_cache import regenerate_thumbnail

            regenerate_thumbnail(path)
        except Exception as e:
            app_logger.error(f"Thumbnail refresh after salvaging {path} failed: {e}")
        from core.library_health import recheck_file

        verified, _msg = recheck_file(path)
        if verified:
            clear_problem(path)

    remaining = get_problem(path, source)
    return {
        "success": True,
        "fixed": result["ok"] and remaining is None,
        "message": result["message"],
        "salvaged": result["salvaged"],
        "failed": result["failed"],
    }, 200


def _rebuild_listed(path, source):
    """Rebuild one listed comic for a selection. Returns ``(outcome, reason)``.

    Runs the same subprocess the row's Rebuild button streams
    (``/stream/single_file``), so the two are one rebuild: it records or clears
    its own Library Health rows, and a large archive is unpacked outside this
    process. One that hangs is ended, and the comic put back
    (``cbz_ops.rebuild_process``).
    """
    from cbz_ops.rebuild_process import RebuildInterrupted, run_rebuild
    from cbz_ops.single_file import REBUILD_EXTENSIONS
    from core import problem_bulk
    from core.problem_files import SOURCE_REBUILD, get_problem, has_problem
    from helpers.library import is_critical_path

    if not has_problem(path):
        return problem_bulk.FAILED, "No longer listed"
    if not os.path.isfile(path) or not path.lower().endswith(REBUILD_EXTENSIONS):
        return problem_bulk.FAILED, "Rebuild does not apply to this entry"
    if is_critical_path(path):
        return problem_bulk.FAILED, "That path is protected"

    try:
        returncode = run_rebuild(path, should_stop=problem_bulk.stop_requested)
    except RebuildInterrupted as e:
        return problem_bulk.FAILED, str(e)
    remaining = get_problem(path, source)
    if returncode == 0 and remaining is None:
        return problem_bulk.OK, None
    if returncode != 0:
        # A failed rebuild records its own row; that message is the news.
        failure = get_problem(path, SOURCE_REBUILD) or remaining or {}
        return problem_bulk.UNCHANGED, failure.get("error_message") or "Rebuild failed"
    return problem_bulk.UNCHANGED, "Rebuilt, but the entry is still listed"


@problem_files_bp.route("/api/problem-files/dismiss", methods=["POST"])
def api_dismiss():
    """Hide or un-hide an entry without touching the file."""
    from core.problem_files import set_dismissed

    path, source, error = _path_and_source()
    if error:
        return error

    data = request.get_json(silent=True) or {}
    dismissed = data.get("dismissed", True)
    updated = set_dismissed(path, source, dismissed=bool(dismissed))
    if not updated:
        return jsonify({"success": False, "error": "No such entry"}), 404
    return jsonify({"success": True, "dismissed": bool(dismissed)})


@problem_files_bp.route("/api/problem-files/remove", methods=["POST"])
def api_remove():
    """Drop an entry from the list, leaving the file alone.

    For a problem the user has fixed outside CLU. Omitting ``source`` removes
    every entry for the path.
    """
    from core.problem_files import clear_problem

    path, source, error = _path_and_source(require_source=False)
    if error:
        return error

    removed = clear_problem(path, source)
    return jsonify({"success": True, "removed": removed})


# What a selection can do. These three are database writes and finish inside
# the request; core.problem_bulk.BACKGROUND_ACTIONS (Re-check, Refresh, Delete)
# read or move files and run on a thread the page follows.
BULK_ACTIONS = ("dismiss", "undismiss", "remove")
# The page lists at most 1000 rows, so a selection cannot be larger.
BULK_MAX_ITEMS = 1000


def _selection_pairs(data):
    """The ``(path, source)`` pairs of a selection: ``(pairs, error_response)``."""
    from core.problem_files import KNOWN_SOURCES

    items = data.get("items")
    if not isinstance(items, list) or not items:
        return None, (jsonify({"success": False, "error": "Nothing selected"}), 400)
    if len(items) > BULK_MAX_ITEMS:
        return None, (jsonify({"success": False, "error": "Too many entries selected"}), 400)

    pairs = []
    for item in items:
        path = item.get("path") if isinstance(item, dict) else None
        source = item.get("source") if isinstance(item, dict) else None
        if not path or not isinstance(path, str) or source not in KNOWN_SOURCES:
            return None, (jsonify({"success": False,
                                   "error": "Invalid entry in selection"}), 400)
        pairs.append((path, source))
    return pairs, None


@problem_files_bp.route("/api/problem-files/bulk/delete-check", methods=["POST"])
def api_bulk_delete_check():
    """Would the trash keep this selection? Asked before the confirmation.

    Body: ``{"items": [...]}`` as for ``/bulk``. Changes nothing. Only listed
    paths are measured.
    """
    from core.problem_files import has_problem
    from helpers.trash import trash_outlook

    pairs, error = _selection_pairs(request.get_json(silent=True) or {})
    if error:
        return error
    paths = [p for p in dict.fromkeys(path for path, _source in pairs) if has_problem(p)]
    return jsonify({"success": True, **trash_outlook(paths)})


@problem_files_bp.route("/api/problem-files/bulk", methods=["POST"])
def api_bulk():
    """Apply one action to every selected entry.

    Body: ``{"action": ..., "items": [{"path": ..., "source": ...}, ...]}``.
    Dismiss, Restore and Remove answer with ``changed``. Re-check, Refresh
    (series.json), Rebuild, Salvage rebuild and Delete answer with ``started``
    and an ``op_id``: the work
    is off-request, and the page follows ``/api/problem-files/bulk/status``.
    """
    from core.problem_bulk import BACKGROUND_ACTIONS
    from core.problem_files import apply_bulk

    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in BULK_ACTIONS and action not in BACKGROUND_ACTIONS:
        return jsonify({"success": False, "error": "Unknown action"}), 400

    pairs, error = _selection_pairs(data)
    if error:
        return error

    if action in BACKGROUND_ACTIONS:
        return _start_background(action, pairs, data)

    changed = apply_bulk(action, pairs)
    if changed is None:
        return jsonify({"success": False, "error": "Could not update the selected entries"}), 500
    return jsonify({"success": True, "changed": changed, "requested": len(pairs)})


def _start_background(action, pairs, data):
    """Start a Re-check / Refresh / Rebuild / Salvage / Delete run over a selection, off-request.

    One run at a time (``core.problem_bulk.claim``). A series.json refresh also
    takes the series.json ``_scan_lock``, which the scan and "Refresh all"
    hold: all three rewrite the same rows.
    """
    from core import problem_bulk
    from core.app_state import complete_operation, operation_keepalive, register_operation
    from core.problem_files import SOURCE_SERIES_JSON

    holds_scan_lock = False
    finish = None
    if action == problem_bulk.ACTION_REFRESH_SERIES_JSON:
        from core.series_json_builder import PROVIDER_CHOICES

        provider = (data.get("provider") or "auto").lower()
        if provider not in PROVIDER_CHOICES:
            return jsonify({"success": False, "error": "Unknown provider"}), 400
        if any(source != SOURCE_SERIES_JSON for _path, source in pairs):
            return jsonify({"success": False,
                            "error": "Refresh applies to series.json entries only"}), 400
        step = problem_bulk.series_json_step(provider)
        label = "Refreshing selected series.json files"
    elif action == problem_bulk.ACTION_DELETE:
        trashed, permanent = [], []

        def step(path, _source):
            payload, _status = _delete_listed(path)
            if not payload.get("success"):
                return problem_bulk.FAILED, payload.get("error") or "Delete failed"
            if payload.get("trash_path"):
                trashed.append(payload["trash_path"])
            elif payload.get("permanent"):
                permanent.append(path)
            return problem_bulk.OK, None

        def finish():
            # The trash evicts to make room, so a file trashed early in the run
            # may be gone by its end, and its name taken by a later one.
            kept = sum(1 for p in set(trashed) if os.path.lexists(p))
            return {"not_in_trash": len(permanent) + len(trashed) - kept}

        label = "Deleting selected Library Health entries"
    elif action == problem_bulk.ACTION_REBUILD:
        step = _rebuild_listed
        label = "Rebuilding selected Library Health entries"
    elif action == problem_bulk.ACTION_SALVAGE:
        def step(path, source):
            payload, _status = _salvage_listed(path, source)
            if not payload.get("success"):
                return problem_bulk.FAILED, payload.get("error") or "Salvage rebuild failed"
            if payload.get("fixed"):
                return problem_bulk.OK, None
            return problem_bulk.UNCHANGED, payload.get("message") or "The file was left as it was"

        label = "Salvaging selected Library Health entries"
    else:
        step = problem_bulk.retry_step
        label = "Re-checking selected Library Health entries"

    if action in (problem_bulk.ACTION_DELETE, problem_bulk.ACTION_REBUILD,
                  problem_bulk.ACTION_SALVAGE):
        # Each works on the file and clears every entry for it, so a file
        # listed under two sources is done once.
        seen = set()
        pairs = [p for p in pairs if not (p[0] in seen or seen.add(p[0]))]

    busy = jsonify({"success": False,
                    "error": "Another selection is still being processed"}), 409
    if action == problem_bulk.ACTION_REFRESH_SERIES_JSON:
        if not _scan_lock.acquire(blocking=False):
            return jsonify({"success": False,
                            "error": "A series.json scan or refresh is already running"}), 409
        holds_scan_lock = True
    token = problem_bulk.claim(action, len(pairs))
    if not token:
        if holds_scan_lock:
            _scan_lock.release()
        return busy

    try:
        op_id = register_operation("problem_files_bulk", label, total=len(pairs))
    except Exception:
        problem_bulk.release(token)
        if holds_scan_lock:
            _scan_lock.release()
        raise
    problem_bulk.set_op(op_id)

    # helpers/trash.py and the provider lookups read current_app, and a bare
    # thread has no application context (see api_refresh_series_json_all).
    app = current_app._get_current_object()

    def _run():
        failed = False
        try:
            with app.app_context(), operation_keepalive(op_id):
                result = problem_bulk.run(action, pairs, step, op_id, finish)
            failed = bool(result.get("error"))
        except Exception as e:  # run() swallows; belt and braces
            failed = True
            app_logger.error(f"Library Health selection run crashed: {e}")
        finally:
            complete_operation(op_id, error=failed)
            problem_bulk.release(token)
            if holds_scan_lock:
                _scan_lock.release()

    try:
        threading.Thread(target=_run, daemon=True, name="problem-files-bulk").start()
    except Exception:  # no thread, so _run's own finally never gives these back
        complete_operation(op_id, error=True)
        problem_bulk.release(token)
        if holds_scan_lock:
            _scan_lock.release()
        raise
    return jsonify({"success": True, "started": True, "op_id": op_id, "total": len(pairs)})


@problem_files_bp.route("/api/problem-files/bulk/status", methods=["GET"])
def api_bulk_status():
    """The running selection run, if any, and the last one's report."""
    from core import problem_bulk

    return jsonify({"success": True, **problem_bulk.status()})


@problem_files_bp.route("/api/problem-files/bulk/stop", methods=["POST"])
def api_bulk_stop():
    """End the running selection run after the row it is on."""
    from core import problem_bulk

    if not problem_bulk.request_stop():
        return jsonify({"success": False, "error": "Nothing is running"}), 409
    return jsonify({"success": True})


@problem_files_bp.route("/api/problem-files/bulk/ack", methods=["POST"])
def api_bulk_ack():
    """Dismiss the last selection run's report from the page."""
    from core import problem_bulk

    problem_bulk.acknowledge()
    return jsonify({"success": True})


@problem_files_bp.route("/api/problem-files/delete", methods=["POST"])
def api_delete():
    """Send the file to trash and drop all of its entries."""
    path, _source, error = _path_and_source(require_source=False)
    if error:
        return error
    payload, status = _delete_listed(path)
    return jsonify(payload), status


def _delete_listed(path):
    """Trash one listed path. Returns ``(payload, http_status)``.

    The whole of Delete, for the row's own button and for a selection
    (``_start_background``) alike, so the two cannot apply different guards.

    Reuses the same primitives as the File Manager rather than re-implementing
    them: ``is_critical_path`` guards the target, ``move_to_trash`` handles the
    size-capped trash and its restore manifest. Needs an application context
    (``helpers/trash.py`` reads ``current_app``).
    """
    from helpers.library import is_critical_path, is_path_provably_gone
    from helpers.trash import move_to_trash
    from core.problem_files import (
        RELEASE_FOLDER_CLASSES, SOURCE_EMPTY_FOLDER, SOURCE_UNPACK,
        clear_problem, clear_problems_under, get_problem, has_problem,
    )

    # A series.json row is a sidecar, not a comic: trashing it would not fix
    # anything and Refresh rewrites it. Refuse by path as well as by source,
    # since the client may omit the source here.
    if os.path.basename(path) == "series.json":
        return {"success": False, "error": "Use Refresh for series.json"}, 400

    # Only ever delete something this page is actually listing. is_critical_path
    # guards WATCH/TARGET/trash but not /config or /cache, and this endpoint
    # otherwise takes an arbitrary path.
    if not has_problem(path):
        return {"success": False, "error": "Not a listed problem file"}, 404

    if not os.path.exists(path):
        # An unmounted library looks the same as a deleted file. Clearing the
        # row then would report a file as deleted that is still on the NAS.
        if not is_path_provably_gone(path):
            return {"success": False,
                    "error": "The file cannot be reached. Is its library mounted?"}, 503
        # Nothing to delete, but the stale entry is still worth clearing.
        clear_problem(path)
        return {"success": True, "trashed": False, "missing": True}, 200

    if is_critical_path(path):
        app_logger.error(f"Refused to delete critical path from Library Health: {path}")
        return {"success": False, "error": "That path is protected"}, 403

    # This page lists two kinds of directory. A release folder in WATCH that
    # the monitor could not unwrap is deleted as it is: its archive parts are
    # the point of the row. An empty folder was listed by a scan that may be a
    # day old, so look again: a folder that holds a comic now is not the folder
    # the user agreed to delete.
    is_folder = os.path.isdir(path)
    unwrap_row = get_problem(path, SOURCE_UNPACK) if is_folder else None
    is_release = bool(
        unwrap_row and unwrap_row.get("error_class") in RELEASE_FOLDER_CLASSES
    )
    if is_folder and not is_release:
        from core.library_health import inspect_folder

        if get_problem(path, SOURCE_EMPTY_FOLDER) is None:
            return {"success": False, "error": "Not a listed empty folder"}, 404
        if inspect_folder(path) is None:
            clear_problem(path, SOURCE_EMPTY_FOLDER)
            return {"success": False, "error": "That folder is no longer empty"}, 409

    try:
        result = move_to_trash(path)
    except Exception as e:
        app_logger.error(f"Error deleting problem file {path}: {e}")
        return {"success": False, "error": str(e)}, 500

    try:
        from app import update_index_on_delete

        update_index_on_delete(path)
    except Exception as e:
        app_logger.error(f"Could not update file index after deleting {path}: {e}")

    clear_problem(path)
    if is_folder:
        clear_problems_under(path)
    trashed = result.get("trashed", False)
    return {
        "success": True,
        "trashed": trashed,
        "trash_path": result.get("path") if trashed else None,
        # An empty folder is removed outright by design; anything else that did
        # not reach the trash is a loss the user should hear about.
        "permanent": not trashed and (is_release or not is_folder),
    }, 200


# ---------------------------------------------------------------------------
# series.json scan
# ---------------------------------------------------------------------------

# One scan at a time: it walks every library folder, and a second walk would
# only race the first over the same rows. The lock lives in
# core.series_json_check so the library health scan's own series.json walk
# takes the same claim.
from core.series_json_check import _scan_lock  # noqa: E402


@problem_files_bp.route("/api/problem-files/scan-series-json", methods=["POST"])
def api_scan_series_json():
    """Start a background scan for series.json files with blank values.

    Off-request: walking a library outlasts gunicorn's 120s timeout. The page
    follows ``/api/operation/<op_id>`` (never ``/api/operations``, which clears
    the notification queue as a side effect).
    """
    from core.app_state import complete_operation, register_operation
    from core.series_json_check import scan_library

    if not _scan_lock.acquire(blocking=False):
        return jsonify({"success": False, "error": "A scan is already running"}), 409

    try:
        op_id = register_operation("series_json_scan", "Scanning series.json files")
    except Exception:
        _scan_lock.release()
        raise

    def _run():
        failed = False
        try:
            scan_library(op_id)
        except Exception as e:
            failed = True
            app_logger.error(f"series.json scan crashed: {e}")
        finally:
            complete_operation(op_id, error=failed)
            _scan_lock.release()

    threading.Thread(target=_run, daemon=True, name="series-json-scan").start()
    return jsonify({"success": True, "op_id": op_id})


@problem_files_bp.route("/api/problem-files/scan-empty-folders", methods=["POST"])
def api_scan_empty_folders():
    """Start a background walk for empty library folders.

    The same walk the library health scan runs daily, on its own so it can be
    run without hashing a batch of comics. The page follows
    ``/api/operation/<op_id>``, like the series.json scan.
    """
    from core.app_state import complete_operation, register_operation
    from core.library_health import empty_folder_scan_running, scan_empty_folders

    if empty_folder_scan_running():
        return jsonify({"success": False, "error": "A scan is already running"}), 409

    op_id = register_operation("empty_folder_scan", "Looking for empty folders")

    def _run():
        failed = False
        try:
            # None: another walk took the lock between the check and here.
            failed = scan_empty_folders(op_id) is None
        except Exception as e:  # scan_empty_folders swallows; belt and braces
            failed = True
            app_logger.error(f"Empty-folder scan crashed: {e}")
        finally:
            complete_operation(op_id, error=failed)

    threading.Thread(target=_run, daemon=True, name="empty-folder-scan").start()
    return jsonify({"success": True, "op_id": op_id})


@problem_files_bp.route("/api/problem-files/refresh-series-json-all", methods=["POST"])
def api_refresh_series_json_all():
    """Refresh every open series.json row, off-request.

    The single-folder Refresh is one to three provider calls; this is that for
    every listed folder, which far outlasts gunicorn's timeout. It shares
    ``_scan_lock`` with the scan: both rewrite the same rows, and a re-scan
    running underneath a refresh would flag folders the refresh is about to fix.
    The page follows ``/api/operation/<op_id>`` and then reads the report from
    ``/api/problem-files/refresh-series-json-all/result``.
    """
    from core.app_state import complete_operation, register_operation
    from core.series_json_builder import PROVIDER_CHOICES
    from core.series_json_check import count_open_series_json, refresh_all

    data = request.get_json(silent=True) or {}
    provider = (data.get("provider") or "auto").lower()
    if provider not in PROVIDER_CHOICES:
        return jsonify({"success": False, "error": "Unknown provider"}), 400

    if not count_open_series_json():
        return jsonify({"success": False, "error": "No series.json problems to refresh"}), 400

    if not _scan_lock.acquire(blocking=False):
        return jsonify({"success": False,
                        "error": "A series.json scan or refresh is already running"}), 409

    try:
        op_id = register_operation("series_json_refresh_all", "Refreshing series.json files")
    except Exception:
        _scan_lock.release()
        raise

    # The provider lookups read current_app (settings, credentials, the shared
    # API clients), and a bare thread has no application context. Without one
    # every lookup raised "Working outside of application context", which the
    # lookup swallowed -- so every folder reported "No provider returned data"
    # while the same refresh from a request worked.
    app = current_app._get_current_object()

    def _run():
        failed = False
        try:
            with app.app_context():
                refresh_all(op_id, provider=provider)
        except Exception as e:
            failed = True
            app_logger.error(f"series.json bulk refresh crashed: {e}")
        finally:
            complete_operation(op_id, error=failed)
            _scan_lock.release()

    threading.Thread(target=_run, daemon=True, name="series-json-refresh-all").start()
    return jsonify({"success": True, "op_id": op_id})


@problem_files_bp.route("/api/problem-files/refresh-series-json-all/result", methods=["GET"])
def api_refresh_series_json_all_result():
    """The last bulk refresh's report, or ``result: null`` if none has run."""
    from core.series_json_check import last_bulk_result

    return jsonify({"success": True, "result": last_bulk_result()})


# ---------------------------------------------------------------------------
# Replacements
# ---------------------------------------------------------------------------

@problem_files_bp.route("/api/problem-files/replace", methods=["POST"])
def api_claim_replacement():
    """Record that a queued download is meant to replace this damaged file.

    Called the moment the user queues something from the search modal. The
    damaged file's own path is the destination, which is the whole reason this
    works: the wanted sweep only files issues that are *missing*, and a corrupt
    file is still a file, so nothing else would ever claim the download.
    """
    from core.problem_replacements import claim_replacement

    path, _source, error = _path_and_source(require_source=False)
    if error:
        return error

    data = request.get_json(silent=True) or {}
    ok = claim_replacement(
        path,
        series=data.get("series", ""),
        issue=data.get("issue", ""),
        query=data.get("query", ""),
        source=data.get("download_source", ""),
    )
    if not ok:
        return jsonify({"success": False, "error": "Could not record the replacement"}), 500
    return jsonify({"success": True})


@problem_files_bp.route("/api/problem-files/replacements/apply", methods=["POST"])
def api_apply_replacements():
    """Run the replacement pass now.

    The page polls this while a swap is outstanding. The pass also runs from
    the download pipeline, so closing the page does not strand a download --
    both callers go through core.problem_replacements so they cannot drift.
    """
    from core.problem_replacements import apply_pending_for_app, list_replacements

    changed = apply_pending_for_app(current_app.config)
    return jsonify(
        {"success": True, "changed": changed, "replacements": list_replacements()}
    )


@problem_files_bp.route("/api/problem-files/replacements/ack", methods=["POST"])
def api_ack_replacement():
    """Dismiss a finished replacement from the banner, or cancel a pending one."""
    from core.problem_replacements import acknowledge, cancel

    path, _source, error = _path_and_source(require_source=False)
    if error:
        return error

    data = request.get_json(silent=True) or {}
    if data.get("cancel"):
        return jsonify({"success": True, "cancelled": cancel(path)})
    return jsonify({"success": True, "acknowledged": acknowledge(path)})
