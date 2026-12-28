"""Small, dependency-light helpers for the download pipeline.

Kept separate from ``api.py`` so the pure logic can be imported and tested
without triggering api.py's import-time side effects (worker threads, DB
connection, cloudscraper). Nothing here imports ``api`` or ``core.database`` at
module scope; the weekly-pack reconciler reaches for both lazily.
"""

import os
import re
import sys
import time
import threading

from core.log_redact import redact_url

# Live api.download_progress status -> weekly_packs_history status. 'queued'
# maps to itself and is filtered out before any write, so a genuinely queued
# download never causes DB churn.
_LIVE_TO_HISTORY_STATUS = {
    'queued': 'queued',
    'in_progress': 'downloading',
    # A download waiting out its auto-retry backoff has not failed yet, and the
    # same task is going back on the queue. Reporting it as 'failed' here would
    # also make is_weekly_pack_downloaded() stop counting it, so the scheduler
    # would queue a *second* download of the same pack alongside the retry.
    'retry_pending': 'downloading',
    'complete': 'completed',
    'error': 'failed',
    'cancelled': 'cancelled',
}


def issue_number_to_int(issue_num) -> int | None:
    """Best-effort parse of an issue-number string to a whole number.

    Used by the auto-download scheduler to test whether an issue falls inside a
    already-downloaded range pack. Returns ``None`` for values that aren't a
    whole number so callers skip the numeric comparison instead of raising:

    - ``"0"`` / ``"00"`` -> ``0`` (leading zeros stripped, but a bare "0" that
      strips to ``''`` must NOT blow up ``int('')``)
    - ``""`` / ``None`` -> ``None``
    - ``"1.MU"`` / ``"½"`` / ``"Annual"`` -> ``None`` (not a whole number)
    - ``"007"`` -> ``7``
    """
    s = str(issue_num).strip()
    if not s:
        return None
    try:
        return int(s.lstrip('0') or '0')
    except (ValueError, TypeError):
        return None


_ISO_DATE = re.compile(r'\d{4}-\d{2}-\d{2}')


def issue_release_date(issue) -> str | None:
    """When an issue came out, as ``YYYY-MM-DD``: its store date, else its
    cover date. ``None`` when it has neither.

    The GetComics sweep and its simulation gate on this (#910). They used to
    gate on ``store_date`` alone and skipped an issue without one as
    "unreleased", while the Pull List, the Wanted page and the series page all
    show it as missing. ComicVine and Metron have no store date for most older
    books, so those gaps were never searched for.

    Only the date part is returned, so the result compares against
    ``date.today().isoformat()``: a stored "2026-12-27 00:00:00" sorts after
    "2026-12-27" and would read as unreleased on its own release day. A value
    that does not start with a date counts as absent.
    """
    for key in ('store_date', 'cover_date'):
        value = issue.get(key)
        if not value:
            continue
        match = _ISO_DATE.match(str(value).strip())
        if match:
            return match.group(0)
    return None


def is_cloudflare_challenge(response) -> bool:
    """Detect a Cloudflare managed / JS "Just a moment..." challenge response.

    No plain HTTP client (requests, cloudscraper, curl_cffi) passes these. When
    we see one, the caller first asks the bundled FlareSolverr for clearance
    (``core.flaresolverr.clear_challenge``), which drives a real Chromium. If
    that is off or fails, retrying is pointless, and the caller surfaces a
    clear "download manually" error instead.

    Accepts anything with ``.headers`` (mapping) and ``.content`` (bytes),
    e.g. a ``requests.Response``.
    """
    try:
        headers = response.headers
        # Most reliable signal: Cloudflare stamps this on challenge responses.
        if 'challenge' in headers.get('cf-mitigated', '').lower():
            return True
        if 'cloudflare' not in headers.get('Server', '').lower():
            return False
        if 'text/html' not in headers.get('Content-Type', '').lower():
            return False
        # Fall back to sniffing the (small) challenge page body for markers.
        snippet = response.content[:4096].lower()
        return (b'just a moment' in snippet
                or b'__cf_chl' in snippet
                or b'challenge-platform' in snippet)
    except Exception:
        return False


def close_quietly(session):
    """Close *session*, swallowing a failing ``close()``.

    Every close in the download paths is bookkeeping on a session we are done
    with -- the caller has already moved on to a replacement, or is on its way
    out with a result in hand. A raising close() must never take that result
    with it, so the policy lives here rather than being re-decided (or
    forgotten) at each call site.
    """
    try:
        session.close()
    except Exception:
        pass


def replace_session(old, make_new):
    """Build a fresh HTTP session with ``make_new()`` and close ``old``.

    Retrying a Cloudflare challenge on a brand-new scraper is right, but the
    scraper being replaced has to be closed explicitly: a dropped cloudscraper
    session is not reclaimed, even after ``gc.collect()`` -- its adapter, pool
    and SSL context stay alive, holding one TLS connection open (CLOSE_WAIT
    once Cloudflare hangs up) for the life of the process. One challenge used
    to leak one connection and roughly a megabyte.

    Closing is safe for a request still in flight on another thread: urllib3
    closes a connection that is returned to a closed pool. The replacement is
    built *before* the old session is closed, and a failing close() is
    swallowed, so neither can abort the retry.
    """
    new = make_new()
    close_quietly(old)
    return new


