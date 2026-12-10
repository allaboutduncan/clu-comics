"""Inferring that an issue was finished in an OPDS reader app.

OPDS has no way for an app to report progress, so the only signal CLU gets is
which pages the app streams. ``note_fetch`` is told about every streamed page
and answers True, once, when the fetches mean "this user finished the issue":

- **A page at or past the finish line was fetched.** The line is the web
  reader's (``hasFinishedCurrentComic`` in ``static/js/reader.js``): from 10
  pages up, the second-to-last page; fewer, the last page. Apps fetch a few
  pages ahead of the one on screen, so this fires a few pages early. That is
  wanted: the trailing pages are usually ads and letters.
- **The fetches are not a bulk grab.** An app caching an issue for offline
  reading pulls every page in seconds. Time since the first fetch divided by
  the distinct pages fetched must reach ``MIN_SECONDS_PER_PAGE``. A failed
  test is not final: a later fetch past the line is tested again.

Only completion is inferred. A position is never inferred from fetches,
because of that same prefetching (see ``.claude/rules/opds.md``).

The state is in memory, which relies on gunicorn's single worker. A restart
mid-issue loses that issue's evidence and nothing else.
"""
import threading
import time

MIN_SECONDS_PER_PAGE = 2.0
ENTRY_TTL_SECONDS = 6 * 3600
MAX_ENTRIES = 2000

_lock = threading.Lock()
_entries = {}  # (user_id, path) -> {'first', 'last', 'pages', 'done'}


def finish_index(page_count):
    """The zero-based page that counts as finishing, or None with no count."""
    try:
        count = int(page_count or 0)
    except (TypeError, ValueError):
        return None
    if count < 1:
        return None
    return count - 2 if count >= 10 else count - 1


def _evict(now):
    """Drop expired entries, then the least recently fetched over the cap."""
    for key in [k for k, e in _entries.items() if now - e['last'] > ENTRY_TTL_SECONDS]:
        del _entries[key]
    excess = len(_entries) - MAX_ENTRIES
    if excess > 0:
        for key in sorted(_entries, key=lambda k: _entries[k]['last'])[:excess]:
            del _entries[key]


def note_fetch(user_id, path, page, page_count, now=None):
    """Record one streamed page. True exactly once, when it means "finished"."""
    line = finish_index(page_count)
    if line is None:
        return False
    if now is None:
        now = time.monotonic()
    key = (user_id, path)
    with _lock:
        entry = _entries.get(key)
        if entry is not None and now - entry['last'] > ENTRY_TTL_SECONDS:
            entry = None
        if entry is None:
            entry = _entries[key] = {'first': now, 'last': now, 'pages': set(), 'done': False}
            if len(_entries) > MAX_ENTRIES:
                _evict(now)
        entry['last'] = now
        entry['pages'].add(page)
        if entry['done'] or page < line:
            return False
        if (now - entry['first']) / len(entry['pages']) < MIN_SECONDS_PER_PAGE:
            return False
        entry['done'] = True
        return True


def reset():
    """Forget everything (tests)."""
    with _lock:
        _entries.clear()
