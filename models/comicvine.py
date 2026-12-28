"""
ComicVine API integration for comic metadata retrieval.

This module provides functions to search for and retrieve comic metadata from ComicVine API,
including volume (series) search, issue search, and metadata mapping to ComicInfo.xml format.
"""

from core.app_logging import app_logger
from datetime import datetime, date
from typing import Optional, Dict, List, Any, Tuple
import os
import re
import threading
import time
from pathlib import Path
from cbz_ops.rename import rename_comic_from_metadata
from core.provider_client import (
    AuthLockout, GuardedClient, LibraryClient, QuotaLatch, Verdict,
)

try:
    from simyan.comicvine import Comicvine
    SIMYAN_AVAILABLE = True
except ImportError:
    SIMYAN_AVAILABLE = False

# Simyan <= 3.1 exposes the ComicvineResource enum used by the deprecated
# Comicvine.search(); 4.0 removed both. Kept only for the legacy fallback in
# _raw_search -- it must never gate SIMYAN_AVAILABLE, or one dead name disables
# the whole ComicVine integration (issue #565).
try:
    from simyan.comicvine import ComicvineResource
except ImportError:
    ComicvineResource = None

# Simyan's typed rate-limit error, when this version exposes one. Guarded
# because simyan may be absent entirely, and the module has been renamed across
# releases -- _is_rate_limit_error falls back to message matching either way.
try:
    from simyan.errors import RateLimitError as _SimyanRateLimitError
    _RATE_LIMIT_ERROR_TYPES = (_SimyanRateLimitError,)
except ImportError:
    _RATE_LIMIT_ERROR_TYPES = ()

# Simyan raises this for an HTTP 401: ComicVine rejected the API key.
try:
    from simyan.errors import AuthenticationError as _SimyanAuthenticationError
    _AUTH_ERROR_TYPES = (_SimyanAuthenticationError,)
except ImportError:
    _AUTH_ERROR_TYPES = ()


def _get_cv_request_timeout() -> int:
    """Per-request timeout (seconds) for the Simyan ComicVine client.

    Bounds each HTTP call so a slow/unresponsive ComicVine can't stall the
    worker indefinitely. Overridable via the COMICVINE_TIMEOUT env var.
    """
    try:
        return int(os.environ.get("COMICVINE_TIMEOUT", "20"))
    except (ValueError, TypeError):
        return 20


CV_REQUEST_TIMEOUT = _get_cv_request_timeout()


def _cv_cache_dir() -> str:
    """Writable directory for Simyan's cache/ratelimit SQLite files.

    Simyan 3.x always caches and defaults to ``$HOME/.cache``, which doesn't exist
    for the container's non-root user and can't be created by it (issue #396).
    Shares its resolution with Mokkari's cache via ``helpers.provider_cache`` so
    the two can't drift apart.
    """
    from helpers.provider_cache import provider_cache_dir

    return provider_cache_dir("simyan")


def _make_cv_client(api_key: str):
    """Construct a Simyan ComicVine client with an explicit request timeout.

    Handles both the modern and legacy Simyan constructor signatures:

    * Modern Simyan (3.x) accepts ``user_agent`` and no longer takes a ``cache``
      argument (caching is configured via ``cache_path``). Passing ``cache=None``
      to it raises ``TypeError``.
    * Legacy Simyan accepts ``cache`` but not ``user_agent``; there the browser
      User-Agent is patched onto the underlying session instead, and ``cache=None``
      disables caching so no cache directory is needed.

    A browser-like User-Agent is set either way so ComicVine (fronted by
    Cloudflare) doesn't reject the default ``Simyan/x`` User-Agent with a 403
    from some hosts.

    Both ``cache_path`` and ``ratelimit_path`` must be passed: each defaults to
    ``get_cache_root() / ...``, which creates a directory under ``$HOME``. Passing
    both short-circuits that and keeps the client independent of ``$HOME``.

    Prefer :func:`get_cv_client` over calling this directly — every client owns a
    background limiter thread and SQLite connections that are never released.
    """
    from models.providers.base import DEFAULT_PROVIDER_USER_AGENT

    # Modern Simyan: no `cache` kwarg, native `user_agent` support.
    client = None
    try:
        cache_dir = Path(_cv_cache_dir())
        client = Comicvine(
            api_key=api_key,
            timeout=CV_REQUEST_TIMEOUT,
            user_agent=DEFAULT_PROVIDER_USER_AGENT,
            cache_path=cache_dir / "cache.sqlite",
            ratelimit_path=cache_dir / "ratelimits.sqlite",
        )
    except TypeError:
        pass

    if client is None:
        # Legacy Simyan: takes `cache`, no `user_agent` — patch the session after.
        client = Comicvine(api_key=api_key, cache=None, timeout=CV_REQUEST_TIMEOUT)
        try:
            client._session.headers.update(
                {"User-Agent": DEFAULT_PROVIDER_USER_AGENT}
            )
        except Exception:
            pass

    _apply_max_delay(client)
    return client


def _cv_max_delay() -> float:
    """Longest a request may wait inside Simyan's own rate limiter.

    Simyan builds its session with ``max_delay=timeout * 2`` (40s by default).
    Once the client is shared process-wide its ``per_hour=200`` bucket actually
    engages, and a saturated bucket makes ``LimiterMixin.send`` raise rather
    than wait past ``max_delay``. Raising the ceiling lets a long sweep ride out
    a full bucket instead of failing. Never unbounded — a live web request must
    not hang forever. Overridable via ``COMICVINE_MAX_DELAY``.
    """
    try:
        return max(0.0, float(os.environ.get("COMICVINE_MAX_DELAY", "60")))
    except (ValueError, TypeError):
        return 60.0


def _apply_max_delay(client) -> None:
    """Best-effort ``max_delay`` bump on a Simyan client's limiter session."""
    try:
        client._session.max_delay = _cv_max_delay()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Shared client cache
#
# Every Simyan client is a CachedLimiterSession: constructing one spins up a
# background pyrate_limiter Leaker thread plus SQLite connections for the HTTP
# cache and the rate-limit bucket, and nothing ever releases them. Building one
# per call (which every function here used to do) leaked a thread and two
# connections per series during a library sweep, and left N independent buckets
# racing each other past ComicVine's limit -- the "Slow down cowboy" rejections.
#
# One shared client per key fixes both: Simyan's own per_second/per_hour budget
# finally accumulates real state, and the thread/connection count stays flat.
# Mirrors models.metron._SESSION_CACHE.
# ---------------------------------------------------------------------------

_CV_CLIENT_CACHE: Dict[str, Any] = {}
_CV_CLIENT_CACHE_LOCK = threading.Lock()


def get_cv_client(api_key: str) -> "ComicVineClient":
    """Return the process-shared ``ComicVineClient`` for ``api_key``.

    Its methods carry Simyan's names and run under the call policy; the Simyan
    client itself stays private to this module.

    Clients are cached and reused across calls and threads. A shared
    ``CachedLimiterSession`` is safe to use concurrently: Simyan writes
    ``headers``/``params`` once at construction and only reads them afterwards,
    urllib3's pool manager is thread-safe, ``requests_cache`` keeps thread-local
    connections, and ``pyrate_limiter``'s SQLite bucket guards itself with a
    lock. One shared bucket is strictly safer than the racing per-call buckets
    it replaces.
    """
    with _CV_CLIENT_CACHE_LOCK:
        client = _CV_CLIENT_CACHE.get(api_key)
        if client is not None:
            return client

    client = ComicVineClient(_make_cv_client(api_key))

    with _CV_CLIENT_CACHE_LOCK:
        # Another thread may have raced us for the same key; keep whichever won
        # so only one is ever cached, and close the loser's session so its
        # Leaker thread doesn't outlive it.
        winner = _CV_CLIENT_CACHE.setdefault(api_key, client)
    if winner is not client:
        _close_cv_client(client)
    return winner


def _close_cv_client(client) -> None:
    """Release a Simyan client's limiter thread, cache and connection pool.

    ``LimiterMixin.close()`` is what stops the background Leaker thread and
    closes the SQLite buckets; without it, dropping a client from the cache
    leaks exactly what the cache exists to prevent.
    """
    try:
        client._library._session.close()
    except Exception:
        pass


def invalidate_cv_client_cache() -> None:
    """Drop all cached ComicVine clients, closing their sessions.

    Used when the API key changes and by tests for isolation.
    """
    with _CV_CLIENT_CACHE_LOCK:
        clients = list(_CV_CLIENT_CACHE.values())
        _CV_CLIENT_CACHE.clear()
    for client in clients:
        _close_cv_client(client)


def _cv_retry_config():
    """Retry budget for ComicVine rate-limit rejections.

    ``COMICVINE_RATE_LIMIT_RETRIES`` — extra attempts after the first (default 3).
    ``COMICVINE_RATE_LIMIT_BACKOFF`` — base seconds, scaled linearly per retry
    (default 5 → waits of 5s, 10s, 15s).
    """
    try:
        retries = int(os.environ.get("COMICVINE_RATE_LIMIT_RETRIES", "3"))
    except (ValueError, TypeError):
        retries = 3
    try:
        backoff = float(os.environ.get("COMICVINE_RATE_LIMIT_BACKOFF", "5"))
    except (ValueError, TypeError):
        backoff = 5.0
    return max(0, retries), max(0.0, backoff)


def _cause_chain(exc):
    """``exc`` and each ``__cause__`` below it, stopping on a cycle."""
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _is_rate_limit_error(exc) -> bool:
    """True when a Simyan/ComicVine error is a rate-limit rejection.

    Three shapes have to be recognised:

    * ComicVine's own status text "Rate limit exceeded. Slow down cowboy.",
      which Simyan surfaces as a ServiceError. Matched on the message so we stay
      robust to Simyan's exception class names changing across versions.
    * Simyan's typed ``RateLimitError`` (HTTP 429/420).
    * Simyan's own rate limiter refusing to wait any longer. That raises
      ``requests.exceptions.Timeout("Rate limit not cleared within max_delay=…")``,
      which ``Comicvine._get_request`` re-raises as the far less specific
      ``ServiceError("Service took too long to respond")``. The original is
      still on ``__cause__``, so walk the chain rather than matching that
      message directly — a genuine network timeout must stay a hard error.
      :func:`_limiter_refused` tells this shape apart from the other two.
    """
    for current in _cause_chain(exc):
        if 'rate limit' in str(current).lower():
            return True
        if _RATE_LIMIT_ERROR_TYPES and isinstance(current, _RATE_LIMIT_ERROR_TYPES):
            return True
    return False