class SharedSession:
    """One HTTP session shared by worker threads, replaced once per failure.

    api.py's three download workers resolve getcomics URLs through one
    module-level cloudscraper session. Rebinding a global from each worker let
    two workers that saw the same session fail both rebuild it -- the second
    closing the replacement the first had just built -- and let a worker swap
    the session out from under another that had just put FlareSolverr's
    clearance cookies on it, so its retry went out on a fresh session with no
    clearance.

    Callers take a local reference with :meth:`get`, make every attempt of one
    hop on it, and hand it back to :meth:`replace` when it fails. Only the
    caller still holding the *current* session rebuilds; one holding an older
    generation gets the session someone else already built. The lock covers
    only the check-and-swap: building a cloudscraper session sends nothing,
    and the old session is closed after the lock is released. Closing it is
    safe for a request still in flight on it (see :func:`replace_session`).
    """

    def __init__(self, make_new):
        self._make_new = make_new
        self._lock = threading.Lock()
        self._session = make_new()

    def get(self):
        with self._lock:
            return self._session

    def replace(self, failed):
        """Retire *failed* and return the session to use instead.

        If *failed* has already been replaced, the existing replacement is
        returned and nothing is built or closed.
        """
        with self._lock:
            if self._session is not failed:
                return self._session
            new = self._make_new()
            self._session = new
        close_quietly(failed)
        return new


# ---------------------------------------------------------------------------
# Cooperative cancellation
#
# /cancel_download only sets a flag on the download's progress entry; nothing
# can interrupt a worker thread mid-transfer. Every download loop therefore has
# to poll for that flag and stop itself — between chunks, between retries and
# between failover mirrors — otherwise "Cancelled" is only a label and the file
# keeps downloading into WATCH, where the monitor happily imports it.
# ---------------------------------------------------------------------------

def is_cancel_requested(progress, download_id) -> bool:
    """True when the download has been flagged for cancellation.

    Tolerates a missing/cleared entry (a dismissed download must read as "not
    cancelled" rather than raise inside a tight chunk loop).
    """
    if not isinstance(progress, dict):
        return False
    entry = progress.get(download_id)
    return bool(isinstance(entry, dict) and entry.get('cancelled'))


def cleanup_partial_files(paths, logger=None) -> list:
    """Delete half-written temp files, returning the ones actually removed.

    A cancelled download must leave nothing behind: ``.part`` files are resume
    state for the next attempt, and a ``.crdownload`` left in WATCH is picked up
    once its extension stops being ignored.
    """
    removed = []
    for path in paths or ():
        if not path or not os.path.exists(path):
            continue
        try:
            os.remove(path)
            removed.append(path)
        except Exception as e:
            if logger:
                logger.warning(f"Failed to remove temp file on cancel: {path} — {e}")
    return removed


def mark_cancelled(progress, download_id, temp_paths=(), logger=None) -> None:
    """Settle a download as cancelled and discard its partial output."""
    cleanup_partial_files(temp_paths, logger)
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if isinstance(entry, dict):
        entry['status'] = 'cancelled'


def set_error_status(progress, download_id, error=None) -> None:
    """Record a failure, unless the user already cancelled this download.

    Aborting a transfer is how a cancel usually surfaces — as a read error,
    exhausted retries, or a truncated body. Without this guard that self-
    inflicted failure overwrites 'cancelled', and the download the user just
    stopped comes back as 'Failed' with a Retry button.
    """
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if not isinstance(entry, dict):
        return
    if entry.get('cancelled'):
        entry['status'] = 'cancelled'
        return
    entry['status'] = 'error'
    if error is not None:
        # Shown on /status; a requests error carries the full URL.
        entry['error'] = redact_url(error)


# ---------------------------------------------------------------------------
# Automatic retry
#
# Most download failures are transient -- an overloaded GetComics mirror, a
# dropped connection, a 5xx. process_download already fails *over* between the
# mirrors it was given, but once the last one raises there is nothing left, and
# a user has to notice the red row on /status and click Retry by hand.
#
# So a failed download gets up to MAX_AUTO_RETRIES more goes, spaced out to give
# an overloaded server time to recover. Two constraints shape the design:
#
# * The wait must not happen on a worker thread. There are only three of them
#   (api.py), so sleeping in one for fifteen minutes would starve the queue --
#   api.py schedules a daemon threading.Timer instead and releases the worker.
# * The retry re-queues the *same task dict*, so fallback_urls, weekly_pack_info,
#   page_url and internal all survive. Rebuilding a bare task (which is what
#   /retry_download historically did) silently drops the fallback mirrors.
#
# The decision logic lives here rather than in api.py so it can be tested --
# api.py starts worker threads and a cloudscraper session at import time and so
# cannot be imported by the suite at all.
# ---------------------------------------------------------------------------

