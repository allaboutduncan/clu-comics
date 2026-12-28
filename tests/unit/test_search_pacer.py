"""core.search_pacer: one limiter shared by every thread (#914).

The GetComics live search slept inside each worker, which never spaced the
workers against each other. These run against a fake clock; the class-level
``wait_turn`` stub from conftest is lifted with ``real_pacing``.
"""

import threading

import pytest

from core.search_pacer import SearchPacer, retry_after_seconds


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def _pacer(**kw):
    kw.setdefault("base_interval", 1.0)
    kw.setdefault("max_interval", 8.0)
    pacer = SearchPacer(**kw)
    clock = FakeClock()
    pacer._clock = clock
    pacer._sleep = clock.sleep
    return pacer, clock


@pytest.mark.real_pacing
class TestSpacing:
    def test_first_request_does_not_wait(self):
        pacer, clock = _pacer()
        pacer.wait_turn()
        assert clock.slept == []

    def test_requests_are_spaced_by_the_interval(self):
        pacer, clock = _pacer()
        starts = []
        for _ in range(4):
            pacer.wait_turn()
            starts.append(clock.now)
        assert [round(b - a, 6) for a, b in zip(starts, starts[1:])] == [1.0, 1.0, 1.0]

    def test_time_already_spent_counts_toward_the_gap(self):
        pacer, clock = _pacer()
        pacer.wait_turn()
        clock.now += 5
        pacer.wait_turn()
        assert clock.slept == []

    def test_threads_share_one_schedule(self):
        """The bug: three workers each sleeping 2s still sent three at once."""
        pacer = SearchPacer(base_interval=0.05, max_interval=1.0)
        import time

        stamps = []
        lock = threading.Lock()

        def worker():
            for _ in range(3):
                pacer.wait_turn()
                with lock:
                    stamps.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        assert len(stamps) == 9
        assert min(gaps) >= 0.04


@pytest.mark.real_pacing
class TestRateLimited:
    def test_a_429_holds_every_caller(self):
        pacer, clock = _pacer()
        pacer.wait_turn()
        pacer.note_rate_limited(30)
        pacer.wait_turn()
        assert sum(clock.slept) == pytest.approx(30)

    def test_a_hold_placed_while_a_caller_sleeps_still_applies(self):
        """A slot is claimed when sending, never reserved ahead."""
        pacer, clock = _pacer()
        pacer.wait_turn()
        real_sleep = clock.sleep

        def sleep_then_429(seconds):
            real_sleep(seconds)
            if len(clock.slept) == 1:
                pacer.note_rate_limited(20)  # another thread saw a 429

        pacer._sleep = sleep_then_429
        pacer.wait_turn()
        assert sum(clock.slept) == pytest.approx(21)

    def test_a_429_widens_the_spacing_up_to_the_cap(self):
        pacer, _ = _pacer()
        for _ in range(6):
            pacer.note_rate_limited(0)
        assert pacer.interval == 8.0

    def test_the_spacing_recovers_after_clean_responses(self):
        pacer, _ = _pacer(recover_after=3)
        pacer.note_rate_limited(0)
        pacer.note_rate_limited(0)
        assert pacer.interval == 4.0
        for _ in range(3):
            pacer.note_success()
        assert pacer.interval == 2.0
        for _ in range(3):
            pacer.note_success()
        assert pacer.interval == 1.0

    def test_a_429_restarts_the_recovery_count(self):
        pacer, _ = _pacer(recover_after=3)
        pacer.note_rate_limited(0)
        pacer.note_success()
        pacer.note_success()
        pacer.note_rate_limited(0)
        pacer.note_success()
        assert pacer.interval == 4.0

    def test_hold_does_not_widen_the_spacing(self):
        pacer, clock = _pacer()
        pacer.hold(10)
        pacer.wait_turn()
        assert sum(clock.slept) == pytest.approx(10)
        assert pacer.interval == 1.0

    def test_reset(self):
        pacer, clock = _pacer()
        pacer.note_rate_limited(50)
        pacer.reset()
        pacer.wait_turn()
        assert clock.slept == [] and pacer.interval == 1.0


class TestRetryAfter:
    def test_seconds(self):
        assert retry_after_seconds({"Retry-After": "30"}, 15, 120) == 30

    def test_capped(self):
        assert retry_after_seconds({"Retry-After": "3600"}, 15, 120) == 120

    def test_missing_uses_the_default(self):
        assert retry_after_seconds({}, 15, 120) == 15

    def test_unreadable_uses_the_default(self):
        assert retry_after_seconds({"Retry-After": "soon"}, 15, 120) == 15

    def test_http_date(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime

        when = datetime.now(timezone.utc) + timedelta(seconds=60)
        got = retry_after_seconds({"Retry-After": format_datetime(when)}, 15, 120)
        assert 55 <= got <= 60

    def test_a_date_in_the_past_is_zero(self):
        assert retry_after_seconds(
            {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, 15, 120) == 0

    def test_a_mock_header_object_uses_the_default(self):
        from unittest.mock import MagicMock

        assert retry_after_seconds(MagicMock(), 15, 120) == 15
        assert retry_after_seconds(None, 15, 120) == 15
