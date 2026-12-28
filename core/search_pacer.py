"""One limiter for every request of a kind, shared by all threads (#914).

The GetComics live search slept *inside* each of three workers, which spaces a
worker against itself and nothing else: a wanted issue sent its 6 to 14 query
variants in a burst, getcomics.org answered some with 429, and the sweep read
those as "no results".

Things that look arbitrary and are not:

- **A slot is claimed at the moment of sending, never reserved ahead.** A
  waiter sleeps, wakes and asks again, so a hold placed while it slept (a 429
  seen by another thread) applies to it too.
- **A 429 slows everyone down, and the pace recovers on its own.** The interval
  doubles (up to ``max_interval``) and halves again after ``recover_after``
  clean responses in a row. The site publishes no limit, so the pacer finds one.
- **Import-light on purpose**: ``tests/conftest.py`` stubs ``wait_turn`` for
  every test, and must not import ``models.getcomics`` to do it.
"""

import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


class SearchPacer:
    def __init__(self, base_interval, max_interval, recover_after=20):
        self.base_interval = float(base_interval)
        self.max_interval = float(max_interval)
        self.recover_after = int(recover_after)
        self._lock = threading.Lock()
        self._clock = time.monotonic
        self._sleep = time.sleep
        self.reset()

    def reset(self):
        with self._lock:
            self._interval = self.base_interval
            self._next_at = 0.0
            self._hold_until = 0.0
            self._ok_streak = 0

    @property
    def interval(self):
        with self._lock:
            return self._interval

    def wait_turn(self):
        """Block until this thread may send one request."""
        while True:
            with self._lock:
                now = self._clock()
                start = max(self._next_at, self._hold_until)
                if start <= now:
                    self._next_at = now + self._interval
                    return
                delay = start - now
            self._sleep(delay)

    def hold(self, seconds):
        """Nobody sends for ``seconds`` (a failed request about to be retried)."""
        with self._lock:
            self._hold_until = max(self._hold_until, self._clock() + max(0.0, seconds))

    def note_rate_limited(self, seconds):
        """A 429: hold everyone for ``seconds`` and widen the spacing."""
        with self._lock:
            self._interval = min(self.max_interval, self._interval * 2)
            self._ok_streak = 0
            self._hold_until = max(self._hold_until, self._clock() + max(0.0, seconds))

    def note_success(self):
        with self._lock:
            if self._interval <= self.base_interval:
                return
            self._ok_streak += 1
            if self._ok_streak >= self.recover_after:
                self._interval = max(self.base_interval, self._interval / 2)
                self._ok_streak = 0


def retry_after_seconds(headers, default, cap):
    """Seconds a ``Retry-After`` header asks for (delta-seconds or an HTTP
    date), clamped to ``cap``; ``default`` when it is absent or unreadable."""
    try:
        raw = headers.get("Retry-After")
    except Exception:
        raw = None
    if not isinstance(raw, str) or not raw.strip():
        return min(default, cap)
    raw = raw.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return min(default, cap)
    return max(0.0, min(seconds, cap))