def _limiter_refused(exc) -> bool:
    """True when Simyan's own limiter gave up waiting, without sending.

    Its per-second bucket never needs more than a second, so a wait past
    ``max_delay`` means the 200/hour bucket is spent -- an hourly quota, not a
    burst. Retrying it inside a sweep is one ``max_delay`` per series for an
    hour.
    """
    return any(
        'rate limit not cleared' in str(current).lower() for current in _cause_chain(exc)
    )


def _auth_rejected(exc) -> bool:
    return bool(_AUTH_ERROR_TYPES) and any(
        isinstance(current, _AUTH_ERROR_TYPES) for current in _cause_chain(exc)
    )


def _is_connection_error(exc) -> bool:
    import requests

    return any(
        isinstance(current, (requests.ConnectionError, requests.Timeout))
        for current in _cause_chain(exc)
    )


# ---------------------------------------------------------------------------
# Call policy (#704)
#
# Pacing is Simyan's: every Comicvine client is a CachedLimiterSession whose
# bucket (1/s, 200/h) is consulted on every HTTP send, each page of a list
# included. CLU used to take a second, per-*call* slot from its own 180/h
# limiter on top -- the #703 anti-pattern, where one list call of many pages
# cost one slot. That limiter is gone; this client adds what Simyan lacks: the
# auth lockout, the hourly quota latch and a bounded wait for web requests.
# ---------------------------------------------------------------------------

_auth_block = AuthLockout("comicvine", "ComicVine")
_hourly = QuotaLatch("ComicVine", "hourly")

# Longest a live web request waits for Simyan's bucket before giving up.
_CV_INTERACTIVE_WAIT = 10.0


class ComicVineUnavailable(Exception):
    """A ComicVine call was skipped: lockout, spent quota, or a busy bucket."""


class ComicVineBusy(ComicVineUnavailable):
    """Simyan's bucket would keep a live web request waiting too long."""


def auth_blocked() -> bool:
    """True while ComicVine has rejected the saved API key."""
    return _auth_block.blocked()


def clear_auth_block() -> None:
    _auth_block.clear()


def latch_auth_failure(status: Optional[int], detail: str = "", context: str = "") -> None:
    _auth_block.latch(status, detail, context)


def log_cv_failure(message: str, exc, level: str = "error") -> None:
    """Log a failed ComicVine lookup, quietly when it was only skipped.

    While the lockout or the hourly quota is latched every call fails at once,
    so a sweep would log one ERROR per item in seconds; the latch has already
    announced the condition once, on its transition. A real failure keeps
    ``level``.
    """
    if isinstance(exc, ComicVineUnavailable) and not isinstance(exc, ComicVineBusy):
        app_logger.debug(message)
    else:
        getattr(app_logger, level)(message)


def paused_reason() -> Optional[str]:
    """Why ComicVine calls are being skipped right now, for a user-facing message."""
    return _cv_policy.paused_reason()


def _bucket_wait_seconds(slots: int = 1) -> float:
    """Seconds until ``slots`` more requests fit Simyan's bucket, taking none.

    ``Bucket.waiting()`` answers only after a put has failed, so this reads the
    bucket directly: for each rate, the item ``limit - slots`` places back from
    the newest must age out of the window first. Every client shares the one
    ``comicvine`` bucket, so any cached client's view will do. 0 when no client
    exists yet, or the bucket cannot be read.
    """
    with _CV_CLIENT_CACHE_LOCK:
        clients = list(_CV_CLIENT_CACHE.values())
    worst = 0.0
    for client in clients[:1]:
        try:
            session = client._library._session
            bucket = session.limiter.bucket_factory[session.bucket_name or "comicvine"]
            now = bucket.now()
            for rate in bucket.rates:
                if slots > rate.limit:
                    continue
                item = bucket.peek(rate.limit - slots)
                if item is None:
                    continue
                worst = max(worst, (item.timestamp + rate.interval - now) / 1000.0)
        except Exception as e:
            app_logger.debug(f"ComicVine rate-limit bucket unreadable: {e}")
    return worst


def hourly_wait_seconds(slots: int = 1) -> float:
    """Seconds until ``slots`` ComicVine requests could go: the latched quota
    or Simyan's bucket, whichever is later. Lets a long job say it is waiting
    instead of sitting silently inside a call."""
    return max(_hourly.remaining_seconds(), _bucket_wait_seconds(slots))


def _in_request() -> bool:
    try:
        from flask import has_request_context

        return has_request_context()
    except Exception:
        return False


class _ComicVinePolicy(GuardedClient):
    """ComicVine's half of the shared call policy: how to read its errors."""

    def __init__(self):
        super().__init__("ComicVine", _auth_block, _hourly)
        self._tls = threading.local()

    @property
    def max_retries(self):
        retries, _ = _cv_retry_config()
        return retries + 1

    def _retry_wait(self, wait, attempt):
        # Simyan's bucket does not learn from a 420 ("Slow down cowboy" is not
        # in its limit_statuses), so this sleep is the only back-off there is.
        _, backoff = _cv_retry_config()
        return backoff * (attempt + 1)

    def _gate(self):
        blocking = getattr(self._tls, "blocking", None)
        interactive = (not blocking) if blocking is not None else _in_request()
        if not interactive:
            return
        wait = _bucket_wait_seconds()
        if wait > _CV_INTERACTIVE_WAIT:
            raise ComicVineBusy(
                f"ComicVine's request budget frees up in about {wait:.0f}s"
            )

    def _classify(self, exc):
        self._tls.last_error = exc
        if isinstance(exc, ComicVineBusy):
            return Verdict.error()
        if _auth_rejected(exc):
            return Verdict.auth(401, str(exc))
        if _limiter_refused(exc):
            return Verdict.quota(max(_bucket_wait_seconds(), 60.0))
        if _is_rate_limit_error(exc):
            return Verdict.retry(1.0)  # scaled by _retry_wait
        if 'resource not found' in str(exc).lower():
            return None  # a miss, not a fault; callers handle it
        if _is_connection_error(exc):
            return Verdict.connection()
        if type(exc).__module__.startswith("simyan"):
            return Verdict.error()
        return None


_cv_policy = _ComicVinePolicy()
_FAILED = object()


if os.environ.get("COMICVINE_RATE_LIMIT_PER_HOUR"):
    app_logger.warning(
        "COMICVINE_RATE_LIMIT_PER_HOUR is no longer used: ComicVine is paced by "
        "Simyan's own per-request limiter (200/hour)"
    )


# Simyan's public read methods: 3.0's, plus the per-resource ``search_*s``
# later versions add. tests/unit/test_provider_calls_guarded.py asserts every
# read the installed Simyan has is listed here.
_SIMYAN_READS = frozenset({
    "get_character", "get_concept", "get_creator", "get_issue", "get_item",
    "get_location", "get_origin", "get_power", "get_publisher", "get_story_arc",
    "get_team", "get_volume", "list_characters", "list_concepts",
    "list_creators", "list_issues", "list_items", "list_locations",
    "list_origins", "list_powers", "list_publishers", "list_story_arcs",
    "list_teams", "list_volumes", "search", "search_characters",
    "search_concepts", "search_creators", "search_issues", "search_items",
    "search_locations", "search_origins", "search_powers", "search_publishers",
    "search_story_arcs", "search_teams", "search_volumes",
})


class ComicVineClient(LibraryClient):
    """A Simyan ``Comicvine`` client whose methods run under the call policy.

    ``get_cv_client(key)`` hands these out. Every method has Simyan's name
    (``cv.get_volume(id)``, ``cv.list_issues(params=...)``) and keeps the
    contract ComicVine callers have always relied on: it returns the result
    or **raises**.

    * A burst rejection ("Slow down cowboy", 429/420) is retried with a linear
      back-off (``COMICVINE_RATE_LIMIT_RETRIES`` / ``_BACKOFF``); after the
      last attempt the rejection itself is raised.
    * Simyan's limiter refusing past ``max_delay`` latches the hourly quota.
      Every later call is skipped with ``ComicVineUnavailable`` until it
      resets, instead of waiting ``max_delay`` per call for an hour.
    * A 401 latches the auth lockout; every later call is skipped the same way
      until the key is changed, tested, or re-enabled.
    * Inside a web request (or ``using(blocking=False)``) a call that would wait
      more than ``_CV_INTERACTIVE_WAIT`` for Simyan's bucket raises
      ``ComicVineBusy`` instead.
    * Any other error raises immediately.
    """

    READ_METHODS = _SIMYAN_READS

    def __init__(self, library, options=None):
        super().__init__(library, _cv_policy, options)

    def _run(self, fn, context: str):
        tls = _cv_policy._tls
        tls.blocking = self._options.blocking
        tls.last_error = None
        try:
            result = _cv_policy.call(fn, f"on {context}", _FAILED, raise_api_errors=True)
        finally:
            tls.blocking = None
        if result is not _FAILED:
            return result
        last = getattr(tls, "last_error", None)
        if last is not None:
            raise last
        raise ComicVineUnavailable(
            f"{paused_reason() or 'ComicVine is unavailable'}; skipped {context}"
        )

    def search_resource(self, resource: str, query: str, max_results: Optional[int] = None):
        """Search one resource ("volume", "story_arc"...), across Simyan versions;
        see :func:`_raw_search`."""
        library = self._library
        context = self._options.context or f"{resource} search {query!r}"
        return self._run(
            lambda: _raw_search(library, resource, query, max_results), context
        )


def _raw_search(cv, resource: str, query: str, max_results: Optional[int] = None):
    """Search one ComicVine resource on a raw Simyan client, across versions.

    Callers go through ``ComicVineClient.search_resource``; only
    ``check_api_key``, the connection test's deliberate bypass, calls this
    directly.

    Simyan 3.1 added per-resource ``search_<plural>()`` methods and deprecated
    ``search(resource=...)``; 4.0 removed ``search()`` and the
    ``ComicvineResource`` enum outright (issue #565). ``resource`` is the
    singular snake_case name -- "volume", "story_arc" -- and both pluralize
    with a bare "s".

    ``max_results`` is passed through only when given, so callers that want
    Simyan's default (500) keep it. Note what that default costs: Simyan
    paginates until it has that many, and ComicVine's /search/ returns a small
    page, so an uncapped search is dozens of HTTP requests against a 200/hour
    bucket -- cap it for anything that only needs to know the call works.
    """
    modern = getattr(cv, f"search_{resource}s", None)
    if callable(modern):
        if max_results is None:
            return modern(query)
        return modern(query, max_results=max_results)

    if ComicvineResource is None:
        raise RuntimeError(
            f"Simyan exposes neither search_{resource}s() nor ComicvineResource"
        )
    kwargs = {} if max_results is None else {"max_results": max_results}
    return cv.search(
        resource=getattr(ComicvineResource, resource.upper()), query=query, **kwargs
    )