# Delay before each successive retry, in seconds. The length of this tuple is
# the real bound on how many retries happen; MAX_AUTO_RETRIES mirrors it so
# callers have a name to report ("gave up after N tries") without indexing.
AUTO_RETRY_DELAYS = (60, 300, 900)
MAX_AUTO_RETRIES = len(AUTO_RETRY_DELAYS)

RETRY_PENDING = 'retry_pending'


# ---------------------------------------------------------------------------
# Provider-level rate-limit cooldown
#
# The retry policy above backs off ONE download. When a provider rate-limits
# the whole client, that is the wrong unit: every queued item hits the same
# wall independently, and each then schedules its own 60/300/900s retries. A
# reported log has 35 consecutive "MEGA download failed: Too many requests /
# temporarily unavailable" against just 4 distinct files, 35 stack traces, and
# not one success -- the client did the rate-limiting to itself.
#
# In memory and per-process, like the download queue it guards. A cooldown that
# is lost on restart costs one wasted request; one that outlives the outage
# would strand a provider that has long since recovered.
# ---------------------------------------------------------------------------

PROVIDER_COOLDOWN_SECONDS = 15 * 60

_provider_cooldowns = {}
_provider_cooldowns_lock = threading.Lock()


def note_provider_rate_limited(provider, seconds=PROVIDER_COOLDOWN_SECONDS):
    """Stand the whole client down from *provider* for a while.

    Returns the moment the cooldown expires.
    """
    until = time.time() + max(0, seconds)
    with _provider_cooldowns_lock:
        _provider_cooldowns[provider] = until
    return until


def provider_cooldown_remaining(provider):
    """Seconds left on *provider*'s cooldown, or 0 when it is free."""
    with _provider_cooldowns_lock:
        until = _provider_cooldowns.get(provider)
        if until is None:
            return 0
        remaining = until - time.time()
        if remaining <= 0:
            del _provider_cooldowns[provider]
            return 0
        return remaining


def provider_rate_limited(provider):
    """True while *provider* is standing down."""
    return provider_cooldown_remaining(provider) > 0


def clear_provider_cooldown(provider):
    """Forget a cooldown — a success proves the provider is answering again."""
    with _provider_cooldowns_lock:
        _provider_cooldowns.pop(provider, None)


def auto_retry_delay(attempt) -> int:
    """Seconds to wait before retry number ``attempt`` (0-indexed).

    Clamps rather than raising, so shortening AUTO_RETRY_DELAYS can never turn
    an out-of-range attempt into an IndexError on a download worker.
    """
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        attempt = 0
    attempt = max(0, min(attempt, len(AUTO_RETRY_DELAYS) - 1))
    return AUTO_RETRY_DELAYS[attempt]


def should_auto_retry(progress, download_id, attempt) -> bool:
    """Whether a just-failed download deserves another automatic attempt.

    False when the budget is spent, when the entry has gone away (dismissed or
    cleared while the download was still running), when the user cancelled, or
    when the failure is one no automated client can get past.

    That last case is Cloudflare: ``download_getcomics`` records ``manual_url``
    on the progress entry when a mirror answers with a managed challenge, and
    the flag persists across failover. Only a real, hand-driven browser passes
    those, so three more attempts spread over twenty minutes would do nothing
    but delay the manual link the user actually needs.
    """
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        return False
    if attempt >= MAX_AUTO_RETRIES:
        return False
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if not isinstance(entry, dict):
        return False
    if is_cancel_requested(progress, download_id):
        return False
    if entry.get('manual_url'):
        return False
    return True


def begin_retry_wait(progress, download_id, attempt, delay, error=None) -> None:
    """Park a failed download in the backoff window before retry ``attempt``.

    ``retry_pending`` is deliberately its own status rather than a flag on
    'error': "Clear Failed Downloads" must not delete a download that is about
    to run again, and the row must not offer a Retry button for something that
    is already retrying.

    ``error`` is kept so the UI can still show what went wrong last time.
    """
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if not isinstance(entry, dict):
        return
    entry['status'] = RETRY_PENDING
    entry['retry_count'] = int(attempt) + 1
    entry['retry_at'] = time.time() + delay
    if error is not None:
        entry['error'] = redact_url(error)


def reset_for_retry(progress, download_id) -> None:
    """Clear per-attempt state so a download can be queued again.

    Shared by the automatic retry timer and the manual /retry_download route so
    the two cannot drift. ``manual_url`` is cleared as well: it is the Cloudflare
    marker, and leaving a stale one behind would veto every future auto-retry of
    this download.
    """
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if not isinstance(entry, dict):
        return
    entry.update({
        'progress': 0,
        'bytes_total': 0,
        'bytes_downloaded': 0,
        'status': 'queued',
        'error': None,
        'cancelled': False,
        'provider': None,
        'manual_url': None,
        'retry_at': None,
        # Queued again, so a worker will hold it again: not clearable until
        # that worker has returned (see clear_settled_downloads).
        WORKER_SETTLED: False,
    })


