"""
Series Blueprint

Provides routes for:
- Releases, Wanted, Pull List pages
- Series search, view, and sync
- Series mapping, subscription
- Issue manual status management
- Publishers CRUD
- Libraries CRUD
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from flask import (
    Blueprint,
    request,
    jsonify,
    render_template,
    redirect,
    url_for,
    flash,
    current_app,
    Response,
)
from models import metron
import core.app_state as app_state
from core.app_logging import app_logger
from core.filename_chars import load_char_map
from core.series_home import foreign_series_metadata
from helpers.collection import match_issues_to_collection
from core.database import (
    get_series_by_id,
    SeriesFolderInUse,
    get_issues_for_series,
    save_issues_bulk,
    update_series_sync_time,
    delete_issues_for_series,
    get_series_needing_sync,
    get_wanted_issues,
    get_libraries,
)
from helpers.paging import DEFAULT_PER_PAGE, PAGE_SIZES, per_page_from
from helpers.library import get_library_for_path

series_bp = Blueprint("series", __name__)


# =============================================================================
# Weekly Releases publisher resolution
# =============================================================================
# Metron's issue-list endpoint returns BaseIssue objects, which carry the series
# but no publisher, so the releases page can't group its own results. Publishers
# come from a series->publisher cache that fills in the background:
#
#   Phase 1 (bulk)  - one publisher-filtered issue-list call per already-known
#                     publisher resolves every series that publisher shipped in
#                     the window at once.
#   Phase 2 (tail)  - capped per-series lookups for whatever Phase 1 missed.
#                     Each publisher discovered here becomes a Phase 1 candidate
#                     on the next pass, so a cold cache converges in a few passes.

_publisher_warm_lock = threading.Lock()
_publisher_warm_active = set()
_publisher_warm_state = {}

# Bounds per pass, so a stubborn window can't sit on Metron's daily quota.
_PUBLISHER_WARM_MAX_PASSES = 6
_PUBLISHER_WARM_BULK_LIMIT = 25
_PUBLISHER_WARM_SERIES_LIMIT = 20


def _release_series_ids(releases_list):
    """Collect the Metron series IDs referenced by a list of issues."""
    ids = []
    for issue in releases_list or []:
        series = getattr(issue, "series", None)
        series_id = getattr(series, "id", None)
        if series_id is None and isinstance(series, dict):
            series_id = series.get("id")
        if series_id is not None:
            ids.append(series_id)
    return ids


def _publisher_window_key(date_after, date_before):
    return f"{date_after}|{date_before or ''}"


def _warm_release_publishers(api, date_after, date_before, unknown_ids, key):
    """Resolve series->publisher for a release window (runs in a thread)."""
    from core.database import get_known_publisher_names, save_series_publishers

    learned_total = 0
    try:
        state = _publisher_warm_state.setdefault(key, {"passes": 0, "swept": set()})
        remaining = set(unknown_ids)

        # Phase 1 is only worth its API calls when the tail is longer than the
        # per-series cap; below that, resolving each series directly is cheaper.
        if len(remaining) > _PUBLISHER_WARM_SERIES_LIMIT:
            candidates = [
                name
                for name in get_known_publisher_names()
                if name not in state["swept"]
            ][:_PUBLISHER_WARM_BULK_LIMIT]
            for name in candidates:
                if not remaining:
                    break
                issues = metron.get_releases(
                    api, date_after, date_before, publisher_name=name
                )
                state["swept"].add(name)
                learned = {series_id: name for series_id in _release_series_ids(issues)}
                if learned:
                    save_series_publishers(learned)
                    learned_total += len(set(learned) & remaining)
                    remaining -= set(learned)

        for series_id in list(remaining)[:_PUBLISHER_WARM_SERIES_LIMIT]:
            details = metron.get_series_details(api, series_id)
            publisher_name = (details or {}).get("publisher_name")
            if publisher_name:
                save_series_publishers({series_id: publisher_name})
                learned_total += 1

        # A pass that learns nothing means the rest is unresolvable right now
        # (no data, or the rate-limit pacer is refusing calls). Stop retrying.
        if not learned_total:
            state["exhausted"] = True

        app_logger.info(
            f"Release publisher warm pass for {key}: resolved {learned_total} "
            f"of {len(unknown_ids)} unknown series"
        )
    except Exception as e:
        app_logger.error(f"Release publisher warm pass failed for {key}: {e}")
        _publisher_warm_state.setdefault(key, {"passes": 0, "swept": set()})[
            "exhausted"
        ] = True
    finally:
        with _publisher_warm_lock:
            _publisher_warm_active.discard(key)


def _start_publisher_warm(api, date_after, date_before, unknown_ids):
    """Start a background warm pass for a window. Returns True if one is running."""
    if not api or not unknown_ids:
        return False

    key = _publisher_window_key(date_after, date_before)
    with _publisher_warm_lock:
        if key in _publisher_warm_active:
            return True
        state = _publisher_warm_state.setdefault(key, {"passes": 0, "swept": set()})
        if state.get("exhausted") or state["passes"] >= _PUBLISHER_WARM_MAX_PASSES:
            return False
        state["passes"] += 1
        _publisher_warm_active.add(key)

    threading.Thread(
        target=_warm_release_publishers,
        args=(api, date_after, date_before, list(unknown_ids), key),
        daemon=True,
    ).start()
    return True


# =============================================================================
# Pages
# =============================================================================


@series_bp.route("/releases")
def releases():
    """
    Weekly Releases page integrated with Metron.
    Shows releases for a specific week or upcoming releases.
    """
    from core.database import (
        get_mapped_series_ids,
        get_series_publishers,
        get_tracked_series_lookup,
        normalize_series_name,
    )

    # Get tracked series lookup for highlighting. The Metron series id is the
    # reliable key; the (name, volume) lookup is the fallback for releases whose
    # id is not the one the series was mapped under.
    tracked_lookup = get_tracked_series_lookup()
    tracked_ids = get_mapped_series_ids()

    api = metron.get_flask_api()
    if not api:
        return render_template(
            "releases.html",
            releases=[],
            error="Metron API not configured or unavailable",
            date_range="N/A",
            view_mode="error",
            tracked_lookup=tracked_lookup,
            tracked_ids=tracked_ids,
            normalize_name=normalize_series_name,
            publisher_map={},
            publisher_pending=False,
            query_after="",
            query_before=None,
        )

    # Get query params
    date_str = request.args.get("date")
    mode = request.args.get("mode", "weekly")

    today = datetime.now()
    current_date = today

    if date_str:
        try:
            current_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            pass

    releases_list = []

    # Calculate week boundaries
    start_date, end_date = metron.calculate_comic_week(current_date)

    # Helper for formatting
    fmt = "%Y-%m-%d"

    if mode == "future":
        curr_start, curr_end = metron.calculate_comic_week(today)
        next_week_end = curr_end + timedelta(days=7)

        future_start = next_week_end

        query_after = future_start.strftime(fmt)
        query_before = None

        display_date_range = f"Future (After {query_after})"

    else:
        # Weekly mode (default)
        query_after = start_date.strftime(fmt)
        query_before = end_date.strftime(fmt)

        display_date_range = f"Week of {query_after} to {query_before}"

    releases_list = metron.get_releases(
        api, date_after=query_after, date_before=query_before
    )

    # Publisher filter data. The issues themselves carry no publisher, so group
    # them through the series->publisher cache and warm the misses in the
    # background; the page polls for the map as it fills.
    series_ids = _release_series_ids(releases_list)
    publisher_map = get_series_publishers(series_ids)
    unknown_ids = [sid for sid in set(series_ids) if sid not in publisher_map]
    publisher_pending = _start_publisher_warm(
        api, query_after, query_before, unknown_ids
    )

    # Navigation links
    prev_week_date = (start_date - timedelta(days=7)).strftime(fmt)
    next_week_date = (start_date + timedelta(days=7)).strftime(fmt)

    return render_template(
        "releases.html",
        releases=releases_list,
        date_range=display_date_range,
        view_mode=mode,
        current_date=start_date.strftime(fmt),
        prev_date=prev_week_date,
        next_date=next_week_date,
        tracked_lookup=tracked_lookup,
        tracked_ids=tracked_ids,
        normalize_name=normalize_series_name,
        publisher_map=publisher_map,
        publisher_pending=publisher_pending,
        query_after=query_after,
        query_before=query_before,
    )


@series_bp.route("/api/releases/publishers", methods=["POST"])
def api_release_publishers():
    """
    Return the cached publisher for each of the given Metron series IDs.

    The Weekly Releases page polls this while its series->publisher cache is
    still filling, so the publisher filter can appear without a page reload.
    Unresolved IDs re-arm the background warm pass (bounded per window).
    """
    from core.database import get_series_publishers

    data = request.get_json(silent=True) or {}

    series_ids = []
    for raw_id in data.get("series_ids") or []:
        try:
            series_ids.append(int(raw_id))
        except (TypeError, ValueError):
            continue

    date_after = (data.get("date_after") or "").strip()
    date_before = (data.get("date_before") or "").strip() or None
    for value in (date_after, date_before):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                return jsonify({"success": False, "error": "Invalid date"}), 400

    publisher_map = get_series_publishers(series_ids)
    unknown_ids = [sid for sid in set(series_ids) if sid not in publisher_map]

    pending = False
    if unknown_ids and date_after:
        pending = _start_publisher_warm(
            metron.get_flask_api(), date_after, date_before, unknown_ids
        )

    return jsonify(
        {
            "success": True,
            "publishers": {str(sid): name for sid, name in publisher_map.items()},
            "unknown": len(unknown_ids),
            "pending": pending,
        }
    )


@series_bp.route("/wanted")
def wanted():
    """
    Wanted Issues page - shows cached missing issues from mapped series.
    Fast load from database cache, refresh via API endpoint.
    """
    from core.database import get_cached_wanted_issues, get_wanted_cache_age
    from core.wanted_reading_lists import (
        get_reading_list_wanted_items,
        dedupe_key,
    )
    from app import refresh_wanted_cache_background

    # Load from cache (fast - no file I/O)
    cached = get_cached_wanted_issues()
    cache_age = get_wanted_cache_age()

    # Unmatched entries of opted-in reading lists. Derived, not cached: an
    # entry is wanted exactly while it has no file, so mapping one by hand (or
    # a later Re-match finding it) takes it off this list with nothing to sync.
    reading_list_wanted = get_reading_list_wanted_items()

    # If cache is empty and not currently refreshing, trigger background refresh
    # But skip if we just refreshed recently (prevents infinite reload when no wanted issues exist)
    recently_refreshed = (time.time() - app_state.wanted_last_refresh_time) < 60
    if (
        not cached
        and not app_state.wanted_refresh_in_progress
        and not recently_refreshed
    ):
        threading.Thread(target=refresh_wanted_cache_background, daemon=True).start()
        # Reading-list rows still render here. This branch fires whenever the
        # mapped-series cache is empty, which for a user who tracks no series
        # is always -- hard-coding them away would hide the section from
        # exactly the people it is for.
        return render_template(
            "wanted.html",
            upcoming=[],
            missing=[],
            series_stats=[],
            reading_list_wanted=reading_list_wanted,
            total_wanted=len(reading_list_wanted),
            total_upcoming=0,
            total_missing=0,
            loading=True,
            refreshing=True,
            cache_age=None,
        )

    # Convert cached data to format expected by template
    from datetime import date

    today = date.today().isoformat()

    wanted_issues = []
    series_stats_dict = {}

    for item in cached:
        issue_data = {
            "id": item["issue_id"],
            "number": item["issue_number"],
            "name": item["issue_name"],
            "store_date": item["store_date"],
            "cover_date": item["cover_date"],
            "image": item["image"],
        }

        series_data = {
            "id": item["series_id"],
            "name": item["series_name"],
            "volume": item["series_volume"],
        }

        wanted_issues.append(
            {
                "issue": issue_data,
                "series": series_data,
                "series_id": item["series_id"],
                "series_name": item["series_name"],
                "series_volume": item["series_volume"],
            }
        )

        # Track series stats
        if item["series_id"] not in series_stats_dict:
            series_stats_dict[item["series_id"]] = {"series": series_data, "missing": 0}
        series_stats_dict[item["series_id"]]["missing"] += 1

    series_stats = list(series_stats_dict.values())

    # Sort by store_date
    def sort_key(item):
        store_date = item["issue"].get("store_date") or "9999-99-99"
        series_name = item["series_name"] or ""
        issue_num = item["issue"].get("number") or ""
        # Suffix-aware: sort "12", "12.1", "12.MU" together and in order instead
        # of collapsing every decimal/suffix issue to the 999999 sentinel.
        head, _, tail = str(issue_num).partition(".")
        try:
            issue_sort = (float(f"{int(head)}.{tail}") if tail.isdigit() else float(int(head)), tail)
        except (ValueError, TypeError):
            issue_sort = (999999.0, str(issue_num))
        return (store_date, series_name, issue_sort)

    wanted_issues.sort(key=sort_key)

    # Group by upcoming (future store_date) vs missing (past/no date)
    upcoming = [
        w
        for w in wanted_issues
        if w["issue"].get("store_date") and w["issue"]["store_date"] > today
    ]
    missing = [
        w
        for w in wanted_issues
        if not w["issue"].get("store_date") or w["issue"]["store_date"] <= today
    ]

    # An issue can be wanted twice over -- missing from a tracked series *and*
    # unmatched in a reading list. The mapped-series row is the better one
    # (real series page, Metron link, store date), so the reading-list copy is
    # suppressed rather than listed alongside it.
    tracked = {
        dedupe_key(w["series_name"], w["issue"].get("number"))
        for w in wanted_issues
    }
    reading_list_wanted = [
        r for r in reading_list_wanted
        if dedupe_key(r.get("series"), r.get("issue_number")) not in tracked
    ]

    return render_template(
        "wanted.html",
        upcoming=upcoming,
        missing=missing,
        series_stats=series_stats,
        reading_list_wanted=reading_list_wanted,
        total_wanted=len(wanted_issues) + len(reading_list_wanted),
        total_upcoming=len(upcoming),
        total_missing=len(missing),
        loading=False,
        refreshing=app_state.wanted_refresh_in_progress,
        cache_age=cache_age,
    )


# The app's one set of page sizes (helpers/paging.py).
PULL_LIST_PAGE_SIZES = PAGE_SIZES
PULL_LIST_DEFAULT_PER_PAGE = DEFAULT_PER_PAGE
# The size last picked in the select; used when the URL does not say.
PULL_LIST_PER_PAGE_COOKIE = "clu_per_page_pull_list"
_PULL_LIST_SORT_KEYS = ("name", "year", "status", "publisher", "issues", "collection", "synced")
# Columns a user may hide, in table order, with their header labels. Series,
# Issues and Actions always show. Stored per user (user_settings), so one
# Clerk's layout is not everyone's.
PULL_LIST_OPTIONAL_COLUMNS = (
    ("year", "Year"),
    ("status", "Status"),
    ("publisher", "Publisher"),
    ("collection", "Collection"),
    ("synced", "Last Synced"),
)
PULL_LIST_HIDDEN_COLUMNS_KEY = "pull_list_hidden_columns"


def _sanitize_hidden_columns(value):
    """Keep only known optional column keys, once each, in table order.

    Anything else (a stale key from an older release, a hand-made payload)
    is dropped rather than stored, so it can never hide a column the page
    cannot show again.
    """
    if not isinstance(value, (list, tuple)):
        return []
    wanted = {v for v in value if isinstance(v, str)}
    return [key for key, _ in PULL_LIST_OPTIONAL_COLUMNS if key in wanted]


def _pull_list_hidden_columns():
    from core.database import get_user_setting
    return _sanitize_hidden_columns(
        get_user_setting(PULL_LIST_HIDDEN_COLUMNS_KEY, default=[]))


def _pull_list_args():
    """The Pull List's filters, sort and page from the query string.

    Anything the page does not offer falls back to its default rather than
    filtering on something invisible.
    """
    args = request.args
    try:
        publisher_id = int(args.get("publisher") or "")
    except ValueError:
        publisher_id = None
    sort = args.get("sort") or ""
    if sort not in _PULL_LIST_SORT_KEYS:
        sort = ""
    status = args.get("status") or ""
    try:
        page = max(1, int(args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    # A size saved under the old set (50, 100, 250) snaps to the nearest one.
    per_page = per_page_from(args.get("per_page"),
                             request.cookies.get(PULL_LIST_PER_PAGE_COOKIE),
                             default=PULL_LIST_DEFAULT_PER_PAGE)
    return {
        "q": (args.get("q") or "").strip(),
        "publisher_id": publisher_id,
        "letter": (args.get("letter") or "").strip().upper(),
        "status": status,
        "sort": sort,
        "descending": bool(sort) and args.get("dir") == "desc",
        "page": page,
        "per_page": per_page,
    }


def _pull_list_filters(a):
    return {k: a[k] for k in ("q", "publisher_id", "letter", "status")}


@series_bp.route("/pull-list")
def pull_list():
    """
    Pull List page - every tracked series, one page at a time.

    Filters, sort and page come from the query string and run in SQL
    (core.database.get_pull_list_page); later changes fetch
    /api/pull-list/rows, rendered from the same row partial.
    """
    from core.database import get_pull_list_facets, get_pull_list_page

    a = _pull_list_args()
    facets = get_pull_list_facets()
    # A letter or publisher the bar no longer offers (a bookmark from before
    # the last such series was unmapped) would filter on something the page
    # shows as "All".
    if a["letter"] and a["letter"] not in facets["letters"]:
        a["letter"] = ""
    if a["publisher_id"] not in {p["id"] for p in facets["publishers"]}:
        a["publisher_id"] = None
    today = datetime.now().strftime("%Y-%m-%d")
    result = get_pull_list_page(today, **a)

    return render_template(
        "pull_list.html",
        series_list=result["rows"],
        pager=result,
        total_series=facets["total"],
        publishers=facets["publishers"],
        letters=facets["letters"],
        filters=a,
        hidden_columns=_pull_list_hidden_columns(),
        optional_columns=PULL_LIST_OPTIONAL_COLUMNS,
        page_sizes=PULL_LIST_PAGE_SIZES,
        default_per_page=PULL_LIST_DEFAULT_PER_PAGE,
        per_page_cookie=PULL_LIST_PER_PAGE_COOKIE,
    )


@series_bp.route("/api/pull-list/rows")
def pull_list_rows():
    """One page of Pull List rows as HTML, for a filter/sort/page change."""
    from core.database import get_pull_list_page

    a = _pull_list_args()
    today = datetime.now().strftime("%Y-%m-%d")
    result = get_pull_list_page(today, **a)
    if result.get("error"):
        return jsonify({"success": False, "error": result["error"]}), 500
    html = render_template(
        "partials/pull_list_rows.html",
        series_list=result["rows"],
        filters=a,
    )
    return jsonify({
        "success": True,
        "html": html,
        "total": result["total"],
        "page": result["page"],
        "per_page": result["per_page"],
        "total_pages": result["total_pages"],
    })


@series_bp.route("/api/pull-list/columns", methods=["POST"])
def save_pull_list_columns():
    """Save which optional Pull List columns the current user hides.

    Body: {"hidden": ["year", "synced", ...]}. Unknown keys are dropped.
    The page hides and shows the columns itself; this only remembers it.
    """
    from core.database import set_user_setting

    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("hidden"), list):
        return jsonify({"success": False, "error": "Expected {\"hidden\": [...]}"}), 400
    hidden = _sanitize_hidden_columns(body["hidden"])
    if not set_user_setting(PULL_LIST_HIDDEN_COLUMNS_KEY, hidden):
        return jsonify({"success": False, "error": "Could not save the column layout"}), 500
    return jsonify({"success": True, "hidden": hidden})


@series_bp.route("/api/pull-list/ids")
def pull_list_ids():
    """Every series id matching the filters, on every page: backs "Select
    all N matching" and keeps a selection inside a new filter."""
    from core.database import get_pull_list_matching_ids

    a = _pull_list_args()
    today = datetime.now().strftime("%Y-%m-%d")
    ids = get_pull_list_matching_ids(today, **_pull_list_filters(a))
    if ids is None:
        return jsonify({"success": False, "error": "Could not read the pull list from the database"}), 500
    return jsonify({"success": True, "ids": ids})


