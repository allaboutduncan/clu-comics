"""Inferring that an issue was finished in an OPDS reader app.

OPDS has no way for an app to report progress, so the only signal CLU gets is
which pages the app streams. ``note_fetch`` is told about every streamed page
and answers True, once, when the fetches mean "this user finished the issue":

- **A page at or past the finish line was fetched.** The line is the web
  reader's (``hasFinishedCurrentComic`` in ``static/js/reader.js``): from 10
  pages up, the second-to-last page; fewer, the last page. Apps fetch a few
  pages ahead of the one on screen, so this fires a few pages early. That is
  wanted: the trailing pages are usually ads and letters.
- **The pages leading up to it arrived a page turn at a time.** An app
  caching an issue for offline reading, a page strip or a jump to the end
  pulls those pages in one burst; a reader gets them one per page turn (after
  the first prefetch). So the last ``TAIL_PAGES`` pages up to the fetched one
  are put in the order they last arrived, and at least ``REQUIRED_GAPS`` of
  the gaps between neighbours must be ``MIN_SECONDS_PER_PAGE`` or longer.
  Only gaps *between* tail pages count. Time since the issue was opened does
  not: three pages read and an offline grab an hour later is not a read. One
  re-request after a grab (a retry, a rotation) makes one gap, which is why
  two are required. A failed test is not final: a later fetch past the line
  is tested again.

It errs toward missing a read. A slow enough bulk download is indistinguishable
from quick reading; a reader who resumes within the app's prefetch of the end,
or whose app pages from its own cache after a grab, is not marked.

Only completion is inferred. A position is never inferred from fetches,
because of that same prefetching (see ``.claude/rules/opds.md``).

The state is in memory, which relies on gunicorn's single worker. A restart
mid-issue loses that issue's evidence and nothing else.
"""
import threading
import time

MIN_SECONDS_PER_PAGE = 4.0
TAIL_PAGES = 6
REQUIRED_GAPS = 2
ENTRY_TTL_SECONDS = 6 * 3600
MAX_ENTRIES = 2000

_lock = threading.Lock()
_entries = {}  # (user_id, path) -> {'last', 'pages': {page: last fetched}, 'done'}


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


def _read_at_a_pace(pages, page, page_count):
    """Did the pages up to *page* arrive like page turns, not like one burst?"""
    need = min(REQUIRED_GAPS, int(page_count) - 1)
    if need < 1:
        return False  # a single page cannot show a pace
    times = sorted(t for p, t in pages.items() if page - TAIL_PAGES < p <= page)
    paced = sum(1 for a, b in zip(times, times[1:]) if b - a >= MIN_SECONDS_PER_PAGE)
    return paced >= need


def retry(user_id, path):
    """The caller could not record the read ``note_fetch`` reported: report it
    again on the next qualifying fetch."""
    with _lock:
        entry = _entries.get((user_id, path))
        if entry is not None:
            entry['done'] = False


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
            entry = _entries[key] = {'last': now, 'pages': {}, 'done': False}
            if len(_entries) > MAX_ENTRIES:
                _evict(now)
        entry['last'] = now
        entry['pages'][page] = now
        if entry['done'] or page < line:
            return False
        if not _read_at_a_pace(entry['pages'], page, page_count):
            return False
        entry['done'] = True
        return True


def reset():
    """Forget everything (tests)."""
    with _lock:
        _entries.clear()
