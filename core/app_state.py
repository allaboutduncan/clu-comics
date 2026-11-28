import time
import uuid
import threading
from contextlib import contextmanager
from apscheduler.schedulers.background import BackgroundScheduler

# ── Unified Scheduler ──
scheduler = BackgroundScheduler(daemon=True)

# ── Wanted Issues Refresh ──
wanted_refresh_in_progress = False
wanted_refresh_lock = threading.Lock()
wanted_last_refresh_time = 0  # timestamp of last completed refresh

# ── Data Directory Stats Cache ──
data_dir_stats_cache = {}
data_dir_stats_last_update = 0
DATA_DIR_STATS_CACHE_DURATION = 300  # 5 minutes

# ── GetComics Sweeps In Flight ──
#
# Scope key -> started_at. A full sweep is "all"; a run scoped to one series is
# "series:<id>".
#
# app.scheduled_getcomics_download de-duplicates through `queued_download_urls`
# and `downloaded_ranges`, both **locals**, so they die with the call: a second
# concurrent sweep starts with both empty and re-queues everything the first is
# still working through. One reported run took 9,408s (2h37m) -- long enough for
# the nightly cron to fire on top of it -- and /api/run-getcomics-now had no
# in-progress check at all, so a click could start a third.
#
# This lives here rather than in app.py because the routes need to answer "is
# one already running?" without importing app.
_getcomics_sweeps = {}
_getcomics_sweeps_lock = threading.Lock()


def getcomics_sweep_scope(only_series_id=None):
    """The claim key for a run. A scoped run gets its own; a full sweep is "all"."""
    return "all" if only_series_id is None else f"series:{only_series_id}"


def claim_getcomics_sweep(scope):
    """Take *scope* for this run, or return False if it is already held.

    Non-blocking: whoever is second stands down rather than queueing, the same
    shape core.problem_replacements and core.comicvine_db_update use.
    """
    with _getcomics_sweeps_lock:
        if scope in _getcomics_sweeps:
            return False
        _getcomics_sweeps[scope] = time.time()
        return True


def release_getcomics_sweep(scope):
    with _getcomics_sweeps_lock:
        _getcomics_sweeps.pop(scope, None)


def getcomics_sweep_running(only_series_id=None):
    """True when a sweep of this scope is already in flight.

    For routes that would rather tell the user than start a run the sweep will
    immediately stand down from.
    """
    with _getcomics_sweeps_lock:
        return getcomics_sweep_scope(only_series_id) in _getcomics_sweeps


def getcomics_sweep_age(scope):
    """Seconds since *scope* was claimed, or None if it is not held."""
    with _getcomics_sweeps_lock:
        started = _getcomics_sweeps.get(scope)
    return None if started is None else time.time() - started


# ── TARGET Wanted-Scan In Flight ──
#
# app.process_incoming_wanted_issues has three callers and no schedule:
# api.py runs it on a bare daemon thread per completed download
# (check_wanted_after_watch_empty), core/wanted_sweep_trigger.py runs it from
# one waiter thread for the Usenet and DC++ pollers (#863), and routes/series.py
# runs it inline on the
# request thread for /api/scan-downloads. Nothing serialised them, so a batch of
# finishing downloads produced a pass each -- one reported log has ~9 running at
# once, every line duplicated two and three times, and an ENOENT storm as the
# losers tried to move files a winner had already moved.
#
# Unlike the GetComics sweep this COALESCES instead of simply dropping. Nothing
# re-triggers this pass on a timer, so a caller that just stands down can strand
# a file in TARGET until the *next* download finishes. A refused claim therefore
# asks the holder for one more pass.
#
# In memory and per-process, like the queue it guards: monitor.py never calls
# this pass, and every caller lives in the gunicorn process.
MAX_TARGET_SWEEP_PASSES = 3

_target_sweep = {"started_at": None, "rerun": False}
_target_sweep_lock = threading.Lock()