def retry_seconds_remaining(entry, now=None) -> int:
    """Whole seconds left in an entry's backoff window, never negative.

    Computed server-side (see /download_status_all) so the countdown cannot be
    thrown off by clock skew between the browser and the container.
    """
    if not isinstance(entry, dict):
        return 0
    try:
        retry_at = float(entry.get('retry_at'))
    except (TypeError, ValueError):
        return 0
    now = time.time() if now is None else now
    return max(0, int(round(retry_at - now)))


# Statuses that mean "this download is still going to happen". A pending retry
# belongs here: nothing more is asked of the user, it restarts on its own.
ACTIVE_STATUSES = frozenset({'queued', 'in_progress', RETRY_PENDING})

# Statuses /retry_download will act on. RETRY_PENDING is included so a user who
# doesn't want to sit through a fifteen-minute backoff can start it themselves.
RETRYABLE_STATUSES = frozenset({'error', RETRY_PENDING})

# Statuses /cancel_download relabels immediately. Cancellation is cooperative
# everywhere else, but a download parked in a backoff window has no thread to
# notice the flag, so the label has to be set here.
CANCELLABLE_STATUSES = ACTIVE_STATUSES

# Terminal statuses of a *managed client* job (Usenet via SABnzbd/NZBGet, DC++
# via AirDC++). These clients share one status vocabulary, which is why the
# status page renders both through the same row builder -- so the buckets its
# two clear buttons act on are defined once, here, rather than per client.
#
# ``complete_no_move`` is in the completed bucket deliberately. The download
# itself finished; what failed is CLU finding the file afterwards, and CLU has
# no way to resolve that on the user's behalf -- the client may be on another
# host, or writing somewhere CLU cannot see. Leaving those rows to be dismissed
# one at a time made "Clear Completed" look broken, because the rows it left
# behind all said "Complete".
CLIENT_COMPLETED_STATUSES = frozenset({'complete', 'complete_no_move'})
CLIENT_FAILED_STATUSES = frozenset({'failed'})

# What the status page's two buttons map to. A bucket name that isn't here is
# rejected by the route rather than silently clearing nothing.
CLIENT_CLEAR_BUCKETS = {
    'completed': CLIENT_COMPLETED_STATUSES,
    'failed': CLIENT_FAILED_STATUSES,
}


def count_active_downloads(progress) -> int:
    """How many downloads are queued, running, or awaiting an auto-retry."""
    if not isinstance(progress, dict):
        return 0
    return sum(
        # A snapshot: the workers write the dict while /download_summary reads.
        1 for entry in list(progress.values())
        if isinstance(entry, dict) and entry.get('status') in ACTIVE_STATUSES
    )


# ---------------------------------------------------------------------------
# Clearing finished downloads
#
# /clear_downloads and /clear_failed_downloads delete rows from the progress
# dict. A row's status alone does not say its worker is done with it:
#
# * /cancel_download relabels a running download 'cancelled' at once, but the
#   worker only notices the flag at its next chunk or mirror. Deleting the row
#   in that window deletes the flag with it, so is_cancel_requested reads False
#   and the worker carries on -- PixelDrain and ComicBookPlus even re-create
#   the row with setdefault -- and the file the user cancelled lands in WATCH.
# * A provider sets 'error' before re-raising, and process_download then fails
#   over to the next mirror. Deleting that row stops the failover with a
#   KeyError and reports the download as failed.
#
# So the worker marks the row settled once process_download has returned, and
# only a settled row is cleared. A cancel during an auto-retry backoff is
# clearable at once: that worker had already returned, and _fire_retry drops a
# row that is no longer tracked.
# ---------------------------------------------------------------------------

WORKER_SETTLED = 'worker_settled'

# Statuses a returning worker must not mark settled: they mean the download was
# queued again (a hand-driven retry raced the worker's return) and another
# worker holds it now.
_HELD_BY_A_WORKER = frozenset({'queued', 'in_progress'})

# What the two clear buttons remove from api.py's progress dict.
CLEAR_COMPLETED_STATUSES = frozenset({'complete', 'cancelled'})
CLEAR_FAILED_STATUSES = frozenset({'error'})


def mark_worker_settled(progress, download_id) -> None:
    """Record that no worker holds this download any more.

    Called by api.py's worker after process_download returns, on every path.
    Never re-creates a row that has gone.
    """
    entry = progress.get(download_id) if isinstance(progress, dict) else None
    if isinstance(entry, dict) and entry.get('status') not in _HELD_BY_A_WORKER:
        entry[WORKER_SETTLED] = True


def _clearable(entry, statuses) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get('status') in statuses
        and bool(entry.get(WORKER_SETTLED))
    )


def clear_settled_downloads(progress, statuses) -> int:
    """Remove every settled download whose status is in ``statuses``.

    Iterates a snapshot: three workers and the retry timers write the dict
    while this runs, and iterating it live raises "dictionary changed size
    during iteration". Each row is re-checked just before it is removed, and
    removed only if it is still the same row. Returns how many were removed.
    """
    if not isinstance(progress, dict):
        return 0
    cleared = 0
    for download_id, entry in list(progress.items()):
        if not _clearable(entry, statuses):
            continue
        if progress.get(download_id) is entry and _clearable(entry, statuses):
            progress.pop(download_id, None)
            cleared += 1
    return cleared


