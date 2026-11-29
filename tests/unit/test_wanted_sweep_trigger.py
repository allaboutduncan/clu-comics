"""The wanted-scan trigger the Usenet and DC++ pollers use (#863).

``app.process_incoming_wanted_issues`` has no schedule, and its only automatic
trigger was a closure in api.py's in-process download path. A download that
finished in SABnzbd was moved into WATCH, on to TARGET by the monitor, and
stayed there until the user scanned by hand. ``core.wanted_sweep_trigger`` is
the missing trigger: one waiter, which scans once WATCH has drained.
"""
import threading

import pytest

import core.wanted_sweep_trigger as trigger

pytestmark = pytest.mark.real_sweep_trigger

WAIT = 5  # seconds a test will wait on a thread before failing


class Harness:
    """Drive the waiter one poll at a time, with no real sleeping."""

    def __init__(self, monkeypatch):
        self.empty = False          # what the next look at WATCH answers
        self.clock = 0.0
        self.sweeps = 0
        self.polls = 0
        self.sweep_error = None
        self._tick = threading.Semaphore(0)     # released by the test
        self._asleep = threading.Semaphore(0)   # released by the waiter
        self.in_sweep = threading.Event()
        self.finish_sweep = threading.Event()
        self.finish_sweep.set()

        monkeypatch.setattr(trigger, "_sleep", self._sleep)
        monkeypatch.setattr(trigger, "_now", lambda: self.clock)
        monkeypatch.setattr(trigger, "_watch_is_empty", self._watch_is_empty)
        monkeypatch.setattr(trigger, "_run_sweep", self._run_sweep)
        monkeypatch.setattr(trigger, "_budget_seconds", lambda: 100)
        with trigger._lock:
            trigger._state.update(
                running=False, deadline=0.0, requested=False, reason=""
            )

    def _sleep(self, _seconds):
        self._asleep.release()
        assert self._tick.acquire(timeout=WAIT), "test never released the poll"

    def _watch_is_empty(self):
        self.polls += 1
        return self.empty

    def _run_sweep(self):
        self.sweeps += 1
        self.in_sweep.set()
        assert self.finish_sweep.wait(WAIT)
        if self.sweep_error:
            raise self.sweep_error

    def wait_asleep(self):
        assert self._asleep.acquire(timeout=WAIT), "waiter never reached its sleep"

    def poll(self):
        """Let the waiter wake once and look at WATCH."""
        self._tick.release()

    def wait_idle(self):
        for _ in range(WAIT * 200):
            with trigger._lock:
                if not trigger._state["running"]:
                    return
            threading.Event().wait(0.005)
        raise AssertionError("waiter never finished")


@pytest.fixture
def h(monkeypatch):
    harness = Harness(monkeypatch)
    yield harness
    # Never leave a waiter alive: it would wake inside the next test, with
    # that test's patches (or none) in place.
    harness.empty = True
    harness.finish_sweep.set()
    for _ in range(20):
        harness._tick.release()
    harness.wait_idle()


class TestWaitsForWatch:
    def test_scans_once_watch_has_drained(self, h):
        assert trigger.request_sweep_after_watch_drains("Usenet") is True
        h.wait_asleep()
        h.poll()                    # still busy
        h.wait_asleep()
        assert h.sweeps == 0
        h.empty = True
        h.poll()
        h.wait_idle()
        assert h.sweeps == 1
        assert h.polls == 2

    def test_no_scan_while_a_file_remains(self, h):
        trigger.request_sweep_after_watch_drains()
        for _ in range(4):
            h.wait_asleep()
            h.poll()
        h.wait_asleep()
        assert h.sweeps == 0

    def test_a_timeout_still_scans(self, h):
        """One archive stuck in WATCH must not hold every later download."""
        trigger.request_sweep_after_watch_drains()
        h.wait_asleep()
        h.clock = 101               # past the 100s budget
        h.poll()
        h.wait_idle()
        assert h.sweeps == 1

    def test_a_failed_watch_check_is_not_empty(self, h, monkeypatch):
        def boom():
            raise OSError("mount went away")

        monkeypatch.setattr(trigger, "_watch_is_empty", boom)
        trigger.request_sweep_after_watch_drains()
        h.wait_asleep()
        h.poll()
        h.wait_asleep()
        assert h.sweeps == 0