_PULL_LIST_EXPORT_FIELDS = (
    "id",
    "name",
    "sort_name",
    "volume",
    "volume_year",
    "year_end",
    "status",
    "publisher_id",
    "publisher_name",
    "imprint",
    "cv_id",
    "gcd_id",
    "resource_url",
    "mapped_path",
    "series_subscription",
)


def _serialize_series_for_export(row):
    """Pick only user-set / identity fields from a mapped-series row."""
    return {k: row.get(k) for k in _PULL_LIST_EXPORT_FIELDS}


@series_bp.route("/api/pull-list/export")
def export_pull_list():
    """Download the current pull list (all mapped series) as a JSON file."""
    from core.database import get_all_mapped_series
    from core.version import __version__

    rows = get_all_mapped_series()
    payload = {
        "version": 1,
        "exported_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "app_version": __version__,
        "series_count": len(rows),
        "series": [_serialize_series_for_export(r) for r in rows],
    }
    body = json.dumps(payload, indent=2, ensure_ascii=False)
    filename = f"pull-list-{datetime.utcnow().strftime('%Y-%m-%d')}.json"
    return Response(
        body,
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@series_bp.route("/api/pull-list/import", methods=["POST"])
def import_pull_list():
    """Restore series rows + mapped_path from an exported JSON file."""
    f = request.files.get("file")
    if not f:
        return jsonify({"success": False, "error": "No file uploaded"}), 400

    raw = f.read(2 * 1024 * 1024)
    if f.read(1):
        return jsonify({"success": False, "error": "File too large (>2MB)"}), 400

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return jsonify({"success": False, "error": f"Invalid JSON: {e}"}), 400

    if not isinstance(payload, dict) or payload.get("version") != 1:
        return jsonify({"success": False, "error": "Unsupported file format"}), 400

    series_list = payload.get("series")
    if not isinstance(series_list, list):
        return jsonify({"success": False, "error": "Missing 'series' array"}), 400

    from core.database import import_series_row

    imported_new = 0
    updated_existing = 0
    skipped = 0
    errors = []
    for entry in series_list:
        # A mapped folder receives downloaded issues: an imported mapping must
        # point into a library, the same rule as /api/series/<id>/map.
        mapped = entry.get("mapped_path") if isinstance(entry, dict) else None
        if mapped and _mapped_folder_refusal(mapped):
            errors.append({
                "id": entry.get("id"),
                "error": "mapped_path is not inside a library",
            })
            continue
        try:
            result = import_series_row(entry)
            if result == "inserted":
                imported_new += 1
            elif result == "updated":
                updated_existing += 1
            else:
                skipped += 1
        except Exception as e:
            errors.append({
                "id": entry.get("id") if isinstance(entry, dict) else None,
                "error": str(e),
            })

    return jsonify({
        "success": True,
        "imported_new": imported_new,
        "updated_existing": updated_existing,
        "skipped": skipped,
        "errors": errors,
    })


@series_bp.route("/api/pull-list/scan", methods=["POST"])
def scan_library_automap():
    """Start a background sidecar scan that auto-maps matching library folders.

    Returns an ``op_id`` the client polls via /api/pull-list/scan/status.
    """
    from flask import current_app
    from models import library_automap

    op_id = library_automap.start_scan_job(current_app._get_current_object())
    return jsonify({"success": True, "op_id": op_id})


@series_bp.route("/api/pull-list/scan/status", methods=["GET"])
def scan_library_automap_status():
    """Poll a running/finished auto-map scan job."""
    from models import library_automap

    op_id = request.args.get("op_id", "")
    job = library_automap.get_scan_job(op_id)
    if not job:
        return jsonify({"success": False, "error": "Unknown or expired scan job"}), 404

    payload = {
        "success": True,
        "status": job["status"],
        "current": job.get("current", 0),
        "total": job.get("total", 0),
        "detail": job.get("detail", ""),
    }
    if job["status"] == "done":
        payload["result"] = job.get("result")
    elif job["status"] == "error":
        payload["error"] = job.get("error")
    return jsonify(payload)


@series_bp.route("/api/pull-list/rematch", methods=["POST"])
def rematch_library_collection():
    """Force a re-match of EVERY mapped series against the files on disk.

    /api/pull-list/scan only folds in unmapped folders, and its tail skips any
    series that already has a cached collection status — so a cache written by a
    buggy matcher is never corrected. This discards the cached status for every
    mapped series, re-runs the matcher, and rebuilds the wanted cache.

    Returns an ``op_id`` the client polls via /api/pull-list/scan/status (the
    re-match shares the scan job store).
    """
    from flask import current_app
    from models import library_automap

    op_id = library_automap.start_rematch_job(current_app._get_current_object())
    return jsonify({"success": True, "op_id": op_id})


@series_bp.route("/api/pull-list/apply", methods=["POST"])
def apply_library_automap():
    """Apply user-selected review matches from the auto-map scan."""
    from models import library_automap

    data = request.get_json(silent=True) or {}
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return jsonify({"success": False, "error": "No items provided"}), 400

    clean = [
        {
            "folder": it.get("folder"),
            "metron_id": it.get("metron_id"),
            "series_name": it.get("series_name"),
            "publisher_name": it.get("publisher_name"),
            "year": it.get("year"),
            "status": it.get("status"),
            "cv_id": it.get("cv_id"),
        }
        for it in items
        if isinstance(it, dict) and it.get("folder") and it.get("metron_id")
    ]
    if not clean:
        return jsonify({"success": False, "error": "No valid items provided"}), 400

    # The folders come back from the browser. Sidecars are written into each
    # and downloads filed into it: every one must be inside a library, for
    # every user, and a non-owner needs a full grant on it. One refusal
    # refuses the batch.
    from core.path_access import grant_refusal
    from helpers.library import is_valid_library_path
    if not all(isinstance(it["folder"], str) and is_valid_library_path(it["folder"])
               for it in clean):
        return jsonify({"success": False,
                        "error": "Every folder must be inside a library"}), 400
    refusal = grant_refusal(*[it["folder"] for it in clean])
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]

    result = library_automap.apply_and_sync(clean)
    return jsonify({
        "success": True,
        "applied": result["applied"],
        "failed": result["failed"],
    })