def build_status_snapshot(progress, now=None) -> dict:
    """Serialisable view of the progress dict for /download_status_all.

    Decorates every download waiting out a backoff with ``retry_in`` (whole
    seconds left) and ``retry_max``. Both are derived server-side: sending an
    absolute ``retry_at`` instead would leave the countdown at the mercy of a
    browser clock that disagrees with the container's, and hardcoding the
    maximum in status.html would let it drift from AUTO_RETRY_DELAYS.

    Entries are copied only when decorated, so the common case stays cheap --
    /status polls this once a second.
    """
    if not isinstance(progress, dict):
        return {}
    now = time.time() if now is None else now
    snapshot = {}
    for download_id, entry in list(progress.items()):
        if isinstance(entry, dict) and entry.get('status') == RETRY_PENDING:
            entry = dict(entry)
            entry['retry_in'] = retry_seconds_remaining(entry, now)
            entry['retry_max'] = MAX_AUTO_RETRIES
        snapshot[download_id] = entry
    return snapshot


def _live_download_progress():
    """Return ``api.download_progress`` if api is already imported, else None.

    Deliberately reads ``sys.modules`` instead of importing: the monitor process
    (and any test that hasn't loaded api) must get a safe ``None`` rather than
    trigger api.py's import-time worker threads. Also rejects non-dict values so
    a ``MagicMock`` stand-in can't produce nondeterministic lookups.
    """
    mod = sys.modules.get('api')
    progress = getattr(mod, 'download_progress', None) if mod is not None else None
    return progress if isinstance(progress, dict) else None


def apply_live_weekly_pack_status(history, progress=None):
    """Overlay live download state onto weekly-pack history rows, in place.

    Reconciliation heals the stored status, but only on rows old enough to have
    been swept; this makes the UI agree with the Status page immediately, and
    adds a ``progress`` percentage for downloads that are actually running.

    Args:
        history: rows from ``get_weekly_packs_history()`` (each with download_id)
        progress: live download-progress mapping; defaults to the live dict.

    Returns the same list.
    """
    if progress is None:
        progress = _live_download_progress() or {}

    for item in history:
        live = progress.get(item.get('download_id'))
        if not isinstance(live, dict):
            continue
        item['status'] = _LIVE_TO_HISTORY_STATUS.get(live.get('status'), item.get('status'))
        if item['status'] == 'downloading':
            item['progress'] = int(live.get('progress') or 0)

    return history


def reconcile_weekly_pack_history(progress=None, stale_after_seconds=900):
    """Sync stuck weekly-pack history rows against live download progress.

    ``weekly_packs_history.status`` is only a mirror — the authoritative state
    lives in the in-memory ``api.download_progress``. Restarts, cancellations,
    cleared entries and crashed workers all leave rows frozen at 'queued' or
    'downloading' forever, which also blocks re-download because
    ``is_weekly_pack_downloaded()`` counts those as done. This resolves each
    frozen row against live state, or marks it 'interrupted' when the download
    it referred to no longer exists.

    Args:
        progress: live download-progress mapping. Defaults to
            ``api.download_progress`` when api is already loaded; when neither is
            available this is a no-op (zero reads of live state, zero writes).
        stale_after_seconds: grace period before a row with no ``download_id``
            is treated as orphaned. api.py's status writes carry no id, so a
            young id-less row may belong to a download that is actually running.
            Callers that know the progress dict is empty (app startup) pass 0.

    Returns:
        Number of rows whose status changed. Performs no writes at rest.

    Assumes a single web worker (``gunicorn -w 1``): the progress dict lives in
    one process. Under multiple workers this would need a DB-backed progress
    store instead.
    """
    from core.app_logging import app_logger
    from core.database import get_stale_weekly_pack_rows, update_weekly_pack_status

    rows = get_stale_weekly_pack_rows(stale_after_seconds)
    if not rows:
        return 0

    if progress is None:
        progress = _live_download_progress()
    if progress is None:
        return 0

    changed = 0
    for row in rows:
        download_id = row.get('download_id')
        live = progress.get(download_id) if download_id else None
        if not isinstance(live, dict):
            live = None

        if live is not None:
            new_status = _LIVE_TO_HISTORY_STATUS.get(live.get('status'))
            if not new_status or new_status == row.get('status'):
                # Already agrees with live state, still queued, or a status we
                # don't model — leave it. Keeps the steady state write-free.
                continue
        elif download_id or row.get('is_stale'):
            # The download this row pointed at is gone (restart, cleared,
            # dismissed), or it predates download_id tracking and has aged out.
            new_status = 'interrupted'
        else:
            # Young row with no id: may belong to an in-flight download whose
            # only writer is api.py (which never passes an id). Leave it alone.
            continue

        if update_weekly_pack_status(
            row['pack_date'], row['publisher'], row['format'], new_status,
            touch_timestamp=False,
        ):
            changed += 1
            app_logger.info(
                f"Reconciled weekly pack {row['pack_date']} {row['publisher']} "
                f"{row['format']}: -> {new_status}"
            )

    return changed