class TestOneWaiter:
    def test_a_batch_is_one_waiter_and_one_scan(self, h):
        started = [trigger.request_sweep_after_watch_drains("Usenet")
                   for _ in range(30)]
        assert started == [True] + [False] * 29
        h.wait_asleep()
        h.empty = True
        h.poll()
        h.wait_idle()
        assert h.sweeps == 1

    def test_a_later_request_extends_the_deadline(self, h):
        trigger.request_sweep_after_watch_drains()
        h.wait_asleep()
        h.clock = 90
        trigger.request_sweep_after_watch_drains()     # deadline is now 190
        h.clock = 150
        h.poll()
        h.wait_asleep()
        assert h.sweeps == 0
        h.clock = 191
        h.poll()
        h.wait_idle()
        assert h.sweeps == 1

    def test_a_request_during_the_scan_earns_another_round(self, h):
        """Its file reached WATCH after the look that started this scan."""
        h.finish_sweep.clear()
        h.empty = True
        trigger.request_sweep_after_watch_drains()
        h.wait_asleep()
        h.poll()
        assert h.in_sweep.wait(WAIT)
        assert trigger.request_sweep_after_watch_drains() is False
        h.finish_sweep.set()
        h.wait_asleep()             # back in the wait, not finished
        h.poll()
        h.wait_idle()
        assert h.sweeps == 2

    def test_a_request_after_the_scan_starts_a_new_waiter(self, h):
        h.empty = True
        assert trigger.request_sweep_after_watch_drains() is True
        h.wait_asleep()
        h.poll()
        h.wait_idle()
        assert trigger.request_sweep_after_watch_drains() is True
        h.wait_asleep()
        h.poll()
        h.wait_idle()
        assert h.sweeps == 2

    def test_a_scan_that_raises_frees_the_waiter(self, h):
        h.empty = True
        h.sweep_error = RuntimeError("boom")
        trigger.request_sweep_after_watch_drains()
        h.wait_asleep()
        h.poll()
        h.wait_idle()
        h.sweep_error = None
        assert trigger.request_sweep_after_watch_drains() is True
        h.wait_asleep()
        h.poll()
        h.wait_idle()
        assert h.sweeps == 2

    def test_a_request_that_cannot_start_a_thread_does_not_raise(self, h, monkeypatch):
        def no_threads(*a, **k):
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(trigger.threading, "Thread", no_threads)
        assert trigger.request_sweep_after_watch_drains() is False
        with trigger._lock:
            assert trigger._state["running"] is False


class TestWatchIsEmpty:
    """The same test api.py's own wait applies."""

    @pytest.fixture
    def watch(self, tmp_path, monkeypatch):
        folder = tmp_path / "watch"
        folder.mkdir()
        monkeypatch.setattr("core.config.get_watch_dir", lambda: str(folder))
        monkeypatch.setattr(
            "core.settings.get_list", lambda key: [".nfo", ".sfv"]
        )
        return folder

    def test_an_empty_folder(self, watch):
        assert trigger._watch_is_empty() is True

    def test_a_comic_counts(self, watch):
        (watch / "sub").mkdir()
        (watch / "sub" / "Avengers 080 (2004).cbr").write_bytes(b"x")
        assert trigger._watch_is_empty() is False

    def test_hidden_and_ignored_names_do_not_count(self, watch):
        (watch / ".temp_Avengers 080").mkdir()
        (watch / ".temp_Avengers 080" / "001.jpg").write_bytes(b"x")
        (watch / "_scratch").mkdir()
        (watch / "_scratch" / "page.jpg").write_bytes(b"x")
        (watch / ".hidden.cbz").write_bytes(b"x")
        (watch / "release.NFO").write_bytes(b"x")
        assert trigger._watch_is_empty() is True

    def test_a_missing_watch_has_nothing_to_wait_for(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "core.config.get_watch_dir", lambda: str(tmp_path / "nope")
        )
        assert trigger._watch_is_empty() is True

    def test_an_unset_watch_has_nothing_to_wait_for(self, monkeypatch):
        monkeypatch.setattr("core.config.get_watch_dir", lambda: "")
        assert trigger._watch_is_empty() is True