def claim_target_sweep():
    """Take the wanted-scan for this run, or return False if it is held.

    A refusal also records that another pass is wanted, so the holder repeats
    the work rather than the caller losing it.
    """
    with _target_sweep_lock:
        if _target_sweep["started_at"] is not None:
            _target_sweep["rerun"] = True
            return False
        _target_sweep["started_at"] = time.time()
        _target_sweep["rerun"] = False
        return True


def finish_target_sweep_pass(may_continue=True):
    """End one pass: keep the claim for another pass, or give it up.

    Returns True when a re-run was requested and *may_continue* allows one; the
    request is consumed and the caller still holds the claim. Otherwise the
    claim is released and False is returned.

    Deciding "nothing more is owed" and releasing the claim MUST be one step
    under the lock. They used to be two (consume the flag, then release in a
    ``finally``), and a request landing between them saw the claim still held,
    set the flag and returned -- and the release then cleared that flag
    unread, stranding the download that asked until some later one finished.
    """
    with _target_sweep_lock:
        if may_continue and _target_sweep["rerun"]:
            _target_sweep["rerun"] = False
            return True
        _target_sweep["started_at"] = None
        _target_sweep["rerun"] = False
        return False


def release_target_sweep():
    """Release the claim. Returns True when a rerun was requested meanwhile."""
    with _target_sweep_lock:
        wanted = _target_sweep["rerun"]
        _target_sweep["started_at"] = None
        _target_sweep["rerun"] = False
        return wanted


def target_sweep_running():
    """True when a wanted-scan is already in flight.

    For routes that would rather say so than start a pass that will stand down.
    """
    with _target_sweep_lock:
        return _target_sweep["started_at"] is not None


def target_sweep_age():
    """Seconds since the wanted-scan was claimed, or None if it is not held."""
    with _target_sweep_lock:
        started = _target_sweep["started_at"]
    return None if started is None else time.time() - started


def single_flight_target_sweep(func):
    """Serialise *func*, running one more pass if any request arrived meanwhile.

    Requests during a pass coalesce into a single further pass, up to
    MAX_TARGET_SWEEP_PASSES in all. A pass that raises still honours a pending
    re-run; the exception propagates only if the final pass raised (earlier
    failures are logged).

    A decorator rather than a wrapper function because api.py imports the name
    ``process_incoming_wanted_issues`` and must not be edited, so the claiming
    callable has to *be* that name. It also leaves the wrapped body untouched,
    which keeps the five AST tests that assert against it working.
    """
    import functools

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        from core.app_logging import app_logger

        if not claim_target_sweep():
            app_logger.debug(
                "Wanted scan already running; coalescing into the run in flight"
            )
            return None
        # The lock is only taken between passes, never while the body runs, so
        # a request arriving mid-pass is recorded at once and returns.
        held = True
        try:
            passes = 0
            while True:
                passes += 1
                result, error = None, None
                try:
                    result = func(*args, **kwargs)
                except Exception as e:
                    # A failed pass must not swallow a re-run someone asked
                    # for meanwhile: their download still needs filing.
                    error = e
                if not finish_target_sweep_pass(passes < MAX_TARGET_SWEEP_PASSES):
                    held = False
                    break
                if error is not None:
                    app_logger.error(
                        f"Wanted scan pass {passes} failed: {error}; "
                        "running the re-run requested meanwhile",
                        exc_info=error,
                    )
                app_logger.debug(
                    f"Wanted scan: coalesced re-run (pass {passes + 1})"
                )
        finally:
            # Anything that escaped the loop (KeyboardInterrupt, SystemExit, an
            # error in the bookkeeping itself) must not leave the claim held,
            # or every later sweep would stand down for the life of the process.
            if held:
                release_target_sweep()
        if error is not None:
            raise error
        return result

    return wrapper


# A download the wanted pass declined to file because its name is already taken
# in the series folder (#731). It stays in TARGET and is matched again on every
# pass while the issue stays wanted -- and a pass runs per completed download --
# so the refusal is announced once per file and is DEBUG after that. Keyed on
# (path, mtime, size): a re-download landing at the same path is a new file and
# is announced again. In memory on purpose; a restart costs one repeated line.
_filing_refusals = set()
_filing_refusals_lock = threading.Lock()
MAX_FILING_REFUSALS = 2000