@series_bp.route("/api/pull-list/add-folder", methods=["POST"])
def add_folder_to_pull_list():
    """Add one folder to the Pull List -- Scan Library for a single folder.

    Called from the folder dropdowns in the File Manager and the collection
    grid. Two shapes:

      {"folder": "/data/DC/Batman"}
          Resolve the folder's series.json / cvinfo sidecars. A folder with no
          usable sidecar comes back as ``status: needs_match`` plus a
          ``suggested_name``, so the caller can offer a series search.

      {"folder": ..., "series_id": 123, "series_name": ..., ...}
          The user picked the series by hand; map straight to it.

    Always 200 for a well-formed request -- the ``status`` field carries the
    outcome (applied / already_mapped / needs_match / conflict / failed).
    """
    from models import library_automap

    data = request.get_json(silent=True) or {}
    folder = data.get("folder")
    if not folder:
        return jsonify({"success": False, "error": "Missing folder"}), 400

    # Sidecars are written into the folder: a non-owner needs a full grant.
    from core.path_access import grant_refusal
    refusal = grant_refusal(folder)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]

    try:
        result = library_automap.add_folder_to_pull_list(
            folder,
            series_id=data.get("series_id"),
            fallback={
                "series_name": data.get("series_name"),
                "publisher_name": data.get("publisher_name"),
                "year": data.get("year"),
                "status": data.get("status"),
                "cv_id": data.get("cv_id"),
            },
        )
    except Exception as e:
        app_logger.error(f"Error adding {folder} to pull list: {e}")
        return jsonify({"success": False, "error": str(e)}), 500

    payload = dict(result)
    payload["success"] = result["status"] != "failed"
    if result["status"] == "failed":
        payload["error"] = result.get("message")
    return jsonify(payload)


@series_bp.route("/series-search")
def series_search():
    """
    Series Search page - search Metron database for series.
    """
    metron_configured = metron.is_metron_configured()

    return render_template("series_search.html", metron_configured=metron_configured)


@series_bp.route("/publishers")
def publishers_page():
    """
    Publishers admin page - manage publishers from Metron or manually.
    """
    from core.database import get_all_publishers

    publishers = get_all_publishers()

    return render_template(
        "publishers.html", publishers=publishers, total_publishers=len(publishers)
    )


@series_bp.route("/issue/<slug>")
def issue_view(slug):
    """
    Resolve an issue ID to its parent series and redirect to the series view.
    """
    from app import generate_series_slug

    match = re.search(r"-(\d+)$", slug)
    if not match:
        flash("Invalid issue URL format", "error")
        return redirect(url_for(".releases"))

    issue_id = int(match.group(1))

    # 1. Try DB cache first (no API call needed)
    from core.database import get_issue_by_id

    cached_issue = get_issue_by_id(issue_id)
    if cached_issue:
        series_id = cached_issue["series_id"]
        cached_series = get_series_by_id(series_id)
        if cached_series:
            series_slug = generate_series_slug(
                cached_series["name"], series_id, cached_series.get("volume")
            )
            return redirect(url_for(".series_view", slug=series_slug))

    # 2. Not cached — call api.issue() to resolve series_id
    api = metron.get_flask_api()
    if not api:
        flash("Metron API not configured", "error")
        return redirect(url_for(".releases"))

    try:
        full_issue = api.using(
            raise_api_errors=True, context=f"resolving issue {issue_id}"
        ).issue(issue_id)
        if full_issue is None:
            flash(metron.paused_reason() or "Issue not found on Metron", "error")
            return redirect(url_for(".releases"))
        series_id = full_issue.series.id
        series_name = full_issue.series.name
        series_volume = getattr(full_issue.series, "volume", None)

        series_slug = generate_series_slug(series_name, series_id, series_volume)
        return redirect(url_for(".series_view", slug=series_slug))
    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(
                f"Metron unavailable while resolving issue {issue_id}: {e}"
            )
            flash("Metron is currently unavailable. Please try again later.", "error")
        else:
            app_logger.error(f"Could not resolve issue {issue_id}: {e}")
            flash("Issue not found on Metron", "error")
        return redirect(url_for(".releases"))