def check_api_key(api_key: str, record: bool = False):
    """Verify a ComicVine API key with one cheap request.

    Returns ``(is_valid, error)``. The one path that runs while the auth
    lockout is latched: a user who fixed their key must be able to prove it.
    With ``record`` (the saved key's connection test) a pass clears the
    lockout and a 401 latches it; an unsaved probe records nothing.

    Deliberately *not* routed through the call policy. A credential
    check has to answer while the user watches the settings page, and retrying
    a saturated rate-limit bucket three times at ``max_delay`` (60s each) turns
    a failed test into minutes of silence before an unhelpful verdict.

    ``max_results=1`` keeps it to a single HTTP request. Checking via a plain
    search spent up to 500 results' worth of pagination per click, which on its
    own could exhaust Simyan's 200/hour bucket and then report the exhaustion
    as the credentials being bad.
    """
    if not SIMYAN_AVAILABLE:
        return False, "Simyan library not installed"

    try:
        cv = get_cv_client(api_key)
        _raw_search(cv._library, "volume", "Batman", max_results=1)
    except Exception as e:
        app_logger.error(f"ComicVine credential check failed: {e}")
        if record and _auth_rejected(e):
            latch_auth_failure(401, str(e), "testing the API key")
        return False, str(e)
    if record:
        clear_auth_block()
    return True, None


def is_simyan_available() -> bool:
    """Check if the Simyan library is available."""
    return SIMYAN_AVAILABLE


def is_comicvine_configured(app=None):
    """Check if ComicVine API key is present in Flask app config.

    Args:
        app: Flask app instance. If None, uses current_app (requires app context).

    Returns:
        True if the API key is configured.
    """
    if app is None:
        from flask import current_app
        config = current_app.config
    else:
        config = app.config
    return bool(config.get("COMICVINE_API_KEY", "").strip())


def get_cv_api_key(app=None):
    """Return the ComicVine API key string, or None if not configured.

    Args:
        app: Flask app instance. If None, uses current_app (requires app context).
    """
    if app is None:
        from flask import current_app
        config = current_app.config
    else:
        config = app.config
    key = config.get("COMICVINE_API_KEY", "").strip()
    return key if key else None


def fetch_cv_arcs(api_key, search=None):
    """Browse or search ComicVine story arcs.

    Args:
        api_key: ComicVine API key
        search: Optional search query string

    Returns:
        List of arc dicts with id, name, description, issue_count, publisher
    """
    if not SIMYAN_AVAILABLE:
        app_logger.error("Simyan library not installed")
        return []

    try:
        cv = get_cv_client(api_key)
        if search:
            arcs = cv.using(context=f"story arc search '{search}'").search_resource(
                "story_arc", search
            )
        else:
            arcs = cv.using(context="story arc list").list_story_arcs(max_results=500)

        if not arcs:
            return []

        results = []
        for arc in arcs:
            desc = None
            if hasattr(arc, 'description') and arc.description:
                desc = re.sub(r'<[^>]+>', '', arc.description).strip()
                if len(desc) > 200:
                    desc = desc[:200] + '...'

            results.append({
                "id": arc.id,
                "name": arc.name,
                "description": desc,
                "issue_count": getattr(arc, 'issue_count', None) or getattr(arc, 'count_of_issues', None),
                "publisher": arc.publisher.name if hasattr(arc, 'publisher') and arc.publisher else None,
            })
        return results

    except Exception as e:
        log_cv_failure(f"Error fetching CV story arcs: {e}", e)
        return []


def fetch_cv_arc_detail(api_key, arc_id):
    """Get full story arc detail with issue list.

    Args:
        api_key: ComicVine API key
        arc_id: ComicVine story arc ID

    Returns:
        Dict with arc info and issues list, or None on failure
    """
    if not SIMYAN_AVAILABLE:
        return None

    try:
        cv = get_cv_client(api_key)
        arc = cv.using(context=f"story arc detail {arc_id}").get_story_arc(arc_id)
        if not arc:
            return None

        issues = []
        if hasattr(arc, 'issues') and arc.issues:
            for issue in arc.issues:
                issues.append({"id": issue.id, "name": issue.name})

        return {
            "id": arc.id,
            "name": arc.name,
            "description": getattr(arc, 'description', None),
            "issues": issues,
            # The cheap half of a sync. This one call already knows the arc's
            # membership and when CV last touched it, so an unchanged arc costs
            # one request instead of the one-per-issue that fetch_cv_arc_issues
            # below has to make. See core.reading_list_sync.comicvine_arc_token.
            "date_last_updated": str(getattr(arc, 'date_last_updated', '') or ''),
        }

    except Exception as e:
        log_cv_failure(f"Error fetching CV story arc {arc_id}: {e}", e)
        return None


def fetch_cv_arc_issues(api_key, arc_id):
    """Resolve full issue data for a CV story arc (for import).

    Each issue in a story arc only has id/name. This fetches each issue
    individually to get volume name, issue number, and year for matching.

    Args:
        api_key: ComicVine API key
        arc_id: ComicVine story arc ID

    Returns:
        List of dicts with series_name, issue_number, volume_id,
        volume_year, cover_date
    """
    if not SIMYAN_AVAILABLE:
        return []

    try:
        detail = fetch_cv_arc_detail(api_key, arc_id)
        if not detail or not detail.get('issues'):
            return []

        cv = get_cv_client(api_key)
        resolved = []

        # One request per issue in the arc, so this loop alone can exhaust the
        # hourly budget -- it has to go through the throttle like everything else.
        for i, entry in enumerate(detail['issues']):
            try:
                issue = cv.using(
                    context=f"arc {arc_id} issue {entry['id']}"
                ).get_issue(entry['id'])
                if not issue:
                    continue

                series_name = ''
                volume_id = None
                start_year = None
                if hasattr(issue, 'volume') and issue.volume:
                    series_name = issue.volume.name or ''
                    volume_id = getattr(issue.volume, 'id', None)
                    # start_year belongs to the VOLUME, not the issue. Reading
                    # it off the issue always produced None, so every CV arc
                    # entry was imported with no year at all.
                    start_year = getattr(issue.volume, 'start_year', None)

                issue_number = str(getattr(issue, 'number', '') or '')
                cover_date = getattr(issue, 'cover_date', None) or getattr(
                    issue, 'store_date', None)

                resolved.append({
                    'series_name': series_name,
                    'issue_number': issue_number,
                    # The ComicVine issue id: an exact match against
                    # file_index.ci_cvid when the file was tagged from CV.
                    'issue_id': entry['id'],
                    # The ComicVine volume id, NOT a year -- keep the two
                    # apart, the importer used to pass this into a year slot.
                    'volume_id': str(volume_id) if volume_id else None,
                    'volume_year': str(start_year) if start_year else None,
                    'cover_date': cover_date,
                })

                if (i + 1) % 10 == 0:
                    app_logger.info(f"CV arc {arc_id}: resolved {i + 1}/{len(detail['issues'])} issues")

            except Exception as e:
                log_cv_failure(f"CV arc {arc_id}: failed to resolve issue {entry['id']}: {e}", e, "warning")
                # Still add a partial entry using the name from the arc
                resolved.append({
                    'series_name': entry.get('name', ''),
                    'issue_number': '',
                    'volume_id': None,
                    'volume_year': None,
                    'cover_date': None,
                })

        return resolved

    except Exception as e:
        log_cv_failure(f"Error resolving CV arc issues for {arc_id}: {e}", e)
        return []


def volume_search_variants(series_name: str) -> List[str]:
    """Query forms to try against ComicVine's search endpoint, in order.

    ComicVine's search is a keyword match over the volume name: a word in the
    query that the volume's name does not contain removes that volume from the
    results entirely. Filenames routinely carry a stray article or connective
    that the catalogue does not -- "Red Range Pirates of the Fireworld 001
    (2025).cbz" against ComicVine's "Red Range: Pirates of Fireworld" -- and the
    verbatim query then returns *nothing at all*, so the cascade in
    routes/metadata.py moves on to the next provider as though the series were
    absent rather than offering it for selection.

    The relaxed variant drops the stopwords in ``models.gcd.STOPWORDS`` -- the
    same list the GCD progressive search has always used for its ``tokenized``
    tier, which is why GCD finds titles like this one and ComicVine does not.
    Every content word is kept, so this can only widen a search that found
    nothing; it never truncates the title down to a franchise name, which is
    how an unrelated volume would get auto-selected downstream.
    """
    if not series_name:
        return []

    variants = [series_name]

    from models.gcd import tokens_for_all_match
    _, tokens = tokens_for_all_match(series_name)
    if tokens:
        relaxed = " ".join(tokens)
        if relaxed.lower() != series_name.strip().lower():
            variants.append(relaxed)

    return variants


def volume_name_matches(series_name: str, volume_name: str) -> bool:
    """Whether ``volume_name`` confidently satisfies a search for ``series_name``.

    Compares the two on *content tokens* -- punctuation normalised away and
    stopwords dropped -- so "Red Range Pirates of the Fireworld" matches
    ComicVine's "Red Range: Pirates of Fireworld", and so a search word can no
    longer be satisfied by appearing *inside* a longer word ("Wolverine"
    silently matching "Wolverines" was a confident auto-tag of the wrong
    series).

    Subset rather than equality: a search name is often a prefix of the
    catalogue's fuller title, and the caller only reaches here with candidates
    the provider already considered relevant.
    """
    from models.gcd import tokens_for_all_match

    _, search_tokens = tokens_for_all_match(series_name or "")
    if not search_tokens:
        return False
    _, volume_tokens = tokens_for_all_match(volume_name or "")
    return set(search_tokens).issubset(set(volume_tokens))


# ComicVine opens a collected edition's volume description by saying so:
# "Trade paperback collection of ...", "Collects issues #1-6", "Hardcover ...".
_COLLECTED_DESCRIPTION = re.compile(
    r'trade\s*paperback|\bTPB\b|\bcollect(?:s|ed|ing|ion)\b|hard\s*cover|'
    r'\bomnibus\b|graphic\s+novel',
    re.IGNORECASE,
)
# ...and the single issues point the other way: "Collected in Giant Monster",
# "later collected as a trade paperback". Those phrases describe the floppies.
_COLLECTED_ELSEWHERE = re.compile(
    r'\bcollected\s+(?:in|as|into)\b.*', re.IGNORECASE | re.DOTALL
)
# Only the opening is read: a floppy's description often mentions its trade
# further down.
_DESCRIPTION_LEAD_CHARS = 160


def _volume_year(volume: Dict[str, Any]) -> Optional[int]:
    """``start_year`` as an int. The local dump stores it as TEXT ("2007")."""
    try:
        return int(str(volume.get('start_year')).strip()[:4])
    except (TypeError, ValueError):
        return None