# ---------------------------------------------------------------------------
# Post-download ownership of WATCH
#
# WATCH has two independent writers: this app's download workers (threads in the
# Gunicorn process) and monitor.py (a separate OS process, run by
# core.monitor_supervisor while the monitor_enabled setting is on). monitor.py's _processing_lock/_in_flight guard is per-process, so
# neither side can see the other's claim. Left to race, both convert the file and
# both move it, so TARGET gains a "Foo.cbz" *and* a "Foo (1).cbz" -- with loose
# extraction pages alongside them, because the monitor's recursive sweep descends
# into the conversion scratch dir while it is still being filled.
#
# The resolution is the contract DC++ and Usenet already follow: put the finished
# file in WATCH and stop (models/dcpp.py, models/usenet.py). The one wrinkle is
# that the monitor refuses some extensions outright, so "hand it over" is only
# correct for files it will actually claim.
# ---------------------------------------------------------------------------

DEFER_TO_MONITOR = "defer"           # leave in WATCH; monitor renames/converts/moves
CONVERT_IN_PLACE = "convert_only"    # convert only, so the monitor will claim the result
FULL_POST_PROCESS = "full"           # no monitor: convert + move to TARGET + rename here

_CONVERTIBLE_EXTS = ('.cbr', '.rar')

# Loose archives the monitor opens unconditionally, so it claims them whatever
# the ignore list says. Defined here rather than in helpers.unwrap (which
# re-exports it) to keep this module import-light -- see the module docstring.
ARCHIVE_EXTS = {'.zip', '.rar'}

# ---------------------------------------------------------------------------
# Partial-download filenames
# ---------------------------------------------------------------------------

# Names the folder monitor must never process. This is the ONE copy: it used to
# exist byte-identically in monitor.py and in routes/files.py's
# /cleanup-orphan-files, and the two drifted -- neither learned about ".dctmp".
#
# The match is substring-anywhere, NOT a suffix test, and that is load-bearing
# twice over: Chrome writes "X.zip.0.crdownload", and CLAIM_SUFFIX below rides
# on the behaviour deliberately (see its comment). Do not "tidy" this into an
# endswith().
TEMP_DOWNLOAD_PATTERNS = (
    '.crdownload', '.tmp', '.part', '.mega', '.bak',
    '.download', '.downloading', '.incomplete',
    # AirDC++/DC++ partial. NOT covered by '.tmp' above -- ".dctmp" has no dot
    # before "tmp", so `'.tmp' in 'x.cbr.dctmp'` is False. That gap is how a
    # live AirDC++ transfer was processed as though it were a finished comic.
    '.dctmp',
)

# Of the above, the ones CLU must never DELETE. A .dctmp belongs to AirDC++,
# which preallocates the file at its full final size and may leave it untouched
# for hours while the transfer waits for a source slot. An mtime rule reads that
# as abandoned, so reaping it destroys live queue state and makes AirDC++ start
# the download over.
#
# "Must not process" and "safe to reap" are two different questions. One list
# answering both is what would make the second one wrong.
EXTERNALLY_OWNED_TEMP_PATTERNS = ('.dctmp',)

# How long a partial download must sit untouched before a sweep may treat it as
# abandoned. It is a *grace period*, not a timeout: a download that is still
# running keeps touching its temp file, so any positive value protects it, while
# a genuinely abandoned file is only ever cleaned up one sweep later. Sized well
# above the slowest transfers seen in the wild -- a 2 GB download at 0.47 MB/s
# writes for over an hour, but never stops writing for 30 minutes.
#
# Both sweeps honour it: monitor.cleanup_orphan_files and routes/files.py's
# /cleanup-orphan-files. The writer of an in-flight download keeps filling its
# unlinked handle and then fails at the final rename, so reaping one early gets
# the download re-queued and killed again on the next pass, forever.
ORPHAN_MIN_AGE_SECONDS = 30 * 60

_NUMBERED_TEMP_RE = re.compile(r'\.\d+\.(crdownload|tmp|part|download)$')
_TRAILING_TEMP_RE = re.compile(r'\.(crdownload|tmp|part|download)$')


def is_temporary_download_file(filename) -> bool:
    """True when *filename* names an in-progress download, not a comic.

    Handles multi-suffix names like ``X.zip.0.crdownload``. Takes a bare
    filename or a full path; only the basename is examined.
    """
    name = os.path.basename(filename or "").lower()
    if not name:
        return False
    if any(pattern in name for pattern in TEMP_DOWNLOAD_PATTERNS):
        return True
    return bool(_NUMBERED_TEMP_RE.search(name) or _TRAILING_TEMP_RE.search(name))