@series_bp.route("/series/<slug>")
def series_view(slug):
    """
    View all issues in a series.
    URL format: /series/series-name-vVOLUME-ID
    """
    from app import generate_series_slug
    from core.database import (
        save_series_mapping,
        get_publisher,
        get_series_mapping,
        get_manual_status_for_series,
    )

    # Extract ID from the end of the slug
    match = re.search(r"-(\d+)$", slug)
    if not match:
        app_logger.error(f"Invalid series URL format - no ID found in slug: {slug}")
        flash("Invalid series URL format", "error")
        return redirect(url_for(".releases"))

    series_id = int(match.group(1))

    # Check for force refresh parameter. A ComicVine-sourced series has no
    # Metron id, so a Metron force-refresh would 404 — always serve it from the
    # local cache (use "API Sync" to refresh its issues from ComicVine).
    from helpers.comicvine_ids import is_comicvine_series_id

    force_refresh = (
        request.args.get("refresh", "").lower() in ("1", "true", "yes")
        and not is_comicvine_series_id(series_id)
    )

    cached_series = None
    if not force_refresh:
        cached_series = get_series_by_id(series_id)
    else:
        app_logger.info(
            f"Force refresh requested for series {series_id}, skipping cache"
        )

    # Use cache if series exists in DB (subscribed series are kept fresh by scheduled sync)
    use_cache = bool(cached_series)

    api = None
    if not use_cache:
        api = metron.get_flask_api()
        if not api:
            if cached_series:
                app_logger.warning(
                    f"API not available, using stale cache for series {series_id}"
                )
                use_cache = True
            else:
                flash("Metron API not configured", "error")
                return redirect(url_for(".releases"))

    # Skipping CLU's own cache isn't enough: mokkari answers api.series() from
    # its response cache, which never expires on read, so the refetch below
    # would replay the same body and fields edited on Metron (the Summary most
    # visibly) would never change. Drop this series' cached responses first.
    if force_refresh and api is not None:
        metron.purge_series_cache(series_id, api=api)

    try:
        if use_cache and cached_series:
            app_logger.info(f"Loading series {series_id} from cache")
            series_info = cached_series

            if cached_series.get("publisher_id"):
                publisher = get_publisher(cached_series["publisher_id"])
                if publisher:
                    series_info["publisher"] = {
                        "id": publisher["id"],
                        "name": publisher["name"],
                    }

            all_issues = get_issues_for_series(series_id)
            app_logger.info(f"Loaded {len(all_issues)} cached issues")

        else:
            app_logger.info(f"Fetching series details for series_id: {series_id}")
            series_info = api.using(
                raise_api_errors=True, context=f"fetching series {series_id}"
            ).series(series_id)
            if series_info is None:
                flash(metron.paused_reason() or "Series not found on Metron", "error")
                return redirect(url_for(".releases"))
            app_logger.info(
                f"Got series_info: {series_info.name if series_info else 'None'}"
            )

            app_logger.info(f"Fetching all issues for series_id: {series_id}")
            all_issues_result = metron.get_all_issues_for_series(api, series_id)
            all_issues = list(all_issues_result) if all_issues_result else []
            app_logger.info(f"Got {len(all_issues)} issues")

            # Cache the data
            from core.database import save_publisher

            if hasattr(series_info, "publisher") and series_info.publisher:
                save_publisher(series_info.publisher.id, series_info.publisher.name)

            if hasattr(series_info, "model_dump"):
                series_dict_for_save = series_info.model_dump(mode="json")
            elif hasattr(series_info, "dict"):
                series_dict_for_save = series_info.dict()
            else:
                series_dict_for_save = {
                    "id": series_id,
                    "name": getattr(series_info, "name", ""),
                }

            # Compute cover_image from first issue
            cover_image = None
            if all_issues:

                def get_issue_attr(obj, key, default=None):
                    if isinstance(obj, dict):
                        return obj.get(key, default)
                    return getattr(obj, key, default)

                def issue_sort_key(x):
                    num = get_issue_attr(x, "number")
                    if num and str(num).replace(".", "").isdigit():
                        return float(num)
                    return 999

                sorted_for_cover = sorted(all_issues, key=issue_sort_key)
                if sorted_for_cover:
                    img = get_issue_attr(sorted_for_cover[0], "image")
                    cover_image = str(img) if img else None

            # Save series to database FIRST (required for foreign key constraint)
            existing_mapping = get_series_mapping(series_id)
            save_series_mapping(
                series_dict_for_save, existing_mapping or None, cover_image
            )

            # Now save issues to cache
            save_issues_bulk(all_issues, series_id)
            update_series_sync_time(series_id, len(all_issues))

            # Mylar-compatible series.json: create or refresh dynamic fields
            # while preserving any user-edited fields.
            if existing_mapping and os.path.isdir(existing_mapping):
                from models.series_json import write_series_json
                series_for_json = dict(series_dict_for_save)
                if cover_image and not series_for_json.get("cover_image"):
                    series_for_json["cover_image"] = cover_image
                from core.series_json_builder import with_description_fallback
                write_series_json(
                    existing_mapping,
                    with_description_fallback(series_for_json, existing_mapping),
                    issues=all_issues,
                    api=api,
                    preserve_existing=True,
                )

        # Helper to get attribute from dict or object
        def get_attr(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            return getattr(obj, key, default)

        # Get cover image
        first_issue_image = None
        if use_cache and cached_series:
            first_issue_image = cached_series.get("cover_image")

        if not first_issue_image and all_issues:

            def sort_key(x):
                num = get_attr(x, "number")
                if num and str(num).replace(".", "").isdigit():
                    return float(num)
                return 999

            sorted_issues = sorted(all_issues, key=sort_key)
            if sorted_issues:
                first_issue_image = get_attr(sorted_issues[0], "image")

        # Check for existing mapping
        mapped_path = get_series_mapping(series_id)

        # If mapped, check which issues are present
        issue_status = {}
        if mapped_path and os.path.isdir(mapped_path):
            issue_status = match_issues_to_collection(
                mapped_path, all_issues, series_info
            )

        # Get manual status
        manual_status = get_manual_status_for_series(series_id)
        if manual_status:
            app_logger.info(f"Series {series_id} manual_status: {manual_status}")

        # Convert series_info to dict for JSON serialization
        series_dict = None
        if series_info:
            if isinstance(series_info, dict):
                series_dict = series_info
            else:
                try:
                    if hasattr(series_info, "model_dump"):
                        series_dict = series_info.model_dump(mode="json")
                    elif hasattr(series_info, "dict"):
                        import json

                        series_dict = json.loads(
                            json.dumps(series_info.dict(), default=str)
                        )
                    elif hasattr(series_info, "__dict__"):
                        import json

                        series_dict = json.loads(
                            json.dumps(vars(series_info), default=str)
                        )
                except Exception as e:
                    app_logger.warning(f"Could not serialize series_info: {e}")
                    series_dict = {
                        "id": getattr(series_info, "id", None),
                        "name": getattr(series_info, "name", None),
                        "sort_name": getattr(series_info, "sort_name", None),
                        "volume": getattr(series_info, "volume", None),
                        "status": str(getattr(series_info, "status", "")),
                        "year_began": getattr(series_info, "year_began", None),
                        "year_end": getattr(series_info, "year_end", None),
                        "desc": getattr(series_info, "desc", None),
                        "cv_id": getattr(series_info, "cv_id", None),
                        "gcd_id": getattr(series_info, "gcd_id", None),
                        "issue_count": getattr(series_info, "issue_count", None),
                        "resource_url": str(getattr(series_info, "resource_url", "")),
                    }
                    publisher = getattr(series_info, "publisher", None)
                    if publisher:
                        series_dict["publisher"] = {
                            "id": getattr(publisher, "id", None),
                            "name": getattr(publisher, "name", None),
                        }

        # Get last_synced_at for UI display
        last_synced_at = None
        if cached_series and cached_series.get("last_synced_at"):
            try:
                sync_dt = datetime.fromisoformat(cached_series["last_synced_at"])
                last_synced_at = sync_dt.strftime("%Y-%m-%d %H:%M")
            except (ValueError, TypeError):
                last_synced_at = cached_series.get("last_synced_at")

        # Get libraries for library selector (Subscribe/Map modals)
        libraries = get_libraries(enabled_only=True)
        default_library = None
        if mapped_path:
            default_library = get_library_for_path(mapped_path)
        if not default_library and libraries:
            default_library = libraries[0]

        from core.database import get_series_subscription, get_series_monitored

        series_subscription = get_series_subscription(series_id)
        series_monitored = get_series_monitored(series_id)

        has_series_json = False
        if mapped_path:
            from models.series_json import SERIES_JSON_FILENAME
            has_series_json = os.path.isfile(
                os.path.join(mapped_path, SERIES_JSON_FILENAME)
            )

        return render_template(
            "series.html",
            series=series_info,
            series_dict=series_dict,
            issues=all_issues,
            first_issue_image=first_issue_image,
            mapped_path=mapped_path,
            issue_status=issue_status,
            manual_status=manual_status,
            last_synced_at=last_synced_at,
            today=datetime.now().strftime("%Y-%m-%d"),
            libraries=libraries,
            default_library=default_library,
            series_subscription=series_subscription,
            series_monitored=series_monitored,
            has_series_json=has_series_json,
            char_map=load_char_map(),
        )
    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(
                f"Metron unavailable while loading series {series_id}: {e}"
            )
            flash("Metron is currently unavailable. Please try again later.", "error")
        else:
            import traceback

            app_logger.error(f"Error fetching series data for series {series_id}: {e}")
            app_logger.error(traceback.format_exc())
            flash(f"Error loading series: {str(e)}", "error")
        return redirect(url_for(".releases"))


# =============================================================================
# Series API
# =============================================================================


def _metron_skipped_response():
    """503 for a Metron call the call policy skipped or gave up on.

    With ``raise_api_errors=True`` a ``None`` result means Metron is paused
    (rejected credentials, spent daily quota) or still rate limiting after the
    retries; real API errors raise and keep their own handling.
    """
    reason = metron.paused_reason() or (
        "Metron is rate limiting requests. Please try again shortly."
    )
    return jsonify({"success": False, "error": reason}), 503


@series_bp.route("/api/series/search", methods=["GET"])
def api_search_series():
    """Search Metron API for series by name."""
    from app import generate_series_slug
    from core.database import get_mapped_series_ids

    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"success": False, "error": "Search query required"}), 400

    publisher_id = request.args.get("publisher_id", "").strip()

    try:
        api = metron.get_flask_api()
        if not api:
            return jsonify(
                {
                    "success": False,
                    "error": "Metron credentials not configured or API unavailable",
                }
            ), 400

        filters = {"name": query}
        if publisher_id:
            try:
                filters["publisher_id"] = int(publisher_id)
            except (TypeError, ValueError):
                pass  # ignore non-numeric publisher filter

        results = api.using(
            raise_api_errors=True, context=f"searching series '{query}'"
        ).series_list(filters)
        if results is None:
            return _metron_skipped_response()

        # Series the user is subscribed to (have a mapped local folder) so the
        # frontend can highlight already-tracked results.
        mapped_ids = get_mapped_series_ids()

        series_list = []
        for series in results:
            series_id = getattr(series, "id", None)
            series_name = getattr(series, "display_name", "") or getattr(
                series, "name", ""
            )
            volume = getattr(series, "volume", None)
            year_began = getattr(series, "year_began", None)
            issue_count = getattr(series, "issue_count", None)
            status = getattr(series, "status", None)

            publisher = getattr(series, "publisher", None)
            publisher_name = getattr(publisher, "name", "") if publisher else ""

            slug = generate_series_slug(series_name, series_id, volume)

            series_list.append(
                {
                    "id": series_id,
                    "name": series_name,
                    "volume": volume,
                    "year_began": year_began,
                    "publisher": publisher_name,
                    "issue_count": issue_count,
                    "status": status,
                    "slug": slug,
                    "subscribed": series_id in mapped_ids,
                }
            )

        return jsonify(
            {"success": True, "series": series_list, "count": len(series_list)}
        )
    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(f"Metron unavailable during series search: {e}")
            return jsonify(
                {
                    "success": False,
                    "error": "Metron is currently unavailable. Please try again later.",
                }
            ), 503
        app_logger.error(f"Error searching Metron series: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


def _mapped_folder_refusal(path):
    """`(message, status)` if `path` may not become a series' mapped folder.

    A mapped folder is written into (cvinfo, series.json) and receives every
    downloaded issue of the series (`process_incoming_wanted_issues`), so it
    must lie inside an enabled library -- judged on the realpath, the nearest
    existing parent for a folder that does not exist yet -- whoever asks. A
    non-owner also needs a `'full'` grant on it. An existing mapping outside
    the libraries is not touched; it simply cannot be saved again.
    """
    from core.path_access import grant_refusal
    from helpers.library import is_valid_library_path

    # Rooted, never relative (a relative path would resolve against the
    # process's working directory). "/data/x" counts on Windows too.
    if not isinstance(path, str) or not (
            os.path.isabs(path) or path.startswith(("/", "\\"))):
        return "The folder must be an absolute path inside a library", 400
    if not is_valid_library_path(path):
        return "The folder must be inside a library", 400
    return grant_refusal(path)


def _destination_conflict(series, path, replace_metadata=False):
    """The 409 body when `path` belongs to a series other than `series` (#917).

    Two kinds of evidence, and only one can be answered:

    - `mapped_to_other`   another series row is mapped to the folder. Never
                          overridable: two rows would file into one folder.
                          Its mapping has to be removed first.
    - `foreign_metadata`  no row is mapped there, but its cvinfo/series.json
                          name another series. Removing a mapping leaves those
                          files behind, so a wrong match could otherwise never
                          be corrected. `can_replace` offers the question, and
                          `replace_metadata` is the user's answer to it.
                          `force` is not: that answers the #796 question.
    """
    from core.database import find_series_mapped_to_folder

    owner = find_series_mapped_to_folder(path, exclude_id=series.get("id"))
    if owner:
        other = owner.get("name") or f"series {owner['id']}"
        return {
            "success": False,
            "reason": "mapped_to_other",
            "error": (f"This folder is mapped to another series ({other}). "
                      "Remove that mapping first, or choose another folder."),
            "can_replace": False,
        }

    if replace_metadata:
        return None
    foreign = foreign_series_metadata(series, path)
    if not foreign:
        return None

    named = []
    if foreign["cv_id"]:
        named.append(f"ComicVine volume {foreign['cv_id']}")
    if foreign["metron_id"]:
        known = get_series_by_id(foreign["metron_id"]) or {}
        label = f"Metron series {foreign['metron_id']}"
        named.append(f"{label}, {known['name']}" if known.get("name") else label)
    files = " and ".join(foreign["files"])
    return {
        "success": False,
        "reason": "foreign_metadata",
        "error": f"This folder's {files} names another series ({'; '.join(named)})",
        "files": foreign["files"],
        "can_replace": True,
    }


@series_bp.route("/api/series/<int:series_id>/map", methods=["POST"])
def map_series(series_id):
    """Map a series to a local directory and save to database."""
    from core.database import save_publisher, save_series_mapping

    data = request.json
    if not data:
        return jsonify({"error": "No data provided"}), 400

    mapped_path = data.get("mapped_path")
    series_data = data.get("series")

    if not mapped_path or not series_data:
        return jsonify({"error": "Missing mapped_path or series data"}), 400
    if not isinstance(series_data, dict):
        return jsonify({"error": "series must be an object"}), 400
    # The URL names the series; a body without an id is that series.
    if series_data.get("id") is None:
        series_data = {**series_data, "id": series_id}

    # cvinfo and series.json are written into the folder and downloaded issues
    # are later moved into it, so it must be inside a library for everyone,
    # owners included (containment is not a permission question), and a
    # non-owner needs a full grant on it.
    refusal = _mapped_folder_refusal(mapped_path)
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]

    try:
        conflict = _destination_conflict(
            series_data, mapped_path, bool(data.get("replace_metadata")))
        if conflict:
            return jsonify(conflict), 409

        publisher = series_data.get("publisher")
        if publisher and isinstance(publisher, dict):
            save_publisher(publisher.get("id"), publisher.get("name"))

        success = save_series_mapping(series_data, mapped_path, protect_destination=True)

        if success:
            # Create cvinfo file with available metadata (mirrors subscribe flow).
            # series_data comes from the frontend, where publisher is a nested dict.
            publisher_name = series_data.get("publisher_name")
            if not publisher_name:
                pub = series_data.get("publisher")
                if isinstance(pub, dict):
                    publisher_name = pub.get("name")

            if os.path.isdir(mapped_path):
                cvinfo_path = os.path.join(mapped_path, "cvinfo")
                created = metron.create_cvinfo_file(
                    cvinfo_path,
                    cv_id=series_data.get("cv_id"),  # Pass None if cv_id is missing
                    series_id=series_data.get("id") or series_id,
                    publisher_name=publisher_name,
                    start_year=series_data.get("year_began"),
                )
                if not created:
                    app_logger.error(f"Failed to create cvinfo at {cvinfo_path}")

            from models.series_json import write_series_json
            from core.series_json_builder import with_description_fallback
            write_series_json(
                mapped_path,
                with_description_fallback(series_data, mapped_path),
                api=metron.get_flask_api(),
            )
            return jsonify({"success": True, "mapped_path": mapped_path})
        else:
            return jsonify({"error": "Failed to save mapping"}), 500

    except SeriesFolderInUse as e:
        return jsonify({"success": False, "error": str(e)}), 409
    except Exception as e:
        app_logger.error(f"Error mapping series {series_id}: {e}")
        return jsonify({"error": str(e)}), 500