def _volume_issue_count(volume: Dict[str, Any]) -> Optional[int]:
    try:
        return int(volume.get('count_of_issues'))
    except (TypeError, ValueError):
        return None


def looks_collected(volume: Dict[str, Any]) -> bool:
    """Whether a ComicVine volume looks like a collected edition or a one-shot.

    A single-issue volume counts: that is the shape ComicVine gives a trade
    ("Giant Monster" (2007), one issue named "TPB/HC") as well as a true
    one-shot, and a file with no issue number is one of the two.
    """
    if _volume_issue_count(volume) == 1:
        return True
    text = re.sub(r'<[^>]+>', ' ', volume.get('description') or '')
    lead = _COLLECTED_ELSEWHERE.sub('', text.strip()[:_DESCRIPTION_LEAD_CHARS])
    return bool(_COLLECTED_DESCRIPTION.search(lead))


def rank_volume_candidates(
    series_name: str,
    volumes: List[Dict[str, Any]],
    year: Optional[int] = None,
    collected: bool = False,
) -> List[Dict[str, Any]]:
    """The volumes that confidently name ``series_name``, best first.

    Replaces "the first volume in list order whose name contains every search
    word", where the order was whatever the source sorted by -- most issues
    first for the local dump, closest start year for the API. Two volumes
    named exactly "Giant Monster" (the 2005 mini-series and the 2007 trade)
    were then separated by nothing but that sort. In order:

    1. an exact content-token name match before a longer title that merely
       contains the words ("Giant Monster" before "Giant Monster Tales");
    2. a volume that started in the file's year;
    3. when the file looks like a collected edition (a TPB/HC marker, or no
       issue number at all), a volume that looks collected;
    4. the closest start year;
    5. the most issues -- the local dump's old tie-break.

    Volumes that fail ``volume_name_matches`` are left out; the caller decides
    what to do when nothing is left (ask the user).
    """
    from models.gcd import tokens_for_all_match

    _, search_tokens = tokens_for_all_match(series_name or "")
    search_set = set(search_tokens)

    def key(vol):
        _, vol_tokens = tokens_for_all_match(vol.get('name') or "")
        exact = set(vol_tokens) == search_set
        vol_year = _volume_year(vol)
        count = _volume_issue_count(vol)
        return (
            0 if exact else 1,
            0 if (year and vol_year == year) else 1,
            0 if (collected and looks_collected(vol)) else 1,
            abs(vol_year - year) if (year and vol_year) else 9999,
            -(count or 0),
        )

    matching = [v for v in volumes if volume_name_matches(series_name, v.get('name'))]
    return sorted(matching, key=key)


