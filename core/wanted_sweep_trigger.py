"""Ask for a TARGET wanted-scan once WATCH has drained (#863).

``app.process_incoming_wanted_issues`` has no schedule. Its only automatic
trigger used to be a closure inside ``api.process_download``
(``check_wanted_after_watch_empty``), which runs when an *in-process HTTP*
download succeeds. A Usenet or DC++ download finishes in a client CLU only
polls: the poller moved the file into WATCH, the monitor moved it to TARGET,
and nothing ever asked for the scan. The issue stayed in TARGET, still Wanted,
until some later HTTP download finished or the user pressed "Scan Download
Directory".

This is that trigger for the pollers. api.py must not be edited and its copy is
a nested closure, so the wait is written again here, with two differences:

- **One waiter, not a thread per download.** A request while a waiter is alive
  extends its deadline and returns, so a batch of thirty NZBs is one thread
  and one scan. Deciding "nobody asked meanwhile" and giving up the waiter
  slot are one step under the lock, the same rule as
  ``core.app_state.finish_target_sweep_pass``: a request landing between the
  two would otherwise be recorded against a waiter that is about to exit.
- **A timeout still scans.** Only finished files reach TARGET (#870), so a
  scan with something stuck in WATCH is safe, and one archive that will not
  unpack must not hold back the filing of every later download.

In memory and per-process, like the claim it feeds: both pollers live in the
gunicorn process, where ``app`` is already imported.
"""
import os
import threading
import time

from core.app_logging import app_logger

POLL_SECONDS = 10

_lock = threading.Lock()
_state = {"running": False, "deadline": 0.0, "requested": False, "reason": ""}

# Seams for tests: the real sleep would make every test take ten seconds.
_sleep = time.sleep
_now = time.monotonic


def _budget_seconds() -> int:
    """How long to wait for the monitor to drain WATCH."""
    from core.download_utils import watch_drain_timeout_seconds

    try:
        from core.settings import get_int

        return watch_drain_timeout_seconds(get_int("RECONCILE_INTERVAL_MINUTES"))
    except Exception:
        return watch_drain_timeout_seconds()


def _watch_is_empty() -> bool:
    """True when WATCH holds nothing the monitor still has to process.

    The same test as ``api.check_wanted_after_watch_empty``: hidden
    directories are pruned (an in-flight ``.temp_*`` extraction would read as
    "busy" for a whole conversion), and dot/underscore names and ignored
    extensions do not count. A WATCH that is not configured or not there has
    nothing to wait for.
    """
    from core.config import get_watch_dir
    from core.settings import get_list
    from helpers import is_hidden

    watch_dir = get_watch_dir()
    if not watch_dir or not os.path.isdir(watch_dir):
        return True
    ignored = tuple(ext.lower() for ext in get_list("IGNORED_EXTENSIONS") if ext)

    for root, dirs, files in os.walk(watch_dir):
        dirs[:] = [d for d in dirs if not is_hidden(os.path.join(root, d))]
        for f in files:
            if f.startswith(".") or f.startswith("_"):
                continue
            if ignored and f.lower().endswith(ignored):
                continue
            return False
    return True


def _run_sweep():
    """Run the wanted scan. Imported lazily: app.py is the running process."""
    from app import process_incoming_wanted_issues

    process_incoming_wanted_issues()


def request_sweep_after_watch_drains(reason: str = "") -> bool:
    """Ask for one wanted scan once WATCH is empty. Never raises.

    Returns True when this call started the waiter and False when it joined
    one already waiting (or could not start one).
    """
    try:
        deadline = _now() + _budget_seconds()
        with _lock:
            _state["deadline"] = max(_state["deadline"], deadline)
            _state["requested"] = True
            if reason:
                _state["reason"] = reason
            if _state["running"]:
                return False
            _state["running"] = True
        try:
            threading.Thread(
                target=_wait_then_sweep, name="wanted-sweep-trigger", daemon=True
            ).start()
        except Exception:
            with _lock:
                _state["running"] = False
            raise
        return True
    except Exception as e:
        app_logger.error(f"Could not schedule the wanted scan: {e}")
        return False


def _wait_then_sweep():
    """Waiter body: wait for WATCH, scan, repeat while requests keep coming."""
    try:
        while True:
            timed_out = False
            while True:
                _sleep(POLL_SECONDS)
                with _lock:
                    # Cleared BEFORE looking at WATCH, never after: a request
                    # made before this point put its file in WATCH first, so
                    # the look below sees it (or the monitor has already moved
                    # it on and the scan finds it). One made after is still
                    # recorded when the scan returns, and earns another round.
                    _state["requested"] = False
                    reason = _state["reason"]
                    expired = _now() >= _state["deadline"]
                try:
                    if _watch_is_empty():
                        break
                except Exception as e:
                    app_logger.debug(f"Wanted scan trigger: WATCH check failed: {e}")
                if expired:
                    timed_out = True
                    break

            label = f" ({reason})" if reason else ""
            if timed_out:
                app_logger.warning(
                    "WATCH folder did not empty in time; checking wanted "
                    f"issues anyway{label}"
                )
            else:
                app_logger.info(f"WATCH folder empty, checking wanted issues{label}")
            try:
                _run_sweep()
            except Exception as e:
                app_logger.error(f"Error checking wanted issues: {e}")

            with _lock:
                if not _state["requested"]:
                    # One step with the check above: a request arriving after
                    # this sees no waiter and starts its own.
                    _state["running"] = False
                    _state["deadline"] = 0.0
                    _state["reason"] = ""
                    return
    except BaseException:
        # Nothing may leave the slot held, or no later download is ever filed.
        with _lock:
            _state["running"] = False
            _state["deadline"] = 0.0
        raise