def first_filing_refusal(path, fingerprint=None):
    """True the first time this file is refused, False on every repeat."""
    key = (path, fingerprint)
    with _filing_refusals_lock:
        if key in _filing_refusals:
            return False
        if len(_filing_refusals) >= MAX_FILING_REFUSALS:
            _filing_refusals.clear()
        _filing_refusals.add(key)
        return True


# ── Operations Registry ──
_operations = {}
_operations_lock = threading.Lock()
COMPLETED_TTL = 15  # seconds before completed ops are purged
STALE_TIMEOUT = 300  # seconds with no update before a running op is marked stale/error


def _resolve_uid(user_id):
    """Best-effort id of the user this op/notification belongs to.

    An explicit ``user_id`` wins; otherwise resolve the request's current user
    (or the Store Owner in a background thread). Kept resilient so the registry
    never raises just because identity can't be determined.
    """
    if user_id is not None:
        return user_id
    try:
        from core.database import current_user_id
        return current_user_id()
    except Exception:
        return None


def _visible(op_or_note, viewer_id, is_owner):
    """Whether a viewer may see an op/notification (owner sees all)."""
    if is_owner or viewer_id is None:
        return True
    return op_or_note.get("user_id") == viewer_id


def register_operation(op_type, label, total=0, op_id=None, user_id=None,
                       status="running", path=None):
    """Register a new long-running operation. Returns the operation ID.

    ``status="queued"`` registers an op that is waiting its turn in a job
    queue (``core.job_queue``); the queue flips it with ``start_operation``.
    A queued op is never marked stalled -- only ``running`` ones are.

    Pass ``op_id`` to use a caller-chosen identifier (e.g. a client-generated
    token for synchronous endpoints that want polled progress). Defaults to a
    fresh uuid when omitted. The op is attributed to ``user_id`` (or the current
    request user / owner) so progress doesn't leak across accounts.

    ``path`` names the one file the op is rewriting, when there is one. Pages
    use it to mark that file as busy where it is listed.
    """
    if op_id is None:
        op_id = uuid.uuid4().hex
    now = time.time()
    with _operations_lock:
        _operations[op_id] = {
            "id": op_id,
            "op_type": op_type,
            "label": label,
            "status": status,
            "current": 0,
            "total": total,
            "detail": "Starting...",
            "started_at": now,
            "updated_at": now,
            "completed_at": None,
            "user_id": _resolve_uid(user_id),
            "path": path,
        }
    return op_id


def update_operation(op_id, current=None, total=None, detail=None):
    """Update progress on an existing operation. No-op if op_id not found."""
    with _operations_lock:
        op = _operations.get(op_id)
        if op is None:
            return
        if current is not None:
            op["current"] = current
        if total is not None:
            op["total"] = total
        if detail is not None:
            op["detail"] = detail
        op["updated_at"] = time.time()


KEEPALIVE_INTERVAL = 60  # seconds between keepalive touches; well inside STALE_TIMEOUT


@contextmanager
def operation_keepalive(op_id, interval=None):
    """Keep a running op clear of ``STALE_TIMEOUT`` for the length of the block.

    Progress reported by the work itself is only as frequent as its slowest
    step: one ``os.walk`` of a library on a busy NAS, or one large archive
    being hashed, can be silent for longer than ``STALE_TIMEOUT``. The sweep
    then marked a scan that was still running "Operation stalled" and pruned
    it, while the scan's own lock made a restart answer 409 (#841).

    The touch only moves ``updated_at``; the detail the work reports stays.
    It ends with the block, so work that raises or returns stops being kept
    alive, and its caller's ``complete_operation`` settles the op as before.
    A no-op without an ``op_id``.
    """
    if not op_id:
        yield
        return
    done = threading.Event()
    every = KEEPALIVE_INTERVAL if interval is None else interval

    def _beat():
        while not done.wait(every):
            update_operation(op_id)

    thread = threading.Thread(target=_beat, daemon=True, name="op-keepalive")
    thread.start()
    try:
        yield
    finally:
        done.set()