@series_bp.route("/api/series/<int:series_id>/mapping", methods=["GET"])
def get_series_mapping_route(series_id):
    """Get the mapped path for a series."""
    from core.database import get_series_mapping

    mapped_path = get_series_mapping(series_id)
    return jsonify({"mapped_path": mapped_path})


@series_bp.route("/api/series/<int:series_id>/mapping", methods=["DELETE"])
def delete_series_mapping_route(series_id):
    """Remove the mapping for a series."""
    from core.database import remove_series_mapping

    success = remove_series_mapping(series_id)
    if success:
        return jsonify({"success": True})
    else:
        return jsonify({"error": "Failed to remove mapping"}), 500


@series_bp.route("/api/series/<int:series_id>/search-aliases", methods=["GET"])
def get_series_search_aliases(series_id):
    """
    Get search aliases for a series.

    Returns:
      - current: comma-separated aliases currently stored in scrape index
      - candidates: pre-populated candidate aliases from sitemap sub-series
    """
    series = get_series_by_id(series_id)
    if not series:
        return jsonify({"success": False, "error": "Series not found"}), 404

    series_name = series.get("name", "")
    if not series_name:
        return jsonify({"success": False, "error": "Series name not found"}), 404

    from models.getcomics import (
        get_series_aliases,
        get_sitemap_subseries_aliases,
    )

    # Get current aliases (reads scrape index, falls back to alias table)
    current = get_series_aliases(series_name)

    # Get pre-populated candidates from sitemap
    candidates = get_sitemap_subseries_aliases(series_name)

    return jsonify({
        "success": True,
        "series_name": series_name,
        "current_aliases": current,
        "candidate_aliases": candidates,
    })


@series_bp.route("/api/series/<int:series_id>/search-aliases", methods=["PUT", "POST"])
def update_series_search_aliases(series_id):
    """
    Update search aliases for a series.

    Stores the aliases in all matching scrape index entries for this series.
    """
    series = get_series_by_id(series_id)
    if not series:
        return jsonify({"success": False, "error": "Series not found"}), 404

    series_name = series.get("name", "")
    if not series_name:
        return jsonify({"success": False, "error": "Series name not found"}), 404

    data = request.get_json() or {}
    aliases = data.get("aliases", "")

    from models.getcomics import update_series_aliases

    updated = update_series_aliases(series_name, aliases)

    return jsonify({
        "success": True,
        "series_name": series_name,
        "entries_updated": updated,
    })


def _existing_home_conflict(series, path):
    """The 409 body when `series` already has a folder other than `path`.

    The folder is named only to a user who could map a series to it; anyone
    else learns that one exists, not where.
    """
    from core.path_access import grant_refusal
    from core.series_home import find_existing_series_home

    home = find_existing_series_home(series, path)
    if not home:
        return None

    existing = home["path"]
    visible = grant_refusal(existing) is None
    where = existing if visible else "a folder you do not have access to"
    if home["reason"] == "mapped":
        error = f"This series is already mapped to {where}"
    elif home["reason"] == "cv_mapped":
        other = home.get("series_name") or f"series {home.get('series_id')}"
        error = (f"The same ComicVine volume is already mapped to {where} "
                 f"(as {other})")
    else:
        error = f"This series already has a folder: {where}"

    app_logger.info(
        f"Subscribe for series {series.get('id')} to {path} stopped: "
        f"{home['reason']} -> {existing}"
    )
    return {
        "success": False,
        "conflict": True,
        "reason": home["reason"],
        "error": error,
        "existing_path": existing if visible else None,
        # Mapping this series onto a folder another series row owns would
        # leave two rows filing into one folder.
        "can_reuse": visible and home["reason"] == "cvinfo",
    }


@series_bp.route("/api/series/<int:series_id>/subscribe", methods=["POST"])
def subscribe_series(series_id):
    """Create folder, map series, and create cvinfo file."""
    from core.database import save_series_mapping

    data = request.get_json() or {}
    path = data.get("path", "").strip()

    if not path:
        return jsonify({"success": False, "error": "Path required"}), 400

    # Safety net: the path comes from a user-editable field (#subscribePath) and
    # is handed straight to os.makedirs. Sanitize each segment (never the '/'
    # separators) so filesystem-hostile characters can't reach disk. Mirrors the
    # client-side sanitizePathSegment() in templates/series.html.
    # A folder that already exists is taken as it is named: "Use existing
    # folder" (#796) sends back a path from disk, and rewriting it would make
    # the very second folder that answer is meant to avoid.
    from helpers import sanitize_path_segment

    if not os.path.isdir(path):
        leading_slash = path.startswith("/")
        segments = [sanitize_path_segment(seg) for seg in path.split("/")]
        segments = [seg for seg in segments if seg]
        path = ("/" if leading_slash else "") + "/".join(segments)

    if not path or path == "/":
        return jsonify({"success": False, "error": "Path required"}), 400

    # The folder is created, cvinfo/series.json are written into it and
    # downloads are filed into it: inside a library for everyone, plus a full
    # grant for a non-owner. Checked before the folder is created.
    refusal = _mapped_folder_refusal(path)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]

    try:
        series = get_series_by_id(series_id)
        if not series:
            return jsonify({"success": False, "error": "Series not found"}), 404

        # A series already in the library under another folder name must not
        # get a second, empty folder (#796). `force` is the user's answer to
        # the 409, not a default.
        if not data.get("force"):
            conflict = _existing_home_conflict(series, path)
            if conflict:
                return jsonify(conflict), 409

        conflict = _destination_conflict(
            series, path, bool(data.get("replace_metadata")))
        if conflict:
            return jsonify(conflict), 409

        os.makedirs(path, exist_ok=True)
        app_logger.info(f"Created folder for subscription: {path}")

        if not save_series_mapping(series, path, protect_destination=True):
            return jsonify({"success": False, "error": "Failed to save mapping"}), 500
        app_logger.info(f"Subscribed series {series_id} to {path}")

        # Background: pre-populate the GetComics scrape index for this series
        # so we're ready for searches without hitting GetComics live
        from models.getcomics import prepopulate_series_index
        series_name = series.get("name", "")
        if series_name:
            prepopulate_series_index(series_name)

        # Create cvinfo file with available metadata
        cv_id = series.get("cv_id")
        metron_id = series.get("id") or series_id
        cvinfo_path = os.path.join(path, "cvinfo")

        # Use metron.create_cvinfo_file to properly handle missing cv_id
        success = metron.create_cvinfo_file(
            cvinfo_path,
            cv_id=cv_id,  # Pass None if cv_id is missing
            series_id=metron_id,
            publisher_name=series.get("publisher_name"),
            start_year=series.get("year_began"),
        )

        if success:
            if not cv_id:
                app_logger.warning(
                    f"Created cvinfo without ComicVine ID for series {series_id} at {cvinfo_path}"
                )
            else:
                app_logger.info(f"Created cvinfo at {cvinfo_path} with CV ID {cv_id}")
        else:
            app_logger.error(f"Failed to create cvinfo at {cvinfo_path}")

        from models.series_json import write_series_json
        from core.series_json_builder import with_description_fallback
        write_series_json(
            path, with_description_fallback(series, path), api=metron.get_flask_api()
        )

        return jsonify({"success": True, "path": path})
    except SeriesFolderInUse as e:
        # Not the retryable #796 conflict: force never transfers ownership.
        return jsonify({"success": False, "error": str(e)}), 409
    except Exception as e:
        app_logger.error(f"Error subscribing series {series_id}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/series/<int:series_id>/subscription", methods=["POST"])
