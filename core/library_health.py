"""The rolling library health scan: integrity, duplicates and strays.

Nothing under WATCH or TARGET is part of the library: it is never hashed,
counted, paired as a duplicate or listed (``helpers.library.staging_matcher``,
``purge_staging_rows``).

Library Health used to be report-only -- a file appeared because an operation
tried to read it and failed -- so an empty page meant "nothing has failed", not
"your library is clean". This module is the opt-in answer: it goes looking.

Things that look arbitrary and are not:

- **It is rolling and resumable, not a full pass.** Each run checks a bounded
  batch (``library_health_batch`` files, and a wall-clock budget), oldest-checked
  first, so a multi-TB library is covered over days with bounded I/O. There is no
  cursor to lose: "needs checking" is derived from ``file_health`` against
  ``file_index`` every time, so a restart, a crash or an index rebuild just
  continues. Files are re-verified after ``library_health_recheck_days`` too --
  without that, bit rot in a file nobody touches would never be found.
- **Results live in ``file_health``, not on ``file_index``.** A rebuild rewrites
  the index wholesale (``DELETE FROM file_index``), and a content hash is the one
  thing here that is expensive to recompute. A row is trusted only while its
  ``(size, mtime)`` still equal the index's, so a rewritten file is re-checked
  with no hook on the writer.
- **A file is stamped only after its outcome is recorded**, the same rule as
  ``core.reading_list_sync.apply``: stamping first would make the next run skip a
  file whose problem was never written down.
- **A mount that goes away mid-run must not flood the ledger.** An unreachable
  library root is excluded from the query up front, and ten consecutive OSErrors
  are never recorded (the streak is held back), because "every file failed at
  once" is a mount, not ten damaged comics. They are *deferred* and the folder
  they share is left out of the rest of the run, so one place that will not
  read cannot stop the rest of the library being checked.
  ``helpers.library.is_path_provably_gone`` is the evidence
  rule: a missing file proves something only while its library root is
  mounted (non-empty), and a file proven gone is forgotten rather than counted
  toward the streak (#693).
- **Heavy checks are paced separately from the cheap ones.** The series.json
  and empty-folder walks run at most once a day on a schedule
  (``CHEAP_CHECK_INTERVAL``), though the batch runs every time. A manual run does
  both.
- **Duplicates are derived, never stored.** "Exact" is two ``file_health`` rows
  with one hash whose files are still indexed, or with one page signature
  (the same pages in different packaging); "likely" is the same tagged
  series+issue(+year+publisher), or a same-folder name that differs only by a
  copy marker. A likely group is never acted on automatically, and nothing here
  deletes: ``resolve_group`` is the only mover and it is user-driven.
- **A dismissed group is keyed on its member set.** A new copy of an issue the
  user already waved through re-opens the group.
- **The summary never recomputes duplicates.** The header badge polls it; the
  group counts and coverage are stored when a scan finishes, and the review page
  derives the live set (regrouping only when the index rows changed).
"""

import hashlib
import io
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zipfile

from core.app_logging import app_logger
from core.series_names import ascii_words
from core.problem_files import (
    CLASS_CBR_BESIDE_CBZ,
    CLASS_EMPTY_FOLDER,
    CLASS_NO_PAGES,
    CLASS_SIDECAR_ONLY_FOLDER,
    CLASS_STRAY_STAGING,
    SOURCE_EMPTY_FOLDER,
    SOURCE_INTEGRITY,
    SOURCE_ORPHAN,
    SOURCE_SERIES_JSON,
    clear_problem,
    count_problems,
    get_problem,
    record_problem,
)

HASHED_EXTS = (".cbz", ".zip", ".cbr", ".rar", ".pdf")
ZIP_EXTS = (".cbz", ".zip")
COMIC_EXTS = (".cbz", ".cbr", ".pdf")
PAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")

# series.json and empty-folder walks are not worth repeating on every batch.
CHEAP_CHECK_INTERVAL = 24 * 3600
# Ten files failing in a row is a mount, not ten damaged comics.
MAX_CONSECUTIVE_IO_ERRORS = 10
DEFAULT_TIME_BUDGET = 900
# A ZIP up to this size is read once: hashed and CRC-checked from one buffer.
# Above it the file is read twice (hash, then the archive check), as it always
# was. On a network or FUSE mount the second read is not served from a page
# cache, so for an ordinary comic this halves the I/O.
SINGLE_READ_MAX_BYTES = 128 * 1024 * 1024
# file_health stamps are committed in groups: one fsync per file made the
# database the slow part of a scan on a fast disk.
COMMIT_EVERY_FILES = 25
COMMIT_EVERY_SECONDS = 5
# A file that could not be judged this run (its folder would not read, or its
# finding could not be written down). No hash, no ledger row, and it goes to
# the back of the queue to be tried again after DEFERRED_RETRY_SECONDS -- not
# after library_health_recheck_days, and not at the head of every batch.
STATUS_DEFERRED = "deferred"
DEFERRED_RETRY_SECONDS = 6 * 3600
# How many separate places one batch will route around before giving up.
MAX_SKIPPED_SCOPES = 20
COVERAGE_CACHE_SECONDS = 60
DEFAULT_DUPLICATE_PAGE = 100
# Content evidence for duplicate verification (#837). Bump the version to have
# the scan collect it again for every archive.
EVIDENCE_VERSION = 1
# The evidence pass reads a zip directory and one image, not the whole file,
# so it may cover this many times the batch size in one run.
EVIDENCE_BATCH_FACTOR = 5
# Two covers this close (64-bit pHash, core/cover_hash.py) are one cover; above
# the second figure they are different covers. Between the two nothing is
# claimed. Provisional: the figures Metron cover matching uses, pending
# calibration on real duplicate pairs (tools/duplicate_evidence.py).
COVER_SAME_DISTANCE = 10
COVER_DIFFERENT_DISTANCE = 16
# A group this large is not compared pair by pair.
MAX_VERIFIED_MEMBERS = 40
MAX_DUPLICATE_PAGE = 500

STATE_KEY = "library_health_state"

# One scan at a time: they walk the same rows and the same disks.
_scan_lock = threading.Lock()
# Set by the page's Stop button; checked between files and between phases.
_stop_event = threading.Event()


# ---------------------------------------------------------------------------
# Claiming (shared by the schedule and the "Run scan now" button)
# ---------------------------------------------------------------------------

def claim_scan():
    """Take the single-flight claim. False means a scan is already running."""
    if not _scan_lock.acquire(blocking=False):
        return False
    _stop_event.clear()
    return True


def release_scan():
    try:
        _scan_lock.release()
    except RuntimeError:
        pass


def scan_running():
    return _scan_lock.locked()


def request_stop():
    """Ask the running scan to stop after the file it is on. False if none is running.

    What it has checked so far is kept: every result is stamped as it is made,
    so the next run simply continues.
    """
    if not _scan_lock.locked():
        return False
    _stop_event.set()
    return True


def stop_requested():
    return _stop_event.is_set()


# ---------------------------------------------------------------------------
# WATCH and TARGET are not the library
# ---------------------------------------------------------------------------

def _staging_matcher():
    """``helpers.library.staging_matcher()``, or a matcher that says "no" if it fails."""
    try:
        from helpers.library import staging_matcher

        return staging_matcher()
    except Exception as e:
        app_logger.debug(f"Library health: staging roots unavailable: {e}")
        return lambda path, is_dir=False: None


def purge_staging_rows():
    """Drop what earlier versions recorded about files in WATCH and TARGET.

    Neither folder is part of the library, so nothing in them is indexed,
    hashed, paired as a duplicate or listed -- but several writers used to put
    them in ``file_index`` (a CBR converted in TARGET was indexed on every
    download), and a row outside every library root is never pruned by an
    index sync. This removes those rows from ``file_index`` and
    ``file_health``, and from the ledger everything except what the folder
    monitor itself reports about a file in WATCH. Every "left in WATCH"
    (stray) row goes too: that check no longer exists.

    Never raises. Returns ``{index, health, problems}`` (rows removed).
    """
    from core.database import db_conn
    from core.problem_files import staging_refusal

    out = {"index": 0, "health": 0, "problems": 0}
    try:
        match = _staging_matcher()
        with db_conn() as conn:
            if not conn:
                return out
            index_paths = [
                path for path, kind in conn.execute(
                    "SELECT path, type FROM file_index"
                ).fetchall()
                if match(path, is_dir=(kind == "directory"))
            ]
            health_paths = [
                path for (path,) in conn.execute("SELECT path FROM file_health").fetchall()
                if match(path)
            ]
            problem_keys = [
                (path, source) for path, source, klass in conn.execute(
                    "SELECT path, source, error_class FROM problem_files"
                ).fetchall()
                if klass == CLASS_STRAY_STAGING
                or staging_refusal(path, source, matcher=match) is not None
            ]
            if not (index_paths or health_paths or problem_keys):
                return out
            conn.executemany("DELETE FROM file_index WHERE path = ?",
                             [(p,) for p in index_paths])
            conn.executemany("DELETE FROM file_health WHERE path = ?",
                             [(p,) for p in health_paths])
            conn.executemany("DELETE FROM problem_files WHERE path = ? AND source = ?",
                             problem_keys)
            conn.commit()
            out = {"index": len(index_paths), "health": len(health_paths),
                   "problems": len(problem_keys)}
        app_logger.info(
            "Library health: removed WATCH/TARGET entries that are not library "
            f"files ({out['index']} index, {out['health']} health, "
            f"{out['problems']} listed)"
        )
    except Exception as e:
        app_logger.error(f"Library health: could not purge staging rows: {e}")
    return out


# ---------------------------------------------------------------------------
# Single-file check
# ---------------------------------------------------------------------------

def hash_file(path):
    """MD5 of the file's bytes (a duplicate fingerprint, not for security)."""
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_evidence(zf):
    """What an open ZIP holds, for telling two copies of a comic apart.

    ``{page_count, page_sig, page_crcs, cover_hashes}``: the page images'
    ``(CRC-32, uncompressed size)`` pairs straight from the zip directory (no
    entry is decompressed), a signature of that set, and the cover's
    perceptual hashes. Pages are image entries only, so a copy with a
    ComicInfo.xml added has the same signature as one without. Never raises.
    """
    out = {"page_count": 0, "page_sig": None, "page_crcs": None, "cover_hashes": None}
    try:
        from core.comic_pages import is_page_name
        from core.cover_hash import cover_hashes_from_zip

        infos = [
            i for i in zf.infolist()
            if not i.is_dir() and is_page_name(i.filename)
        ]
        out["page_count"] = len(infos)
        # An empty entry has CRC 0 whatever it was meant to be: no evidence.
        pairs = sorted({
            (i.CRC & 0xFFFFFFFF, i.file_size & 0xFFFFFFFF)
            for i in infos if i.file_size
        })
        if pairs:
            blob = b"".join(struct.pack("<II", crc, size) for crc, size in pairs)
            out["page_crcs"] = blob
            out["page_sig"] = hashlib.sha1(blob, usedforsecurity=False).hexdigest()
        covers = cover_hashes_from_zip(zf)
        if covers:
            out["cover_hashes"] = ",".join(covers)
    except Exception as e:
        app_logger.debug(f"Library health: could not collect page evidence: {e}")
    return out