def search_volumes(api_key: str, series_name: str, year: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Search for comic volumes (series) on ComicVine.

    Args:
        api_key: ComicVine API key
        series_name: Name of the series to search for
        year: Optional year to filter/rank results

    Returns:
        List of volume dictionaries with id, name, start_year, publisher info

    Raises:
        Exception: If API request fails
    """
    if not SIMYAN_AVAILABLE:
        raise Exception("Simyan library not installed. Install with: pip install simyan")

    try:
        app_logger.info(f"Searching ComicVine for volume: '{series_name}' (year: {year})")

        # Initialize ComicVine API client
        cv = get_cv_client(api_key)

        # Search for volumes using fuzzy search. Retry on rate-limit so a burst
        # throttle doesn't force a premature failover to a lesser provider.
        #
        # Progressively relax the query rather than giving up on the verbatim
        # one: see volume_search_variants for why a filename's stray article
        # otherwise makes an indexed series look absent.
        volumes = None
        for query in volume_search_variants(series_name):
            volumes = cv.using(context=f"volume search '{query}'").search_resource(
                "volume", query
            )
            if volumes:
                if query != series_name:
                    app_logger.info(
                        f"No volumes for '{series_name}'; relaxed query '{query}' found "
                        f"{len(volumes)}"
                    )
                break

        if not volumes:
            app_logger.info(f"No volumes found for '{series_name}'")
            return []

        # Convert to simple dict format
        results = []
        for vol in volumes:
            # Get image URL and convert to string (Pydantic HttpUrl isn't JSON serializable)
            image_url = None
            if hasattr(vol, 'image') and vol.image and hasattr(vol.image, 'thumbnail'):
                image_url = str(vol.image.thumbnail) if vol.image.thumbnail else None

            vol_dict = {
                "id": vol.id,
                "name": vol.name,
                "start_year": getattr(vol, 'start_year', None),
                "publisher_name": vol.publisher.name if hasattr(vol, 'publisher') and vol.publisher else None,
                "count_of_issues": (getattr(vol, 'issue_count', None)
                                    or getattr(vol, 'count_of_issues', None)),
                "image_url": image_url,
                "description": getattr(vol, 'description', None)
            }
            # Truncate description if present
            if vol_dict["description"] and len(vol_dict["description"]) > 200:
                vol_dict["description"] = vol_dict["description"][:200] + "..."
            results.append(vol_dict)

        app_logger.info(f"Found {len(results)} volumes")

        # If year is provided, sort by closest year match
        if year:
            results = _rank_volumes_by_year(results, year)

        return results

    except Exception as e:
        log_cv_failure(f"Error searching ComicVine volumes: {str(e)}", e)
        raise


def _rank_volumes_by_year(volumes: List[Dict[str, Any]], target_year: int) -> List[Dict[str, Any]]:
    """
    Rank volumes by how close their start_year is to the target year.

    Args:
        volumes: List of volume dictionaries
        target_year: Target year to match

    Returns:
        Sorted list of volumes (closest year first)
    """
    def year_distance(vol):
        vol_year = _volume_year(vol)
        if vol_year is None:
            return 9999  # Put volumes without year at the end
        return abs(vol_year - target_year)

    return sorted(volumes, key=year_distance)


def get_issue_by_number(api_key: str, volume_id: int, issue_number: str, year: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Get a specific issue from a volume by issue number.

    Args:
        api_key: ComicVine API key
        volume_id: ComicVine volume ID
        issue_number: Issue number (can be "1", "12.1", etc.)
        year: Optional publication year for filtering

    Returns:
        Issue dictionary with metadata, or None if not found

    Raises:
        Exception: If API request fails
    """
    if not SIMYAN_AVAILABLE:
        raise Exception("Simyan library not installed. Install with: pip install simyan")

    try:
        app_logger.info(f"Searching for issue #{issue_number} in volume {volume_id} (year: {year})")

        # Initialize ComicVine API client
        cv = get_cv_client(api_key)

        # Get issues from the volume
        # Build filter string
        filter_str = f"volume:{volume_id},issue_number:{issue_number}"

        issues = cv.using(
            context=f"issue lookup volume:{volume_id} #{issue_number}"
        ).list_issues(params={"filter": filter_str})

        if not issues:
            app_logger.info(f"No issues found for volume {volume_id}, issue #{issue_number}")
            return None

        # If year is provided and multiple issues found, filter by year
        if year and len(issues) > 1:
            issues = [issue for issue in issues if _extract_year_from_date(issue.cover_date) == year]

        # If still multiple issues, take the first one
        if not issues:
            app_logger.info(f"No issues found matching year {year}")
            return None

        basic_issue = issues[0]

        # Fetch full issue details to get all metadata (credits, characters, etc.)
        issue = cv.using(context=f"issue detail {basic_issue.id}").get_issue(
            basic_issue.id
        )

        # Convert to dict format
        issue_dict = _issue_to_dict(issue)

        app_logger.info(f"Found issue: {issue_dict['name']} (ID: {issue_dict['id']})")

        return issue_dict

    except Exception as e:
        log_cv_failure(f"Error getting ComicVine issue: {str(e)}", e)
        raise


def get_issue_by_id(api_key: str, issue_id: int) -> Optional[Dict[str, Any]]:
    """
    Fetch one issue by its ComicVine issue id (the ``4000-<id>`` number).

    Returns the same dict as get_issue_by_number, or None when ComicVine
    returns nothing. Request failures raise, like get_issue_by_number.
    """
    if not SIMYAN_AVAILABLE:
        raise Exception("Simyan library not installed. Install with: pip install simyan")

    cv = get_cv_client(api_key)
    issue = cv.using(context=f"issue detail {issue_id}").get_issue(int(issue_id))
    if not issue:
        return None
    return _issue_to_dict(issue)


def _extract_year_from_date(date_str: Optional[str]) -> Optional[int]:
    """
    Extract year from a date string.

    Args:
        date_str: Date string in format "YYYY-MM-DD"

    Returns:
        Year as integer, or None if parsing fails
    """
    if not date_str:
        return None

    try:
        # Try parsing as YYYY-MM-DD
        date_obj = datetime.strptime(date_str, "%Y-%m-%d")
        return date_obj.year
    except (ValueError, TypeError):
        # Try extracting just the year
        try:
            return int(date_str.split("-")[0])
        except (ValueError, IndexError, AttributeError):
            return None


# ComicVine returns a creator's roles as ONE comma-joined string
# (GenericCreator.roles, aliased from the API's "role") -- e.g. "penciler, inker"
# or "writer, cover". Each token is matched independently so one creator can fill
# several ComicInfo buckets; matching the whole string with a first-match-wins
# chain silently dropped every credit but one.
#
# Order is significant: the first matcher a *token* hits wins for that token, so
# "cover" and "color" must precede the penciller group, otherwise "cover artist"
# and "color artist" would also land in Penciller.
_CV_ROLE_MATCHERS = (
    (("cover",), "cover_artists"),
    (("editor",), "editors"),
    (("translat",), "translators"),
    (("letter",), "letterers"),
    (("color", "colour"), "colorists"),
    (("ink", "finish", "embellish"), "inkers"),
    (("writer", "script", "plot", "story"), "writers"),
    (("pencil", "illustrat", "artist", "painter", "breakdown", "layout"), "pencillers"),
)

# Bucket names, in matcher order. Callers build their issue dicts from these.
CREDIT_BUCKETS = tuple(bucket for _, bucket in _CV_ROLE_MATCHERS)


def parse_creator_roles(creators: Any) -> Dict[str, List[str]]:
    """Bucket ComicVine person credits by ComicInfo role.

    Accepts either Simyan ``GenericCreator`` objects (``.name`` / ``.roles``) or
    plain dicts from the local SQLite dump (``{"name": ..., "role": ...}``), so
    the API and local-DB paths share one implementation.

    Names are de-duplicated per bucket and keep their original order. Role tokens
    matching no bucket are dropped.
    """
    buckets: Dict[str, List[str]] = {bucket: [] for bucket in CREDIT_BUCKETS}

    for credit in creators or []:
        if isinstance(credit, dict):
            name = credit.get('name')
            roles = credit.get('role') or credit.get('roles') or ''
        else:
            name = getattr(credit, 'name', None)
            if name is None:
                name = str(credit)
            roles = getattr(credit, 'roles', None) or ''

        if not name:
            continue

        for token in str(roles).lower().split(','):
            token = token.strip()
            if not token:
                continue
            for needles, bucket in _CV_ROLE_MATCHERS:
                if any(needle in token for needle in needles):
                    if name not in buckets[bucket]:
                        buckets[bucket].append(name)
                    break

    return buckets


def _issue_to_dict(issue: Any) -> Dict[str, Any]:
    """
    Convert a Simyan Issue object to a dictionary.

    Args:
        issue: Simyan Issue object

    Returns:
        Dictionary with issue metadata
    """
    # Parse cover date or store date (prefer cover_date, fallback to store_date)
    year = None
    month = None
    day = None
    date_str = None

    # Try cover_date first (preferred), then store_date as fallback
    date_value = getattr(issue, 'cover_date', None)
    if not date_value:
        date_value = getattr(issue, 'store_date', None)

    if date_value:
        # Handle datetime objects, date objects, and strings
        if isinstance(date_value, (datetime, date)):
            # Already a datetime or date object
            year = date_value.year
            month = date_value.month
            day = date_value.day
            date_str = date_value.strftime("%Y-%m-%d")
            app_logger.info(f"DEBUG _issue_to_dict: date/datetime object - year={year}, month={month}, day={day}")
        elif isinstance(date_value, str):
            # String format
            date_str = date_value
            year = _extract_year_from_date(date_str)
            app_logger.info(f"DEBUG _issue_to_dict: date_str={date_str}, extracted year={year}")
            try:
                date_obj = datetime.strptime(date_str, "%Y-%m-%d")
                month = date_obj.month
                day = date_obj.day
                app_logger.info(f"DEBUG _issue_to_dict: parsed month={month}, day={day}")
            except (ValueError, TypeError):
                app_logger.warning(f"DEBUG _issue_to_dict: Failed to parse date_str={date_str}")
                pass
        else:
            # Unknown type - try converting to string
            date_str = str(date_value)
            year = _extract_year_from_date(date_str)
            app_logger.info(f"DEBUG _issue_to_dict: unknown type {type(date_value)}, converted to string={date_str}, year={year}")

    # Preserve BOTH raw dates separately (normalized to YYYY-MM-DD strings) so
    # downstream rename templating can distinguish cover vs store dates. The
    # Year/Month/Day above intentionally remain cover-preferred-then-store.
    def _norm_date(d):
        if not d:
            return None
        if isinstance(d, (datetime, date)):
            return d.strftime("%Y-%m-%d")
        return str(d)
    cover_date_raw = _norm_date(getattr(issue, 'cover_date', None))
    store_date_raw = _norm_date(getattr(issue, 'store_date', None))

    # Extract person credits (creators). A creator's roles arrive as one
    # comma-joined string, so parse_creator_roles splits it and can place the
    # same person in several buckets ("penciler, inker" -> Penciller AND Inker).
    credits = parse_creator_roles(getattr(issue, 'creators', None))

    # Extract character names
    character_list = []
    characters = getattr(issue, 'characters', None)
    if characters:
        character_list = [char.name if hasattr(char, 'name') else str(char) for char in characters]

    # Extract teams
    team_list = []
    teams = getattr(issue, 'teams', None)
    if teams:
        team_list = [team.name if hasattr(team, 'name') else str(team) for team in teams]

    # Extract locations
    location_list = []
    locations = getattr(issue, 'locations', None)
    if locations:
        location_list = [loc.name if hasattr(loc, 'name') else str(loc) for loc in locations]

    # Extract story arcs. ComicInfo's StoryArc is a comma-separated field, so
    # keep every arc rather than only the first.
    arc_names = []
    for arc in getattr(issue, 'story_arcs', None) or []:
        arc_name = arc.name if hasattr(arc, 'name') else None
        if arc_name and arc_name not in arc_names:
            arc_names.append(arc_name)
    story_arc = ', '.join(arc_names) if arc_names else None

    # Get volume info
    volume = getattr(issue, 'volume', None)
    volume_name = volume.name if volume and hasattr(volume, 'name') else None
    volume_id = volume.id if volume and hasattr(volume, 'id') else None
    publisher = None
    if volume and hasattr(volume, 'publisher') and volume.publisher:
        publisher = volume.publisher.name if hasattr(volume.publisher, 'name') else None

    # Get image URL (convert HttpUrl to string for JSON serialization)
    image = getattr(issue, 'image', None)
    image_url = str(image.thumbnail) if image and hasattr(image, 'thumbnail') and image.thumbnail else None

    return {
        "id": issue.id,
        "name": getattr(issue, 'name', None),  # BasicIssue.name -> Title
        "issue_number": getattr(issue, 'number', None),  # BasicIssue.number -> Number
        "volume_name": volume_name,  # BasicIssue.volume.name -> Series
        "volume_id": volume_id,
        "publisher": publisher,
        "cover_date": cover_date_raw,  # raw cover_date (YYYY-MM-DD) or None
        "store_date": store_date_raw,  # raw store_date (YYYY-MM-DD) or None
        "year": year,  # Parsed from cover_date or store_date -> Year
        "month": month,  # Parsed from cover_date or store_date -> Month
        "day": day,  # Parsed from cover_date or store_date -> Day
        "description": getattr(issue, 'description', None),  # BasicIssue.description -> Summary
        "image_url": image_url,
        "page_count": None,  # ComicVine doesn't always provide page count
        "writers": credits["writers"],
        "pencillers": credits["pencillers"],
        "inkers": credits["inkers"],
        "colorists": credits["colorists"],
        "letterers": credits["letterers"],
        "cover_artists": credits["cover_artists"],
        "editors": credits["editors"],
        "translators": credits["translators"],
        "characters": character_list,
        "teams": team_list,
        "locations": location_list,
        "story_arc": story_arc,
        # site_detail_url -> ComicInfo Web
        "site_url": str(issue.site_url) if getattr(issue, 'site_url', None) else None,
    }


from html.parser import HTMLParser as _HTMLParser

# Tags whose start or end is a line break in the plain-text Summary.
_DESCRIPTION_BLOCK_TAGS = frozenset({
    'p', 'div', 'br', 'li', 'ul', 'ol', 'blockquote',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'tr',
})
# Tags whose whole content is dropped: ComicVine's cover-credit tables and
# embedded images do not survive as text, they become a run of loose names.
_DESCRIPTION_SKIP_TAGS = frozenset({'table', 'figure', 'script', 'style'})
_COVER_LIST_HEADING = re.compile(r'^\s*list of (?:covers|variants?)\b.*$', re.IGNORECASE)


class _DescriptionTextParser(_HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in _DESCRIPTION_SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _DESCRIPTION_BLOCK_TAGS and not self._skip_depth:
            self.parts.append('\n')

    def handle_startendtag(self, tag, attrs):
        if tag in _DESCRIPTION_BLOCK_TAGS and not self._skip_depth:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in _DESCRIPTION_SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _DESCRIPTION_BLOCK_TAGS and not self._skip_depth:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def description_to_text(description: Any) -> Optional[str]:
    """Reduce a ComicVine HTML description to the plain text ComicInfo expects.

    ComicVine stores issue and volume descriptions as HTML -- the API and the
    local dump alike -- and ComicInfo ``<Summary>`` is plain text, so writing
    it through verbatim shows ``<p>``/``<br />`` as literal text in every
    reader. Block tags become line breaks (the CBZ info modal renders Summary
    with ``white-space: pre-line``), entities are decoded, and the cover-credit
    tables ComicVine appends are dropped along with their heading.

    Returns None for an empty result so the tag is omitted rather than blank.
    """
    if description is None:
        return None
    text = str(description)
    if '<' in text or '&' in text:
        parser = _DescriptionTextParser()
        try:
            parser.feed(text)
            parser.close()
            text = ''.join(parser.parts)
        except Exception:
            # Malformed beyond what HTMLParser tolerates: fall back to a bare
            # tag strip rather than writing the markup.
            import html as _html
            text = _html.unescape(re.sub(r'<[^>]+>', '\n', text))

    lines = []
    for line in text.replace('\xa0', ' ').splitlines():
        line = re.sub(r'[ \t]+', ' ', line).strip()
        if _COVER_LIST_HEADING.match(line):
            continue
        lines.append(line)
    # Collapse runs of blank lines (from nested blocks and <br /><br />) to one.
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
    return text or None


def map_to_comicinfo(issue_data: Dict[str, Any], volume_data: Optional[Dict[str, Any]] = None, start_year: Optional[int] = None, source_label: str = 'ComicVine CVDB') -> Dict[str, Any]:
    """
    Map ComicVine issue data to ComicInfo.xml format.

    Args:
        issue_data: Issue data from ComicVine
        volume_data: Optional volume data for additional context
        start_year: Optional series start year to use for Volume field (preferred over publication year)
        source_label: Label used in the Notes field to identify the metadata
            source. Defaults to the ComicVine API's "ComicVine CVDB"; the local
            SQLite provider passes "ComicVine (Local DB)" to differentiate.

    Returns:
        Dictionary in ComicInfo.xml format
    """
    # Use volume name from volume_data if available, otherwise from issue_data
    series_name = volume_data.get('name') if volume_data else issue_data.get('volume_name')

    # Get publisher - prefer volume_data (from search results), fallback to issue_data
    publisher = None
    if volume_data and volume_data.get('publisher_name'):
        publisher = volume_data.get('publisher_name')
    else:
        publisher = issue_data.get('publisher')

    # Get volume ID for Notes field
    from datetime import datetime
    volume_id = volume_data.get('id') if volume_data else issue_data.get('volume_id')
    current_date = datetime.now().strftime('%Y-%m-%d')
    if volume_id:
        notes = f'Metadata from {source_label}. Volume ID: {volume_id} — retrieved {current_date}.'
    else:
        notes = f'Metadata from {source_label} — retrieved {current_date}.'

    # Append cover_date or store_date if available
    if issue_data.get('cover_date') or issue_data.get('store_date'):
        notes += f' Cover/Store Date: {issue_data.get("cover_date") or issue_data.get("store_date")}.'

    # Machine-readable issue identity, in the form comicbox/ComicTagger emit and
    # parse. Without it no other tagger (or a later CLU re-tag) can tell which
    # ComicVine issue a file was matched to -- the Volume ID above is not enough.
    # 4000 is ComicVine's resource prefix for issues. Appended, so the
    # "Volume ID:" prefix other code keys off stays byte-identical.
    issue_id = issue_data.get('id')
    if issue_id:
        notes += f' [Issue ID 4000-{issue_id}] urn:comicvine:4000-{issue_id}'

    comicinfo = {
        'Series': series_name,
        'Number': issue_data.get('issue_number'),
        # Use start_year (series start year) for Volume field, fallback to publication year
        'Volume': start_year if start_year else (volume_data.get('start_year') if volume_data else issue_data.get('year')),
        'Title': issue_data.get('name'),
        'Publisher': publisher,
        'Summary': description_to_text(issue_data.get('description')),
        'Year': issue_data.get('year'),
        'Month': issue_data.get('month'),
        'Day': issue_data.get('day'),
        # Raw provider dates (NOT written to ComicInfo.xml — generate_comicinfo_xml
        # uses an explicit tag allowlist; consumed only by rename templating)
        'CoverDate': issue_data.get('cover_date'),
        'StoreDate': issue_data.get('store_date'),
        'Writer': ', '.join(issue_data.get('writers', [])) if issue_data.get('writers') else None,
        'Penciller': ', '.join(issue_data.get('pencillers', [])) if issue_data.get('pencillers') else None,
        'Inker': ', '.join(issue_data.get('inkers', [])) if issue_data.get('inkers') else None,
        'Colorist': ', '.join(issue_data.get('colorists', [])) if issue_data.get('colorists') else None,
        'Letterer': ', '.join(issue_data.get('letterers', [])) if issue_data.get('letterers') else None,
        'CoverArtist': ', '.join(issue_data.get('cover_artists', [])) if issue_data.get('cover_artists') else None,
        'Editor': ', '.join(issue_data.get('editors', [])) if issue_data.get('editors') else None,
        'Translator': ', '.join(issue_data.get('translators', [])) if issue_data.get('translators') else None,
        'Characters': ', '.join(issue_data.get('characters', [])) if issue_data.get('characters') else None,
        'Teams': ', '.join(issue_data.get('teams', [])) if issue_data.get('teams') else None,
        'Locations': ', '.join(issue_data.get('locations', [])) if issue_data.get('locations') else None,
        'StoryArc': issue_data.get('story_arc'),
        # ComicVine's site_detail_url. Note ComicVine has no genre data at all,
        # so Genre is deliberately absent here -- an existing Genre survives via
        # the merge in core.comicinfo.merge_comicinfo_bytes.
        'Web': issue_data.get('site_url'),
        'PageCount': issue_data.get('page_count'),
        'LanguageISO': 'en',  # ComicVine is primarily English content
        'Notes': notes,
        'Count': None,  # Not needed per requirements
    }

    # Debug logging for date fields
    app_logger.info(f"DEBUG map_to_comicinfo: cover_date={issue_data.get('cover_date')}, year={issue_data.get('year')}, month={issue_data.get('month')}, day={issue_data.get('day')}")

    # Remove None values
    return {k: v for k, v in comicinfo.items() if v is not None}


def search_and_get_metadata(api_key: str, series_name: str, issue_number: str, year: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    High-level function to search for a series and get issue metadata.

    Args:
        api_key: ComicVine API key
        series_name: Name of the series
        issue_number: Issue number
        year: Optional year for better matching

    Returns:
        Dictionary with metadata in ComicInfo.xml format, or None if not found

    Raises:
        Exception: If API request fails
    """
    try:
        # Search for volumes
        volumes = search_volumes(api_key, series_name, year)

        if not volumes:
            app_logger.info(f"No volumes found for '{series_name}'")
            return None

        # Auto-select first volume (already sorted by year if provided)
        selected_volume = volumes[0]
        app_logger.info(f"Auto-selected volume: {selected_volume['name']} ({selected_volume['start_year']})")

        # Get the issue
        issue_data = get_issue_by_number(api_key, selected_volume['id'], issue_number, year)

        if not issue_data:
            logger.info(f"Issue #{issue_number} not found in volume {selected_volume['name']}")
            return None

        # Map to ComicInfo format
        comicinfo = map_to_comicinfo(issue_data, selected_volume)

        # Add image URL for UI display
        comicinfo['_image_url'] = issue_data.get('image_url')
        comicinfo['_volume_matches'] = volumes  # For showing alternatives if needed

        return comicinfo

    except Exception as e:
        log_cv_failure(f"Error in search_and_get_metadata: {str(e)}", e)
        raise


def auto_move_file(file_path: str, volume_data: Dict[str, Any], config: Dict[str, Any]) -> Optional[str]:
    """
    Automatically move a file to an organized location based on the custom move pattern.

    Args:
        file_path: Current absolute path to the file
        volume_data: Volume data containing 'name', 'start_year', 'publisher_name'
        config: Flask app config with ENABLE_AUTO_MOVE and CUSTOM_MOVE_PATTERN

    Returns:
        New file path if moved successfully, None if not moved

    Raises:
        Exception: If file move fails
    """
    try:
        # Check if auto-move is enabled
        if not config.get("ENABLE_AUTO_MOVE", False):
            app_logger.debug("Auto-move is disabled in config")
            return None

        # Get the custom move pattern
        move_pattern = config.get("CUSTOM_MOVE_PATTERN", "")
        if not move_pattern:
            app_logger.warning("CUSTOM_MOVE_PATTERN is empty, skipping auto-move")
            return None

        # Extract metadata values for pattern replacement
        series_name = volume_data.get('name', '')
        start_year = str(volume_data.get('start_year', '')) if volume_data.get('start_year') else ''
        publisher = volume_data.get('publisher_name', '')

        # Log the metadata values
        app_logger.info(f"📦 Auto-move preparation - series_name: '{series_name}', start_year: '{start_year}', publisher: '{publisher}'")

        # Replace pattern placeholders with actual values. Values are sanitized
        # like any folder name: a '/' in "Armageddon / X-Men" must not become
        # a separator and nest a folder.
        from helpers import sanitize_path_segment
        folder_structure = move_pattern
        folder_structure = folder_structure.replace('{series_name}', sanitize_path_segment(series_name) or '')
        folder_structure = folder_structure.replace('{start_year}', start_year)
        folder_structure = folder_structure.replace('{publisher}', sanitize_path_segment(publisher) or '')

        # Handle other optional placeholders that might be in the pattern
        # These won't have values from volume data, so we'll just remove them or keep them as-is
        folder_structure = folder_structure.replace('{volume_number}', '')
        folder_structure = folder_structure.replace('{issue_number}', '')
        # Any token we have no value for must not reach disk as literal text
        # (mirrors the Settings preview and the subscribe path, #616).
        folder_structure = re.sub(r'\{[A-Za-z_][^}]*\}', '', folder_structure)

        # Drop empty segments (double slashes, leading/trailing slashes)
        # and collapse the whitespace an empty token leaves behind.
        segments = (' '.join(seg.split()) for seg in folder_structure.split('/'))
        folder_structure = '/'.join(seg for seg in segments if seg)

        app_logger.info(f"📂 Computed folder structure: '{folder_structure}'")

        # Construct the target directory path under the library the file is
        # already in, else the default library. Never a hard-coded /data: on an
        # install whose library is mounted elsewhere, /data is the container's
        # own filesystem and anything moved there is lost with the container.
        from helpers.library import get_library_for_path, get_default_library_root
        lib = get_library_for_path(file_path)
        base_dir = lib['path'] if lib else get_default_library_root()
        if not os.path.isdir(base_dir):
            app_logger.warning(
                f"Library root '{base_dir}' does not exist, skipping auto-move"
            )
            return None
        target_dir = os.path.join(base_dir, folder_structure)

        app_logger.info(f"🎯 Target directory: '{target_dir}'")

        # Create target directory if it doesn't exist
        os.makedirs(target_dir, exist_ok=True)
        app_logger.info(f"✅ Target directory created/verified: '{target_dir}'")

        # Get the filename from the current path
        filename = os.path.basename(file_path)

        # Construct the new file path
        new_file_path = os.path.join(target_dir, filename)

        # Check if source file exists
        if not os.path.exists(file_path):
            app_logger.error(f"❌ Source file does not exist: '{file_path}'")
            return None

        # Check if a file with the same name already exists at the target
        if os.path.exists(new_file_path):
            app_logger.warning(f"⚠️ File already exists at target location: '{new_file_path}', skipping move")
            return None

        # Move the file
        app_logger.info(f"🚚 Moving file from '{file_path}' to '{new_file_path}'")
        # move_file, not shutil.move: the source is usually in TARGET, another
        # mount, and shutil.move's copy2 fallback fails a complete copy on a
        # library mount that refuses utime/chmod (#582). The exists-check above
        # is what keeps this from overwriting a filed comic.
        from helpers import move_file, match_parent_permissions
        move_file(file_path, new_file_path)
        match_parent_permissions(new_file_path)
        app_logger.info(f"✅ File successfully moved to: '{new_file_path}'")

        return new_file_path

    except Exception as e:
        app_logger.error(f"❌ Error during auto-move: {str(e)}")
        import traceback
        app_logger.error(f"Traceback: {traceback.format_exc()}")
        raise


def get_metadata_by_volume_id(api_key: str, volume_id: int, issue_number: str, year: Optional[int] = None, start_year: Optional[int] = None, publisher_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Get issue metadata using a known volume ID (from cvinfo file).

    Args:
        api_key: ComicVine API key
        volume_id: ComicVine volume ID (extracted from cvinfo URL)
        issue_number: Issue number to look up
        year: Optional year for filtering
        start_year: Optional series start year to use for Volume field
        publisher_name: Optional publisher name (from cvinfo cache or volume details)
            so Publisher in ComicInfo.xml can be populated reliably without
            depending on Simyan's issue.volume.publisher expansion.

    Returns:
        Dictionary with metadata in ComicInfo.xml format, or None if not found
    """
    try:
        # Get the issue directly using volume_id
        issue_data = get_issue_by_number(api_key, volume_id, issue_number, year)

        if not issue_data:
            return None

        # Build a minimal volume_data dict so map_to_comicinfo can use its
        # preferred path (volume_data['publisher_name']) instead of relying on
        # issue.volume.publisher which Simyan's get_issue does not reliably populate.
        volume_data = None
        if publisher_name or start_year:
            volume_data = {
                'id': volume_id,
                'name': issue_data.get('volume_name'),
                'publisher_name': publisher_name,
                'start_year': start_year,
            }

        comicinfo = map_to_comicinfo(issue_data, volume_data, start_year=start_year)
        comicinfo['_image_url'] = issue_data.get('image_url')

        return comicinfo
    except Exception as e:
        log_cv_failure(f"Error in get_metadata_by_volume_id: {str(e)}", e)
        return None


def parse_cvinfo_volume_id(cvinfo_path: str) -> Optional[int]:
    """
    Parse a cvinfo file and extract the ComicVine volume ID.

    cvinfo file contains a URL like: https://comicvine.gamespot.com/avengers/4050-150431/
    The volume ID is the number after '4050-' (e.g., 150431)

    Args:
        cvinfo_path: Path to the cvinfo file

    Returns:
        Volume ID as integer, or None if not found/parseable
    """
    return parse_cvinfo_ids(cvinfo_path)[0]


def parse_cvinfo_ids(cvinfo_path: str) -> Tuple[Optional[int], Optional[int]]:
    """``(ComicVine volume id, Metron series id)`` from one read of a cvinfo.

    Either is None when the file does not carry it (or cannot be read). The
    folder maps read a cvinfo per indexed folder, so both ids come from a
    single open.
    """
    import re

    try:
        with open(cvinfo_path, 'r', encoding='utf-8') as f:
            content = f.read().strip()
    except Exception as e:
        app_logger.error(f"Error parsing cvinfo file {cvinfo_path}: {e}")
        return None, None

    # Match pattern: 4050-{volume_id}
    volume = re.search(r'/4050-(\d+)', content)
    series = re.search(r'series_id:\s*(\d+)', content, re.IGNORECASE)
    return (int(volume.group(1)) if volume else None,
            int(series.group(1)) if series else None)


def find_cvinfo_in_folder(folder_path: str) -> Optional[str]:
    """
    Look for a cvinfo file in a folder (case-insensitive).

    Args:
        folder_path: Path to the folder to search

    Returns:
        Full path to cvinfo file if found, None otherwise
    """
    try:
        for item in os.listdir(folder_path):
            if item.lower() == 'cvinfo':
                return os.path.join(folder_path, item)
        return None
    except Exception as e:
        app_logger.error(f"Error searching for cvinfo in {folder_path}: {e}")
        return None


def read_cvinfo_fields(cvinfo_path: str) -> Dict[str, Any]:
    """
    Read publisher_name and start_year from cvinfo file if present.

    Args:
        cvinfo_path: Path to the cvinfo file

    Returns:
        Dict with 'publisher_name' and 'start_year' keys (values may be None)
    """
    result = {'publisher_name': None, 'start_year': None}

    try:
        with open(cvinfo_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line.startswith('publisher_name:'):
                    result['publisher_name'] = line.split(':', 1)[1].strip()
                elif line.startswith('start_year:'):
                    try:
                        result['start_year'] = int(line.split(':', 1)[1].strip())
                    except ValueError:
                        pass
    except Exception as e:
        app_logger.error(f"Error reading cvinfo fields from {cvinfo_path}: {e}")

    return result


def write_cvinfo_fields(cvinfo_path: str, publisher_name: Optional[str], start_year: Optional[int]) -> bool:
    """
    Append publisher_name and start_year to cvinfo file if not already present.

    Args:
        cvinfo_path: Path to the cvinfo file
        publisher_name: Publisher name to save
        start_year: Series start year to save

    Returns:
        True if successful, False otherwise
    """
    from core.config import is_oneshot_folder
    if is_oneshot_folder(os.path.dirname(cvinfo_path)):
        app_logger.debug(f"Skipping cvinfo write in one-shot folder: {cvinfo_path}")
        return False
    try:
        # Read existing content
        existing = read_cvinfo_fields(cvinfo_path)

        # Determine what needs to be added
        lines_to_add = []
        if publisher_name and not existing['publisher_name']:
            lines_to_add.append(f"publisher_name: {publisher_name}")
        if start_year and not existing['start_year']:
            lines_to_add.append(f"start_year: {start_year}")

        if not lines_to_add:
            return True  # Nothing to add

        # Append to file
        with open(cvinfo_path, 'a', encoding='utf-8') as f:
            for line in lines_to_add:
                f.write(f"\n{line}")

        from helpers import match_parent_permissions
        match_parent_permissions(cvinfo_path)

        app_logger.debug(f"Added to cvinfo: {', '.join(lines_to_add)}")
        return True

    except Exception as e:
        app_logger.error(f"Error writing cvinfo fields to {cvinfo_path}: {e}")
        return False


def create_cvinfo_file(cvinfo_path: str, cv_id: int, publisher_name: Optional[str] = None,
                       start_year: Optional[int] = None) -> bool:
    """
    Create a cvinfo file for a ComicVine-only series.

    Writes the ``/4050-<id>/`` URL line (read back as the CV volume id) and the
    optional fields, and deliberately no ``series_id:`` line: that is read back
    as a Metron id, so a ComicVine id there would be misread.

    Returns:
        True if successful, False otherwise
    """
    from core.config import is_oneshot_folder
    if is_oneshot_folder(os.path.dirname(cvinfo_path)):
        app_logger.debug(f"Skipping cvinfo write in one-shot folder: {cvinfo_path}")
        return False
    try:
        with open(cvinfo_path, 'w', encoding='utf-8') as f:
            f.write(f"https://comicvine.gamespot.com/volume/4050-{cv_id}/")

        from helpers import match_parent_permissions
        match_parent_permissions(cvinfo_path)
    except Exception as e:
        app_logger.error(f"Error creating cvinfo file {cvinfo_path}: {e}")
        return False
    write_cvinfo_fields(cvinfo_path, publisher_name, start_year)
    app_logger.info(f"Created cvinfo file: {cvinfo_path}")
    return True


MANGA_CVINFO_KEYS = [
    'mangadex_id', 'mangadex_title', 'mangadex_alt_title',
    'mangaupdates_id', 'mangaupdates_title', 'mangaupdates_alt_title',
]


def read_cvinfo_manga_fields(cvinfo_path: str) -> Dict[str, Optional[str]]:
    """
    Read manga provider fields from a cvinfo file.

    Args:
        cvinfo_path: Path to the cvinfo file

    Returns:
        Dict with manga field keys (values may be None)
    """
    result: Dict[str, Optional[str]] = {k: None for k in MANGA_CVINFO_KEYS}

    try:
        with open(cvinfo_path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                for key in MANGA_CVINFO_KEYS:
                    if line.startswith(f'{key}:'):
                        result[key] = line.split(':', 1)[1].strip()
                        break
    except FileNotFoundError:
        pass
    except Exception as e:
        app_logger.error(f"Error reading manga cvinfo fields from {cvinfo_path}: {e}")

    return result


def write_cvinfo_manga_fields(cvinfo_path: str, fields: Dict[str, str]) -> bool:
    """
    Append manga provider fields to a cvinfo file, skipping duplicates.

    Args:
        cvinfo_path: Path to the cvinfo file
        fields: Dict of field name -> value to write

    Returns:
        True if successful, False otherwise
    """
    from core.config import is_oneshot_folder
    if is_oneshot_folder(os.path.dirname(cvinfo_path)):
        app_logger.debug(f"Skipping cvinfo write in one-shot folder: {cvinfo_path}")
        return False
    try:
        existing = read_cvinfo_manga_fields(cvinfo_path)

        lines_to_add = []
        for key in MANGA_CVINFO_KEYS:
            if key in fields and fields[key] and not existing.get(key):
                lines_to_add.append(f"{key}: {fields[key]}")

        if not lines_to_add:
            return True

        with open(cvinfo_path, 'a', encoding='utf-8') as f:
            for line in lines_to_add:
                f.write(f"\n{line}")

        app_logger.debug(f"Added manga fields to cvinfo: {', '.join(lines_to_add)}")
        return True

    except Exception as e:
        app_logger.error(f"Error writing manga cvinfo fields to {cvinfo_path}: {e}")
        return False


def get_volume_details(api_key: str, volume_id: int) -> Dict[str, Any]:
    """
    Fetch volume details from ComicVine.

    Args:
        api_key: ComicVine API key
        volume_id: ComicVine volume ID

    Returns:
        Dict with 'publisher_name' and 'start_year' (always present, for
        backward compatibility) plus 'id', 'name', 'count_of_issues',
        'description', 'image_url' when the volume is found.
    """
    result = {'publisher_name': None, 'start_year': None}

    if not SIMYAN_AVAILABLE:
        app_logger.warning("Simyan library not available for volume details lookup")
        return result

    try:
        app_logger.info(f"Fetching volume details for volume ID: {volume_id}")
        cv = get_cv_client(api_key)
        volume = cv.using(context=f"volume details {volume_id}").get_volume(volume_id)

        if volume:
            result['id'] = getattr(volume, 'id', volume_id)
            result['name'] = getattr(volume, 'name', None)
            result['start_year'] = getattr(volume, 'start_year', None)
            result['count_of_issues'] = getattr(volume, 'issue_count', None) \
                or getattr(volume, 'count_of_issues', None)
            result['description'] = getattr(volume, 'description', None)
            if hasattr(volume, 'publisher') and volume.publisher:
                result['publisher_name'] = getattr(volume.publisher, 'name', None)
            image = getattr(volume, 'image', None)
            if image:
                url = getattr(image, 'original_url', None) or getattr(image, 'thumbnail', None)
                result['image_url'] = str(url) if url else None

            app_logger.info(
                f"Volume details: name={result.get('name')}, "
                f"publisher={result['publisher_name']}, start_year={result['start_year']}"
            )

        return result

    except Exception as e:
        log_cv_failure(f"Error fetching volume details for {volume_id}: {e}", e)
        return result


def get_all_issues_for_volume(api_key: str, volume_id: int) -> List[Dict[str, Any]]:
    """
    Fetch every issue belonging to a ComicVine volume (basic records).

    Returns lightweight issue dicts suitable for save_issues_bulk / collection
    matching — issue number and dates, not full per-issue credits. Paginated so
    large volumes are fully covered.

    Args:
        api_key: ComicVine API key
        volume_id: ComicVine volume ID

    Returns:
        List of dicts: {id, cv_id, number, name, cover_date, store_date,
        image, resource_url}. The ``id`` is offset into the ComicVine range so
        it can't collide with a Metron issue id.
    """
    from helpers.comicvine_ids import COMICVINE_SERIES_ID_OFFSET

    if not SIMYAN_AVAILABLE:
        app_logger.warning("Simyan library not available for volume issue listing")
        return []

    cv = get_cv_client(api_key)
    issues: List[Dict[str, Any]] = []
    seen_ids = set()
    offset = 0
    page_size = 100
    max_issues = 10000  # safety backstop against runaway pagination

    try:
        while len(issues) < max_issues:
            page = cv.using(
                context=f"issue list volume:{volume_id} offset:{offset}"
            ).list_issues(params={"filter": f"volume:{volume_id}", "offset": offset})
            if not page:
                break

            new = 0
            for issue in page:
                iid = getattr(issue, "id", None)
                if iid is None or iid in seen_ids:
                    continue
                seen_ids.add(iid)
                new += 1

                image = getattr(issue, "image", None)
                image_url = None
                if image:
                    url = getattr(image, "original_url", None) or getattr(image, "thumbnail", None)
                    image_url = str(url) if url else None

                def _date(value):
                    return str(value) if value else None

                issues.append({
                    "id": COMICVINE_SERIES_ID_OFFSET + int(iid),
                    "cv_id": iid,
                    "number": getattr(issue, "number", None)
                    or getattr(issue, "issue_number", None),
                    "name": getattr(issue, "name", None),
                    "cover_date": _date(getattr(issue, "cover_date", None)),
                    "store_date": _date(getattr(issue, "store_date", None)),
                    "image": image_url,
                    "resource_url": str(getattr(issue, "site_detail_url", None))
                    if getattr(issue, "site_detail_url", None) else None,
                })

            if new < page_size:
                break
            offset += page_size

        app_logger.info(f"Fetched {len(issues)} issues for ComicVine volume {volume_id}")
        return issues

    except Exception as e:
        log_cv_failure(f"Error fetching issues for ComicVine volume {volume_id}: {e}", e)
        return issues


# Re-export from shared provider base for backward compatibility
from models.providers.base import extract_issue_number  # noqa: F811


def add_comicinfo_to_archive(file_path: str, xml_content, merge_existing: bool = True) -> bool:
    """
    Add or update ComicInfo.xml in a CBZ archive.

    Args:
        file_path: Path to the CBZ file
        xml_content: XML content to add (str or bytes)
        merge_existing: Carry forward tags the archive already had that
            xml_content does not supply (the default). No provider covers every
            ComicInfo field, so a plain rebuild loses data on every re-tag.

    Returns:
        True on success, False on failure
    """
    import zipfile
    from helpers import open_zip_for_write
    from core.comicinfo import merge_comicinfo_bytes

    # Normalize up front so the merge below always has bytes to work with.
    if isinstance(xml_content, str):
        xml_content = xml_content.encode('utf-8')

    try:
        # open_zip_for_write assembles the new archive on a local volume and
        # moves it into place (never seeking the data mount, which can raise
        # "OSError: [Errno 29] Illegal seek" on mergerfs/network/FUSE), then
        # matches the destination's parent-folder permissions. The source is
        # read and closed inside — before the move — so ordering is safe.
        with open_zip_for_write(file_path) as zout:
            with zipfile.ZipFile(file_path, 'r') as zin:
                for item in zin.infolist():
                    # Skip existing ComicInfo.xml (any case, any nesting level)
                    # -- but read it first so tags the new metadata omits survive.
                    if os.path.basename(item.filename).lower() == 'comicinfo.xml':
                        if merge_existing:
                            try:
                                xml_content = merge_comicinfo_bytes(
                                    xml_content, zin.read(item.filename)
                                )
                            except Exception as merge_error:
                                app_logger.warning(
                                    f"Could not merge existing ComicInfo.xml in {file_path}: {merge_error}"
                                )
                        continue
                    zout.writestr(item, zin.read(item.filename))

            zout.writestr('ComicInfo.xml', xml_content)

        return True

    except Exception as e:
        app_logger.error(f"Error adding ComicInfo.xml to {file_path}: {e}")
        return False


# The ComicInfo serializer lives in core.comicinfo. This module used to carry
# a second, drifting copy of it; re-exported here because app.py imports the
# name from models.comicvine alongside add_comicinfo_to_archive.
from core.comicinfo import generate_comicinfo_xml  # noqa: F401


def auto_fetch_metadata_for_folder(folder_path: str, api_key: str, target_file: str = None) -> Dict[str, Any]:
    """
    Auto-fetch ComicVine metadata for comics in a folder using cvinfo.

    Processes all comic files in the folder that don't have meaningful comicinfo.xml.
    Files are processed one at a time consecutively (API rate limiting).

    Args:
        folder_path: Path to the folder containing cvinfo and comic files
        api_key: ComicVine API key
        target_file: Optional specific file to prioritize (just moved)

    Returns:
        Dict with 'processed', 'skipped', 'errors' counts and 'details' list
    """
    from core.comicinfo import read_comicinfo_from_zip, has_trusted_notes, is_zip_container
    from core import auto_tag_guard
    import time

    result = {'processed': 0, 'skipped': 0, 'errors': 0, 'details': []}

    # Find cvinfo file
    cvinfo_path = find_cvinfo_in_folder(folder_path)
    if not cvinfo_path:
        app_logger.debug(f"No cvinfo file found in {folder_path}")
        return result

    # Parse volume ID
    volume_id = parse_cvinfo_volume_id(cvinfo_path)
    if not volume_id:
        app_logger.warning(f"Could not extract volume ID from {cvinfo_path}")
        return result

    app_logger.info(f"Found cvinfo with volume ID: {volume_id}")

    # Read cvinfo fields for publisher_name and start_year
    cvinfo_fields = read_cvinfo_fields(cvinfo_path)
    start_year = cvinfo_fields.get('start_year')
    publisher_name = cvinfo_fields.get('publisher_name')

    # If not present in cvinfo, fetch from ComicVine and save
    if not start_year or not publisher_name:
        app_logger.info("Fetching volume details from ComicVine to get publisher/start_year")
        volume_details = get_volume_details(api_key, volume_id)

        if volume_details.get('start_year') or volume_details.get('publisher_name'):
            # Update local vars
            if not start_year and volume_details.get('start_year'):
                start_year = volume_details['start_year']
            if not publisher_name and volume_details.get('publisher_name'):
                publisher_name = volume_details['publisher_name']

            # Save to cvinfo for future use
            write_cvinfo_fields(cvinfo_path, publisher_name, start_year)

    # Get list of comic files to process
    comic_files = []

    # If target_file is specified, only process that file (not all files in folder)
    if target_file:
        if os.path.isfile(target_file) and target_file.lower().endswith(('.cbz', '.cbr')):
            comic_files = [target_file]
        else:
            app_logger.debug(f"Target file not a valid comic: {target_file}")
            return result
    else:
        # No target file - process all comics in folder (e.g., manual batch operation)
        for item in os.listdir(folder_path):
            item_path = os.path.join(folder_path, item)
            if os.path.isfile(item_path) and item.lower().endswith(('.cbz', '.cbr')):
                comic_files.append(item_path)

    for file_path in comic_files:
        try:
            # ComicInfo.xml lives inside a zip container, and a .cbr raises
            # from every reader and writer in core.comicinfo. Counting that as
            # an error puts a file nobody can tag into the failure total on
            # every run; it is a skip. CLU converts CBRs in the pipeline, so
            # one here is a file the user chose to keep.
            if not is_zip_container(file_path):
                app_logger.debug(f"Skipping {file_path} - not a zip container")
                result['skipped'] += 1
                result['details'].append(
                    {'file': file_path, 'status': 'skipped', 'reason': 'not a zip container'}
                )
                continue

            # Check if file already has meaningful metadata. Notes written by
            # the scrapers in core.comicinfo.UNTRUSTED_NOTES_MARKERS don't count.
            existing = read_comicinfo_from_zip(file_path)

            if has_trusted_notes(existing.get('Notes')):
                app_logger.debug(f"Skipping {file_path} - already has metadata")
                # Skipped, but not silently when its tags and its name
                # disagree about the issue (#919).
                auto_tag_guard.log_stale_tag(app_logger, file_path, existing)
                result['skipped'] += 1
                result['details'].append({'file': file_path, 'status': 'skipped', 'reason': 'has metadata'})
                continue

            # Extract issue number from filename
            issue_number = extract_issue_number(os.path.basename(file_path))
            if not issue_number:
                # One-shot operations (a single target file) fall back to issue
                # #1; multi-file folders error rather than map every file to #1.
                if len(comic_files) == 1:
                    issue_number = "1"
                    app_logger.info(f"No issue number in {os.path.basename(file_path)}; defaulting to #1 (one-shot)")
                else:
                    app_logger.warning(f"Could not extract issue number from {file_path}")
                    result['errors'] += 1
                    result['details'].append({'file': file_path, 'status': 'error', 'reason': 'no issue number'})
                    continue

            # Fetch metadata from ComicVine (pass start_year + publisher_name
            # so Volume and Publisher fields are populated from cvinfo cache)
            metadata = get_metadata_by_volume_id(
                api_key,
                volume_id,
                issue_number,
                start_year=start_year,
                publisher_name=publisher_name,
            )

            if not metadata:
                app_logger.warning(f"No metadata found for {file_path}, issue #{issue_number}")
                result['errors'] += 1
                result['details'].append({'file': file_path, 'status': 'error', 'reason': 'not found on ComicVine'})
                continue

            # The series came from the folder and the number from the
            # filename. A file that names another series is left untagged (#919).
            refused = auto_tag_guard.refusal(file_path, metadata)
            if refused:
                app_logger.warning(
                    f"Not tagging {file_path} as #{issue_number}: {refused}"
                )
                result['skipped'] += 1
                result['details'].append(
                    {'file': file_path, 'status': 'skipped', 'reason': refused}
                )
                continue

            # Generate and add ComicInfo.xml to the file
            xml_content = generate_comicinfo_xml(metadata)
            if add_comicinfo_to_archive(file_path, xml_content):
                app_logger.debug(f"Added metadata to {file_path}")
                result['processed'] += 1

                # Auto-rename if enabled
                from cbz_ops.rename import rename_comic_from_metadata
                new_path, was_renamed = rename_comic_from_metadata(file_path, metadata)
                if was_renamed:
                    # rename_comic_from_metadata does no database work; every
                    # other caller follows it with update_file_index_entry and
                    # this one did not, so an auto-tag rename orphaned the index
                    # row along with the bookmarks and reading-list mappings.
                    # update_file_index_entry, not app.update_index_on_move:
                    # models/ has to stay importable from the monitor process.
                    try:
                        from core.database import update_file_index_entry
                        update_file_index_entry(
                            file_path,
                            name=os.path.basename(new_path),
                            new_path=new_path,
                            parent=os.path.dirname(new_path),
                        )
                    except Exception as e:
                        app_logger.warning(
                            f"Index update failed for {file_path} -> {new_path}: {e}"
                        )
                    result['details'].append({'file': file_path, 'status': 'success', 'renamed_to': new_path})
                else:
                    result['details'].append({'file': file_path, 'status': 'success'})
            else:
                result['errors'] += 1
                result['details'].append({'file': file_path, 'status': 'error', 'reason': 'failed to add XML'})

            # Rate limiting - wait between API calls
            time.sleep(1)

        except Exception as e:
            log_cv_failure(f"Error processing {file_path}: {e}", e)
            result['errors'] += 1
            result['details'].append({'file': file_path, 'status': 'error', 'reason': str(e)})

    return result
