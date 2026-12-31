"""Run one rebuild as a subprocess that can be given up on.

``cbz_ops.single_file`` renames a comic to ``.zip`` and then ``.zip.bak`` while
it works, so a rebuild killed half way leaves the comic under a name nothing in
the library recognises. :func:`run_rebuild` kills it when it hangs (or when the
user has asked to stop) and puts the comic back under its own name.
"""

import os
import shutil
import subprocess
import sys
import time

from core.app_logging import app_logger

# Each extraction tool already has a limit of its own (up to an hour, by
# archive size, and there are three to try). This is the backstop for what has
# none: a read or write that never returns on a stalled mount.
REBUILD_TIMEOUT = 4 * 3600
# After a stop request: long enough for most rebuilds to finish by themselves.
STOP_GRACE = 60
POLL_SECONDS = 1
KILL_WAIT = 15


class RebuildInterrupted(Exception):
    """The rebuild was given up on. The message is meant for the user."""


def run_rebuild(path, should_stop=None):
    """Rebuild *path* in a subprocess and return its exit status.

    ``should_stop()`` is asked while it runs. Raises
    :class:`RebuildInterrupted` when the rebuild was killed.
    """
    before = _Snapshot(path)
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "cbz_ops.single_file", path],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + REBUILD_TIMEOUT
    stopping = False
    while True:
        try:
            return proc.wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if not stopping and should_stop is not None and should_stop():
            stopping = True
            deadline = min(deadline, now + STOP_GRACE)
        if now >= deadline:
            break

    why = "Stopped before it finished" if stopping else "Timed out"
    if not _kill_tree(proc):
        # Still alive (blocked in the kernel on a dead mount): it may yet
        # write, so moving its files now could lose the comic.
        app_logger.error(f"Rebuild of {path} could not be stopped; its files were not touched")
        raise RebuildInterrupted(
            f"{why}, but the rebuild could not be ended. The comic may be next to "
            f"its old name as .zip or .zip.bak")
    if proc.returncode == 0:
        return 0  # it finished just before the kill
    app_logger.warning(f"Rebuild of {path} was ended: {why}")
    if not before.restore():
        raise RebuildInterrupted(f"{why}, and the comic could not be put back. "
                                 f"Look for it as .zip or .zip.bak")
    raise RebuildInterrupted(f"{why}; the file was left as it was")


def _kill_tree(proc):
    """Kill the rebuild and the archive tool it may be waiting for.

    The tools run in sessions of their own (``helpers.run_archive_tool``), so a
    process-group kill would miss them. The rebuild is suspended first: it
    cannot start another tool, or tidy up, while its children are listed.
    Returns False when the rebuild or a tool is still alive afterwards.
    """
    import psutil

    children = []
    try:
        parent = psutil.Process(proc.pid)
        parent.suspend()
        children = parent.children(recursive=True)
    except psutil.Error:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    for child in children:
        try:
            child.kill()
        except psutil.Error:
            pass
    # Popen reaps its own child; psutil must not wait for that one.
    try:
        proc.wait(timeout=KILL_WAIT)
    except subprocess.TimeoutExpired:
        return False
    _gone, alive = psutil.wait_procs(children, timeout=KILL_WAIT)
    return not alive


def _signature(path):
    """Size and mtime: what a rename keeps. None when there is no such file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


class _Snapshot:
    """What was there before the rebuild, to put it back afterwards."""

    def __init__(self, path):
        self.path = path
        directory, filename = os.path.split(path)
        self.base = os.path.join(directory, os.path.splitext(filename)[0])
        self.signature = _signature(path)
        self.output = self.base + ".cbz"
        scratch = (self.base + "_folder",
                   os.path.join(directory, f".temp_{os.path.basename(self.base)}"))
        # Only what the rebuild created is ours to remove.
        self.scratch = [d for d in scratch if not os.path.lexists(d)]
        self.had_output = os.path.lexists(self.output)

    def restore(self):
        """Undo a killed rebuild. True when the comic is under its own name."""
        try:
            if _signature(self.path) != self.signature:
                # The comic is recognised by its size and mtime, never by name
                # alone: an unrelated .zip or .rar may sit beside it.
                for suffix in (".zip.bak", ".zip", ".rar"):
                    if _signature(self.base + suffix) == self.signature:
                        os.replace(self.base + suffix, self.path)
                        break
            elif self.output != self.path and not self.had_output:
                # A converted copy beside an original that is still there.
                if os.path.exists(self.output):
                    os.remove(self.output)
        except OSError as e:
            app_logger.error(f"Could not restore {self.path} after a stopped rebuild: {e}")

        for folder in self.scratch:
            if os.path.isdir(folder):
                shutil.rmtree(folder, ignore_errors=True)
        return os.path.exists(self.path)