def _unpack_pages(blob):
    """The ``(crc, size)`` set stored in ``file_health.page_crcs``, or None."""
    if not blob or len(blob) % 8:
        return None
    return frozenset(struct.iter_unpack("<II", bytes(blob)))


def inspect_archive(path, data=None, evidence=None):
    """``(status, error_class, error_message)`` for one archive.

    ``status`` is ``"ok"`` or ``"damaged"``. Only ZIP/CBZ is CRC-checked: CLU
    has no CRC check for RAR (the WATCH pipeline converts those anyway) and a
    PDF is not an archive, so those are hashed and passed. The messages are the
    ones ``core.problem_files.classify`` already knows how to explain.

    ``data`` is the file's bytes when the caller has already read them
    (``check_file``), so the archive is checked without a second read.

    ``evidence`` is a dict the caller wants filled with ``collect_evidence``
    while the archive is open. It is filled only for an archive that passes:
    a damaged file is "not verified", never compared.
    """
    lower = path.lower()
    if not lower.endswith(ZIP_EXTS):
        return "ok", None, None
    try:
        size = len(data) if data is not None else os.path.getsize(path)
        if size == 0:
            return "damaged", "EmptyFile", "The file is empty (0 bytes)"
        # ZipFile raises BadZipFile("File is not a zip file") itself; a separate
        # is_zipfile() was one more open of the file for the same answer.
        with zipfile.ZipFile(io.BytesIO(data) if data is not None else path) as zf:
            bad = zf.testzip()
            if bad is not None:
                return "damaged", "BadCRC", f"Bad CRC-32 for file '{bad}'"
            # Only a .cbz is *a comic*; a .zip in a library may be anything, and
            # "no pages" would be a false alarm on it. Its CRCs are still checked.
            if lower.endswith(".cbz"):
                pages = [
                    n for n in zf.namelist()
                    if n.lower().endswith(PAGE_EXTENSIONS)
                    and not os.path.basename(n).startswith(("._", "."))
                ]
                if not pages:
                    return "damaged", CLASS_NO_PAGES, "Archive contains no page images"
            if evidence is not None:
                evidence.update(collect_evidence(zf))
    except OSError:
        raise
    except Exception as e:
        from helpers import archive_error_detail

        return "damaged", type(e).__name__, archive_error_detail(e)
    return "ok", None, None


def check_file(path, evidence=None):
    """Hash and verify one file. Raises OSError when it cannot be read.

    Returns ``(digest, status, error_class, error_message)``. A ZIP no larger
    than ``SINGLE_READ_MAX_BYTES`` is read **once** and both the hash and the
    archive check run on that buffer; anything else is hashed in chunks and,
    if it is an archive, opened again. ``evidence``: see ``inspect_archive``.
    """
    if path.lower().endswith(ZIP_EXTS):
        try:
            small = os.path.getsize(path) <= SINGLE_READ_MAX_BYTES
        except OSError:
            raise
        if small:
            with open(path, "rb") as f:
                data = f.read()
            digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
            status, cls, msg = inspect_archive(path, data=data, evidence=evidence)
            return digest, status, cls, msg
    digest = hash_file(path)
    status, cls, msg = inspect_archive(path, evidence=evidence)
    return digest, status, cls, msg


