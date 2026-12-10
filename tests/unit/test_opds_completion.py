"""core/opds_completion.py: inferring a finished issue from OPDS stream fetches.

OPDS has no way for a reader app to report progress, so "finished" is read off
the pages it streams: a fetch at or past the web reader's finish line, at a
pace that is reading and not an app caching the whole issue.
"""
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import opds_completion as oc


@pytest.fixture(autouse=True)
def _clean():
    oc.reset()
    yield
    oc.reset()


def test_finish_index():
    """The web reader's rule: from 10 pages up the second-to-last page counts."""
    assert oc.finish_index(22) == 20
    assert oc.finish_index(10) == 8
    assert oc.finish_index(9) == 8
    assert oc.finish_index(1) == 0
    assert oc.finish_index(0) is None
    assert oc.finish_index(None) is None


def test_paced_read_marks_once():
    for p in range(21):  # pages 0..20, ten seconds apart
        got = oc.note_fetch(1, "/a.cbz", p, 22, now=p * 10.0)
        assert got is (p == 20)
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=300.0) is False


def test_bulk_grab_is_not_marked():
    assert not any(oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1) for p in range(22))


def test_failed_pace_is_retested_on_a_later_finish_fetch():
    for p in range(22):
        oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1)
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=120.0) is True  # 120s over 22 pages


def test_before_the_finish_line_never_marks():
    assert not any(oc.note_fetch(1, "/a.cbz", p, 22, now=p * 60.0) for p in range(20))


def test_repeat_fetches_count_once():
    for _ in range(50):
        oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    assert oc.note_fetch(1, "/a.cbz", 20, 22, now=5.0) is True  # 2 distinct pages in 5s


def test_users_and_paths_are_separate():
    oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    assert oc.note_fetch(2, "/a.cbz", 20, 22, now=100.0) is False  # user 2's first fetch
    assert oc.note_fetch(1, "/b.cbz", 20, 22, now=100.0) is False


def test_no_page_count_never_marks():
    assert oc.note_fetch(1, "/a.cbz", 5, 0, now=0.0) is False
    assert oc.note_fetch(1, "/a.cbz", 5, None, now=99.0) is False


def test_expired_entry_starts_fresh():
    for p in range(22):
        oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1)
    later = oc.ENTRY_TTL_SECONDS + 10.0
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=later) is False  # a new entry, 0s old


def test_map_is_capped(monkeypatch):
    monkeypatch.setattr(oc, "MAX_ENTRIES", 3)
    for i in range(10):
        oc.note_fetch(1, f"/{i}.cbz", 0, 22, now=float(i))
    assert len(oc._entries) <= 3
    assert (1, "/9.cbz") in oc._entries  # the newest survives


def test_concurrent_finish_returns_true_once():
    oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(lambda p: oc.note_fetch(1, "/a.cbz", p, 22, now=100.0), [20, 21] * 8))
    assert got.count(True) == 1