def toggle_series_subscription(series_id):
    """Toggle On the Stack subscription for a series."""
    from core.database import set_series_subscription

    try:
        data = request.get_json()
        enabled = data.get("enabled", True)
        set_series_subscription(series_id, enabled)
        return jsonify({"success": True})
    except Exception as e:
        app_logger.error(f"Error toggling subscription for series {series_id}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/series/<int:series_id>/monitored", methods=["POST"])
def toggle_series_monitored(series_id):
    """Toggle whether a series is monitored (searched for new/missing issues)."""
    from core.database import set_series_monitored

    try:
        data = request.get_json()
        enabled = data.get("enabled", True)
        set_series_monitored(series_id, enabled)
        return jsonify({"success": True})
    except Exception as e:
        app_logger.error(f"Error toggling monitored for series {series_id}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/series/bulk-monitored", methods=["POST"])
def bulk_toggle_series_monitored():
    """Set the monitored flag for many series at once (Pull List multi-select)."""
    from core.database import set_series_monitored_bulk

    try:
        data = request.get_json() or {}
        enabled = bool(data.get("enabled", True))
        series_ids = []
        for sid in data.get("series_ids", []):
            try:
                series_ids.append(int(sid))
            except (TypeError, ValueError):
                continue
        updated = set_series_monitored_bulk(series_ids, enabled)
        return jsonify({"success": True, "updated": updated})
    except Exception as e:
        app_logger.error(f"Error bulk-toggling monitored: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/series/<int:series_id>/check-collection", methods=["GET"])
def check_series_collection(series_id):
    """
    Check which issues exist in the mapped directory.

    Query params:
        refresh: If 'true', bypass cache and re-scan the directory
    """
    from core.database import (
        get_series_mapping,
        invalidate_collection_status_for_series,
        get_manual_status_for_series,
    )

    refresh = request.args.get("refresh", "false").lower() == "true"

    mapped_path = get_series_mapping(series_id)
    if not mapped_path:
        return jsonify({"error": "Series not mapped"}), 404

    if not os.path.isdir(mapped_path):
        return jsonify({"error": "Mapped directory not found"}), 404

    if refresh:
        invalidate_collection_status_for_series(series_id)
        app_logger.info(f"Refreshing collection status for series {series_id}")

    try:
        cached_series = get_series_by_id(series_id)
        cached_issues = get_issues_for_series(series_id)

        if cached_series and cached_issues:
            series_info = cached_series
            all_issues = cached_issues
        else:
            api = metron.get_flask_api()
            if not api:
                return jsonify(
                    {"error": "Metron API not configured and no cached data"}
                ), 500

            series_info = api.using(
                raise_api_errors=True, context=f"fetching series {series_id}"
            ).series(series_id)
            if series_info is None:
                return _metron_skipped_response()
            all_issues_result = metron.get_all_issues_for_series(api, series_id)
            all_issues = list(all_issues_result) if all_issues_result else []

        issue_status = match_issues_to_collection(
            mapped_path, all_issues, series_info, use_cache=not refresh
        )

        manual_status = get_manual_status_for_series(series_id)

        found_count = sum(1 for s in issue_status.values() if s.get("found"))
        manual_count = len(manual_status)
        manual_not_found = sum(
            1
            for num in manual_status.keys()
            if not issue_status.get(num, {}).get("found")
        )
        missing_count = len(all_issues) - found_count - manual_not_found

        return jsonify(
            {
                "success": True,
                "issue_status": issue_status,
                "manual_status": manual_status,
                "found_count": found_count,
                "manual_count": manual_count,
                "missing_count": missing_count,
                "total_count": len(all_issues),
            }
        )

    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(
                f"Metron unavailable while checking collection for series {series_id}: {e}"
            )
            return jsonify(
                {"error": "Metron is currently unavailable. Please try again later."}
            ), 503
        app_logger.error(f"Error checking collection for series {series_id}: {e}")
        return jsonify({"error": str(e)}), 500


@series_bp.route(
    "/api/series/<int:series_id>/issue/<issue_number>/delete-file", methods=["POST"]
)
def delete_issue_file(series_id, issue_number):
    """
    Delete an issue's file from the collection and put the issue back on the
    wanted list.

    The file goes to the trash (honouring the trash settings), any manual
    owned/skipped mark is cleared, and the series' collection-status and wanted
    caches are rebuilt — so the issue shows as Wanted on the series page and is
    picked up again by auto-download.

    Body:
        path: Path of the file to delete (absolute, or relative to the mapped
              folder). Must resolve inside this series' mapped folder.
    """
    from core.database import get_series_mapping, clear_manual_status
    from helpers.collection import rebuild_wanted_for_series
    from helpers.trash import move_to_trash

    data = request.get_json(silent=True) or {}
    file_path = (data.get("path") or "").strip()
    if not file_path:
        return jsonify({"error": "Missing file path"}), 400

    mapped_path = get_series_mapping(series_id)
    if not mapped_path:
        return jsonify({"error": "Series not mapped"}), 404

    target = (
        file_path
        if os.path.isabs(file_path)
        else os.path.join(mapped_path, file_path)
    )

    # Only files inside the series' own folder can be deleted through here —
    # the path comes from the browser, so it can't be trusted on its own.
    real_target = os.path.normcase(os.path.realpath(target))
    real_root = os.path.normcase(os.path.realpath(mapped_path))
    if real_target != real_root and not real_target.startswith(real_root + os.sep):
        app_logger.error(
            f"Refused to delete {target}: outside mapped folder for series {series_id}"
        )
        return jsonify({"error": "File is not inside the mapped series folder"}), 403

    if os.path.isdir(target):
        return jsonify({"error": "Path is a directory, not an issue file"}), 400

    if not os.path.exists(target):
        return jsonify({"error": "File does not exist"}), 404

    try:
        result = move_to_trash(target)
    except Exception as e:
        app_logger.error(f"Error deleting issue file {target}: {e}")
        return jsonify({"error": str(e)}), 500

    try:
        from app import update_index_on_delete

        update_index_on_delete(target)
    except Exception as e:
        app_logger.error(f"Failed to update file index for {target}: {e}")

    # A leftover "owned" mark would keep the issue off the wanted list.
    clear_manual_status(series_id, issue_number)

    wanted_count = rebuild_wanted_for_series(series_id)
    app_logger.info(
        f"Deleted file for series {series_id} issue {issue_number}: {target}"
    )

    return jsonify(
        {
            "success": True,
            "trashed": result.get("trashed", False),
            "wanted_count": wanted_count,
        }
    )


# =============================================================================
# Manual Status
# =============================================================================


@series_bp.route("/api/series/<int:series_id>/manual-status", methods=["GET"])
def get_series_manual_status(series_id):
    """Get all manually-marked issue statuses for a series."""
    from core.database import get_manual_status_for_series

    manual_status = get_manual_status_for_series(series_id)
    return jsonify({"success": True, "manual_status": manual_status})


@series_bp.route(
    "/api/series/<int:series_id>/issue/<issue_number>/manual-status", methods=["POST"]
)
def set_issue_manual_status(series_id, issue_number):
    """Set or update manual status for an issue."""
    from core.database import set_manual_status

    data = request.get_json() or {}
    status = data.get("status")
    notes = (data.get("notes") or "").strip() or None

    if status not in ("owned", "skipped"):
        return jsonify({"error": 'Invalid status. Must be "owned" or "skipped"'}), 400

    success = set_manual_status(series_id, issue_number, status, notes)
    if success:
        return jsonify({"success": True, "status": status, "notes": notes})
    else:
        return jsonify({"error": "Failed to set manual status"}), 500


@series_bp.route(
    "/api/series/<int:series_id>/issue/<issue_number>/manual-status", methods=["DELETE"]
)
def delete_issue_manual_status(series_id, issue_number):
    """Clear manual status for an issue."""
    from core.database import clear_manual_status

    success = clear_manual_status(series_id, issue_number)
    if success:
        return jsonify({"success": True})
    else:
        return jsonify({"error": "Failed to clear manual status"}), 500


@series_bp.route("/api/series/<int:series_id>/bulk-manual-status", methods=["POST"])
def set_bulk_manual_status(series_id):
    """Set manual status for multiple issues at once."""
    from core.database import bulk_set_manual_status

    data = request.get_json() or {}
    issue_numbers = data.get("issue_numbers", [])
    status = data.get("status")
    notes = data.get("notes", "").strip() or None

    if not issue_numbers:
        return jsonify({"error": "No issue numbers provided"}), 400

    if status not in ("owned", "skipped"):
        return jsonify({"error": 'Invalid status. Must be "owned" or "skipped"'}), 400

    count = bulk_set_manual_status(series_id, issue_numbers, status, notes)
    if count >= 0:
        return jsonify({"success": True, "count": count, "status": status})
    else:
        return jsonify({"error": "Failed to set bulk manual status"}), 500


