"""Background runs of a Library Health selection.

The page's selection bar can Re-check, Refresh or Delete many rows at once.
Each of those reads, rewrites or moves a file, so a selection far outlasts a
request: the route starts one of these runs on a thread and the page only
*follows* it (``status``). Nothing depends on the page staying open, or on it
not being reloaded -- a reloaded page asks ``status`` and picks the run up
again, and the report of the last run is kept until the user dismisses it.

One run at a time (``claim``). The state is in memory, like the operations
registry and ``series_json_check.last_bulk_result``: the single gunicorn worker
is what makes that sound. It is a report, not a ledger -- the rows still listed
are the ledger.

Dismiss, Restore and Remove are not here: they are database-only and finish
inside the request (``core.problem_files.apply_bulk``).
"""

import threading
import time

from core.app_logging import app_logger

ACTION_RETRY = "retry"
ACTION_REFRESH_SERIES_JSON = "refresh-sj"
ACTION_DELETE = "delete"
ACTION_REBUILD = "rebuild"
ACTION_SALVAGE = "salvage"
BACKGROUND_ACTIONS = (ACTION_RETRY, ACTION_REFRESH_SERIES_JSON, ACTION_DELETE,
                      ACTION_REBUILD, ACTION_SALVAGE)

# What a step reports for one row.
OK = "ok"                # fixed / corrected / deleted
UNCHANGED = "unchanged"  # ran, and the row is still a problem
FAILED = "failed"        # could not run at all

_LABELS = {
    ACTION_RETRY: "re-check",
    ACTION_REFRESH_SERIES_JSON: "series.json refresh",
    ACTION_DELETE: "delete",
    ACTION_REBUILD: "rebuild",
    ACTION_SALVAGE: "salvage rebuild",
}

_lock = threading.Lock()
_state = {"running": None, "last": None, "stop": False}


def claim(action, total):
    """Take the one run slot. False when a run is already going."""
    with _lock:
        if _state["running"] is not None:
            return False
        _state["running"] = {
            "action": action, "total": total, "current": 0,
            "op_id": None, "started_at": time.time(),
        }
        _state["stop"] = False
        return True


def set_op(op_id):
    with _lock:
        if _state["running"] is not None:
            _state["running"]["op_id"] = op_id


def release():
    """Give the slot back. Safe to call twice; ``run`` already does."""
    with _lock:
        _state["running"] = None
        _state["stop"] = False


def request_stop():
    """Ask the run to end after the row it is on. False when none is running."""
    with _lock:
        if _state["running"] is None:
            return False
        _state["stop"] = True
        return True


def _stop_requested():
    with _lock:
        return _state["stop"]


def status():
    """``{"running": {...} | None, "result": {...} | None}`` for the page."""
    with _lock:
        running = dict(_state["running"]) if _state["running"] else None
        if running is not None:
            running["stopping"] = _state["stop"]
        last = dict(_state["last"]) if _state["last"] else None
    return {"running": running, "result": last}


def acknowledge():
    """Forget the last run's report (the user dismissed it)."""
    with _lock:
        _state["last"] = None


def retry_step(path, source):
    """Re-run the operation behind one row; the row's own state is the answer."""
    from core.problem_files import get_problem, retry_problem

    if get_problem(path, source) is None:
        return FAILED, "No longer listed"
    ok, message = retry_problem(path, source)
    if ok and get_problem(path, source) is None:
        return OK, None
    return UNCHANGED, message or "Still failing"


def series_json_step(provider="auto"):
    """A step that rewrites one listed series.json and re-checks it."""
    def step(path, source):
        from core.problem_files import SOURCE_SERIES_JSON, get_problem
        from core.series_json_check import refresh_one

        if source != SOURCE_SERIES_JSON or get_problem(path, source) is None:
            return FAILED, "No longer listed"
        reason = refresh_one(path, provider=provider)
        return (UNCHANGED, reason) if reason else (OK, None)

    return step


def run(action, pairs, step, op_id=None):
    """Apply ``step(path, source)`` to every pair. Never raises.

    ``step`` returns ``(OK | UNCHANGED | FAILED, reason)``. One row failing,
    or raising, never ends the run. Returns the report, which is also kept for
    :func:`status`: ``{action, total, done, ok, unchanged: [...], failed:
    [...], stopped, started_at, finished_at}``, the two lists holding
    ``{path, source, reason}``.
    """
    from core.app_state import update_operation

    result = {
        "action": action, "total": len(pairs), "done": 0, "ok": 0,
        "unchanged": [], "failed": [], "stopped": False,
        "started_at": time.time(), "finished_at": None,
    }
    try:
        if op_id:
            update_operation(op_id, current=0, total=len(pairs), detail="Starting")
        for i, (path, source) in enumerate(pairs, start=1):
            if _stop_requested():
                result["stopped"] = True
                break
            try:
                outcome, reason = step(path, source)
            except Exception as e:
                outcome, reason = FAILED, f"Unexpected error: {e}"
                app_logger.error(f"Library Health {_LABELS.get(action, action)} "
                                 f"failed for {path}: {e}")
            if outcome == OK:
                result["ok"] += 1
            else:
                bucket = "unchanged" if outcome == UNCHANGED else "failed"
                result[bucket].append({"path": path, "source": source, "reason": reason or ""})
                app_logger.debug(f"Library Health {_LABELS.get(action, action)}: "
                                 f"{path} ({source}): {outcome}: {reason}")
            result["done"] = i
            with _lock:
                if _state["running"] is not None:
                    _state["running"]["current"] = i
            if op_id:
                update_operation(op_id, current=i, detail=f"{i} of {len(pairs)}")
    except Exception as e:  # the bookkeeping itself; steps are caught above
        app_logger.error(f"Library Health {_LABELS.get(action, action)} run crashed: {e}")
        result["error"] = str(e)
    finally:
        result["finished_at"] = time.time()
        with _lock:
            _state["last"] = result
            _state["running"] = None
            _state["stop"] = False

    problems = result["unchanged"] + result["failed"]
    shown = "; ".join(f"{p['path']} ({p['reason']})" for p in problems[:20])
    more = f" (+{len(problems) - 20} more)" if len(problems) > 20 else ""
    app_logger.info(
        f"Library Health {_LABELS.get(action, action)} of a selection: "
        f"{result['ok']} of {result['total']} done, {len(result['unchanged'])} unchanged, "
        f"{len(result['failed'])} failed"
        + (", stopped early" if result["stopped"] else "")
        + (f": {shown}{more}" if problems else "")
    )
    return result