def _index_signature(conn, path):
    """``(size, modified_at)`` as the index holds them, or None if unindexed."""
    row = conn.execute(
        "SELECT size, modified_at FROM file_index WHERE path = ?", (path,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def _evidence_values(evidence):
    """The five evidence columns for one row. ``{}``/None: never collected."""
    if not evidence:
        return (None, None, None, None, None)
    return (
        evidence.get("page_count"), evidence.get("page_sig"),
        evidence.get("page_crcs"), evidence.get("cover_hashes"),
        EVIDENCE_VERSION,
    )


def _store_health(conn, path, digest, size, mtime, status, evidence=None):
    # The evidence is written with the row, never kept from the one it
    # replaces: this runs when the file was read again, and what the old row
    # said about its pages may no longer be true.
    conn.execute(
        """
        INSERT OR REPLACE INTO file_health
            (path, content_hash, size, mtime, checked_at, status,
             page_count, page_sig, page_crcs, cover_hashes, evidence_version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (path, digest, size, mtime, time.time(), status) + _evidence_values(evidence),
    )


def _apply_outcome(path, status, cls, msg):
    """Write the ledger row for one finished check (before stamping it)."""
    if status == "ok":
        clear_problem(path, SOURCE_INTEGRITY)
        return True
    return record_problem(path, SOURCE_INTEGRITY, error_class=cls, error_message=msg)


def recheck_file(path):
    """Re-verify one file now. ``(ok, message)``; records or clears its own row."""
    from core.database import db_conn
    from core.problem_files import staging_refusal

    if staging_refusal(path, SOURCE_INTEGRITY) is not None:
        # Not a library file: the scan does not judge it, so neither does this.
        clear_problem(path, SOURCE_INTEGRITY)
        return True, "Files in WATCH and TARGET are not checked"
    evidence = {}
    try:
        digest, status, cls, msg = check_file(path, evidence=evidence)
    except OSError as e:
        record_problem(path, SOURCE_INTEGRITY, exc=e)
        return False, "Could not read the file"
    _apply_outcome(path, status, cls, msg)
    try:
        with db_conn() as conn:
            if conn:
                sig = _index_signature(conn, path)
                if sig is None:
                    st = os.stat(path)
                    sig = (st.st_size, st.st_mtime)
                _store_health(conn, path, digest, sig[0], sig[1], status,
                              evidence=evidence)
                conn.commit()
    except Exception as e:
        app_logger.error(f"Could not store health for {path}: {e}")
    if status == "ok":
        return True, "Archive verified"
    return False, "Still damaged"


# ---------------------------------------------------------------------------
# The rolling batch
# ---------------------------------------------------------------------------

def _ext_clause(column, exts):
    return "(" + " OR ".join(f"LOWER({column}) LIKE '%{e}'" for e in exts) + ")"


def _unreachable_roots():
    """Library roots that are not mounted right now.

    ``is_root_mounted``, not ``isdir``: an unmounted bind mount is still a
    directory, just an empty one, and every file under it would be an OSError.
    """
    from helpers.library import get_library_roots, is_root_mounted

    out = []
    try:
        for root in get_library_roots():
            if not is_root_mounted(root):
                out.append(root)
    except Exception as e:
        app_logger.debug(f"Library health: could not list roots: {e}")
    return out


def _like_under(folder):
    """``LIKE`` patterns (for ``ESCAPE '\\'``) for everything under ``folder``.

    One per separator: index rows on Windows are written with either.
    """
    base = folder.rstrip("/\\")
    escaped = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return [escaped + "/%", escaped + "\\\\%"]


def files_needing_check(limit, recheck_days, exclude_roots=()):
    """Index rows with no trustworthy ``file_health`` row, stalest first.

    ``exclude_roots`` are folders to leave out entirely (unmounted libraries,
    and places this batch has already found unreadable). A ``deferred`` row is
    due again after ``DEFERRED_RETRY_SECONDS``. Nothing under WATCH or TARGET
    is ever returned.
    """
    from core.database import db_conn

    now = time.time()
    cutoff = now - max(1, recheck_days) * 86400
    sql = (
        "SELECT f.path, f.size, f.modified_at FROM file_index f "
        "LEFT JOIN file_health h ON h.path = f.path "
        "WHERE f.type = 'file' AND " + _ext_clause("f.path", HASHED_EXTS) + " "
        "AND (h.path IS NULL OR h.mtime IS NOT f.modified_at "
        "     OR h.size IS NOT f.size OR h.checked_at < ? "
        "     OR (h.status = ? AND h.checked_at < ?)) "
    )
    params = [cutoff, STATUS_DEFERRED, now - DEFERRED_RETRY_SECONDS]
    for root in exclude_roots:
        for pattern in _like_under(root):
            sql += "AND f.path NOT LIKE ? ESCAPE '\\' "
            params.append(pattern)
    sql += "ORDER BY COALESCE(h.checked_at, 0) ASC LIMIT ?"
    params.append(limit)
    try:
        with db_conn() as conn:
            if not conn:
                return []
            rows = conn.execute(sql, params).fetchall()
    except Exception as e:
        app_logger.error(f"Library health: could not list files to check: {e}")
        return []
    match = _staging_matcher()
    return [
        {"path": r[0], "size": r[1], "mtime": r[2]}
        for r in rows if not match(r[0])
    ]


def files_needing_evidence(limit, exclude_roots=()):
    """Healthy archives the scan has checked but holds no page evidence for.

    Rows written before the evidence existed (or under an older
    ``EVIDENCE_VERSION``). Only a row that is still trusted and passed: a
    stale or damaged one gets its evidence, or none, from the full check.
    """
    from core.database import db_conn

    sql = (
        "SELECT f.path, f.size, f.modified_at FROM file_index f "
        "JOIN file_health h ON h.path = f.path "
        "WHERE f.type = 'file' AND " + _ext_clause("f.path", ZIP_EXTS) + " "
        "AND h.status = 'ok' AND h.mtime IS f.modified_at AND h.size IS f.size "
        "AND h.evidence_version IS NOT ? "
    )
    params = [EVIDENCE_VERSION]
    for root in exclude_roots:
        for pattern in _like_under(root):
            sql += "AND f.path NOT LIKE ? ESCAPE '\\' "
            params.append(pattern)
    sql += "ORDER BY h.checked_at ASC LIMIT ?"
    params.append(limit)
    try:
        with db_conn() as conn:
            if not conn:
                return []
            rows = conn.execute(sql, params).fetchall()
    except Exception as e:
        app_logger.error(f"Library health: could not list files needing evidence: {e}")
        return []
    match = _staging_matcher()
    return [
        {"path": r[0], "size": r[1], "mtime": r[2]}
        for r in rows if not match(r[0])
    ]


def _evidence_pass(conn, limit, exclude, roots, deadline, bump):
    """Fill in page evidence for archives checked before it existed.

    Reads the zip directory and the cover only: no hash, no CRC check, and
    ``checked_at`` does not move, so the file's place in the re-check queue is
    untouched. An archive that will not open is stamped with no evidence (the
    next full check owns that verdict) so it is not tried again every run.
    Ten unreadable files in a row are a place, as in the batch: they are left
    unstamped and that folder is left out of the rest of the pass.
    Returns the number of rows filled in.
    """
    done = skipped = 0
    remaining = limit
    exclude = list(exclude)
    held = []
    seen = set()  # a re-query can return rows whose update is not committed yet

    def store(item, evidence):
        conn.execute(
            "UPDATE file_health SET page_count = ?, page_sig = ?, page_crcs = ?, "
            "cover_hashes = ?, evidence_version = ? "
            "WHERE path = ? AND size IS ? AND mtime IS ?",
            _evidence_values(evidence)[:4] + (EVIDENCE_VERSION,)
            + (item["path"], item["size"], item["mtime"]),
        )
        bump()

    while remaining > 0:
        todo = files_needing_evidence(remaining, exclude)
        if not todo:
            break
        rerouted = False
        for item in todo:
            if _stop_event.is_set() or time.monotonic() > deadline:
                remaining = 0
                break
            remaining -= 1
            if item["path"] in seen:
                continue
            seen.add(item["path"])
            try:
                with zipfile.ZipFile(item["path"]) as zf:
                    evidence = collect_evidence(zf)
            except OSError:
                held.append(item)
                if len(held) < MAX_CONSECUTIVE_IO_ERRORS:
                    continue
                scope = _streak_scope([h["path"] for h in held], roots)
                held.clear()
                if scope is None or skipped >= MAX_SKIPPED_SCOPES:
                    remaining = 0
                else:
                    exclude.append(scope)
                    skipped += 1
                    rerouted = True
                break
            except Exception as e:
                app_logger.debug(
                    f"Library health: no page evidence for {item['path']}: {e}"
                )
                evidence = None
            for h in held:
                store(h, None)
            held.clear()
            store(item, evidence)
            if evidence:
                done += 1
        if not rerouted:
            break
    for h in held:
        store(h, None)
    return done


def _open_integrity_paths():
    """Paths that have an ``integrity`` row now, or None if that cannot be read.

    Loaded once per batch so a healthy file with no row costs no ledger call at
    all: clearing "just in case" was a connection and a commit per file.
    """
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return None
            return {
                r[0] for r in conn.execute(
                    "SELECT path FROM problem_files WHERE source = ?", (SOURCE_INTEGRITY,)
                ).fetchall()
            }
    except Exception as e:
        app_logger.debug(f"Library health: could not read integrity rows: {e}")
        return None


def _streak_scope(paths, roots):
    """The folder a run of unreadable files has in common, or None.

    One folder when they all sit in it (a permissions problem on a series
    folder), otherwise the library root they share (a mount that went away).
    None when they share neither: that is not something to route around.
    The answer is spelled as the index spells it, because it is matched
    against index paths.
    """
    parents = {os.path.dirname(p) for p in paths}
    if len(parents) == 1:
        parent = next(iter(parents))
        return parent or None
    for root in sorted(roots, key=len, reverse=True):
        base = root.rstrip("/\\")
        if base and all(p.startswith((base + "/", base + "\\")) for p in paths):
            return root
    return None


def run_batch(limit, recheck_days, time_budget=DEFAULT_TIME_BUDGET, op_id=None):
    """Check up to ``limit`` files. Never raises. Returns a stats dict.

    ``aborted`` means the batch gave up; ``skipped`` lists folders it routed
    around because nothing in them would read (they are tried again later);
    ``stopped`` means the user asked it to stop.
    """
    from core.app_state import update_operation
    from core.database import db_conn

    stats = {
        "checked": 0, "damaged": 0, "unreadable": 0, "missing": 0,
        "deferred": 0, "aborted": False, "stopped": False, "cleared": 0,
        "skipped": [], "evidence": 0,
    }
    started = time.monotonic()
    vanished = []
    try:
        from helpers.library import get_library_roots, is_path_provably_gone

        roots, mounted = get_library_roots(), {}
        exclude = list(_unreachable_roots())
        open_rows = _open_integrity_paths()

        with db_conn() as conn:
            if not conn:
                return stats
            pending_commit = {"n": 0, "at": time.monotonic()}

            def commit(force=False):
                if not pending_commit["n"]:
                    return
                if (force or pending_commit["n"] >= COMMIT_EVERY_FILES
                        or time.monotonic() - pending_commit["at"] >= COMMIT_EVERY_SECONDS):
                    conn.commit()
                    pending_commit["n"], pending_commit["at"] = 0, time.monotonic()

            def bump():
                pending_commit["n"] += 1
                commit()

            def stamp(path, size, mtime, digest, status, evidence=None):
                _store_health(conn, path, digest, size, mtime, status, evidence=evidence)
                bump()

            def ledger(fn, *args, **kwargs):
                # The ledger writes on its own connection. Holding this one's
                # write transaction open across that would make it wait out
                # busy_timeout, so the stamps so far are committed first.
                commit(force=True)
                return fn(*args, **kwargs)

            def defer(path, size, mtime):
                stamp(path, size, mtime, None, STATUS_DEFERRED)
                stats["deferred"] += 1

            def settle(item):
                """Record one finished check, then stamp it -- in that order.

                A finding that could not be written down (the ledger is full,
                or the write failed) is deferred, never stamped as damaged:
                the stamp would hide the file from every scan for
                ``recheck_days`` with its damage recorded nowhere.
                """
                path, size, mtime, digest, status, cls, msg, exc = item[:8]
                evidence = item[8] if len(item) > 8 else None
                if exc is not None:
                    if ledger(record_problem, path, SOURCE_INTEGRITY, exc=exc):
                        stats["unreadable"] += 1
                        stamp(path, size, mtime, None, "unreadable")
                        if open_rows is not None:
                            open_rows.add(path)
                    else:
                        defer(path, size, mtime)
                elif status == "ok":
                    if open_rows is None or path in open_rows:
                        if ledger(clear_problem, path, SOURCE_INTEGRITY):
                            stats["cleared"] += 1
                        if open_rows is not None:
                            open_rows.discard(path)
                    stamp(path, size, mtime, digest, status, evidence=evidence)
                else:
                    if ledger(record_problem, path, SOURCE_INTEGRITY,
                              error_class=cls, error_message=msg):
                        stats["damaged"] += 1
                        stamp(path, size, mtime, digest, status)
                        if open_rows is not None:
                            open_rows.add(path)
                    else:
                        defer(path, size, mtime)
                stats["checked"] += 1

            try:
                remaining = limit
                seen = 0
                held = []  # outcomes held back until the streak is known to be clean
                finished = False
                while remaining > 0 and not finished:
                    todo = files_needing_check(remaining, recheck_days, exclude)
                    if not todo:
                        break
                    total = seen + len(todo)
                    rerouted = False
                    for item in todo:
                        if _stop_event.is_set():
                            stats["stopped"] = True
                            finished = True
                            break
                        if time.monotonic() - started > time_budget:
                            finished = True
                            break
                        path = item["path"]
                        if op_id:
                            # Before every file, not every tenth: ten large
                            # archives on a slow disk outlast STALE_TIMEOUT.
                            update_operation(
                                op_id, detail=f"Checked {seen} of {total} files"
                            )
                        seen += 1
                        remaining -= 1
                        evidence = {}
                        try:
                            digest, status, cls, msg = check_file(path, evidence=evidence)
                        except FileNotFoundError:
                            parent = os.path.dirname(path)
                            if parent and os.path.isdir(parent):
                                # Gone from a folder that is there: the index is behind.
                                # Stamp it so it stops heading the queue; no ledger row
                                # (listing would prune it at once -- _is_definitely_gone).
                                stamp(path, item["size"], item["mtime"], None, "missing")
                                stats["missing"] += 1
                                for h in held:
                                    settle(h)
                                held.clear()
                                continue
                            if is_path_provably_gone(path, roots=roots, mounted=mounted):
                                # Its whole folder went, in a library that is mounted:
                                # deleted or moved outside CLU. Not a mount problem, so
                                # no streak and no integrity row; the index forgets it
                                # (#693). Counting these as I/O errors aborted every
                                # batch, because they are never stamped and so head
                                # the queue for good.
                                vanished.append(path)
                                stats["missing"] += 1
                                for h in held:
                                    settle(h)
                                held.clear()
                                continue
                            held.append((path, item["size"], item["mtime"], None, None, None, None,
                                         FileNotFoundError(path)))
                        except OSError as e:
                            held.append((path, item["size"], item["mtime"], None, None, None, None, e))
                        else:
                            # A file read: the failures before it were their own.
                            for h in held:
                                settle(h)
                            held.clear()
                            settle((path, item["size"], item["mtime"], digest, status, cls, msg,
                                    None, evidence))
                            continue
                        if len(held) < MAX_CONSECUTIVE_IO_ERRORS:
                            continue
                        # Ten in a row is a place that will not read (a mount that
                        # went away, a folder with the wrong permissions), not ten
                        # damaged comics. Nothing is recorded for them. They are
                        # deferred so they stop heading the queue, that place is
                        # left out, and the rest of the library is still checked.
                        scope = _streak_scope([h[0] for h in held], roots)
                        if scope is None or len(stats["skipped"]) >= MAX_SKIPPED_SCOPES:
                            app_logger.warning(
                                f"Library health scan stopped: {len(held)} files in a row "
                                "could not be read. This looks like a mount problem, not "
                                "damaged comics; nothing was recorded for them."
                            )
                            held.clear()
                            stats["aborted"] = True
                            finished = True
                            break
                        app_logger.warning(
                            f"Library health scan: {len(held)} files in a row could not be "
                            f"read under {scope}. This looks like a mount or permissions "
                            "problem, not damaged comics; nothing was recorded for them and "
                            "the rest of the library is still being checked."
                        )
                        for h in held:
                            defer(h[0], h[1], h[2])
                        held.clear()
                        exclude.append(scope)
                        stats["skipped"].append(scope)
                        rerouted = True
                        break
                    if not rerouted:
                        finished = True
                # A short run of failures at the end of the batch is recorded, as
                # it always was: fewer than ten is individual files.
                for h in held:
                    settle(h)
                held.clear()
                # Archives checked before page evidence existed get it from a
                # much lighter read, in what is left of this run's time.
                if not (stats["stopped"] or stats["aborted"]):
                    commit(force=True)
                    stats["evidence"] = _evidence_pass(
                        conn, max(1, limit) * EVIDENCE_BATCH_FACTOR, exclude, roots,
                        started + time_budget, bump,
                    )
            finally:
                # Whatever ends the batch, the results made so far are kept:
                # each one is a file that does not have to be read again.
                try:
                    commit(force=True)
                except Exception as e:
                    app_logger.error(f"Library health: could not save batch results: {e}")
    except Exception as e:
        app_logger.error(f"Library health batch failed: {e}")
        stats["aborted"] = True
    if vanished:
        # After the batch's own connection is closed: forget_deleted_paths
        # opens its own, and a second writer would wait out busy_timeout.
        from core.database import forget_deleted_paths

        forget_deleted_paths(vanished)
    return stats


def prune_health_rows():
    """Drop ``file_health`` rows for paths that left the index.

    Only when the index is non-empty: a rebuild in progress would otherwise look
    like "everything was deleted" and throw every hash away.
    """
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return 0
            if not conn.execute("SELECT 1 FROM file_index LIMIT 1").fetchone():
                return 0
            cur = conn.execute(
                "DELETE FROM file_health WHERE path NOT IN (SELECT path FROM file_index)"
            )
            conn.commit()
            return cur.rowcount
    except Exception as e:
        app_logger.error(f"Library health: could not prune file_health: {e}")
        return 0


# ---------------------------------------------------------------------------
# Cheap checks
# ---------------------------------------------------------------------------

def comicinfo_counts():
    """``{total, missing}`` over indexed CBZ/ZIP. Counts only, no ledger rows:
    a library with 40,000 untagged files must not become a 40,000-row page."""
    from core.database import db_conn

    out = {"total": 0, "missing": 0}
    try:
        with db_conn() as conn:
            if not conn:
                return out
            row = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN has_comicinfo = 0 THEN 1 ELSE 0 END) "
                "FROM file_index WHERE type = 'file' AND " + _ext_clause("path", ZIP_EXTS)
            ).fetchone()
            out["total"] = row[0] or 0
            out["missing"] = row[1] or 0
    except Exception as e:
        app_logger.error(f"Library health: could not count ComicInfo: {e}")
    return out


def _existing_orphan_rows(klass):
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return set()
            return {
                r[0]
                for r in conn.execute(
                    "SELECT path FROM problem_files WHERE source = ? AND error_class = ?",
                    (SOURCE_ORPHAN, klass),
                ).fetchall()
            }
    except Exception as e:
        app_logger.error(f"Library health: could not read orphan rows: {e}")
        return set()


def scan_orphans():
    """Record a ``.cbr`` sitting beside its own ``.cbz``. Never raises.

    Returns ``{pairs, cleared}``. From the index, so no library walk, and so
    nothing in WATCH or TARGET is ever looked at: comics waiting in a staging
    folder are not a library problem (the old "left in WATCH for a day" check
    is gone, and ``purge_staging_rows`` removes the rows it wrote). Rows are
    only cleared under roots that were reachable this run -- an unmounted
    library looks exactly like "every pair was fixed".
    """
    from core.database import db_conn
    from helpers.library import get_library_roots, is_root_mounted

    stats = {"pairs": 0, "cleared": 0}
    try:
        reachable = tuple(
            os.path.join(r, "") for r in get_library_roots() if is_root_mounted(r)
        )
        match = _staging_matcher()
        seen = set()
        with db_conn() as conn:
            rows = conn.execute(
                "SELECT path FROM file_index WHERE type = 'file' AND LOWER(path) LIKE '%.cbr'"
            ).fetchall() if conn else []
        for (path,) in rows:
            if match(path):
                continue
            parent = os.path.dirname(path)
            if not parent or not os.path.isdir(parent):
                continue
            base = os.path.splitext(path)[0]
            if any(os.path.isfile(base + e) for e in (".cbz", ".CBZ")):
                seen.add(path)
                stats["pairs"] += 1
                record_problem(
                    path, SOURCE_ORPHAN, error_class=CLASS_CBR_BESIDE_CBZ,
                    error_message="A .cbz with the same name is in the same folder",
                )
        for path in _existing_orphan_rows(CLASS_CBR_BESIDE_CBZ) - seen:
            if reachable and path.startswith(reachable):
                if clear_problem(path, SOURCE_ORPHAN):
                    stats["cleared"] += 1
    except Exception as e:
        app_logger.error(f"Library health: orphan scan failed: {e}")
    return stats


def recheck_orphan(path):
    """Re-evaluate one orphan row. ``(ok, message)``; clears it when it no longer holds."""
    row = get_problem(path, SOURCE_ORPHAN)
    if row is None:
        return True, "No longer listed"
    klass = row.get("error_class")
    if klass == CLASS_STRAY_STAGING or _staging_matcher()(path):
        # A row from before WATCH and TARGET stopped being checked.
        clear_problem(path, SOURCE_ORPHAN)
        return True, "Files in WATCH and TARGET are not checked"
    if not os.path.exists(path):
        clear_problem(path, SOURCE_ORPHAN)
        return True, "The file is gone"
    if klass == CLASS_CBR_BESIDE_CBZ:
        base = os.path.splitext(path)[0]
        if not any(os.path.isfile(base + e) for e in (".cbz", ".CBZ")):
            clear_problem(path, SOURCE_ORPHAN)
            return True, "No .cbz beside it any more"
        return False, "A .cbz is still beside it"
    return False, "Unknown entry"


# ---------------------------------------------------------------------------
# Empty folders
# ---------------------------------------------------------------------------
#
# A library folder with no comics in it: nothing at all, or only the metadata a
# move or a delete elsewhere left behind. Things that look arbitrary and are not:
#
# - **Only the topmost empty folder is listed.** "Publisher/Series/" with an
#   empty "Series" and nothing else in "Publisher" is one row (Publisher), not
#   two: deleting it removes the lot, and two rows would offer to delete a folder
#   that the first Delete already took away.
# - **A library root and every protected root are never listed, and the walk
#   never descends into a protected one** (WATCH/TARGET inside a library). They
#   count as content, so the folder above them is not empty either.
# - **A hidden subfolder counts as content.** The walk does not look inside it,
#   and "I did not look" must not become "there is nothing there".
# - **Only names CLU itself writes count as leftovers** -- cvinfo, series.json
#   and folder art. Anything else (a cover.jpg, a .nfo, a text file) is the
#   user's and keeps the folder off the list. OS litter (dotfiles, Thumbs.db,
#   desktop.ini) is ignored altogether.
# - **Delete re-checks.** A folder flagged yesterday may hold a comic today, so
#   ``/api/problem-files/delete`` asks ``inspect_folder`` again before trashing.

SIDECAR_NAMES = frozenset({"cvinfo", "series.json"})
# The stems routes.collection.FOLDER_ART_STEMS serves as folder art (core must
# not import routes), with helpers.FOLDER_THUMBNAIL_EXTENSIONS.
FOLDER_ART_STEMS = frozenset({"folder", "header", "overlay"})
OS_LITTER_NAMES = frozenset({"thumbs.db", "desktop.ini"})
# New empty-folder rows per scan. The ledger caps *all* open rows at
# MAX_OPEN_PROBLEMS, and a reorganised library can leave thousands of empty
# folders behind; cosmetic rows must not crowd out damaged comics.
MAX_EMPTY_FOLDER_ROWS = 500

_empty_scan_lock = threading.Lock()


def _leftover_kind(name):
    """``None`` for content, ``"litter"`` to ignore, ``"sidecar"`` for leftovers."""
    from helpers import FOLDER_THUMBNAIL_EXTENSIONS

    lower = name.lower()
    if lower.startswith(".") or lower in OS_LITTER_NAMES:
        return "litter"
    if lower in SIDECAR_NAMES:
        return "sidecar"
    stem, ext = os.path.splitext(lower)
    if stem in FOLDER_ART_STEMS and ext in FOLDER_THUMBNAIL_EXTENSIONS:
        return "sidecar"
    return None


def _empty_tree(top, protected):
    """Every folder under ``top`` (itself included) that holds no content.

    Returns ``{dirpath: leftovers}``, where ``leftovers`` is the sorted list of
    sidecar names anywhere beneath it (empty for a truly empty folder). One
    top-down walk so hidden and protected folders can be pruned, then a pass in
    reverse, which visits every child before its parent.
    """
    from helpers import is_hidden

    order = []
    info = {}
    for dirpath, dirnames, filenames in os.walk(top):
        keep, blocked = [], False
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if is_hidden(full) or os.path.realpath(full) in protected:
                blocked = True
            else:
                keep.append(d)
        dirnames[:] = keep
        leftovers, content = [], blocked
        for name in filenames:
            kind = _leftover_kind(name)
            if kind is None:
                content = True
                break
            if kind == "sidecar":
                leftovers.append(name)
        order.append(dirpath)
        info[dirpath] = (content, leftovers, [os.path.join(dirpath, d) for d in keep])

    empty = {}
    for dirpath in reversed(order):
        content, leftovers, children = info[dirpath]
        if content or any(c not in empty for c in children):
            continue
        names = set(leftovers)
        for c in children:
            names.update(empty[c])
        empty[dirpath] = sorted(names)
    return empty


def _empty_outcome(leftovers):
    """``(error_class, message)`` for an empty folder's ledger row."""
    if not leftovers:
        return CLASS_EMPTY_FOLDER, "No files"
    shown = ", ".join(leftovers[:6])
    more = f" and {len(leftovers) - 6} more" if len(leftovers) > 6 else ""
    return CLASS_SIDECAR_ONLY_FOLDER, f"Only {shown}{more}"


def _protected_realpaths():
    from helpers.library import get_protected_roots

    return {os.path.realpath(p) for p in get_protected_roots()}


def inspect_folder(path):
    """``(error_class, message)`` if ``path`` is an empty library folder, else None.

    None also for a library root, a protected root, or anything that is not a
    reachable directory -- the answer Delete needs before it trashes a folder.
    """
    try:
        if not os.path.isdir(path):
            return None
        protected = _protected_realpaths()
        if os.path.realpath(path) in protected:
            return None
        found = _empty_tree(path, protected)
    except OSError:
        return None
    if path not in found:
        return None
    return _empty_outcome(found[path])


def _existing_empty_folder_rows():
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return None
            return {
                r[0]
                for r in conn.execute(
                    "SELECT path FROM problem_files WHERE source = ?",
                    (SOURCE_EMPTY_FOLDER,),
                ).fetchall()
            }
    except Exception as e:
        app_logger.error(f"Library health: could not read empty-folder rows: {e}")
        return None


def empty_folder_scan_running():
    return _empty_scan_lock.locked()


def scan_empty_folders(op_id=None):
    """Record the library's empty folders and clear rows that no longer hold.

    Never raises. Returns ``{folders, flagged, cleared, capped}`` (``folders``
    being the empty folders found, ``flagged`` the rows written), or None when
    another empty-folder scan is already running. Rows are cleared only under
    roots that were actually walked: an unmounted library would otherwise look
    like "every empty folder was filled".
    """
    from core.app_state import operation_keepalive

    if not _empty_scan_lock.acquire(blocking=False):
        return None
    try:
        # One os.walk per library root reports nothing while it runs.
        with operation_keepalive(op_id):
            return _scan_empty_folders(op_id)
    finally:
        _empty_scan_lock.release()


def _scan_empty_folders(op_id):
    """The walk itself. The caller holds ``_empty_scan_lock``."""
    from core.app_state import update_operation
    from helpers.library import get_library_roots

    stats = {"folders": 0, "flagged": 0, "cleared": 0, "capped": 0}
    try:
        protected = _protected_realpaths()
        existing = _existing_empty_folder_rows() or set()
        walked, seen = [], set()
        for root in get_library_roots():
            if not os.path.isdir(root):
                continue
            walked.append(os.path.join(root, ""))
            if op_id:
                update_operation(op_id, detail=f"Looking for empty folders in {root}")
            found = _empty_tree(root, protected)
            for path, leftovers in sorted(found.items()):
                # The root itself is never listed, and a folder inside an empty
                # one is covered by its parent's row.
                parent = os.path.dirname(path)
                if path == root or (parent in found and parent != root):
                    continue
                stats["folders"] += 1
                seen.add(path)
                if path not in existing and stats["flagged"] >= MAX_EMPTY_FOLDER_ROWS:
                    stats["capped"] += 1
                    continue
                cls, msg = _empty_outcome(leftovers)
                if record_problem(path, SOURCE_EMPTY_FOLDER, error_class=cls, error_message=msg):
                    stats["flagged"] += 1
        for path in existing - seen:
            if walked and path.startswith(tuple(walked)):
                if clear_problem(path, SOURCE_EMPTY_FOLDER):
                    stats["cleared"] += 1
    except Exception as e:
        app_logger.error(f"Library health: empty-folder scan failed: {e}")
    app_logger.info(
        f"Empty-folder scan: {stats['flagged']} listed, {stats['cleared']} cleared"
        + (f", {stats['capped']} more not listed (cap {MAX_EMPTY_FOLDER_ROWS})"
           if stats["capped"] else "")
    )
    return stats


def recheck_empty_folder(path):
    """Re-evaluate one empty-folder row. ``(ok, message)``, as ``recheck_orphan``."""
    if get_problem(path, SOURCE_EMPTY_FOLDER) is None:
        return True, "No longer listed"
    if not os.path.isdir(path):
        clear_problem(path, SOURCE_EMPTY_FOLDER)
        return True, "The folder is gone"
    outcome = inspect_folder(path)
    if outcome is None:
        clear_problem(path, SOURCE_EMPTY_FOLDER)
        return True, "The folder has content now"
    record_problem(path, SOURCE_EMPTY_FOLDER, error_class=outcome[0], error_message=outcome[1])
    return False, "Still empty"


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------

_COPY_MARKER = re.compile(r"\s*\(\d{1,3}\)\s*$")
_CLAIM_SUFFIX = re.compile(r"_\d{1,3}$")


def _norm_text(value):
    return ascii_words(value)


def _norm_number(value):
    """``"001"`` and ``"1"`` are one issue; ``"-1"`` keeps its sign (see the
    negative-issue-number handling in the matcher and renamer)."""
    v = (value or "").strip().lower()
    if not v:
        return ""
    m = re.fullmatch(r"(-?)0*(\d+)(.*)", v)
    if not m:
        return v
    return f"{m.group(1)}{m.group(2)}{m.group(3)}"


def name_key(filename):
    """A filename with only copy markers removed.

    Deliberately *not* "strip every parenthetical": that would fold
    ``Batman 001 (Variant A)`` into ``Batman 001 (Variant B)``. Only the two
    markers CLU and file managers actually append are dropped -- a trailing
    ``(1)`` and the ``_4`` a download name-claim adds.
    """
    base = os.path.splitext(filename)[0]
    base = _COPY_MARKER.sub("", base)
    base = _CLAIM_SUFFIX.sub("", base)
    # "-1" is a real issue number, distinct from "1" (see the negative-issue
    # handling in the matcher); _norm_text would otherwise drop the sign.
    base = re.sub(r"(?<![A-Za-z0-9])-(?=\d)", " neg", base)
    return _norm_text(base)


_BRACKETED = re.compile(r"[\(\[][^\)\]]*[\)\]]")


def issue_stem(filename, number):
    """The series part of a comic's filename: everything before its issue number.

    ``Future Quest 001 (2016).cbz`` -> ``future quest``;
    ``Aquaman - Jabberjaw Special 001 (2018).cbz`` -> ``aquaman jabberjaw special``.
    Brackets and copy markers go first, so ``Batman 001 (1).cbz`` and
    ``Batman 001 (digital).cbz`` share a stem. Plain regexes, not
    ``parse_comic_filename``: that logs at INFO on every match, and this runs
    once per file in the library.
    """
    base = os.path.splitext(os.path.basename(filename))[0]
    base = _BRACKETED.sub(" ", base)
    base = _CLAIM_SUFFIX.sub("", base)
    tokens = _norm_text(base).split()
    target = _norm_number(number)
    for i, tok in enumerate(tokens):
        if i > 0 and _norm_number(tok) == target:
            return " ".join(tokens[:i])
    return " ".join(tokens)


def _sha(text):
    return hashlib.sha1(text.encode("utf-8", "surrogatepass"), usedforsecurity=False).hexdigest()


def _members_sig(paths):
    return _sha("\n".join(sorted(paths)))


def _keeper_scores(members, pages=None):
    """One comparable tuple per member, in the order the keeper is chosen by."""
    pages = pages or {}
    sets = [pages.get(m["path"]) for m in members]
    known = all(sets)

    def score(i, m):
        mine = sets[i]
        superset = known and all(
            mine >= other for j, other in enumerate(sets) if j != i
        )
        return (
            m.get("status") != "damaged",
            bool(superset),
            bool(m.get("has_comicinfo")),
            m["path"].lower().endswith(".cbz"),
            m.get("size") or 0,
            m.get("modified_at") or 0,
        )
    return [score(i, m) for i, m in enumerate(members)]


def _suggest_keeper(members, pages=None):
    """The copy to keep: undamaged, holding every page the others hold, tagged,
    a .cbz, bigger, newer -- in that order.

    ``pages`` is ``{path: page set}`` where the scan has stored one; "holds
    every page" is only claimed when every member has a set.
    """
    scores = _keeper_scores(members, pages)
    best = max(range(len(members)), key=lambda i: scores[i])
    return members[best]["path"]


_KEEP_REASONS = (
    "It is the undamaged copy",
    None,  # superset: worded with the page count, below
    "It has ComicInfo tags",
    "It is a CBZ",
    "It is the larger file",
    "It is the newer file",
)


def _keep_reason(members, keeper, pages=None):
    """Why ``keeper`` was suggested: the first rule that separates it from the
    next best copy."""
    pages = pages or {}
    scores = _keeper_scores(members, pages)
    idx = next(i for i, m in enumerate(members) if m["path"] == keeper)
    others = [scores[i] for i in range(len(members)) if i != idx]
    if not others:
        return ""
    runner_up = max(others)
    for pos, (mine, theirs) in enumerate(zip(scores[idx], runner_up)):
        if mine == theirs:
            continue
        if pos == 1:
            extra = len(pages[keeper]) - max(
                len(pages[m["path"]]) for m in members if m["path"] != keeper
            )
            what = "the other copy" if len(members) == 2 else "the other copies"
            return (
                f"It contains every page of {what}"
                + (f", plus {extra} more" if extra > 0 else "")
            )
        return _KEEP_REASONS[pos]
    return "The copies rank the same; this is the first by path"


def _pair_evidence(a, b):
    """Compare two copies on what the scan stored about their content.

    ``a``/``b`` are ``{pages, page_count, covers}``. Returns ``{verdict,
    shared_pages, smaller, page_counts, cover_distance}`` with ``verdict`` one of:

    - ``same``: they share at least half the pages of the smaller copy (and
      more than one: scanner credit pages repeat across unrelated releases),
      or their covers match *and* they are about the same length. A cover on
      its own proves little: a trade and its first issue share one.
    - ``different``: the covers clearly differ and no page is shared. Named
      for what it is; a variant cover of the same issue lands here too.
    - ``unknown``: evidence is missing on either side, or says neither.
    """
    from core.cover_hash import hamming

    out = {
        "verdict": "unknown", "shared_pages": None, "smaller": None,
        "page_counts": [a.get("page_count"), b.get("page_count")],
        "cover_distance": None,
    }
    pa, pb = a.get("pages"), b.get("pages")
    if pa and pb:
        shared = len(pa & pb)
        smaller = min(len(pa), len(pb))
        out["shared_pages"], out["smaller"] = shared, smaller
        if pa == pb or shared >= max(2, (smaller + 1) // 2):
            out["verdict"] = "same"
    if a.get("covers") and b.get("covers"):
        try:
            out["cover_distance"] = min(
                hamming(x, y) for x in a["covers"] for y in b["covers"]
            )
        except ValueError:
            out["cover_distance"] = None
    dist = out["cover_distance"]
    if out["verdict"] != "same" and dist is not None:
        ca, cb = out["page_counts"]
        if dist <= COVER_SAME_DISTANCE:
            if ca and cb and abs(ca - cb) <= max(3, (15 * max(ca, cb) + 99) // 100):
                out["verdict"] = "same"
        elif dist > COVER_DIFFERENT_DISTANCE and out["shared_pages"] == 0:
            out["verdict"] = "different"
    return out


def _why_unverified(member):
    """Why a copy has no content evidence, in the page's words."""
    ext = os.path.splitext(member["path"])[1].lower()
    if ext not in ZIP_EXTS:
        return f"{ext.lstrip('.').upper() or 'This'} files cannot be compared by content"
    if member.get("status") == "damaged":
        return "A damaged copy cannot be compared by content"
    return "Not checked by the library health scan yet"


def _pair_text(pair):
    """One pair's evidence as a sentence fragment."""
    parts = []
    shared, smaller = pair["shared_pages"], pair["smaller"]
    ca, cb = pair["page_counts"]
    if shared is not None:
        if shared and shared == smaller and ca == cb:
            parts.append(f"all {shared} pages identical")
        elif shared:
            parts.append(f"{shared} of {smaller} pages identical")
        else:
            parts.append("no identical pages")
    dist = pair["cover_distance"]
    if dist is not None:
        if dist <= COVER_SAME_DISTANCE:
            parts.append(f"same cover (distance {dist})")
        elif dist > COVER_DIFFERENT_DISTANCE:
            parts.append(f"different covers (distance {dist})")
        else:
            parts.append(f"similar covers (distance {dist})")
    if ca and cb and not (shared and shared == smaller and ca == cb):
        parts.append(f"{ca} and {cb} pages")
    return ", ".join(parts)


def _verify_group(members, evidence_by_path):
    """``(verification, evidence, per-path match)`` for a likely group.

    Every pair is compared. The group is ``verified`` when any pair is the
    same content, ``different_covers`` when every pair is positively
    different, and ``unverified`` otherwise. ``match`` says how each member
    compares with the first member it was found the same as; the caller turns
    that into a verdict against the keeper.
    """
    n = len(members)
    pairs = []
    if n <= MAX_VERIFIED_MEMBERS:
        for i in range(n):
            for j in range(i + 1, n):
                pair = _pair_evidence(
                    evidence_by_path.get(members[i]["path"]) or {},
                    evidence_by_path.get(members[j]["path"]) or {},
                )
                pair["a"], pair["b"] = i, j
                pairs.append(pair)
    verdicts = [p["verdict"] for p in pairs]
    if "same" in verdicts:
        verification = "verified"
    elif pairs and all(v == "different" for v in verdicts):
        verification = "different_covers"
    else:
        verification = "unverified"

    if verification == "unverified":
        missing = [
            m for m in members
            if not (evidence_by_path.get(m["path"]) or {}).get("pages")
        ]
        if n > MAX_VERIFIED_MEMBERS:
            summary = "Too many copies to compare"
        elif missing:
            summary = _why_unverified(missing[0])
        else:
            summary = "The content neither matches nor clearly differs"
            if n == 2:
                summary += ": " + _pair_text(pairs[0])
    elif n == 2:
        text = _pair_text(pairs[0])
        summary = text[:1].upper() + text[1:]
    else:
        same = sum(1 for v in verdicts if v == "same")
        summary = (
            f"{same} of {len(pairs)} pairs have matching content"
            if verification == "verified"
            else "Every copy has a different cover and no pages in common"
        )
    return verification, {"summary": summary, "pairs": pairs}


def _load_dismissals():
    """``{group_key: (members_sig, until_scan)}``."""
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return {}
            return {
                key: (sig, bool(until_scan))
                for key, sig, until_scan in conn.execute(
                    "SELECT group_key, members_sig, until_scan FROM duplicate_dismissals"
                ).fetchall()
            }
    except Exception as e:
        app_logger.error(f"Library health: could not read dismissals: {e}")
        return {}


def _member(row, health):
    path = row["path"]
    h = health.get(path) or {}
    return {
        "path": path,
        "name": os.path.basename(path),
        "folder": os.path.dirname(path),
        "size": row["size"],
        "modified_at": row["modified_at"],
        "series": row["ci_series"],
        "number": row["ci_number"],
        "year": row["ci_year"],
        "has_comicinfo": bool(row["has_comicinfo"]),
        "provider": row["ci_provider"],
        "hash": h.get("hash"),
        "status": h.get("status"),
        "page_count": h.get("page_count"),
    }


# One grouping, reused while its input is unchanged. Reading the rows is the
# cheap part; the grouping runs several regexes per comic, and the review page
# used to do all of it on every load and again inside every action (three
# times for one rename). The cache is keyed on a fingerprint of the rows the
# groups are derived from, so it can never be stale: there is no expiry and no
# writer has to remember to invalidate it. It holds the groups *without*
# dismissal state, which is applied on read, so dismissing or restoring a
# group costs no regrouping.
_dup_lock = threading.Lock()
_dup_cache = {"fingerprint": None, "groups": None}


def invalidate_duplicates():
    """Drop the cached groups (they are re-derived on the next read)."""
    with _dup_lock:
        _dup_cache["fingerprint"] = None
        _dup_cache["groups"] = None


def _load_group_evidence(paths, health):
    """``{path: {pages, page_count, covers}}`` for copies with stored evidence.

    Only for a file whose health row is trusted and passed (``health`` is the
    trusted set). A failed read leaves the groups unverified, never wrong.
    """
    from core.database import db_conn

    wanted = [
        p for p in paths
        if (health.get(p) or {}).get("status") == "ok" and health[p].get("page_sig")
    ]
    blobs = {}
    try:
        with db_conn() as conn:
            if conn:
                for i in range(0, len(wanted), 400):
                    chunk = wanted[i:i + 400]
                    marks = ",".join("?" * len(chunk))
                    for path, blob in conn.execute(
                        f"SELECT path, page_crcs FROM file_health WHERE path IN ({marks})",
                        chunk,
                    ).fetchall():
                        blobs[path] = blob
    except Exception as e:
        app_logger.error(f"Library health: could not read page evidence: {e}")
    out = {}
    for path in wanted:
        pages = _unpack_pages(blobs.get(path))
        if not pages:
            continue
        h = health[path]
        out[path] = {
            "pages": pages,
            "page_count": h.get("page_count"),
            "covers": [c for c in (h.get("covers") or "").split(",") if c],
        }
    return out


def _derive_duplicates():
    """Every group, dismissed or not, as ``{exact: [...], likely: [...]}``. Raises.

    ``exact`` holds the groups that are certainly one comic: identical files
    (``kind: "exact"``) and identical pages in different packaging
    (``kind: "pages"``).
    """
    from core.database import db_conn

    with db_conn() as conn:
        if not conn:
            raise RuntimeError("Database unavailable")
        conn.row_factory = sqlite3.Row
        comics = conn.execute(
            "SELECT path, size, modified_at, ci_series, ci_number, ci_year, "
            "ci_publisher, has_comicinfo, ci_provider FROM file_index "
            "WHERE type = 'file' AND " + _ext_clause("path", COMIC_EXTS)
        ).fetchall()
        health = {
            r["path"]: {
                "hash": r["content_hash"], "status": r["status"],
                "page_sig": r["page_sig"], "page_count": r["page_count"],
                "covers": r["cover_hashes"],
            }
            for r in conn.execute(
                "SELECT h.path, h.content_hash, h.status, h.page_sig, h.page_count, "
                "h.cover_hashes FROM file_health h "
                "JOIN file_index f ON f.path = h.path "
                "WHERE h.content_hash IS NOT NULL AND h.status != 'missing' "
                "AND h.mtime IS f.modified_at AND h.size IS f.size"
            ).fetchall()
        }
    # A download waiting in WATCH or TARGET is not a second copy of the comic
    # it will replace or be filed as.
    match = _staging_matcher()
    comics = [r for r in comics if not match(r["path"])]
    fingerprint = hash((
        tuple(tuple(r) for r in comics),
        # The evidence is part of the input: a scan that only fills it in
        # changes what the groups say without changing a path or a hash.
        tuple(sorted(
            (p, h["hash"], h["status"], h["page_sig"] or "", h["page_count"] or 0,
             h["covers"] or "")
            for p, h in health.items()
        )),
    ))
    with _dup_lock:
        if _dup_cache["groups"] is not None and _dup_cache["fingerprint"] == fingerprint:
            return _dup_cache["groups"]
    by_path = {r["path"]: r for r in comics}
    out = {"exact": [], "likely": []}
    claimed_sets = set()

    def emit(kind, reason, group_key, paths, evidence_by_path=None):
        paths = [p for p in paths if p in by_path]
        if len(paths) < 2:
            return
        members = [_member(by_path[p], health) for p in paths]
        members.sort(key=lambda m: m["path"])
        verification, evidence, pages = None, None, {}
        if kind == "likely":
            evidence_by_path = evidence_by_path or {}
            pages = {
                m["path"]: evidence_by_path[m["path"]]["pages"]
                for m in members
                if (evidence_by_path.get(m["path"]) or {}).get("pages")
            }
            verification, evidence = _verify_group(members, evidence_by_path)
        keeper = _suggest_keeper(members, pages)
        keep_idx = next(i for i, m in enumerate(members) if m["path"] == keeper)
        if kind == "likely":
            # Each copy against the one that would be kept: that is the copy
            # "trash the rest" would leave standing in for it.
            against = {}
            for pair in evidence["pairs"]:
                if keep_idx in (pair["a"], pair["b"]):
                    other = pair["b"] if pair["a"] == keep_idx else pair["a"]
                    against[other] = pair["verdict"]
            for i, m in enumerate(members):
                m["match"] = "keeper" if i == keep_idx else against.get(i, "unknown")
        if verification == "different_covers":
            # Not duplicates as far as anything can tell: nothing to reclaim.
            wasted = 0
        elif verification == "verified":
            wasted = sum(m["size"] or 0 for m in members if m.get("match") == "same")
        else:
            sizes = [m["size"] or 0 for m in members]
            wasted = max(0, sum(sizes) - (members[keep_idx]["size"] or 0))
        out["likely" if kind == "likely" else "exact"].append({
            "id": _sha(group_key)[:16],
            "key": group_key,
            "kind": kind,
            "members_sig": _members_sig(paths),
            "reason": reason,
            "members": members,
            "keep_suggestion": keeper,
            "keep_reason": _keep_reason(members, keeper, pages),
            "wasted_bytes": wasted,
            "verification": verification,
            "evidence": evidence,
        })

    # Exact: identical bytes.
    by_hash = {}
    for path, h in health.items():
        if path in by_path and h["hash"]:
            by_hash.setdefault(h["hash"], []).append(path)
    exact_sets = set()
    for digest, paths in by_hash.items():
        if len(paths) > 1:
            exact_sets.add(frozenset(paths))
            emit("exact", "Identical files (same content hash)", f"exact:{digest}", paths)
    claimed_sets |= exact_sets

    # Likely 1: the same tagged issue. Tags alone are not enough -- an event
    # whose issues were all matched to the parent series (Future Quest and
    # its "Aquaman / Jabberjaw Special", "Green Lantern / Space Ghost
    # Special"...) carries one series, number and year across different
    # comics. So the year must be known, and the filenames must agree on the
    # series (issue_stem); a tag that contradicts the filename is a tagging
    # problem, not a duplicate.
    tagged = {}
    for r in comics:
        series, number = _norm_text(r["ci_series"]), _norm_number(r["ci_number"])
        year = str(r["ci_year"] or "").strip()
        if not series or not number or not year:
            continue
        stem = issue_stem(r["path"], r["ci_number"])
        key = (series, number, year, _norm_text(r["ci_publisher"]), stem)
        tagged.setdefault(key, []).append(r["path"])
    likely = []
    for key, paths in tagged.items():
        if len(paths) < 2 or frozenset(paths) in claimed_sets:
            continue
        claimed_sets.add(frozenset(paths))
        likely.append(("Tagged as the same series, issue and year, with matching file names",
                       "tag:" + _sha("|".join(key)), paths))

    # Likely 2: one folder, names that differ only by a copy marker.
    named = {}
    for r in comics:
        key = (os.path.dirname(r["path"]), name_key(os.path.basename(r["path"])))
        if key[1]:
            named.setdefault(key, []).append(r["path"])
    for key, paths in named.items():
        if len(paths) < 2 or frozenset(paths) in claimed_sets:
            continue
        claimed_sets.add(frozenset(paths))
        likely.append(("Same name in one folder, apart from a copy marker",
                       "name:" + _sha("|".join(key)), paths))

    # The page sets are read only for the copies that are in a likely group:
    # they are the bulk of the evidence and most of the library needs none.
    evidence_by_path = _load_group_evidence(
        {p for _reason, _key, paths in likely for p in paths}, health
    )
    for reason, group_key, paths in likely:
        emit("likely", reason, group_key, paths, evidence_by_path)

    # Same pages, different packaging: every page image is identical, the
    # bytes of the file are not. Writing a ComicInfo.xml rewrites the archive,
    # so a tagged copy and an untagged one never share a content hash, and
    # with different names or tags no tier above pairs them either. It runs
    # last and stands down for a set an earlier tier already lists (the same
    # set, or a larger one), so a tag or name group keeps its key and with it
    # any dismissal; that group reads "verified" instead.
    claimed_by_path = {}
    for claimed in claimed_sets:
        for p in claimed:
            claimed_by_path.setdefault(p, []).append(claimed)
    by_sig = {}
    for path, h in health.items():
        if path in by_path and h["status"] == "ok" and h["page_sig"]:
            by_sig.setdefault(h["page_sig"], []).append(path)
    for sig, paths in by_sig.items():
        if len(paths) < 2:
            continue
        members = frozenset(paths)
        if any(members <= claimed for claimed in claimed_by_path.get(paths[0], ())):
            continue
        emit("pages", "Identical pages, packaged differently", f"pages:{sig}", paths)

    # Path as the tie-break, so paging through the list is stable. Groups the
    # content says are different comics go last: they are the least urgent.
    out["exact"].sort(key=lambda g: (-g["wasted_bytes"], g["members"][0]["path"]))
    out["likely"].sort(key=lambda g: (
        g["verification"] == "different_covers", -g["wasted_bytes"], g["members"][0]["path"],
    ))
    with _dup_lock:
        _dup_cache["fingerprint"], _dup_cache["groups"] = fingerprint, out
    return out


def find_duplicates(include_dismissed=False, strict=False):
    """``{exact: [...], likely: [...]}`` as the index stands now.

    The rows are read on every call; the grouping is reused while they are
    unchanged (``_derive_duplicates``). Never raises; a read failure yields
    empty lists -- unless ``strict``, for a caller that must tell "there are
    none" from "could not look".
    """
    out = {"exact": [], "likely": []}
    try:
        base = _derive_duplicates()
        dismissals = _load_dismissals()
        for kind in ("exact", "likely"):
            for g in base[kind]:
                stored_sig, until_scan = dismissals.get(g["key"], (None, False))
                is_dismissed = stored_sig == g["members_sig"]
                if is_dismissed and not include_dismissed:
                    continue
                out[kind].append(dict(
                    g,
                    dismissed=is_dismissed,
                    # "scan": hidden until the next scan; "not_duplicate": for good.
                    dismiss_mode=(
                        ("scan" if until_scan else "not_duplicate") if is_dismissed else None
                    ),
                ))
    except Exception as e:
        app_logger.error(f"Library health: duplicate search failed: {e}")
        if strict:
            raise
        return {"exact": [], "likely": []}
    return out


def duplicate_counts():
    """``(exact, likely, different)`` group counts, dismissed groups left out.

    A likely group whose copies have different covers and no page in common is
    counted on its own: it is shown for review, but it is not a duplicate as
    far as anything can tell, so it stays out of the score and the badge.
    """
    found = find_duplicates()
    different = sum(
        1 for g in found["likely"] if g.get("verification") == "different_covers"
    )
    return len(found["exact"]), len(found["likely"]) - different, different


def count_duplicates():
    """``(exact, likely)``: the groups that count as duplicates."""
    return duplicate_counts()[:2]


def count_page_groups():
    """How many of the exact groups are "same pages, different packaging"."""
    return sum(1 for g in find_duplicates()["exact"] if g["kind"] == "pages")


def _find_group(group_id, strict=False):
    found = find_duplicates(include_dismissed=True, strict=strict)
    for kind in ("exact", "likely"):
        for g in found[kind]:
            if g["id"] == group_id:
                return g
    return None


def dismiss_group(group_id, dismissed=True, until_scan=False, seen_paths=None):
    """Hide (or re-show) a group until its member set changes.

    Returns ``{success, gone, changed, error}`` for every expected outcome, and
    raises on a database failure: the caller logs it and answers with a fixed
    message (``helpers.responses.error_response``), so no exception text ever
    reaches the result.

    ``until_scan`` is for a group the user resolved somewhere else (the File
    Manager, another machine): it is hidden only until the next scan finishes
    (``expire_scan_dismissals``), so if the copies are in fact still there the
    group comes back instead of being forgotten for good.

    A group that no longer exists is a success (``gone``), not an error: the
    commonest reason is exactly that the user fixed it elsewhere before
    clicking, and there is nothing left to hide. Telling that apart from a
    failed read is why the lookup is ``strict``.

    ``seen_paths`` is the member list the page showed. A copy the user never
    saw must not be hidden along with the ones they did, so if one has turned
    up the dismissal is refused (``changed``) and the page reloads. Copies that
    have since gone are fine: the dismissal is signed on what is left.
    """
    from core.database import db_conn

    group = _find_group(group_id, strict=True)
    if group is None:
        return {"success": True, "gone": True}
    paths = [m["path"] for m in group["members"]]
    if dismissed and seen_paths is not None and not set(paths) <= set(seen_paths):
        return {"success": False, "changed": True,
                "error": "Another copy has turned up since the page loaded"}
    with db_conn() as conn:
        if not conn:
            return {"success": False, "error": "Database unavailable"}
        if dismissed:
            conn.execute(
                "INSERT OR REPLACE INTO duplicate_dismissals "
                "(group_key, members_sig, until_scan) VALUES (?, ?, ?)",
                (group["key"], _members_sig(paths), 1 if until_scan else 0),
            )
        else:
            conn.execute(
                "DELETE FROM duplicate_dismissals WHERE group_key = ?", (group["key"],)
            )
        conn.commit()
    return {"success": True, "gone": False}


def expire_scan_dismissals(started_at):
    """Drop the until-next-scan dismissals made before a scan began. Returns the count.

    Bounded by the scan's *start*, not its end, so a group dismissed while a
    scan is running waits for the next one rather than reappearing at once.
    """
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return 0
            cur = conn.execute(
                "DELETE FROM duplicate_dismissals "
                "WHERE until_scan = 1 AND dismissed_at < datetime(?, 'unixepoch')",
                (int(started_at),),
            )
            conn.commit()
            return cur.rowcount
    except Exception as e:
        app_logger.error(f"Library health: could not expire dismissals: {e}")
        return 0


def resolve_group(group_id, keep_path, trash_paths):
    """Keep one copy and move the others to the trash. Needs an app context.

    Everything is re-derived and validated server-side: the paths must be
    members of the group *as it is now*, the keeper cannot be among those
    trashed, and the keeper must still exist -- so a stale page, or a crafted
    request, cannot trash a file that is not a duplicate of something safe.
    Returns ``{success, results, error}``.
    """
    from core.database import db_conn, forget_deleted_paths
    from helpers.library import is_critical_path
    from helpers.trash import move_to_trash

    group = _find_group(group_id)
    if group is None:
        return {"success": False, "error": "That group no longer exists"}
    members = {m["path"] for m in group["members"]}
    trash_paths = list(dict.fromkeys(trash_paths or []))
    if keep_path not in members:
        return {"success": False, "error": "The file to keep is not in this group"}
    if not trash_paths or any(p not in members for p in trash_paths):
        return {"success": False, "error": "Some files are not in this group"}
    if keep_path in trash_paths:
        return {"success": False, "error": "Cannot trash the file you are keeping"}
    if not os.path.isfile(keep_path):
        return {"success": False, "error": "The file to keep is no longer on disk"}

    results, trashed = [], []
    for path in trash_paths:
        try:
            if is_critical_path(path):
                results.append({"path": path, "success": False, "error": "Protected path"})
                continue
            res = move_to_trash(path)
            trashed.append(path)
            results.append({"path": path, "success": True, "trashed": res.get("trashed")})
        except Exception as e:
            results.append({"path": path, "success": False, "error": str(e)})

    if trashed:
        try:
            forget_deleted_paths(trashed)
            for path in trashed:
                clear_problem(path)
            with db_conn() as conn:
                if conn:
                    conn.executemany(
                        "DELETE FROM file_health WHERE path = ?", [(p,) for p in trashed]
                    )
                    conn.commit()
        except Exception as e:
            app_logger.error(f"Library health: bookkeeping after duplicate trash failed: {e}")
    return {"success": all(r["success"] for r in results), "results": results}


def validate_member_rename(group_id, path, new_name):
    """Check a rename asked for from the compare view. Returns ``{new_path}`` or ``{error}``.

    Only a *likely* group offers it: those are different comics whose names or
    tags collide, and a rename changes the name key and the filename stem
    (``issue_stem``) the group was found by. An exact group is identical bytes,
    which no rename can change. The path must be a member of the group as it is
    now, so a stale page or a crafted request cannot rename anything else, and
    the new name stays in the same folder with the same extension -- a rename
    that turned a ``.cbr`` into a ``.cbz`` would only be lying about the format.

    The name is refused rather than cleaned: it is what the user typed, and
    quietly writing something else to disk is worse than saying why not.
    """
    from core.filename_chars import FILENAME_ILLEGAL_CHARS

    group = _find_group(group_id, strict=True)
    if group is None:
        return {"error": "That group no longer exists"}
    if group["kind"] != "likely":
        return {"error": "Only likely duplicates can be resolved by renaming"}
    if path not in {m["path"] for m in group["members"]}:
        return {"error": "That file is not in this group"}

    name = (new_name or "").strip()
    old_name = os.path.basename(path)
    if not name or name in (".", ".."):
        return {"error": "Enter a file name"}
    bad = sorted({c for c in name if c in FILENAME_ILLEGAL_CHARS or ord(c) < 32})
    if bad:
        shown = " ".join(c if ord(c) >= 32 else f"U+{ord(c):04X}" for c in bad)
        return {"error": f"A file name cannot contain: {shown}"}
    if name[0] in "._":
        # helpers.is_hidden treats these as junk: the file would drop out of the library.
        return {"error": "A file name cannot start with . or _"}
    old_ext = os.path.splitext(old_name)[1]
    stem, ext = os.path.splitext(name)
    if not stem.strip() or ext.lower() != old_ext.lower():
        return {"error": f"Keep the {old_ext or 'original'} extension"}
    if name == old_name:
        return {"error": "The name is unchanged"}
    return {"new_path": os.path.join(os.path.dirname(path), name)}


def follow_member_rename(old_path, new_path):
    """Carry a renamed file's ``file_health`` row over to its new path.

    ``os.rename`` keeps size and mtime, so the row is still trusted (it is matched
    on ``(size, mtime)`` against the index). Without this a renamed file loses its
    hash until the next scan re-reads it -- and if it was also in an exact group,
    that group would vanish from the page as though it had been resolved. This is
    deliberately not in ``move_path_references``: a file moved anywhere else is
    simply re-hashed.
    """
    from core.database import db_conn

    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.execute("DELETE FROM file_health WHERE path = ?", (new_path,))
            conn.execute("UPDATE file_health SET path = ? WHERE path = ?", (new_path, old_path))
            conn.commit()
            return True
    except Exception as e:
        app_logger.error(f"Library health: could not follow a rename to {new_path}: {e}")
        return False


def group_exists(group_id):
    """True/False, or None when the duplicates could not be read."""
    try:
        return _find_group(group_id, strict=True) is not None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# State, summary and score
# ---------------------------------------------------------------------------

def load_state():
    from core.database import get_user_preference

    try:
        state = get_user_preference(STATE_KEY, None)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def save_state(state):
    from core.database import set_user_preference

    try:
        return bool(set_user_preference(STATE_KEY, state, category="system"))
    except Exception as e:
        app_logger.error(f"Library health: could not save scan state: {e}")
        return False


def coverage():
    """``{total, checked, pct}`` -- how much of the library has a current result."""
    from core.database import db_conn

    out = {"total": 0, "checked": 0, "pct": 0}
    try:
        with db_conn() as conn:
            if not conn:
                return out
            clause = _ext_clause("f.path", HASHED_EXTS)
            out["total"] = conn.execute(
                f"SELECT COUNT(*) FROM file_index f WHERE f.type = 'file' AND {clause}"
            ).fetchone()[0]
            out["checked"] = conn.execute(
                "SELECT COUNT(*) FROM file_index f JOIN file_health h ON h.path = f.path "
                f"WHERE f.type = 'file' AND {clause} "
                "AND h.mtime IS f.modified_at AND h.size IS f.size "
                "AND h.status != ?",
                (STATUS_DEFERRED,),
            ).fetchone()[0]
    except Exception as e:
        app_logger.error(f"Library health: could not compute coverage: {e}")
    if out["total"]:
        out["pct"] = int(100 * out["checked"] / out["total"])
    return out


def compute_score(integrity_open, exact_groups, likely_groups, orphans_open, other_open):
    """0-100, 100 being nothing to report. Each term is capped so one noisy
    category cannot zero the score on its own."""
    penalty = (
        min(60, 10 * integrity_open)
        + min(15, exact_groups)
        + min(10, likely_groups)
        + min(10, orphans_open)
        + min(5, other_open)
    )
    return max(0, 100 - penalty)


_coverage_cache = {"at": 0.0, "value": None}


def _live_coverage():
    """``coverage()``, at most once every ``COVERAGE_CACHE_SECONDS``."""
    now = time.monotonic()
    cached = _coverage_cache["value"]
    if cached is not None and now - _coverage_cache["at"] < COVERAGE_CACHE_SECONDS:
        return cached
    value = coverage()
    _coverage_cache["value"], _coverage_cache["at"] = value, now
    return value


def get_summary(live=False):
    """Everything the card and the badge show. Cheap: no scanning, no duplicates.

    Coverage is two whole-table counts over ``file_index``, and the badge is
    polled from every open tab, so the stored figure from the last scan is
    used. ``live`` (the Library Health page) recounts, but no more often than
    ``COVERAGE_CACHE_SECONDS``.
    """
    from core.settings import get_bool, get_int

    state = load_state()
    probs = count_problems()
    by = probs.get("by_source", {})
    integrity_open = by.get(SOURCE_INTEGRITY, 0)
    orphans_open = by.get(SOURCE_ORPHAN, 0)
    other_open = sum(
        n for src, n in by.items() if src not in (SOURCE_INTEGRITY, SOURCE_ORPHAN)
    )
    exact = state.get("dup_exact_groups", 0)
    likely = state.get("dup_likely_groups", 0)
    score = compute_score(integrity_open, exact, likely, orphans_open, other_open)
    if integrity_open:
        level = "red"
    elif score < 100:
        level = "amber"
    else:
        level = "green"
    stored = state.get("coverage")
    if live or not isinstance(stored, dict):
        cov = _live_coverage()
    else:
        cov = stored
    return {
        "enabled": get_bool("LIBRARY_HEALTH_SCAN_ENABLED"),
        "running": scan_running(),
        "stopping": scan_running() and stop_requested(),
        "interval_hours": get_int("LIBRARY_HEALTH_INTERVAL_HOURS"),
        "last_run_at": state.get("last_run_at"),
        "cheap_checks_at": state.get("cheap_checks_at"),
        "last_batch": state.get("last_batch"),
        "coverage": cov,
        "integrity_open": integrity_open,
        "orphans_open": orphans_open,
        "other_open": other_open,
        "series_json_open": by.get(SOURCE_SERIES_JSON, 0),
        "empty_folders_open": by.get(SOURCE_EMPTY_FOLDER, 0),
        "duplicates": {
            "exact": exact, "likely": likely,
            "different": state.get("dup_different_groups", 0),
            # Part of "exact": identical pages in different packaging.
            "pages": state.get("dup_pages_groups", 0),
        },
        "comicinfo": state.get("comicinfo"),
        "score": score,
        "level": level,
    }


# ---------------------------------------------------------------------------
# Running a scan
# ---------------------------------------------------------------------------

def run_scan(op_id=None, run_cheap=True, batch=None, time_budget=DEFAULT_TIME_BUDGET):
    """One scan. The caller holds the claim (``claim_scan``). Never raises.

    State is saved after each stage, not only at the end: a scan killed by a
    restart must not repeat the daily walks at the next heartbeat. A stop
    request (``request_stop``) ends it after the current file; what was done
    is kept and the remaining stages are skipped.

    The op is kept alive for the whole scan (``operation_keepalive``): every
    stage has a step that can be silent for longer than ``STALE_TIMEOUT`` on a
    big library, and an op marked "stalled" while this still holds the claim
    cannot be restarted (#841).
    """
    from core.app_state import operation_keepalive

    with operation_keepalive(op_id):
        return _run_scan(op_id, run_cheap, batch, time_budget)


def _run_scan(op_id, run_cheap, batch, time_budget):
    from core.app_state import update_operation
    from core.settings import get_int

    state = load_state()
    now = time.time()
    result = {}

    def progress(detail):
        if op_id:
            update_operation(op_id, detail=detail)

    try:
        limit = batch if batch is not None else max(1, get_int("LIBRARY_HEALTH_BATCH"))
        recheck_days = max(1, get_int("LIBRARY_HEALTH_RECHECK_DAYS"))

        # First of all: nothing under WATCH or TARGET is part of the library,
        # and rows that older versions wrote for them would otherwise be
        # hashed, counted and paired below.
        result["staging_purged"] = purge_staging_rows()

        # Before the batch and the duplicate count, both of which read the
        # index: a folder deleted outside CLU otherwise stays in it, and its
        # comics pair up as "duplicates" of the copies they were moved to.
        from core.database import prune_vanished_index_dirs

        result["pruned_dirs"] = prune_vanished_index_dirs()
        # Same evidence rule, for folder art cached for folders that no longer
        # exist (core/folder_art.py is not hooked to deletion; a trashed folder
        # can come back).
        from core import folder_art

        folder_art.prune_orphans()
        stats = run_batch(limit, recheck_days, time_budget=time_budget, op_id=op_id)
        stats["pruned"] = prune_health_rows()
        state["last_batch"] = stats
        state["coverage"] = coverage()
        result["batch"] = stats
        save_state(state)

        if run_cheap and not stop_requested():
            from core import series_json_check

            progress("Checking series.json files")
            # The page's own series.json scan and "Refresh all" rewrite the
            # same rows; whoever holds the claim owns them.
            if series_json_check.claim_scan():
                try:
                    result["series_json"] = series_json_check.scan_library(op_id=op_id)
                finally:
                    series_json_check.release_scan()
            else:
                result["series_json"] = {"skipped": "A series.json scan is already running"}
            if not stop_requested():
                progress("Looking for a .cbr beside its .cbz")
                result["orphans"] = scan_orphans()
            if not stop_requested():
                progress("Looking for empty folders")
                found = scan_empty_folders(op_id=op_id)
                # None: the page's own empty-folder scan holds the lock.
                result["empty_folders"] = (
                    found if found is not None
                    else {"skipped": "An empty-folder scan is already running"}
                )
            if not stop_requested():
                state["comicinfo"] = comicinfo_counts()
                # Only a complete set of walks counts as today's.
                state["cheap_checks_at"] = now
                save_state(state)

        progress("Looking for duplicates")
        # "Dismiss" promised to hide a group only until this scan: any that
        # still exist are counted and listed again.
        expire_scan_dismissals(now)
        exact, likely, different = duplicate_counts()
        state["dup_exact_groups"] = exact
        state["dup_likely_groups"] = likely
        state["dup_different_groups"] = different
        state["dup_pages_groups"] = count_page_groups()
        state["coverage"] = coverage()
        state["last_run_at"] = now
        save_state(state)
        _coverage_cache["value"] = None
        result["stopped"] = bool(stats.get("stopped")) or stop_requested()
        app_logger.info(
            f"Library health scan: {stats['checked']} checked, {stats['damaged']} damaged, "
            f"{stats['unreadable']} unreadable, {stats['deferred']} deferred, "
            f"{exact} exact / {likely} likely duplicate groups"
            f"{' (aborted)' if stats['aborted'] else ''}"
            f"{' (stopped)' if result['stopped'] else ''}"
        )
    except Exception as e:
        app_logger.error(f"Library health scan failed: {e}")
        result["error"] = str(e)
    return result


# WATCH/TARGET rows are removed even on an install that never enabled the
# scan: they are in the index, and so on Missing XML and in searches, too.
_staging_purge_at = {"at": 0.0}


def _purge_staging_daily():
    now = time.time()
    if now - _staging_purge_at["at"] < CHEAP_CHECK_INTERVAL:
        return
    _staging_purge_at["at"] = now
    purge_staging_rows()


def run_scheduled_scan():
    """Heartbeat body. Gated on the opt-in and on the configured interval.

    Registered as a short ``IntervalTrigger`` and gated here on the persisted
    ``last_run_at`` -- the same reasoning as ``core.comicvine_db_update``: an
    interval trigger's clock restarts at process start and the scheduler has no
    jobstore, so a long trigger on a container restarted often would never fire.
    """
    from core.app_state import complete_operation, register_operation
    from core.settings import get_bool, get_int

    if not get_bool("LIBRARY_HEALTH_SCAN_ENABLED"):
        _purge_staging_daily()
        return None
    state = load_state()
    interval = max(1, get_int("LIBRARY_HEALTH_INTERVAL_HOURS")) * 3600
    last = state.get("last_run_at") or 0
    if time.time() - last < interval - 60:
        return None
    if not claim_scan():
        return None
    op_id = None
    failed = False
    try:
        try:
            op_id = register_operation("library_health", "Library health scan")
        except Exception:
            op_id = None
        cheap_due = time.time() - (state.get("cheap_checks_at") or 0) >= CHEAP_CHECK_INTERVAL
        result = run_scan(op_id=op_id, run_cheap=cheap_due)
        failed = "error" in result
        return result
    finally:
        if op_id:
            complete_operation(op_id, error=failed)
        release_scan()