@series_bp.route("/api/series/<int:series_id>/bulk-manual-status", methods=["DELETE"])
def delete_bulk_manual_status(series_id):
    """Clear manual status for multiple issues at once."""
    from core.database import bulk_clear_manual_status

    data = request.get_json() or {}
    issue_numbers = data.get("issue_numbers", [])

    if not issue_numbers:
        return jsonify({"error": "No issue numbers provided"}), 400

    count = bulk_clear_manual_status(series_id, issue_numbers)
    if count >= 0:
        return jsonify({"success": True, "count": count})
    else:
        return jsonify({"error": "Failed to clear bulk manual status"}), 500


# =============================================================================
# Sync
# =============================================================================


def _sync_comicvine_series(series_id):
    """Refresh a ComicVine-sourced series' issue list, then re-match the collection."""
    from core.database import clear_wanted_cache_for_series
    from helpers.comicvine_ids import cv_id_from_series_id
    from models import comicvine_source

    # Either source will do -- the local SQLite dump answers this without
    # spending any API budget, and falls through to the web API when the dump
    # doesn't know the volume.
    if not comicvine_source.is_available():
        return jsonify(
            {"error": "ComicVine not configured (no API key or local DB)"}
        ), 500

    try:
        series_mapping = get_series_by_id(series_id)
        mapped_path = series_mapping.get("mapped_path") if series_mapping else None

        cv_issues = comicvine_source.get_all_issues_for_volume(
            cv_id_from_series_id(series_id)
        )
        delete_issues_for_series(series_id)
        save_issues_bulk(cv_issues, series_id)
        update_series_sync_time(series_id, len(cv_issues))
        clear_wanted_cache_for_series(series_id)

        issue_status = {}
        found_count = 0
        missing_count = len(cv_issues)
        if mapped_path and series_mapping and os.path.exists(mapped_path):
            issue_status = match_issues_to_collection(
                mapped_path, cv_issues, series_mapping
            )
            found_count = sum(1 for s in issue_status.values() if s.get("found"))
            missing_count = len(cv_issues) - found_count

        return jsonify({
            "success": True,
            "series_id": series_id,
            "issue_count": len(cv_issues),
            "issue_status": issue_status,
            "found_count": found_count,
            "missing_count": missing_count,
            "synced_at": datetime.now().isoformat(),
        })
    except Exception as e:
        app_logger.error(f"Error syncing ComicVine series {series_id}: {e}")
        return jsonify({"error": str(e)}), 500


@series_bp.route("/api/sync/series/<int:series_id>", methods=["POST"])
def sync_series(series_id):
    """Force sync a specific series (Metron, or ComicVine for cv-sourced ids)."""
    from core.database import clear_wanted_cache_for_series, update_series_desc
    from helpers.comicvine_ids import is_comicvine_series_id

    if is_comicvine_series_id(series_id):
        return _sync_comicvine_series(series_id)

    api = metron.get_flask_api()
    if not api:
        return jsonify(
            {"error": "Metron credentials not configured or API unavailable"}
        ), 500

    try:
        series_mapping = get_series_by_id(series_id)
        mapped_path = series_mapping.get("mapped_path") if series_mapping else None

        # An explicit sync must reach Metron, not mokkari's response cache,
        # which serves stale bodies until the process restarts.
        metron.purge_series_cache(series_id, api=api)

        series_info = api.using(
            raise_api_errors=True, context=f"syncing series {series_id}"
        ).series(series_id)
        if series_info is None and metron.paused_reason():
            return _metron_skipped_response()
        if not series_info:
            return jsonify({"error": "Series not found"}), 404

        # Take the API's description whenever it differs — a Summary edited on
        # Metron has to land here, not only fill a blank one.
        api_desc = getattr(series_info, "desc", None) or (
            series_info.get("desc") if isinstance(series_info, dict) else None
        )
        db_desc = series_mapping.get("desc") if series_mapping else None
        if api_desc and api_desc != db_desc:
            update_series_desc(series_id, api_desc)
            app_logger.info(f"Updated description for series {series_id}")

        all_issues_result = metron.get_all_issues_for_series(api, series_id)
        all_issues = list(all_issues_result) if all_issues_result else []

        delete_issues_for_series(series_id)
        save_issues_bulk(all_issues, series_id)
        update_series_sync_time(series_id, len(all_issues))

        clear_wanted_cache_for_series(series_id)

        issue_status = {}
        found_count = 0
        missing_count = len(all_issues)

        if mapped_path and os.path.exists(mapped_path):
            issue_status = match_issues_to_collection(
                mapped_path, all_issues, series_info
            )
            found_count = sum(1 for s in issue_status.values() if s.get("found"))
            missing_count = len(all_issues) - found_count

        return jsonify(
            {
                "success": True,
                "series_id": series_id,
                "issue_count": len(all_issues),
                "issue_status": issue_status,
                "found_count": found_count,
                "missing_count": missing_count,
                "synced_at": datetime.now().isoformat(),
            }
        )

    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(
                f"Metron unavailable while syncing series {series_id}: {e}"
            )
            return jsonify(
                {"error": "Metron is currently unavailable. Please try again later."}
            ), 503
        app_logger.error(f"Error syncing series {series_id}: {e}")
        return jsonify({"error": str(e)}), 500