def is_reapable_temp_file(filename) -> bool:
    """True when *filename* is a partial download CLU is allowed to delete.

    The subset of :func:`is_temporary_download_file` that CLU itself owns.
    Anything in EXTERNALLY_OWNED_TEMP_PATTERNS belongs to a download client
    that manages its own queue and must be left alone -- see that constant.
    """
    if not is_temporary_download_file(filename):
        return False
    name = os.path.basename(filename or "").lower()
    return not any(p in name for p in EXTERNALLY_OWNED_TEMP_PATTERNS)


def monitor_enabled() -> bool:
    """True when monitor.py owns WATCH (the ``monitor_enabled`` setting).

    The same setting ``core.monitor_supervisor`` starts and stops the monitor
    on, so api.py and the supervisor cannot disagree about who drains WATCH.
    Imported lazily to keep this module import-light.
    """
    from core.settings import get_bool
    return get_bool("MONITOR_ENABLED")


def parse_ignored_extensions(value) -> set:
    """IGNORED_EXTENSIONS config string -> {'.ext', ...}.

    Tolerates spacing, casing and a missing leading dot, so a hand-edited
    config.ini can't silently desync this from monitor.py's own parse.
    """
    out = set()
    for part in (value or "").split(","):
        part = part.strip().lower()
        if part:
            out.add(part if part.startswith(".") else "." + part)
    return out


def monitor_claims(file_path, ignored_extensions) -> bool:
    """Whether monitor.py would import *file_path* as-is.

    Mirror of ``DownloadCompleteHandler._handle_file_if_complete``: everything
    except an in-progress download or an ignored extension, plus every archive.
    ``.zip`` and ``.rar`` are on the shipped IGNORED_EXTENSIONS default because
    they are not comics to move -- but the monitor unpacks them unconditionally,
    so it claims them regardless of the list. Kept in lockstep by
    tests/unit/test_monitor.py::test_monitor_claims_loose_rar.
    """
    if not file_path:
        return False
    # The monitor's first gate. Checked before the archive branch: a
    # "pack.zip.crdownload" is a partial download, not an archive to unpack.
    if is_temporary_download_file(file_path):
        return False
    ext = os.path.splitext(file_path)[1].lower()
    if not ext:
        return False
    if ext in ARCHIVE_EXTS:
        return True
    return ext not in parse_ignored_extensions(ignored_extensions)


def post_download_action(file_path, *, monitor_running,
                         ignored_extensions) -> str:
    """Decide who finishes a completed download sitting in WATCH."""
    if not file_path:
        return DEFER_TO_MONITOR
    if not monitor_running:
        # Nothing else drains WATCH in this configuration.
        return FULL_POST_PROCESS
    if monitor_claims(file_path, ignored_extensions):
        return DEFER_TO_MONITOR
    # The monitor will never touch this extension -- a .cbr the user has put on
    # their own ignore list, now that archives always bypass it. Convert it into
    # something it does claim, but still leave the rename and the move to it so
    # only one process ever writes into TARGET.
    if os.path.splitext(file_path)[1].lower() in _CONVERTIBLE_EXTS:
        return CONVERT_IN_PLACE
    return DEFER_TO_MONITOR


def watch_drain_timeout_seconds(reconcile_interval_minutes=5) -> int:
    """How long to wait for monitor.py to drain WATCH before giving up.

    Must cover a fully missed watchdog event, where the file waits for the next
    reconciliation sweep: two sweep intervals plus conversion headroom, never
    less than the historical 5 minutes. Capped at an hour so a long sweep
    interval can't leave a poller thread alive per download indefinitely. The
    wanted-issue check it gates is NOT scheduled: api.py gives up on a timeout,
    and core.wanted_sweep_trigger (the Usenet/DC++ trigger) scans anyway.
    """
    try:
        minutes = int(reconcile_interval_minutes)
    except (TypeError, ValueError):
        minutes = 5
    return max(300, min(3600, minutes * 60 * 2 + 120))


def download_notification_body(dest_filename, file_path=None, provider=None,
                               error=None, attempts=0):
    """Build the body of a download-complete/failed notification.

    Lives here rather than in api.py so it can be tested without triggering
    api.py's import-time side effects (worker threads, cloudscraper, DB).

    ``dest_filename`` is absent for browser-extension grabs, so fall back to the
    resolved path before giving up and calling it "Unknown file".

    ``attempts`` is the number of automatic retries already spent. Saying so
    distinguishes "this mirror hiccuped once" from "CLU tried for twenty minutes
    and this one is genuinely dead", which is the whole point of holding the
    failure push back until the retries are exhausted.
    """
    name = dest_filename
    if not name and file_path:
        name = os.path.basename(file_path)
    lines = [name or "Unknown file"]
    if provider:
        lines.append(f"Source: {provider}")
    if error:
        lines.append(f"Error: {redact_url(error)}")
    try:
        attempts = int(attempts)
    except (TypeError, ValueError):
        attempts = 0
    if attempts == 1:
        lines.append("Gave up after 1 automatic retry")
    elif attempts > 1:
        lines.append(f"Gave up after {attempts} automatic retries")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Destination-name reservation
