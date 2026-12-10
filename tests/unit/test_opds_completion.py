"""core/opds_completion.py: inferring a finished issue from OPDS stream fetches.

OPDS has no way for a reader app to report progress, so "finished" is read off
the pages it streams: a fetch at or past the web reader's finish line, with the
pages just before it having arrived one page turn at a time and not in the
single burst of an app caching the issue.

Times below are seconds; the pace threshold is ``MIN_SECONDS_PER_PAGE``.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import opds_completion as oc

A = "/a.cbz"


@pytest.fixture(autouse=True)
def _clean():
    oc.reset()
    yield
    oc.reset()


def _read(pages, start=0.0, step=10.0, user=1, path=A, count=22):
    """Fetch *pages* one every *step* seconds; the answers, in order."""
    return [oc.note_fetch(user, path, p, count, now=start + i * step)
            for i, p in enumerate(pages)]


def _grab(start=0.0, user=1, path=A, count=22):
    """An app caching the whole issue: every page within a couple of seconds."""
    return _read(range(count), start=start, step=0.1, user=user, path=path, count=count)


def test_finish_index():
    """The web reader's rule: from 10 pages up the second-to-last page counts."""
    assert oc.finish_index(22) == 20
    assert oc.finish_index(10) == 8
    assert oc.finish_index(9) == 8
    assert oc.finish_index(1) == 0
    assert oc.finish_index(0) is None
    assert oc.finish_index(None) is None


class TestReading:
    def test_a_paced_read_marks_once_at_the_finish_line(self):
        got = _read(range(22))
        assert got.index(True) == 20
        assert got.count(True) == 1

    def test_a_reader_app_prefetching_ahead_is_marked(self):
        """Pages 0-3 arrive at once on open, then one more per page turn."""
        _read(range(4), step=0.0)
        got = _read(range(4, 21), start=15.0, step=15.0)
        assert got[-1] is True and got.count(True) == 1

    def test_resuming_part_way_is_marked(self):
        """Opened at page 15: 15-18 at once, then 19 and 20 a page turn apart."""
        _read(range(15, 19), step=0.0)
        assert _read([19, 20], start=20.0, step=20.0) == [False, True]

    def test_before_the_finish_line_never_marks(self):
        assert not any(_read(range(20), step=60.0))

    def test_a_short_issue_needs_its_last_page(self):
        assert _read(range(3), count=3) == [False, False, True]

    def test_a_single_page_file_is_never_marked(self):
        """One fetch cannot show a pace."""
        assert _read([0, 0, 0], count=1) == [False, False, False]


class TestNotReading:
    def test_a_bulk_grab_is_not_marked(self):
        assert not any(_grab())

    def test_reading_a_few_pages_then_caching_the_issue_is_not_marked(self):
        """Idle time is not reading time: an hour passes, then the grab."""
        _read(range(3))
        assert not any(_grab(start=3600.0))

    def test_one_refetch_after_a_grab_is_not_marked(self):
        """A retry, a rotation or an expired cache entry re-requests a page."""
        _grab()
        assert oc.note_fetch(1, A, 21, 22, now=120.0) is False

    def test_jumping_to_the_end_is_not_marked(self):
        """Three pages read, then the last page opened: its neighbours arrive
        with it, and nothing between was fetched."""
        _read(range(3))
        assert not any(_read([19, 20, 21], start=60.0, step=0.0))

    def test_a_page_strip_of_every_page_is_not_marked(self):
        _read(range(3))
        assert not any(_read(range(22), start=40.0, step=0.05))

    def test_repeat_fetches_of_one_page_prove_nothing(self):
        _grab()
        assert not any(_read([20] * 10, start=100.0, step=30.0))

    def test_no_page_count_never_marks(self):
        assert oc.note_fetch(1, A, 5, 0, now=0.0) is False
        assert oc.note_fetch(1, A, 5, None, now=99.0) is False


class TestAfterAGrab:
    def test_reading_it_later_by_streaming_is_marked(self):
        """The app cached nothing after all and streams again as the user reads."""
        _grab()
        got = _read(range(22), start=600.0, step=12.0)
        assert got.count(True) == 1

    def test_an_expired_grab_is_forgotten(self):
        _grab()
        later = oc.ENTRY_TTL_SECONDS + 10.0
        assert oc.note_fetch(1, A, 21, 22, now=later) is False
        assert len(oc._entries[(1, A)]['pages']) == 1


class TestBookkeeping:
    def test_users_and_paths_are_separate(self):
        _read(range(20))
        assert not any(_read([20, 21], start=300.0, user=2))
        assert not any(_read([20, 21], start=300.0, path="/b.cbz"))
        assert _read([20], start=300.0) == [True]

    def test_retry_lets_a_failed_mark_be_tried_again(self):
        assert _read(range(21))[-1] is True
        assert oc.note_fetch(1, A, 21, 22, now=400.0) is False
        oc.retry(1, A)
        assert oc.note_fetch(1, A, 21, 22, now=410.0) is True

    def test_retry_for_an_unknown_issue_is_harmless(self):
        oc.retry(9, "/nothing.cbz")

    def test_map_is_capped(self, monkeypatch):
        monkeypatch.setattr(oc, "MAX_ENTRIES", 3)
        for i in range(10):
            oc.note_fetch(1, f"/{i}.cbz", 0, 22, now=float(i))
        assert len(oc._entries) <= 3
        assert (1, "/9.cbz") in oc._entries  # the newest survives

    def test_concurrent_finish_returns_true_once(self):
        _read(range(20))
        with ThreadPoolExecutor(8) as ex:
            got = list(ex.map(lambda p: oc.note_fetch(1, A, p, 22, now=300.0), [20, 21] * 8))
        assert got.count(True) == 1