def start_operation(op_id, detail="Starting..."):
    """Move a queued operation to running. No-op if op_id not found."""
    with _operations_lock:
        op = _operations.get(op_id)
        if op is None:
            return
        now = time.time()
        op["status"] = "running"
        op["started_at"] = now
        op["updated_at"] = now
        op["detail"] = detail


def get_operation(op_id):
    """A copy of the op, or None when it is unknown or already pruned."""
    with _operations_lock:
        op = _operations.get(op_id)
        return dict(op) if op else None


def complete_operation(op_id, error=False):
    """Mark an operation as completed or errored."""
    with _operations_lock:
        op = _operations.get(op_id)
        if op is None:
            return
        op["status"] = "error" if error else "completed"
        op["completed_at"] = time.time()
        if not error:
            op["current"] = op["total"]


def get_active_operations(viewer_id=None, is_owner=False):
    """Return operations visible to the viewer, auto-pruning completed/stale ops.

    With no viewer (``viewer_id=None``) or for an owner, every op is returned
    (backward-compatible default). A non-owner viewer sees only their own ops.
    """
    now = time.time()
    with _operations_lock:
        # Mark stale running ops as error (generator abandoned / connection lost)
        for op in _operations.values():
            if op["status"] == "running" and (now - op["updated_at"]) > STALE_TIMEOUT:
                op["status"] = "error"
                op["completed_at"] = now
                op["detail"] = "Operation stalled"

        # Prune expired completed operations
        expired = [
            oid for oid, op in _operations.items()
            if op["status"] in ("completed", "error")
            and op["completed_at"] is not None
            and (now - op["completed_at"]) > COMPLETED_TTL
        ]
        for oid in expired:
            del _operations[oid]
        return [op for op in _operations.values() if _visible(op, viewer_id, is_owner)]


# ── Background Notifications ──
_notifications = []
_notifications_lock = threading.Lock()
NOTIFICATION_TTL = 300  # seconds before notifications expire


def add_notification(message, level="warning", user_id=None):
    """Add a notification for the UI to display (e.g., partial extraction warnings).

    Attributed to ``user_id`` (or the current request user / owner) so toasts
    don't surface on another account's screen.
    """
    with _notifications_lock:
        _notifications.append({
            "message": message,
            "level": level,
            "created_at": time.time(),
            "user_id": _resolve_uid(user_id),
        })


def get_and_clear_notifications(viewer_id=None, is_owner=False):
    """Return the viewer's pending notifications and clear (only) those.

    With no viewer or for an owner, all notifications are returned and cleared
    (backward-compatible default). A non-owner viewer sees and clears only their
    own; others' notifications are retained. Expired ones are always pruned.
    """
    now = time.time()
    with _notifications_lock:
        fresh = [n for n in _notifications if (now - n["created_at"]) < NOTIFICATION_TTL]
        mine = [n for n in fresh if _visible(n, viewer_id, is_owner)]
        # Retain fresh notifications that belong to other users.
        retained = [n for n in fresh if not _visible(n, viewer_id, is_owner)]
        _notifications.clear()
        _notifications.extend(retained)
        return mine


# ── Database Integrity State ──
# Result of the last DB integrity check. Unlike notifications this is NOT
# TTL-pruned, so the UI can read it any time after the startup check.
_db_integrity = {"ok": True, "error": None, "checked_at": 0}
_db_integrity_lock = threading.Lock()


def set_db_integrity(ok, error=None):
    """Record the outcome of a database integrity check."""
    with _db_integrity_lock:
        _db_integrity["ok"] = bool(ok)
        _db_integrity["error"] = error
        _db_integrity["checked_at"] = time.time()


def get_db_integrity():
    """Return a copy of the last recorded database integrity state."""
    with _db_integrity_lock:
        return dict(_db_integrity)