# ---------------------------------------------------------------------------

# The claim marker's extension. It must contain ".crdownload": WATCH is the
# download directory, and monitor.py's _is_temporary_download_file() matches
# ".crdownload" anywhere in a name, so a marker wearing it is invisible to the
# monitor and is reaped by the orphan sweep if a crash ever leaks one. A plain
# ".claim" would be picked up and moved to TARGET as if it were a comic.
CLAIM_SUFFIX = ".claim.crdownload"

# Enough room for a pathological pile-up, but bounded so a directory that
# somehow cannot be written to can never spin forever.
_MAX_CLAIM_CANDIDATES = 1000


_MAX_DOWNLOAD_NAME_BYTES = 200


def safe_download_filename(name):
    """Reduce a download's name to a single file name inside its directory.

    The name comes from the remote server (``Content-Disposition``, the URL
    path, MEGA's file attributes) or from an unauthenticated ``/download``
    request, and was joined onto the download directory as-is -- so a header
    of ``filename="../../app/x.py"`` (percent-encoded or not) wrote the body
    wherever the service account could create a file (GHSA-f7j2-w7wv-3xp4).

    Only the last segment survives, with either separator, a drive prefix,
    control characters and ``.``/``..`` gone. What is left goes through the
    character map (``core.filename_chars``, the one sanitizer for a name CLU
    writes to disk), exactly as a folder name does in
    ``helpers.sanitize_path_segment``: a filesystem-hostile character such as
    ``<``, ``>``, ``"`` or ``|`` is removed (``:`` becomes `` -`` under the
    default map). The result is capped well under NAME_MAX so a hostile length
    cannot push every candidate into ``OSError``. Ordinary comic names
    ("Batman 001 (2024).cbz", "Devil's Due #1 & More.cbz") come through
    unchanged -- the File Manager shows them, so this is not ``secure_filename``.

    The segment is cut *before* the map runs: the map removes ``/`` and ``\\``,
    so mapping first would fuse ``../../x.py`` into one name instead of
    reducing it to ``x.py``.
    """
    from core.filename_chars import apply_char_map, load_char_map

    name = "" if name is None else str(name)
    name = "".join(c for c in name if c >= " " and c != "\x7f")
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = os.path.splitdrive(name)[1].strip()
    if name:
        name = apply_char_map(name, load_char_map()).strip()
    if name in ("", ".", ".."):
        import uuid
        return f"download_{uuid.uuid4().hex}"

    if len(name.encode("utf-8")) > _MAX_DOWNLOAD_NAME_BYTES:
        base, ext = os.path.splitext(name)
        if len(ext.encode("utf-8")) > 16:
            base, ext = name, ""
        budget = _MAX_DOWNLOAD_NAME_BYTES - len(ext.encode("utf-8"))
        base = base.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip()
        name = (base or "download") + ext
    return name


def claim_download_path(dl_dir, filename):
    """Reserve a free destination name in *dl_dir*, atomically.

    Returns ``(final_path, claim_path)``. The claim is a zero-length marker file
    that exists until :func:`release_download_claim` removes it; a second thread
    computing the same name fails ``O_EXCL`` against it and steps to the next
    candidate.

    This replaces a bare ``while os.path.exists(final): bump the counter`` loop.
    That test only ever looked at the *finished* ``.cbz``, which does not exist
    while a download is running -- so with three worker threads two downloads
    picked the same name within one second, wrote into the same temp file, and
    the loser died with "Temp file not found" when the winner renamed it away.

    The claim is on the destination name rather than the per-attempt temp file:
    the temp name carries the attempt number, so claiming it would release and
    re-take the reservation on every retry and reopen the same window.

    *filename* is reduced to one bare segment first (:func:`safe_download_filename`):
    every caller passes a name that came from somewhere it does not control.
    """
    filename = safe_download_filename(filename)
    base, ext = os.path.splitext(filename)
    for counter in range(_MAX_CLAIM_CANDIDATES):
        candidate = filename if counter == 0 else f"{base}_{counter}{ext}"
        final_path = os.path.join(dl_dir, candidate)
        # A completed file of this name is not ours to overwrite.
        if os.path.exists(final_path):
            continue
        claim_path = final_path + CLAIM_SUFFIX
        try:
            fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue          # another download holds this name
        except OSError:
            break             # not a naming problem -- stop guessing
        os.close(fd)
        return final_path, claim_path

    # Every candidate was taken (or the directory refused us). A unique name
    # beats failing the download outright.
    import uuid
    final_path = os.path.join(dl_dir, f"{base}_{uuid.uuid4().hex[:8]}{ext}")
    claim_path = final_path + CLAIM_SUFFIX
    try:
        os.close(os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except OSError:
        pass
    return final_path, claim_path


def release_download_claim(claim_path):
    """Drop a reservation taken by :func:`claim_download_path`.

    Always safe to call, including with ``None`` and after the marker is gone --
    it runs on every download's way out, success or failure.
    """
    if not claim_path:
        return
    try:
        os.remove(claim_path)
    except OSError:
        pass
