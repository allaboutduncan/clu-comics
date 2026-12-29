"""A backup must never open the live database file itself.

POSIX drops *every* ``fcntl`` lock a process holds on a file as soon as the
process closes *any* descriptor on it. ``backup_database`` hashed the live
``.db`` with a plain ``open()``, so SQLite's locks in the app process vanished;
the next connection ``monitor.py`` closed believed it was the last one,
checkpointed, and deleted the ``-wal`` the app was still writing to. The result
was "disk I/O error" followed by "database disk image is malformed".

Windows locks are per handle, so the real reproduction only runs on POSIX. The
audit-hook tests assert the cause, not the damage, and run everywhere.
"""
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from unittest.mock import patch

import pytest

from core import database

# sys.addaudithook cannot be undone, so one permanent hook records only while
# a test has switched it on.
_recording = None


def _audit(event, args):
    if _recording is not None and event == "open":
        _recording.append(args[0])


sys.addaudithook(_audit)


def _raw_opens_of_live_db(db_path, action):
    """Run ``action`` and return the live files it opened outside SQLite."""
    global _recording
    _recording = opened = []
    try:
        result = action()
    finally:
        _recording = None
    live = {os.path.abspath(db_path + s) for s in ("", "-wal", "-shm")}
    hits = [
        p for p in opened
        if isinstance(p, (str, os.PathLike)) and os.path.abspath(p) in live
    ]
    return result, hits


def _write(conn, key):
    conn.execute(
        "INSERT INTO user_preferences (key, value) VALUES (?, ?)", (key, "x" * 500)
    )
    conn.commit()


def _listing(db_path):
    return os.listdir(os.path.dirname(db_path))


class TestNoRawOpenOfTheLiveDatabase:
    def test_the_recorder_sees_a_raw_open(self, db_path, db_connection):
        """Without this, a hook that recorded nothing would pass the rest."""
        _, hits = _raw_opens_of_live_db(db_path, lambda: open(db_path, "rb").close())
        assert hits == [db_path]

    def test_backup(self, db_path, db_connection):
        name, hits = _raw_opens_of_live_db(db_path, database.backup_database)
        assert name.startswith("comic_utils_backup_")
        assert hits == []

    def test_unchanged_backup(self, db_path, db_connection):
        assert database.backup_database()
        name, hits = _raw_opens_of_live_db(db_path, database.backup_database)
        assert name is None
        assert hits == []

    def test_quarantine(self, db_path, db_connection):
        name, hits = _raw_opens_of_live_db(
            db_path, lambda: database.backup_database(known_integrity=False)
        )
        assert name.startswith("comic_utils_corrupt_")
        assert hits == []


@pytest.mark.skipif(os.name == "nt", reason="Windows locks are per handle")
class TestSecondProcessKeepsTheWal:
    """The reported failure, end to end, with a child standing in for monitor.py."""

    _OTHER_PROCESS = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], timeout=5)\n"
        "c.execute('SELECT COUNT(*) FROM user_preferences').fetchone()\n"
        "c.close()\n"
    )

    @pytest.mark.parametrize("known_integrity", [None, False])
    def test_database_survives(self, db_path, db_connection, known_integrity):
        _write(db_connection, "before")

        assert database.backup_database(known_integrity=known_integrity)

        for i in range(5):
            subprocess.run(
                [sys.executable, "-I", "-c", self._OTHER_PROCESS, db_path],
                check=True, timeout=60,
            )
            assert os.path.exists(db_path + "-wal"), (
                "another process deleted the WAL while this one still had the "
                "database open: the backup dropped our locks"
            )
            _write(db_connection, f"after-{i}")
            other = sqlite3.connect(db_path, timeout=5)
            try:
                _write(other, f"other-{i}")
            finally:
                other.close()

        assert database.check_integrity(db_path, quick=False) == (True, "ok")
        rows = db_connection.execute(
            "SELECT COUNT(*) FROM user_preferences "
            "WHERE key LIKE 'after-%' OR key LIKE 'other-%'"
        ).fetchone()[0]
        assert rows == 10


class TestChangeDetection:
    def test_a_commit_still_in_the_wal_is_a_change(self, db_path, db_connection):
        """The old hash read only the main file, so a change that had not been
        checkpointed yet looked like no change and the backup was skipped."""
        db_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert database.backup_database()

        _write(db_connection, "only-in-the-wal")
        name = database.backup_database()
        assert name, "a committed change was reported as unchanged"

        folder = os.path.dirname(db_path)
        with zipfile.ZipFile(os.path.join(folder, name)) as zf:
            assert b"only-in-the-wal" in zf.read("comic_utils.db")

    def test_unchanged_is_skipped_and_leaves_nothing(self, db_path, db_connection):
        assert database.backup_database()
        before = sorted(_listing(db_path))
        assert database.backup_database() is None
        assert sorted(_listing(db_path)) == before


class TestQuarantineSnapshot:
    def test_holds_the_database_and_is_deduplicated(self, db_path, db_connection):
        name = database.backup_database(known_integrity=False)
        with zipfile.ZipFile(os.path.join(os.path.dirname(db_path), name)) as zf:
            names = zf.namelist()
            assert names[0] == "comic_utils.db"
            assert "comic_utils.db-wal" in names
            assert len(zf.read("comic_utils.db")) == os.path.getsize(db_path)

        before = sorted(_listing(db_path))
        assert database.backup_database(known_integrity=False) is None
        assert sorted(_listing(db_path)) == before

    @pytest.mark.parametrize("failure", ["exit", "timeout"])
    def test_a_failed_child_is_none_and_leaves_nothing(
        self, db_path, db_connection, failure
    ):
        """None, not False: False would abort the restore the user needs."""
        def _run(cmd, **kwargs):
            # What a killed child leaves behind.
            with open(json.loads(kwargs["input"])["dest"] + ".partial", "wb") as f:
                f.write(b"half")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 1)
            return subprocess.CompletedProcess(cmd, 1, "", "boom")

        before = sorted(_listing(db_path))
        with patch.object(database.subprocess, "run", _run):
            assert database.backup_database(known_integrity=False) is None
        assert sorted(_listing(db_path)) == before
