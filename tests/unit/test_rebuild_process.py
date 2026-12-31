"""A rebuild that hangs is ended, and the comic is put back (cbz_ops/rebuild_process).

Real processes stand in for ``cbz_ops.single_file``: what is under test is that
the kill reaches the archive tool too, and that the files end up where they were.
"""

import os
import subprocess
import sys
import time

import psutil
import pytest

from cbz_ops import rebuild_process
from cbz_ops.rebuild_process import RebuildInterrupted, run_rebuild

HANG = "import time; time.sleep(120)"


@pytest.fixture
def rebuild_as(monkeypatch):
    """Run the given Python source in place of the rebuild."""
    real = subprocess.Popen
    started = []

    def use(source):
        def popen(cmd, **kwargs):
            assert cmd[1:4] == ["-u", "-m", "cbz_ops.single_file"]
            proc = real([sys.executable, "-c", source, cmd[4]], **kwargs)
            started.append(proc)
            return proc

        monkeypatch.setattr(rebuild_process.subprocess, "Popen", popen)
        return started

    monkeypatch.setattr(rebuild_process, "POLL_SECONDS", 0.05)
    yield use
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture
def comic(tmp_path):
    path = tmp_path / "Batman 001.cbz"
    path.write_bytes(b"original comic")
    os.utime(path, (1_000_000_000, 1_000_000_000))
    return path


def _stop_when(path):
    return lambda: os.path.exists(path)


def _names(folder):
    return sorted(p.name for p in folder.iterdir())


@pytest.mark.parametrize("code", [0, 1])
def test_the_exit_status_is_returned(rebuild_as, comic, code):
    rebuild_as(f"raise SystemExit({code})")
    assert run_rebuild(str(comic), should_stop=lambda: False) == code


@pytest.mark.parametrize("suffix", [".zip", ".zip.bak", ".rar"])
def test_a_stopped_rebuild_puts_the_comic_back(rebuild_as, comic, monkeypatch, suffix):
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    base = str(comic)[:-4]
    rebuild_as(f"import os; os.mkdir({base + '_folder'!r}); "
               f"os.rename({str(comic)!r}, {base + suffix!r}); {HANG}")
    with pytest.raises(RebuildInterrupted, match="left as it was"):
        run_rebuild(str(comic), should_stop=_stop_when(base + suffix))
    assert comic.read_bytes() == b"original comic"
    assert _names(comic.parent) == [comic.name]


def test_a_hung_rebuild_times_out(rebuild_as, comic, monkeypatch):
    monkeypatch.setattr(rebuild_process, "REBUILD_TIMEOUT", 0.3)
    rebuild_as(HANG)
    with pytest.raises(RebuildInterrupted, match="Timed out"):
        run_rebuild(str(comic))
    assert comic.read_bytes() == b"original comic"


def test_stop_lets_a_rebuild_finish_within_the_grace_period(rebuild_as, comic):
    rebuild_as("import time; time.sleep(0.5)")
    assert run_rebuild(str(comic), should_stop=lambda: True) == 0


def test_an_unrelated_neighbour_is_not_taken_for_the_comic(rebuild_as, comic, monkeypatch):
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    base = str(comic)[:-4]
    other = comic.with_suffix(".rar")
    other.write_bytes(b"something else entirely")
    rebuild_as(f"import os; os.rename({str(comic)!r}, {base + '.zip'!r}); {HANG}")
    with pytest.raises(RebuildInterrupted):
        run_rebuild(str(comic), should_stop=_stop_when(base + ".zip"))
    assert comic.read_bytes() == b"original comic"
    assert other.read_bytes() == b"something else entirely"


def test_a_stopped_conversion_keeps_the_original_only(rebuild_as, tmp_path, monkeypatch):
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    cbr = tmp_path / "X.cbr"
    cbr.write_bytes(b"rar")
    cbz = tmp_path / "X.cbz"
    rebuild_as(f"open({str(cbz)!r}, 'w').close(); {HANG}")
    with pytest.raises(RebuildInterrupted):
        run_rebuild(str(cbr), should_stop=_stop_when(cbz))
    assert _names(tmp_path) == ["X.cbr"]


def test_a_cbz_that_was_already_beside_the_original_is_kept(rebuild_as, tmp_path, monkeypatch):
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    (tmp_path / "X.cbr").write_bytes(b"rar")
    (tmp_path / "X.cbz").write_bytes(b"mine")
    rebuild_as(HANG)
    with pytest.raises(RebuildInterrupted):
        run_rebuild(str(tmp_path / "X.cbr"), should_stop=lambda: True)
    assert (tmp_path / "X.cbz").read_bytes() == b"mine"


def test_the_archive_tool_is_killed_too(rebuild_as, comic, tmp_path, monkeypatch):
    """The tools run in their own session, out of reach of a group kill."""
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    pid_file = tmp_path / "tool.pid"
    rebuild_as(
        "import os, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', {HANG!r}], start_new_session=True); "
        f"f = open({str(pid_file) + '.tmp'!r}, 'w'); f.write(str(p.pid)); f.close(); "
        f"os.rename({str(pid_file) + '.tmp'!r}, {str(pid_file)!r}); {HANG}"
    )
    with pytest.raises(RebuildInterrupted):
        run_rebuild(str(comic), should_stop=_stop_when(pid_file))
    pid = int(pid_file.read_text())
    for _ in range(100):
        if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return
        time.sleep(0.05)
    raise AssertionError("the archive tool is still running")


def test_nothing_is_moved_while_the_rebuild_is_still_alive(rebuild_as, comic, monkeypatch):
    monkeypatch.setattr(rebuild_process, "STOP_GRACE", 0)
    monkeypatch.setattr(rebuild_process, "_kill_tree", lambda proc: False)
    moved = str(comic)[:-4] + ".zip"
    rebuild_as(f"import os; os.rename({str(comic)!r}, {moved!r}); {HANG}")
    with pytest.raises(RebuildInterrupted, match="could not be ended"):
        run_rebuild(str(comic), should_stop=_stop_when(moved))
    assert os.path.exists(moved) and not comic.exists()