@series_bp.route("/api/sync/all", methods=["POST"])
def sync_all_series():
    """Sync all mapped series that need updating"""
    api = metron.get_flask_api()
    if not api:
        return jsonify(
            {"error": "Metron credentials not configured or API unavailable"}
        ), 500

    try:
        hours = request.json.get("hours", 24) if request.is_json else 24
        series_to_sync = get_series_needing_sync(hours)

        results = []
        for series in series_to_sync:
            series_id = series["id"]
            try:
                series_info = api.using(
                    context=f"syncing series {series_id}"
                ).series(series_id)
                if not series_info:
                    results.append(
                        {"series_id": series_id, "success": False, "error": "Not found"}
                    )
                    continue

                all_issues_result = metron.get_all_issues_for_series(api, series_id)
                all_issues = list(all_issues_result) if all_issues_result else []

                delete_issues_for_series(series_id)
                save_issues_bulk(all_issues, series_id)
                update_series_sync_time(series_id, len(all_issues))

                results.append(
                    {
                        "series_id": series_id,
                        "success": True,
                        "issue_count": len(all_issues),
                    }
                )

            except Exception as e:
                error_msg = (
                    "Metron is currently unavailable"
                    if metron.is_connection_error(e)
                    else str(e)
                )
                log = (
                    app_logger.warning
                    if metron.is_connection_error(e)
                    else app_logger.error
                )
                log(f"Error syncing series {series_id}: {e}")
                results.append(
                    {"series_id": series_id, "success": False, "error": error_msg}
                )

        return jsonify(
            {
                "success": True,
                "synced": len([r for r in results if r["success"]]),
                "failed": len([r for r in results if not r["success"]]),
                "results": results,
            }
        )

    except Exception as e:
        app_logger.error(f"Error in sync_all_series: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Wanted API
# =============================================================================


@series_bp.route("/api/wanted", methods=["GET"])
def get_wanted_issues_api():
    """Get all wanted issues across all tracked series"""
    try:
        wanted = get_wanted_issues()
        return jsonify({"success": True, "issues": wanted, "count": len(wanted)})
    except Exception as e:
        app_logger.error(f"Error getting wanted issues: {e}")
        return jsonify({"error": str(e)}), 500


@series_bp.route("/api/scan-downloads", methods=["POST"])
def api_scan_downloads():
    """Scan TARGET folder for wanted issues."""
    from app import process_incoming_wanted_issues

    # Say so rather than appear to succeed while doing nothing: the pass is
    # single-flight, so a click landing on top of the automatic sweep would
    # otherwise return "scan complete" for work it never did. The run in
    # flight picks up this request (see core.app_state.single_flight_target_sweep).
    if app_state.target_sweep_running():
        return jsonify({
            "success": False,
            "error": "A download scan is already running; it will pick up this request.",
        }), 409

    try:
        process_incoming_wanted_issues()
        return jsonify({"success": True, "message": "Download directory scan complete"})
    except Exception as e:
        app_logger.error(f"Failed to scan downloads: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/refresh-wanted", methods=["POST"])
def api_refresh_wanted():
    """Trigger wanted issues cache refresh in background."""
    from app import refresh_wanted_cache_background

    try:
        if app_state.wanted_refresh_in_progress:
            return jsonify({"success": True, "message": "Refresh already in progress"})

        threading.Thread(target=refresh_wanted_cache_background, daemon=True).start()
        return jsonify({"success": True, "message": "Wanted issues refresh started"})
    except Exception as e:
        app_logger.error(f"Failed to start wanted refresh: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/wanted-status", methods=["GET"])
def api_wanted_status():
    """Get wanted issues cache refresh status."""
    from core.database import get_wanted_cache_age, get_cached_wanted_issues

    try:
        cache_age = get_wanted_cache_age()
        cached = get_cached_wanted_issues()
        count = len(cached) if cached else 0

        return jsonify(
            {
                "refreshing": app_state.wanted_refresh_in_progress,
                "cache_age": cache_age,
                "count": count,
            }
        )
    except Exception as e:
        app_logger.error(f"Failed to get wanted status: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Libraries API
# =============================================================================


@series_bp.route("/api/libraries", methods=["GET"])
def api_get_libraries():
    """Get the configured libraries the current user may access."""
    from core.database import get_libraries
    from core.auth import accessible_library_ids, current_user, is_login_required

    try:
        include_disabled = request.args.get("all", "").lower() == "true"
        libraries = get_libraries(enabled_only=not include_disabled)
        # Non-owners only see libraries they've been granted (no-op in
        # implicit-owner mode / for owners).
        if is_login_required():
            allowed = accessible_library_ids(current_user())
            libraries = [lib for lib in libraries if lib["id"] in allowed]
        return jsonify({"success": True, "libraries": libraries})
    except Exception as e:
        app_logger.error(f"Error getting libraries: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/libraries", methods=["POST"])
def api_add_library():
    """Add a new library."""
    from core.database import add_library
    from app import scan_filesystem_for_sync
    from core.database import sync_file_index_incremental, invalidate_browse_cache

    data = request.get_json() or {}
    name = data.get("name", "").strip()
    path = data.get("path", "").strip()

    if not name:
        return jsonify({"success": False, "error": "Library name is required"}), 400
    if not path:
        return jsonify({"success": False, "error": "Library path is required"}), 400

    if not os.path.exists(path):
        return jsonify({"success": False, "error": f"Path does not exist: {path}"}), 400
    if not os.path.isdir(path):
        return jsonify(
            {"success": False, "error": f"Path is not a directory: {path}"}
        ), 400

    try:
        library_id = add_library(name, path)
        if library_id:
            # Registered so a page can follow the rebuild through
            # /api/operation/<op_id> (the Guided Setup shows its progress).
            op_id = app_state.register_operation(
                "index", f"Indexing library: {name}"
            )

            def rebuild_index_for_new_library():
                # The scan reports no progress of its own, and a big library
                # outlasts STALE_TIMEOUT; keep the op from reading "stalled".
                with app_state.operation_keepalive(op_id):
                    try:
                        app_logger.info(
                            f"Rebuilding file index after adding library: {name}"
                        )
                        app_state.update_operation(op_id, detail="Scanning folders...")
                        walked_roots = []
                        filesystem_entries = scan_filesystem_for_sync(
                            walked_roots=walked_roots
                        )
                        app_state.update_operation(
                            op_id,
                            detail=f"Updating the index ({len(filesystem_entries)} entries)...",
                        )
                        sync_file_index_incremental(
                            filesystem_entries, walked_roots=walked_roots
                        )
                        app_logger.info(
                            f"File index rebuilt successfully for new library: {name}"
                        )
                        app_state.complete_operation(op_id)
                    except Exception as e:
                        app_logger.error(f"Error rebuilding index for new library: {e}")
                        app_state.complete_operation(op_id, error=True)

            thread = threading.Thread(target=rebuild_index_for_new_library, daemon=True)
            thread.start()

            return jsonify(
                {
                    "success": True,
                    "id": library_id,
                    "op_id": op_id,
                    "message": f"Library '{name}' added successfully. File index is being rebuilt.",
                }
            )
        else:
            return jsonify(
                {
                    "success": False,
                    "error": "Failed to add library (path may already exist)",
                }
            ), 400
    except Exception as e:
        app_logger.error(f"Error adding library: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/libraries/<int:library_id>", methods=["PUT", "PATCH"])
def api_update_library(library_id):
    """Update an existing library."""
    from core.database import update_library, get_library_by_id

    existing = get_library_by_id(library_id)
    if not existing:
        return jsonify({"success": False, "error": "Library not found"}), 404

    data = request.get_json() or {}
    name = data.get("name")
    path = data.get("path")
    enabled = data.get("enabled")

    if path:
        path = path.strip()
        if not os.path.exists(path):
            return jsonify(
                {"success": False, "error": f"Path does not exist: {path}"}
            ), 400
        if not os.path.isdir(path):
            return jsonify(
                {"success": False, "error": f"Path is not a directory: {path}"}
            ), 400

    try:
        if update_library(library_id, name=name, path=path, enabled=enabled):
            return jsonify({"success": True, "message": "Library updated successfully"})
        else:
            return jsonify({"success": False, "error": "Failed to update library"}), 400
    except Exception as e:
        app_logger.error(f"Error updating library: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/libraries/<int:library_id>", methods=["DELETE"])
def api_delete_library(library_id):
    """Delete a library."""
    from core.database import delete_library, get_library_by_id

    existing = get_library_by_id(library_id)
    if not existing:
        return jsonify({"success": False, "error": "Library not found"}), 404

    try:
        if delete_library(library_id):
            return jsonify({"success": True, "message": "Library deleted successfully"})
        else:
            return jsonify({"success": False, "error": "Failed to delete library"}), 400
    except Exception as e:
        app_logger.error(f"Error deleting library: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# Publishers API
# =============================================================================


@series_bp.route("/api/publishers", methods=["GET"])
def api_get_publishers():
    """Get all publishers from the database."""
    from core.database import get_all_publishers

    try:
        publishers = get_all_publishers()
        return jsonify({"success": True, "publishers": publishers})
    except Exception as e:
        app_logger.error(f"Error getting publishers: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers", methods=["POST"])
def api_add_publisher():
    """Add a new publisher."""
    from core.database import save_publisher, get_db_connection

    data = request.get_json() or {}
    publisher_id = data.get("id")
    name = data.get("name")
    path = data.get("path")
    logo = data.get("logo")

    if not name:
        return jsonify({"success": False, "error": "Name is required"}), 400

    if publisher_id is None:
        conn = get_db_connection()
        if conn:
            c = conn.cursor()
            c.execute("SELECT MIN(id) FROM publishers")
            min_id = c.fetchone()[0]
            publisher_id = (min_id - 1) if min_id and min_id < 0 else -1
            conn.close()

    try:
        success = save_publisher(publisher_id, name, path, logo)
        if success:
            return jsonify({"success": True, "id": publisher_id})
        else:
            return jsonify({"success": False, "error": "Failed to save publisher"}), 500
    except Exception as e:
        app_logger.error(f"Error adding publisher: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers/<signed:publisher_id>", methods=["DELETE"])
def api_delete_publisher(publisher_id):
    """Delete a publisher."""
    from core.database import delete_publisher

    try:
        success = delete_publisher(publisher_id)
        if success:
            return jsonify({"success": True})
        else:
            return jsonify({"success": False, "error": "Publisher not found"}), 404
    except Exception as e:
        app_logger.error(f"Error deleting publisher: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers/<signed:publisher_id>", methods=["PUT", "PATCH"])
def api_update_publisher(publisher_id):
    """Update a publisher."""
    from core.database import db_conn

    data = request.get_json() or {}
    name = data.get("name")
    path = data.get("path")
    logo = data.get("logo")

    try:
        with db_conn() as conn:
            if not conn:
                return jsonify(
                    {"success": False, "error": "Database connection failed"}
                ), 500

            c = conn.cursor()

            ALLOWED_COLUMNS = {"name", "path", "logo", "brand_keywords"}
            updates = []
            params = []

            if name is not None:
                updates.append("name")
                params.append(name)
            if path is not None:
                updates.append("path")
                params.append(path if path else None)
            if logo is not None:
                updates.append("logo")
                params.append(logo if logo else None)
            if "brand_keywords" in data:
                updates.append("brand_keywords")
                params.append(data["brand_keywords"] if data["brand_keywords"] else None)

            if not updates:
                return jsonify({"success": False, "error": "No fields to update"}), 400

            if not all(col in ALLOWED_COLUMNS for col in updates):
                return jsonify({"success": False, "error": "Invalid field"}), 400

            set_clause = ", ".join(col + " = ?" for col in updates)
            params.append(publisher_id)
            c.execute("UPDATE publishers SET " + set_clause + " WHERE id = ?", params)  # nosec B608 - columns validated against ALLOWED_COLUMNS
            conn.commit()

            if c.rowcount > 0:
                app_logger.info(f"Updated publisher ID: {publisher_id}")
                return jsonify({"success": True})
            else:
                return jsonify({"success": False, "error": "Publisher not found"}), 404

    except Exception as e:
        app_logger.error(f"Error updating publisher: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers/search", methods=["GET"])
def api_search_publishers():
    """Search Metron API for publishers."""
    from core.database import get_all_publishers

    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"success": False, "error": "Search query required"}), 400

    try:
        api = metron.get_flask_api()
        if not api:
            return jsonify(
                {
                    "success": False,
                    "error": "Metron credentials not configured or API unavailable",
                }
            ), 400

        results = api.using(
            raise_api_errors=True, context=f"searching publishers '{query}'"
        ).publishers_list({"name": query})
        if results is None:
            return _metron_skipped_response()

        existing_publishers = get_all_publishers()
        existing_ids = {p["id"] for p in existing_publishers}

        publishers = []
        for pub in results:
            pub_id = pub.id if hasattr(pub, "id") else pub.get("id")
            pub_name = pub.name if hasattr(pub, "name") else pub.get("name")
            pub_image = str(pub.image) if hasattr(pub, "image") and pub.image else None

            publishers.append(
                {
                    "id": pub_id,
                    "name": pub_name,
                    "image": pub_image,
                    "exists": pub_id in existing_ids,
                }
            )

        return jsonify({"success": True, "publishers": publishers})
    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(f"Metron unavailable during publisher search: {e}")
            return jsonify(
                {
                    "success": False,
                    "error": "Metron is currently unavailable. Please try again later.",
                }
            ), 503
        app_logger.error(f"Error searching Metron publishers: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers/sync", methods=["POST"])
def api_sync_publishers():
    """Fetch all publishers from Metron and store them in the database."""
    from core.database import save_publisher

    try:
        api = metron.get_flask_api()
        if not api:
            return jsonify(
                {
                    "success": False,
                    "error": "Metron credentials not configured or API unavailable",
                }
            ), 400

        # Empty filters page through every publisher on Metron; each page is
        # paced by the session's limiter, not by this one call.
        results = api.using(
            raise_api_errors=True, context="syncing all publishers"
        ).publishers_list({})
        if results is None:
            return _metron_skipped_response()

        count = 0
        for pub in results:
            pub_id = pub.id if hasattr(pub, "id") else pub.get("id")
            pub_name = pub.name if hasattr(pub, "name") else pub.get("name")
            if pub_id is None or not pub_name:
                continue
            if save_publisher(pub_id, pub_name):
                count += 1

        return jsonify({"success": True, "count": count})
    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(f"Metron unavailable during publisher sync: {e}")
            return jsonify(
                {
                    "success": False,
                    "error": "Metron is currently unavailable. Please try again later.",
                }
            ), 503
        app_logger.error(f"Error syncing Metron publishers: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@series_bp.route("/api/publishers/<signed:publisher_id>/logo", methods=["POST"])
def api_download_publisher_logo(publisher_id):
    """Download and save a publisher logo from URL."""
    from core.database import update_publisher_logo
    import urllib.request
    import urllib.error

    data = request.get_json() or {}
    logo_url = data.get("url")

    if not logo_url:
        return jsonify({"success": False, "error": "Logo URL required"}), 400

    from urllib.parse import urlparse

    parsed = urlparse(logo_url)
    if parsed.scheme not in ("http", "https"):
        return jsonify(
            {"success": False, "error": "Only HTTP/HTTPS URLs are allowed"}
        ), 400

    try:
        cache_dir = current_app.config.get("CACHE_DIR", "/cache")
        logos_dir = os.path.join(cache_dir, "publisher_logos")
        os.makedirs(logos_dir, exist_ok=True)

        ext = os.path.splitext(logo_url.split("?")[0])[1] or ".png"
        logo_filename = f"{publisher_id}{ext}"
        logo_path = os.path.join(logos_dir, logo_filename)

        req = urllib.request.Request(logo_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as response:  # nosec B310 - scheme validated above
            with open(logo_path, "wb") as f:
                f.write(response.read())

        relative_path = f"publisher_logos/{logo_filename}"
        success = update_publisher_logo(publisher_id, relative_path)

        if success:
            return jsonify({"success": True, "logo_path": relative_path})
        else:
            return jsonify(
                {"success": False, "error": "Failed to update database"}
            ), 500

    except urllib.error.URLError as e:
        app_logger.error(f"Error downloading logo: {e}")
        return jsonify({"success": False, "error": f"Download failed: {e}"}), 500
    except Exception as e:
        app_logger.error(f"Error saving publisher logo: {e}")
        return jsonify({"success": False, "error": str(e)}), 500
