import sqlite3
import os
import re
import shutil
import hashlib
import json
import random
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime
from typing import Optional
from core.config import CONFIG_DIR, get_cache_dir
from core.app_logging import app_logger
from core.metadata_normalize import (
    normalize_credit_list,
    split_credit_list,
    strip_provider_ids,
)

# Bumped when a one-shot *data* migration must run (schema migrations use
# PRAGMA table_info presence checks instead). Stored in PRAGMA user_version and
# written only after the migration completes, so a crash mid-backfill leaves
# the previous value in place and the work re-runs on the next startup.
#   1 = strip provider IDs ("Ron Lim [3258]") from credit columns in
#       file_index, file_metadata_tags and issues_read.
CURRENT_DATA_MIGRATION_VERSION = 1

# The ANALYZE thread init_db() spawns. Kept so callers can wait for it to
# finish -- see wait_for_background_analyze().
_analyze_thread = None


def get_db_path():
    target_dir = CONFIG_DIR
    if not os.path.exists(target_dir):
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as e:
            app_logger.error(f"Failed to create config dir {target_dir}: {e}")
            # Fallback to a local directory for dev environments without /config
            target_dir = "config"
            os.makedirs(target_dir, exist_ok=True)

    return os.path.join(target_dir, "comic_utils.db")


def _db_appears_populated(db_path):
    """Return True if the DB at db_path has any user data (file_index rows or
    issues_read rows). Used to distinguish a freshly-created schema-only DB
    from one with actual reading history."""
    if not os.path.exists(db_path):
        return False
    try:
        c = sqlite3.connect(db_path, timeout=5)
        try:
            cur = c.cursor()
            for table in ("file_index", "issues_read", "series", "publishers"):
                try:
                    cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
                    if cur.fetchone() is not None:
                        return True
                except sqlite3.OperationalError:
                    # Table may not exist yet on a brand-new DB; that's fine.
                    pass
            return False
        finally:
            c.close()
    except sqlite3.Error as e:
        app_logger.warning(f"Could not inspect {db_path} for population check: {e}")
        return False


def _migrate_db_to_config_dir():
    """Move comic_utils.db (and WAL/SHM sidecars) from the legacy CACHE_DIR
    location to CONFIG_DIR. No-op once migrated. Safe to run on every startup."""
    legacy_dir = get_cache_dir()
    legacy_db = os.path.join(legacy_dir, "comic_utils.db")
    new_db = get_db_path()

    app_logger.info(
        f"DB migration check: legacy={legacy_db} (exists={os.path.exists(legacy_db)}), "
        f"new={new_db} (exists={os.path.exists(new_db)})"
    )

    if not os.path.exists(legacy_db):
        return
    try:
        if os.path.realpath(legacy_db) == os.path.realpath(new_db):
            app_logger.info(
                "DB migration: legacy and new path resolve to the same file; skipping."
            )
            return
    except OSError:
        return

    if os.path.exists(new_db):
        # Both exist. If the new one is empty (schema only) and the legacy is
        # populated, complete the move — the user almost certainly wants their
        # real data. Otherwise leave both in place and warn.
        legacy_populated = _db_appears_populated(legacy_db)
        new_populated = _db_appears_populated(new_db)
        if legacy_populated and not new_populated:
            backup_path = new_db + ".empty.bak"
            app_logger.warning(
                f"DB migration: new {new_db} is empty but legacy {legacy_db} has data. "
                f"Backing up empty DB to {backup_path} and moving legacy into place."
            )
            try:
                # Move the empty new DB aside (and any sidecars) before restoring legacy.
                shutil.move(new_db, backup_path)
                for suffix in ("-wal", "-shm"):
                    side = new_db + suffix
                    if os.path.exists(side):
                        shutil.move(side, backup_path + suffix)
            except Exception as e:
                app_logger.error(f"DB migration: could not set aside empty new DB: {e}")
                return
            # Fall through to the move-legacy block below.
        else:
            app_logger.warning(
                f"DB exists at both {legacy_db} and {new_db} "
                f"(legacy_populated={legacy_populated}, new_populated={new_populated}); "
                f"using the new location. The legacy file is orphaned and can be deleted manually."
            )
            return

    app_logger.info(f"Migrating SQLite DB: {legacy_db} -> {new_db}")
    os.makedirs(os.path.dirname(new_db), exist_ok=True)
    try:
        shutil.move(legacy_db, new_db)
        for suffix in ("-wal", "-shm"):
            old_side = legacy_db + suffix
            if os.path.exists(old_side):
                shutil.move(old_side, new_db + suffix)
        app_logger.info("DB migration complete.")
    except Exception as e:
        app_logger.error(f"DB migration failed: {e}")
        raise


def _rebuild_add_user_scope(c, table, new_table_sql, new_cols, index_sqls):
    """Rebuild a path-keyed table to add per-user scoping (one-time, idempotent).

    SQLite can't alter a column's UNIQUE constraint in place, so we create a new
    table (``{table}__new``) with a ``user_id`` column and a composite UNIQUE on
    ``(user_id, path)``, copy every existing row assigning it to the Store Owner
    (``user_id = 1``), then swap it into place. No-op once ``user_id`` exists.

    Args:
        c: open cursor (inside init_db's transaction)
        table: table to migrate
        new_table_sql: CREATE statement for ``{table}__new`` (composite UNIQUE)
        new_cols: column names present in the new table
        index_sqls: index statements to (re)create on the swapped-in table
    """
    old_cols = [r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
    if not old_cols or "user_id" in old_cols:
        return  # table absent or already migrated

    app_logger.info(f"Migrating {table}: adding per-user scope (user_id)")
    c.execute(new_table_sql)
    # Copy only columns common to both schemas (excludes user_id, set to owner).
    common = [col for col in old_cols if col in new_cols and col != "user_id"]
    collist = ", ".join(common)
    c.execute(
        f"INSERT INTO {table}__new ({collist}, user_id) "
        f"SELECT {collist}, 1 FROM {table}"
    )
    c.execute(f"DROP TABLE {table}")
    c.execute(f"ALTER TABLE {table}__new RENAME TO {table}")
    for isql in index_sqls:
        c.execute(isql)


def init_db():
    """Initialize the SQLite database and create tables if they don't exist.

    Serialised across processes. The body below is not a harmless "create if
    missing" pass: it moves the database file between volumes
    (``_migrate_db_to_config_dir``) and performs four CREATE-copy-DROP-RENAME
    table rebuilds (``_rebuild_add_user_scope``), none of it inside a
    transaction. ``busy_timeout`` serialises single statements, not a
    four-statement rebuild, so two concurrent runs can drop a table between
    another run's copy and rename.

    Two processes reaching here at once is reachable in practice: gunicorn
    kills a worker that exceeds ``--timeout 120`` and respawns it, which
    re-imports ``app.py`` (a second ``init_db()``) and launches a second
    ``monitor.py`` while the orphaned first one -- never reaped, since
    ``run_monitor`` blocks in ``communicate()`` -- is still running its own.

    The lock fails open: if it cannot be taken we log and proceed, because
    refusing to start is worse than the race we are avoiding.
    """
    from core.db_lock import exclusive_lock, db_lock_path

    with exclusive_lock(db_lock_path(get_db_path())) as acquired:
        if not acquired:
            app_logger.warning(
                "Proceeding with database initialization without the "
                "cross-process lock."
            )
        return _init_db_locked()


def _init_db_locked():
    """The real ``init_db()`` body. Call only while holding the init lock."""
    _migrate_db_to_config_dir()
    _needs_tag_backfill = False
    try:
        db_path = get_db_path()
        app_logger.info(f"Initializing database at {db_path}")

        conn = sqlite3.connect(db_path, timeout=30)
        c = conn.cursor()

        # Enable WAL mode for better concurrency (allows reads during writes)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        # Enable foreign key enforcement for ON DELETE CASCADE
        c.execute("PRAGMA foreign_keys=ON")

        # Read before anything below creates a table: an empty file is a fresh
        # install, which the Guided Setup stamp at the end needs to know.
        c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'")
        _fresh_db = c.fetchone()[0] == 0

        # Create thumbnail_jobs table
        c.execute("""
            CREATE TABLE IF NOT EXISTS thumbnail_jobs (
                path TEXT PRIMARY KEY,
                status TEXT,
                file_mtime REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create problem_files table (per-file failures surfaced on /library-health).
        #
        # A ledger, not a history: a row is deleted once the file processes
        # cleanly. Keyed on (path, source) rather than path alone because one
        # file can be broken in two ways at once -- the thumbnailer cannot read
        # page 1 *and* a metadata rewrite hit bad CRCs elsewhere -- and because
        # retry dispatches on source. See core/problem_files.py.
        c.execute("""
            CREATE TABLE IF NOT EXISTS problem_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL,
                source TEXT NOT NULL,
                error_class TEXT,
                error_message TEXT,
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                occurrences INTEGER NOT NULL DEFAULT 1,
                file_mtime REAL,
                dismissed_at TIMESTAMP,
                UNIQUE(path, source)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_problem_files_path ON problem_files(path)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_problem_files_open "
            "ON problem_files(dismissed_at, last_seen)"
        )

        # file_health: the rolling library scan's per-file result (content hash
        # plus integrity verdict). Its own table rather than columns on
        # file_index because the index is rewritten wholesale by a rebuild, and
        # a hash is the one thing here that is expensive to recompute. The row
        # is only trusted while (size, mtime) still match the index. See
        # core/library_health.py.
        c.execute("""
            CREATE TABLE IF NOT EXISTS file_health (
                path TEXT PRIMARY KEY,
                content_hash TEXT,
                size INTEGER,
                mtime REAL,
                checked_at REAL NOT NULL,
                status TEXT NOT NULL
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_health_hash "
            "ON file_health(content_hash)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_health_checked "
            "ON file_health(checked_at)"
        )
        # Content evidence for duplicate verification (#837), collected by the
        # scan while the archive is open: the page images' (CRC-32, size) pairs
        # from the zip directory, and the cover's perceptual hash. NULL
        # evidence_version = never collected ("not verified").
        c.execute("PRAGMA table_info(file_health)")
        health_columns = [col[1] for col in c.fetchall()]
        for name, decl in (
            ("page_count", "INTEGER"),
            ("page_sig", "TEXT"),
            ("page_crcs", "BLOB"),
            ("cover_hashes", "TEXT"),
            ("evidence_version", "INTEGER"),
        ):
            if name not in health_columns:
                c.execute(f"ALTER TABLE file_health ADD COLUMN {name} {decl}")
        # A dismissed duplicate group stays dismissed only while its member set
        # is unchanged (members_sig), so a new copy turning up re-opens it.
        # until_scan=1 is "I dealt with it elsewhere": the next library health
        # scan drops the row, so a group that still exists comes back.
        c.execute("""
            CREATE TABLE IF NOT EXISTS duplicate_dismissals (
                group_key TEXT PRIMARY KEY,
                members_sig TEXT NOT NULL,
                dismissed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                until_scan INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute("PRAGMA table_info(duplicate_dismissals)")
        if "until_scan" not in [col[1] for col in c.fetchall()]:
            c.execute(
                "ALTER TABLE duplicate_dismissals ADD COLUMN until_scan INTEGER NOT NULL DEFAULT 0"
            )

        # Create problem_file_replacements table.
        #
        # A user who searches from the Library Health page and downloads a
        # replacement already told us where it belongs -- the damaged file's own
        # path. This records that intent so the finished download can be filed
        # straight onto it, instead of sitting in TARGET forever: the issue is
        # not "missing" (a corrupt file is still a file), so the wanted sweep
        # ignores it.
        #
        # Keyed on target_path: one outstanding replacement per damaged file.
        c.execute("""
            CREATE TABLE IF NOT EXISTS problem_file_replacements (
                target_path TEXT PRIMARY KEY,
                series TEXT,
                issue TEXT,
                query TEXT,
                source TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                detail TEXT,
                trashed_path TEXT,
                new_filename TEXT,
                requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                applied_at TIMESTAMP,
                acknowledged_at TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_problem_replacements_status "
            "ON problem_file_replacements(status)"
        )

        # Create recent_files table (rotating log of last 100 files added to /data)
        c.execute("""
            CREATE TABLE IF NOT EXISTS recent_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                file_name TEXT NOT NULL,
                file_size INTEGER,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create file_index table (persistent file index for fast search)
        c.execute("""
            CREATE TABLE IF NOT EXISTS file_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL,
                size INTEGER,
                parent TEXT,
                has_thumbnail INTEGER DEFAULT 0,
                modified_at REAL,
                last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: Add has_thumbnail column if it doesn't exist (for existing databases)
        c.execute("PRAGMA table_info(file_index)")
        columns = [col[1] for col in c.fetchall()]
        if "has_thumbnail" not in columns:
            c.execute(
                "ALTER TABLE file_index ADD COLUMN has_thumbnail INTEGER DEFAULT 0"
            )

        # Migration: Add modified_at column if it doesn't exist
        if "modified_at" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN modified_at REAL")

        # Migration: Add ComicInfo.xml metadata columns for file_index
        metadata_columns = [
            "ci_title",  # Title field from ComicInfo
            "ci_series",  # Series name
            "ci_number",  # Issue number
            "ci_count",  # Total issues in series
            "ci_volume",  # Volume number
            "ci_year",  # Publication year
            "ci_writer",  # Writer(s) - comma-separated
            "ci_penciller",  # Penciller(s) - comma-separated
            "ci_inker",  # Inker(s) - comma-separated
            "ci_colorist",  # Colorist(s) - comma-separated
            "ci_letterer",  # Letterer(s) - comma-separated
            "ci_coverartist",  # Cover artist(s) - comma-separated
            "ci_publisher",  # Publisher name
            "ci_genre",  # Genre(s) - comma-separated
            "ci_characters",  # Characters - comma-separated
            "metadata_scanned_at",  # Timestamp of last scan (REAL)
        ]
        for col in metadata_columns:
            if col not in columns:
                col_type = "REAL" if col == "metadata_scanned_at" else "TEXT"
                c.execute(f"ALTER TABLE file_index ADD COLUMN {col} {col_type}")
                app_logger.info(f"Migrating file_index: adding {col} column")

        # Migration: Add first_indexed_at column to track when files were first added
        if "first_indexed_at" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN first_indexed_at REAL")
            # Backfill existing records with modified_at as a fallback
            c.execute(
                "UPDATE file_index SET first_indexed_at = modified_at WHERE first_indexed_at IS NULL"
            )
            app_logger.info("Migrating file_index: adding first_indexed_at column")

        # Migration: Add has_comicinfo column to track ComicInfo.xml presence
        # NULL = not yet scanned, 0 = scanned & no XML, 1 = scanned & has XML
        if "has_comicinfo" not in columns:
            c.execute(
                "ALTER TABLE file_index ADD COLUMN has_comicinfo INTEGER DEFAULT NULL"
            )
            # Reset metadata_scanned_at for all comic files to trigger re-scan
            c.execute("""UPDATE file_index SET metadata_scanned_at = NULL
                         WHERE type = 'file' AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')""")
            app_logger.info(
                "Migrating file_index: adding has_comicinfo column (triggering re-scan)"
            )

        # Migration: Add ci_metronid so the library can be joined against
        # Metron's "issues modified since X" feed. The id lives only inside the
        # archive (<MetronId> in ComicInfo.xml), so without an indexed copy
        # there is no way to answer "which of my files is this changed issue?"
        # without opening every CBZ. NULL = not yet read, 0 = read and not a
        # Metron file, otherwise the issue id. The 0 matters: it is what stops
        # the backfill in core/metadata_scanner.queue_metronid_backfill() from
        # re-queueing every ComicVine-tagged file forever.
        if "ci_metronid" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN ci_metronid INTEGER")
            app_logger.info("Migrating file_index: adding ci_metronid column")

        # Migration: Add ci_provider -- which provider wrote the file's
        # ComicInfo.xml, parsed from Notes by core.comicinfo.provider_from_notes.
        # NULL = not yet read, '' = read and no recognisable provider, otherwise
        # a ProviderType value (or 'manual'). The '' matters for the same reason
        # ci_metronid's 0 does: it keeps untagged files out of the backfill queue
        # in core/metadata_scanner.queue_provider_backfill().
        if "ci_provider" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN ci_provider TEXT")
            app_logger.info("Migrating file_index: adding ci_provider column")

        # Migration: Add ci_cvid -- the ComicVine issue id, read from ComicInfo
        # Web/Notes by core.comicinfo.comicvine_issue_id. Same contract as
        # ci_metronid: NULL = not yet read, 0 = read and none, otherwise the id.
        # A CBL names its issues by ComicVine id, so this turns a reading-list
        # match into a lookup instead of a guess.
        if "ci_cvid" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN ci_cvid INTEGER")
            app_logger.info("Migrating file_index: adding ci_cvid column")

        # Migration: Add page_count -- how many pages the archive holds, for
        # the OPDS page-streaming link (pse:count is required on every entry).
        # NULL = not counted yet. Filled the first time a feed lists the file
        # (core.issue_lookup.fill_page_counts) and corrected whenever a page
        # route finds the archive disagrees (note_page_count).
        if "page_count" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN page_count INTEGER")
            app_logger.info("Migrating file_index: adding page_count column")

        # Migration: Add ci_summary -- ComicInfo <Summary>, shown on OPDS issue
        # entries and in the token API. Same contract as ci_provider: NULL =
        # not yet read, '' = read and there is none. The NULL is what puts an
        # already-scanned comic into the idle backfill queue
        # (get_files_needing_metronid_backfill), so existing libraries fill in
        # without a full rescan being asked for.
        if "ci_summary" not in columns:
            c.execute("ALTER TABLE file_index ADD COLUMN ci_summary TEXT")
            app_logger.info("Migrating file_index: adding ci_summary column")

        # Create indexes for file_index table
        c.execute("CREATE INDEX IF NOT EXISTS idx_file_index_name ON file_index(name)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_parent ON file_index(parent)"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_file_index_type ON file_index(type)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_file_index_path ON file_index(path)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_metadata_scan ON file_index(metadata_scanned_at, modified_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_characters ON file_index(ci_characters)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_writer ON file_index(ci_writer)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_metronid ON file_index(ci_metronid)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_cvid ON file_index(ci_cvid)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_provider ON file_index(ci_provider)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_first_indexed ON file_index(first_indexed_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_publisher ON file_index(ci_publisher)"
        )
        # Collation-matched companion for browse-by-publisher's exact NOCASE
        # match (see idx_fmt_kind_value_nocase for the credit-side equivalent).
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_publisher_nocase"
            " ON file_index(ci_publisher COLLATE NOCASE) WHERE type = 'file'"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_series ON file_index(ci_series)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_year ON file_index(ci_year)"
        )
        # Covering index for GROUP BY on the publisher->series->year axis chain
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_pub_series_year"
            " ON file_index(ci_publisher, ci_series, ci_year)"
        )
        # Partial index for the metadata browser base filter (comic files only).
        # Accelerates the "type = 'file' AND name LIKE '%.cb?'" predicate that
        # every metadata_facets / metadata_browse query starts with.
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_comics_publisher"
            " ON file_index(ci_publisher) WHERE type = 'file'"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_comics_series"
            " ON file_index(ci_series) WHERE type = 'file'"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_index_comics_year"
            " ON file_index(ci_year) WHERE type = 'file'"
        )

        # -----------------------------------------------------------------
        # file_metadata_tags: normalised key/value rows exploded from the
        # comma-separated ci_writer / ci_penciller / ci_characters / ci_genre
        # (etc.) columns. Replaces padded-LIKE scans with indexed equality
        # joins for the metadata browser.
        # -----------------------------------------------------------------
        c.execute("""
            CREATE TABLE IF NOT EXISTS file_metadata_tags (
                file_path TEXT NOT NULL,
                kind TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (file_path, kind, value)
            ) WITHOUT ROWID
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_fmt_kind_value"
            " ON file_metadata_tags(kind, value)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_fmt_value"
            " ON file_metadata_tags(value)"
        )
        # Browse-by-credit matches case-insensitively (the padded-LIKE it
        # replaced was case-insensitive), so it needs a collation-matched
        # index or the planner falls back to a full scan per request.
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_fmt_kind_value_nocase"
            " ON file_metadata_tags(kind, value COLLATE NOCASE)"
        )

        # Create rebuild_schedule table (store file index rebuild schedule)
        c.execute("""
            CREATE TABLE IF NOT EXISTS rebuild_schedule (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                frequency TEXT NOT NULL DEFAULT 'disabled',
                time TEXT NOT NULL DEFAULT '02:00',
                weekday INTEGER DEFAULT 0,
                last_rebuild TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Insert default schedule if not exists
        c.execute("SELECT COUNT(*) FROM rebuild_schedule WHERE id = 1")
        if c.fetchone()[0] == 0:
            c.execute("""
                INSERT INTO rebuild_schedule (id, frequency, time, weekday)
                VALUES (1, 'disabled', '02:00', 0)
            """)

        # Create sync_schedule table (store series sync schedule)
        c.execute("""
            CREATE TABLE IF NOT EXISTS sync_schedule (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                frequency TEXT NOT NULL DEFAULT 'disabled',
                time TEXT NOT NULL DEFAULT '03:00',
                weekday INTEGER DEFAULT 0,
                last_sync TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Insert default sync schedule if not exists
        c.execute("SELECT COUNT(*) FROM sync_schedule WHERE id = 1")
        if c.fetchone()[0] == 0:
            c.execute("""
                INSERT INTO sync_schedule (id, frequency, time, weekday)
                VALUES (1, 'disabled', '03:00', 0)
            """)

        # Create GetComics auto-download schedule table
        c.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_schedule (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                frequency TEXT NOT NULL DEFAULT 'disabled',
                time TEXT NOT NULL DEFAULT '03:00',
                weekday INTEGER DEFAULT 0,
                last_run TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Insert default getcomics schedule if not exists
        c.execute("SELECT COUNT(*) FROM getcomics_schedule WHERE id = 1")
        if c.fetchone()[0] == 0:
            c.execute("""
                INSERT INTO getcomics_schedule (id, frequency, time, weekday)
                VALUES (1, 'disabled', '03:00', 0)
            """)

        # Create GetComics sitemap URL index table
        c.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_sitemap_urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_norm TEXT NOT NULL,
                url_slug TEXT NOT NULL,
                full_url TEXT NOT NULL UNIQUE,
                category TEXT,
                lastmod TEXT,
                indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(series_norm, url_slug)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_sitemap_series ON getcomics_sitemap_urls(series_norm)")

        # Create GetComics sitemap pages tracking table (for conditional fetching)
        c.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_sitemap_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sitemap_url TEXT NOT NULL UNIQUE,
                last_modified TEXT,
                etag TEXT,
                last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create Weekly Packs configuration table
        c.execute("""
            CREATE TABLE IF NOT EXISTS weekly_packs_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER DEFAULT 0,
                format TEXT NOT NULL DEFAULT 'JPG',
                publishers TEXT NOT NULL DEFAULT '[]',
                weekday INTEGER DEFAULT 2,
                time TEXT NOT NULL DEFAULT '10:00',
                retry_enabled INTEGER DEFAULT 1,
                start_date TEXT,
                last_run TIMESTAMP,
                last_successful_pack TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: Add start_date column if it doesn't exist (for existing installations)
        try:
            c.execute("ALTER TABLE weekly_packs_config ADD COLUMN start_date TEXT")
        except Exception:
            pass  # Column already exists

        # Insert default weekly packs config if not exists
        c.execute("SELECT COUNT(*) FROM weekly_packs_config WHERE id = 1")
        if c.fetchone()[0] == 0:
            c.execute("""
                INSERT INTO weekly_packs_config (id, enabled, format, publishers, weekday, time, retry_enabled)
                VALUES (1, 0, 'JPG', '[]', 2, '10:00', 1)
            """)

        # Create Weekly Packs download history table
        c.execute("""
            CREATE TABLE IF NOT EXISTS weekly_packs_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pack_date TEXT NOT NULL,
                publisher TEXT NOT NULL,
                format TEXT NOT NULL,
                download_url TEXT,
                status TEXT DEFAULT 'queued',
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                download_id TEXT,
                UNIQUE(pack_date, publisher, format)
            )
        """)

        # Migration: link each row to its live api.download_progress entry so a
        # stuck 'queued'/'downloading' row can be reconciled against real state.
        c.execute("PRAGMA table_info(weekly_packs_history)")
        wph_columns = [col[1] for col in c.fetchall()]
        if "download_id" not in wph_columns:
            c.execute("ALTER TABLE weekly_packs_history ADD COLUMN download_id TEXT")

        # What each automatic download run did (core/download_runs.py): one row
        # per GetComics sweep / weekly-pack run, one item per issue it searched
        # for. Skips are counters in counts_json, never items, and old runs are
        # pruned when a new one starts, so both tables stay bounded.
        c.execute("""
            CREATE TABLE IF NOT EXISTS download_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                trigger TEXT,
                scope TEXT,
                started_at TIMESTAMP NOT NULL,
                finished_at TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'running',
                error TEXT,
                counts_json TEXT NOT NULL DEFAULT '{}',
                items_truncated INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_runs_kind_started "
            "ON download_runs(kind, started_at)"
        )
        c.execute("""
            CREATE TABLE IF NOT EXISTS download_run_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                series_id INTEGER,
                series_name TEXT,
                issue_number TEXT,
                source TEXT,
                provider TEXT,
                outcome TEXT NOT NULL,
                detail TEXT,
                download_id TEXT,
                download_status TEXT,
                updated_at TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_run_items_run "
            "ON download_run_items(run_id)"
        )
        # Every settled download (manual ones too) looks its item up by this.
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_download_run_items_download "
            "ON download_run_items(download_id)"
        )

        # Create wanted_issues table (cache pre-computed wanted issues)
        c.execute("""
            CREATE TABLE IF NOT EXISTS wanted_issues (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                issue_id INTEGER NOT NULL,
                issue_number TEXT,
                issue_name TEXT,
                store_date TEXT,
                cover_date TEXT,
                image TEXT,
                series_name TEXT,
                series_volume INTEGER,
                cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(series_id, issue_id)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_wanted_issues_series ON wanted_issues(series_id)"
        )

        # When the GetComics sweep last queued a download for a mapped-series
        # issue.
        #
        # Reading-list entries have carried this stamp (on the entry row) since
        # they joined the Wanted list; mapped-series issues had nothing, so the
        # only de-duplication protecting them was `queued_download_urls`, a
        # local of one sweep call. A sweep that fails to produce a filed comic
        # -- a dead mirror, a provider rate-limiting every request -- therefore
        # re-queued the same issue on every single run.
        #
        # It is a table of its own rather than a column on `wanted_issues`
        # because refresh_wanted_cache_background opens by wiping that table,
        # which would throw the stamp away exactly when it is needed. Keyed on
        # issue_number rather than issue_id: the id is a provider's, and the
        # number is what the search and the filing actually match on.
        c.execute("""
            CREATE TABLE IF NOT EXISTS wanted_queue_log (
                series_id INTEGER NOT NULL,
                issue_number TEXT NOT NULL,
                last_queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (series_id, issue_number)
            )
        """)

        # When the sweep last queued a pack, by models.getcomics.pack_queue_key.
        # A pack is found for every issue in its range, and only the issue that
        # queued it is stamped above, so one that never lands was queued again
        # each night for the next issue (#558). Holding the pack, not the
        # issues, leaves them free to be found as single issues.
        c.execute("""
            CREATE TABLE IF NOT EXISTS pack_queue_log (
                pack_key TEXT PRIMARY KEY,
                last_queued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # What the Metron refresh sweep (core/credit_backfill.py) last learned
        # about an issue: the record's `modified` it looked at, and when. A
        # record edit that changes nothing ComicInfo carries leaves the file
        # (and so its Notes stamp) alone, and without this the changed-issues
        # feed would re-offer it every night. Keyed on the Metron issue id, not
        # a path: file_index is wiped by a rebuild and a file can move.
        c.execute("""
            CREATE TABLE IF NOT EXISTS metron_issue_checks (
                issue_id INTEGER PRIMARY KEY,
                seen_modified TEXT,
                checked_at REAL NOT NULL
            )
        """)

        # Create browse_cache table (cache pre-computed browse results)
        c.execute("""
            CREATE TABLE IF NOT EXISTS browse_cache (
                path TEXT PRIMARY KEY,
                result TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create index for faster lookups
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_browse_cache_path ON browse_cache(path)"
        )

        # Note: favorite_publishers table has been merged into publishers table
        # with path and favorite columns. Drop if exists for clean migration.
        c.execute("DROP TABLE IF EXISTS favorite_publishers")

        # Create favorite_series table (folders within publishers)
        c.execute("""
            CREATE TABLE IF NOT EXISTS favorite_series (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_path TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_favorite_series_path ON favorite_series(series_path)"
        )

        # Create reading_lists table
        c.execute("""
            CREATE TABLE IF NOT EXISTS reading_lists (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source TEXT,
                thumbnail_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migrate reading_lists table: add thumbnail_path if not exists
        c.execute("PRAGMA table_info(reading_lists)")
        columns = [row[1] for row in c.fetchall()]
        if "thumbnail_path" not in columns:
            app_logger.info(
                "Migrating reading_lists table: adding thumbnail_path column"
            )
            c.execute("ALTER TABLE reading_lists ADD COLUMN thumbnail_path TEXT")
        if "tags" not in columns:
            app_logger.info("Migrating reading_lists table: adding tags column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN tags TEXT DEFAULT '[]'")
        if "source_hash" not in columns:
            app_logger.info("Migrating reading_lists table: adding source_hash column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN source_hash TEXT DEFAULT NULL")
        if "last_synced" not in columns:
            app_logger.info("Migrating reading_lists table: adding last_synced column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN last_synced TIMESTAMP DEFAULT NULL")
        if "source_version" not in columns:
            # One opaque change token per list, whatever the provider: a
            # Metron ISO ``modified``, a fingerprint of an arc's issue ids, or
            # the sha256 of a GitHub CBL. ``core.reading_list_sync`` compares
            # it and never parses it. Pre-existing GitHub rows keep working
            # because the reader falls back to ``source_hash`` while this is
            # NULL, so there is nothing to backfill.
            app_logger.info("Migrating reading_lists table: adding source_version column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN source_version TEXT DEFAULT NULL")
        if "description" not in columns:
            app_logger.info("Migrating reading_lists table: adding description column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN description TEXT DEFAULT NULL")
        if "user_id" not in columns:
            app_logger.info("Migrating reading_lists table: adding user_id column")
            # Existing lists belong to the Store Owner (user_id=1). Entries
            # inherit scope through their reading_list_id FK.
            c.execute("ALTER TABLE reading_lists ADD COLUMN user_id INTEGER DEFAULT 1")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_reading_lists_user ON reading_lists(user_id)"
            )
        if "track_wanted" not in columns:
            # Opt-in, per list, to the Wanted page and the nightly GetComics
            # sweep: an unmatched entry is a wanted issue even though it has no
            # Metron series mapping. Default OFF -- importing a 300-issue arc
            # must not silently start 300 searches on upgrade.
            app_logger.info("Migrating reading_lists table: adding track_wanted column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN track_wanted INTEGER DEFAULT 0")
        if "exclude_auto_sync" not in columns:
            # Opt-out, per list, of the scheduled reading-list sync. A user who
            # edits a list by hand would otherwise have every edit undone by
            # the next sweep. The manual Sync button still works -- it is an
            # explicit request. Default OFF keeps every existing list syncing.
            app_logger.info("Migrating reading_lists table: adding exclude_auto_sync column")
            c.execute("ALTER TABLE reading_lists ADD COLUMN exclude_auto_sync INTEGER DEFAULT 0")

        # Create reading_list_entries table
        c.execute("""
            CREATE TABLE IF NOT EXISTS reading_list_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reading_list_id INTEGER NOT NULL,
                series TEXT,
                issue_number TEXT,
                volume INTEGER,
                year INTEGER,
                issue_year INTEGER,
                metron_id INTEGER,
                matched_file_path TEXT,
                manual_override_path TEXT,
                FOREIGN KEY (reading_list_id) REFERENCES reading_lists (id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reading_list_entries_list_id ON reading_list_entries(reading_list_id)"
        )
        # move_path_references / clear_path_references look these columns up by
        # path on every rename and delete; a 300-file batch rename is 300 x 2
        # full table scans without them. They serve the "= ?" arms only --
        # SQLite's LIKE is case-insensitive by default and cannot use a
        # BINARY-collated index. Do NOT "fix" that with COLLATE NOCASE: these
        # paths are stored byte-exact so they join against file_index.path.
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_rle_matched_path ON reading_list_entries(matched_file_path)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_rle_override_path ON reading_list_entries(manual_override_path)"
        )

        # Migrate: add sort_order column to reading_list_entries if missing
        rle_columns = [row[1] for row in c.execute("PRAGMA table_info(reading_list_entries)").fetchall()]
        if "sort_order" not in rle_columns:
            app_logger.info("Migrating reading_list_entries table: adding sort_order column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN sort_order INTEGER DEFAULT 0")
            c.execute("UPDATE reading_list_entries SET sort_order = id WHERE sort_order = 0")

        # Migrate: issue_year and metron_id.
        #
        # `year` is the year the SERIES began; `issue_year` is when this
        # particular issue came out. Matching a reading list entry to a file
        # needs both -- a library filename usually carries the issue year and a
        # folder the series year -- and conflating them is what let
        # "Batwoman (2026) #7" map to "Batwoman 007 (2012)".
        #
        # `metron_id` is the Metron issue id, joinable against
        # file_index.ci_metronid for an exact match that needs no guessing.
        if "issue_year" not in rle_columns:
            app_logger.info("Migrating reading_list_entries table: adding issue_year column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN issue_year INTEGER")
        if "metron_id" not in rle_columns:
            app_logger.info("Migrating reading_list_entries table: adding metron_id column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN metron_id INTEGER")
        # The ComicVine ids a CBL carries in <Database Name="cv" Series= Issue=>.
        # The issue id joins file_index.ci_cvid; the volume id joins a folder's
        # cvinfo. Both were thrown away at parse time before.
        if "cv_issue_id" not in rle_columns:
            app_logger.info("Migrating reading_list_entries table: adding cv_issue_id column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN cv_issue_id INTEGER")
        if "cv_volume_id" not in rle_columns:
            app_logger.info("Migrating reading_list_entries table: adding cv_volume_id column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN cv_volume_id INTEGER")
        if "last_queued_at" not in rle_columns:
            # When the GetComics sweep last queued a download for this entry.
            #
            # A reading-list entry has no mapped_path, so
            # process_incoming_wanted_issues cannot file the download against
            # it -- the entry stays unmatched until something re-matches it.
            # Without this stamp the sweep would re-queue the same issue every
            # night forever. The sweep re-matches tracked lists first (which
            # closes the loop once the WATCH/TARGET pipeline has filed the
            # comic); this bounds the damage when that never happens.
            app_logger.info("Migrating reading_list_entries table: adding last_queued_at column")
            c.execute("ALTER TABLE reading_list_entries ADD COLUMN last_queued_at TIMESTAMP")

        # Create issues_read table (comic files marked as read)
        c.execute("""
            CREATE TABLE IF NOT EXISTS issues_read (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                issue_path TEXT NOT NULL UNIQUE,
                read_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                page_count INTEGER DEFAULT 0,
                time_spent INTEGER DEFAULT 0
            )
        """)

        # Check if we need to migrate issues_read table
        c.execute("PRAGMA table_info(issues_read)")
        columns = [row[1] for row in c.fetchall()]
        if "page_count" not in columns:
            app_logger.info("Migrating issues_read table: adding page_count column")
            c.execute("ALTER TABLE issues_read ADD COLUMN page_count INTEGER DEFAULT 0")
        if "time_spent" not in columns:
            app_logger.info("Migrating issues_read table: adding time_spent column")
            c.execute("ALTER TABLE issues_read ADD COLUMN time_spent INTEGER DEFAULT 0")
        # Add metadata columns for reading trends
        if "writer" not in columns:
            app_logger.info("Migrating issues_read table: adding writer column")
            c.execute("ALTER TABLE issues_read ADD COLUMN writer TEXT DEFAULT ''")
        if "penciller" not in columns:
            app_logger.info("Migrating issues_read table: adding penciller column")
            c.execute("ALTER TABLE issues_read ADD COLUMN penciller TEXT DEFAULT ''")
        if "characters" not in columns:
            app_logger.info("Migrating issues_read table: adding characters column")
            c.execute("ALTER TABLE issues_read ADD COLUMN characters TEXT DEFAULT ''")
        if "publisher" not in columns:
            app_logger.info("Migrating issues_read table: adding publisher column")
            c.execute("ALTER TABLE issues_read ADD COLUMN publisher TEXT DEFAULT ''")
        if "hide" not in columns:
            app_logger.info("Migrating issues_read table: adding hide column")
            c.execute("ALTER TABLE issues_read ADD COLUMN hide INTEGER DEFAULT 0")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issues_read_path ON issues_read(issue_path)"
        )

        # Create to_read table (files and folders marked as "want to read")
        c.execute("""
            CREATE TABLE IF NOT EXISTS to_read (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_to_read_path ON to_read(path)")

        # Create reading_list_to_read table (reading lists marked "want to read").
        # Separate from to_read because that table is keyed on a filesystem path
        # and a reading list has none — a synthetic path would leak into every
        # path-keyed consumer (folder-scope filtering, /to-read, OPDS, api_v1).
        # Born user-scoped, so no _rebuild_add_user_scope migration is needed.
        c.execute("""
            CREATE TABLE IF NOT EXISTS reading_list_to_read (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                reading_list_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, reading_list_id),
                FOREIGN KEY (reading_list_id) REFERENCES reading_lists (id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_rl_to_read_user "
            "ON reading_list_to_read(user_id)"
        )

        # Create stats_cache table (cache computed statistics)
        c.execute("""
            CREATE TABLE IF NOT EXISTS stats_cache (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create user_preferences table (key-value store for user settings)
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                category TEXT DEFAULT 'general',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create folder_thumbnail_pins table (per-folder cover override).
        # comic_path is stored byte-exact as it arrives from the grid, for the
        # same reason reading_positions does: these paths are joined against
        # file_index.path, and normalising either side breaks the join.
        c.execute("""
            CREATE TABLE IF NOT EXISTS folder_thumbnail_pins (
                folder_path TEXT PRIMARY KEY,
                comic_path TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Folder-level art (cover, header banner, overlay) kept in the cache
        # volume rather than written into the library folder (#720). See
        # core/folder_art.py. folder_path is byte-exact, like the pins, and is
        # followed on a folder move by move_path_references.
        c.execute("""
            CREATE TABLE IF NOT EXISTS folder_art (
                folder_path TEXT NOT NULL,
                kind TEXT NOT NULL,
                file TEXT NOT NULL,
                source TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (folder_path, kind)
            )
        """)

        # Create reading_positions table (save reading position for comics).
        # Shape matches the post-migration table produced by
        # _rebuild_add_user_scope(); page_number is 1-indexed.
        c.execute("""
            CREATE TABLE IF NOT EXISTS reading_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                comic_path TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                total_pages INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                time_spent INTEGER DEFAULT 0,
                UNIQUE(user_id, comic_path)
            )
        """)

        # Check if we need to migrate reading_positions table
        c.execute("PRAGMA table_info(reading_positions)")
        columns = [row[1] for row in c.fetchall()]
        if "time_spent" not in columns:
            app_logger.info(
                "Migrating reading_positions table: adding time_spent column"
            )
            c.execute(
                "ALTER TABLE reading_positions ADD COLUMN time_spent INTEGER DEFAULT 0"
            )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reading_positions_path ON reading_positions(comic_path)"
        )

        # Migration: Check if file_mtime column exists, add if not
        c.execute("PRAGMA table_info(thumbnail_jobs)")
        columns = [column[1] for column in c.fetchall()]
        if "file_mtime" not in columns:
            app_logger.info("Migrating database: adding file_mtime column")
            c.execute("ALTER TABLE thumbnail_jobs ADD COLUMN file_mtime REAL")

        # Migration: Drop file_move_history table if it exists (removed feature)
        c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='file_move_history'"
        )
        if c.fetchone():
            app_logger.info(
                "Migrating database: dropping file_move_history table (removed feature)"
            )
            c.execute("DROP TABLE file_move_history")

        # Clean up orphaned reading list entries from previous deletes
        c.execute("""
            DELETE FROM reading_list_entries
            WHERE reading_list_id NOT IN (SELECT id FROM reading_lists)
        """)
        if c.rowcount > 0:
            app_logger.info(f"Cleaned up {c.rowcount} orphaned reading list entries")

        # Create publishers table (Metron publishers with optional local path mapping)
        c.execute("""
            CREATE TABLE IF NOT EXISTS publishers (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                path TEXT,
                favorite INTEGER DEFAULT 0,
                logo TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: Add path, favorite, and logo columns to existing publishers table
        try:
            c.execute("PRAGMA table_info(publishers)")
            columns = [row[1] for row in c.fetchall()]
            app_logger.info(f"Publishers table columns before migration: {columns}")
            if "path" not in columns:
                c.execute("ALTER TABLE publishers ADD COLUMN path TEXT")
                conn.commit()
                app_logger.info("Added 'path' column to publishers table")
            if "favorite" not in columns:
                c.execute(
                    "ALTER TABLE publishers ADD COLUMN favorite INTEGER DEFAULT 0"
                )
                conn.commit()
                app_logger.info("Added 'favorite' column to publishers table")
            if "logo" not in columns:
                c.execute("ALTER TABLE publishers ADD COLUMN logo TEXT")
                conn.commit()
                app_logger.info("Added 'logo' column to publishers table")
            if "brand_keywords" not in columns:
                c.execute("ALTER TABLE publishers ADD COLUMN brand_keywords TEXT")
                conn.commit()
                app_logger.info("Added 'brand_keywords' column to publishers table")
        except Exception as migration_error:
            app_logger.error(f"Publisher migration error: {migration_error}")

        c.execute("CREATE INDEX IF NOT EXISTS idx_publishers_path ON publishers(path)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_publishers_favorite ON publishers(favorite)"
        )

        # Create series table (Metron series with local mapping)
        c.execute("""
            CREATE TABLE IF NOT EXISTS series (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                sort_name TEXT,
                volume INTEGER,
                status TEXT,
                publisher_id INTEGER,
                imprint TEXT,
                volume_year INTEGER,
                year_end INTEGER,
                desc TEXT,
                cv_id INTEGER,
                gcd_id INTEGER,
                resource_url TEXT,
                mapped_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (publisher_id) REFERENCES publishers(id)
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_series_cv_id ON series(cv_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_series_gcd_id ON series(gcd_id)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_series_mapped_path ON series(mapped_path)"
        )

        # Migration: Add issue_count and last_synced_at columns to series table
        c.execute("PRAGMA table_info(series)")
        series_columns = [col[1] for col in c.fetchall()]
        if "issue_count" not in series_columns:
            c.execute("ALTER TABLE series ADD COLUMN issue_count INTEGER")
            app_logger.info("Added issue_count column to series table")
        if "last_synced_at" not in series_columns:
            c.execute("ALTER TABLE series ADD COLUMN last_synced_at TIMESTAMP")
            app_logger.info("Added last_synced_at column to series table")
        if "cover_image" not in series_columns:
            c.execute("ALTER TABLE series ADD COLUMN cover_image TEXT")
            app_logger.info("Added cover_image column to series table")
        if "series_subscription" not in series_columns:
            c.execute("ALTER TABLE series ADD COLUMN series_subscription INTEGER DEFAULT NULL")
            app_logger.info("Added series_subscription column to series table")
        if "monitored" not in series_columns:
            c.execute("ALTER TABLE series ADD COLUMN monitored INTEGER DEFAULT 1")
            app_logger.info("Added monitored column to series table")

        # Create metron_series_publishers table (series_id -> publisher name).
        # Metron's /issue/ list endpoint returns BaseIssue objects, which carry
        # the series but NOT the publisher, so the Weekly Releases publisher
        # filter has no publisher to group on. This is a standalone cache that
        # fills in the background; it is deliberately NOT the `series` table,
        # which holds the user's tracked/mapped series and would be polluted by
        # every series that happens to ship in a given week.
        c.execute("""
            CREATE TABLE IF NOT EXISTS metron_series_publishers (
                series_id INTEGER PRIMARY KEY,
                publisher_name TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_metron_series_publishers_name"
            " ON metron_series_publishers(publisher_name)"
        )

        # Create issues table (Metron issues cached for tracked series)
        c.execute("""
            CREATE TABLE IF NOT EXISTS issues (
                id INTEGER PRIMARY KEY,
                series_id INTEGER NOT NULL,
                number TEXT,
                name TEXT,
                cover_date TEXT,
                store_date TEXT,
                image TEXT,
                resource_url TEXT,
                cv_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (series_id) REFERENCES series(id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issues_series_id ON issues(series_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issues_store_date ON issues(store_date)"
        )

        # Create collection_status table (cache for issue-to-file mappings)
        c.execute("""
            CREATE TABLE IF NOT EXISTS collection_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                issue_id INTEGER NOT NULL,
                issue_number TEXT NOT NULL,
                found INTEGER DEFAULT 0,
                file_path TEXT,
                file_mtime REAL,
                matched_via TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(series_id, issue_id),
                FOREIGN KEY (series_id) REFERENCES series(id) ON DELETE CASCADE,
                FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_collection_status_series ON collection_status(series_id)"
        )

        # One-time purge of collection_status rows written by the pre-boundary
        # matcher. generate_filename_pattern had a trailing (?!\d) but no leading
        # (?<!\d), so issue #1 matched "Nightwing 051 (2016).cbz" and dozens of
        # issues were cached as owned all pointing at one wrong file. Both tables
        # are pure derived caches (manual owned/skipped lives in
        # issue_manual_status and is untouched), so dropping them makes the next
        # series view / wanted refresh re-match with the fixed pattern.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_boundary_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                # wanted_issues is derived from collection_status; emptying it
                # makes get_wanted_cache_age() return None, which the Wanted page
                # already treats as stale and rebuilds.
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_boundary_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(issue-number boundary fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Same shape, second cause: generate_filename_pattern only relaxed the
        # series/issue separator when the configured pattern spelled it as a
        # single space, so every install whose pattern reads
        # "{series_name} #{issue_number} ..." compiled the "#" as a literal and
        # the rename-pattern tier never matched. Files without ComicInfo.xml
        # were cached as missing and re-downloaded forever. The rows outlive
        # the code fix, so drop them once more.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_separator_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_separator_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(series/issue separator fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Third cause (#792): the scan's last tier searched each filename for
        # the wanted number anywhere, so "Batman 400 - Knightfall Part 1" was
        # cached as #1 and "Spider-Man 2099 005" as #2099. Those rows say
        # "owned" for issues nobody has, and a found row is only re-checked
        # when its file changes, so they never heal on their own.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_issue_position_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_issue_position_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(issue-position fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Fourth cause (#857): "Series (2019) Volume 01 TPB.cbz" in a
        # miniseries folder was cached as #1. The scan now skips that file,
        # but the found row is only re-checked when the file changes.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_format_after_year_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_format_after_year_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(format-after-year fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Fifth cause: the #857 check also skipped real issues named with the
        # year first ("Batman (2016) #058 - Annual Checkup"), one-shots and
        # trades whose issues are named "Volume One", so they were cached as
        # missing. collection_status heals on the next series view, but
        # wanted_issues is only rebuilt when it is empty.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_format_word_fix_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_format_word_fix_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(format-word fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Sixth cause: with a rename pattern that puts a title after the
        # number, the pattern tier gave "X #22 - ..., Part 4 - ... (2026)" to
        # #4, so #22 was cached as missing and #4 as owned by the wrong file.
        # wanted_issues is only rebuilt when it is empty.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_title_part_number_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_title_part_number_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(title part-number fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Seventh cause (#880): on a collected series the number before the
        # year was passed over for a "Volume N" in the title, so "X 001 (2005)
        # - Volume 2" was cached as missing and the owned trade became wanted.
        # wanted_issues is only rebuilt when it is empty.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_collected_issue_position_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_collected_issue_position_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(collected-series issue position fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Eighth cause (#919): the filename tier took a file for the issue
        # its number named whatever series its name gave, and the ComicInfo
        # tier took a <Number> with no <Series> over the filename's own
        # number, so a misfiled or mis-tagged file was cached as an owned
        # issue. wanted_issues is only rebuilt when it is empty.
        c.execute(
            "SELECT value FROM user_preferences "
            "WHERE key = 'collection_status_foreign_series_purge'"
        )
        if not c.fetchone():
            try:
                c.execute("DELETE FROM collection_status")
                purged = c.rowcount
                c.execute("DELETE FROM wanted_issues")
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('collection_status_foreign_series_purge', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                if purged:
                    app_logger.info(
                        f"Purged {purged} cached collection-status rows "
                        "(foreign-series filename fix); series will re-match on next view"
                    )
            except sqlite3.OperationalError:
                pass

        # Create issue_manual_status table (for manually marking issues as owned/skipped)
        c.execute("""
            CREATE TABLE IF NOT EXISTS issue_manual_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                issue_number TEXT NOT NULL,
                status TEXT NOT NULL,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(series_id, issue_number),
                FOREIGN KEY (series_id) REFERENCES series(id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issue_manual_status_series ON issue_manual_status(series_id)"
        )

        # Create libraries table (multiple library roots support)
        c.execute("""
            CREATE TABLE IF NOT EXISTS libraries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_libraries_path ON libraries(path)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_libraries_enabled ON libraries(enabled)"
        )

        # Create provider_credentials table (encrypted API credentials)
        c.execute("""
            CREATE TABLE IF NOT EXISTS provider_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_type TEXT NOT NULL UNIQUE,
                credentials_encrypted BLOB NOT NULL,
                credentials_nonce BLOB NOT NULL,
                is_valid INTEGER DEFAULT 0,
                last_tested TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create library_providers table (provider configuration per library)
        c.execute("""
            CREATE TABLE IF NOT EXISTS library_providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                library_id INTEGER NOT NULL,
                provider_type TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                FOREIGN KEY (library_id) REFERENCES libraries(id) ON DELETE CASCADE,
                UNIQUE(library_id, provider_type)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_library_providers_library ON library_providers(library_id)"
        )

        # Create download_clients table (encrypted download client config).
        # One row per client type; is_active picks the live client *within a
        # client_group* ('usenet' for SABnzbd/NZBGet, 'dcpp' for AirDC++), so a
        # Usenet client and a DC++ client can be active at the same time.
        c.execute("""
            CREATE TABLE IF NOT EXISTS download_clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_type TEXT NOT NULL UNIQUE,
                client_group TEXT NOT NULL DEFAULT 'usenet',
                config_encrypted BLOB NOT NULL,
                config_nonce BLOB NOT NULL,
                is_active INTEGER DEFAULT 0,
                is_valid INTEGER DEFAULT 0,
                last_tested TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: pre-DC++ databases have no client_group. The 'usenet'
        # default backfills the existing SABnzbd/NZBGet rows correctly.
        c.execute("PRAGMA table_info(download_clients)")
        dc_columns = [col[1] for col in c.fetchall()]
        if "client_group" not in dc_columns:
            c.execute(
                "ALTER TABLE download_clients "
                "ADD COLUMN client_group TEXT NOT NULL DEFAULT 'usenet'"
            )

        # Create dcpp_jobs table — a crash-recovery ledger for DC++ bundles.
        #
        # AirDC++ runs as its own process and keeps downloading across a CLU
        # restart, but the bundle id and the last-known target path lived only
        # in models.dcpp.dcpp_downloads, so a restart orphaned the job: CLU
        # could neither re-attach to it nor work out where the file landed.
        # `target` is the load-bearing column — with "remove finished bundles"
        # enabled in AirDC++, the last target seen while the bundle was running
        # is the ONLY remaining signal of where a completed file went.
        #
        # This is a ledger, not a history: rows are deleted once resolved.
        c.execute("""
            CREATE TABLE IF NOT EXISTS dcpp_jobs (
                download_id TEXT PRIMARY KEY,
                client_type TEXT NOT NULL,
                client_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                series TEXT,
                issue TEXT,
                status TEXT NOT NULL DEFAULT 'downloading',
                error TEXT,
                percent INTEGER DEFAULT 0,
                stage TEXT,
                bytes_total INTEGER,
                bytes_downloaded INTEGER,
                target TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(client_type, client_id)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_dcpp_jobs_status ON dcpp_jobs(status)"
        )

        # Create indexers table (id-keyed, priority-ordered list of indexers).
        c.execute("""
            CREATE TABLE IF NOT EXISTS indexers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                indexer_type TEXT NOT NULL DEFAULT 'newznab',
                url TEXT NOT NULL,
                config_encrypted BLOB NOT NULL,
                config_nonce BLOB NOT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                is_valid INTEGER DEFAULT 0,
                last_tested TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_indexers_priority ON indexers(priority)"
        )

        # Create provider_cache table (unified cache for all providers)
        c.execute("""
            CREATE TABLE IF NOT EXISTS provider_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_type TEXT NOT NULL,
                cache_type TEXT NOT NULL,
                provider_id TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP,
                UNIQUE(provider_type, cache_type, provider_id)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_provider_cache_lookup ON provider_cache(provider_type, cache_type, provider_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_provider_cache_expires ON provider_cache(expires_at)"
        )

        # Create Komga sync configuration table (single-row)
        c.execute("""
            CREATE TABLE IF NOT EXISTS komga_sync_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                server_url TEXT NOT NULL DEFAULT '',
                credentials_encrypted BLOB,
                credentials_nonce BLOB,
                path_prefix_komga TEXT NOT NULL DEFAULT '',
                path_prefix_clu TEXT NOT NULL DEFAULT '',
                enabled INTEGER DEFAULT 0,
                last_sync TIMESTAMP,
                last_sync_read_count INTEGER DEFAULT 0,
                last_sync_progress_count INTEGER DEFAULT 0,
                frequency TEXT NOT NULL DEFAULT 'disabled',
                time TEXT NOT NULL DEFAULT '05:00',
                weekday INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        c.execute(
            'INSERT OR IGNORE INTO komga_sync_config (id, server_url) VALUES (1, "")'
        )

        # Create Komga sync log table (tracks which books have been synced)
        c.execute("""
            CREATE TABLE IF NOT EXISTS komga_sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                komga_book_id TEXT NOT NULL,
                komga_path TEXT NOT NULL,
                clu_path TEXT,
                sync_type TEXT NOT NULL,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(komga_book_id, sync_type)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_komga_sync_book ON komga_sync_log(komga_book_id)"
        )

        # Create Komga library mappings table (per-library path prefix mappings)
        c.execute("""
            CREATE TABLE IF NOT EXISTS komga_library_mappings (
                library_id INTEGER NOT NULL PRIMARY KEY,
                komga_path_prefix TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (library_id) REFERENCES libraries(id) ON DELETE CASCADE
            )
        """)

        # Migration: Add connection_valid column to komga_sync_config
        c.execute("PRAGMA table_info(komga_sync_config)")
        komga_columns = [col[1] for col in c.fetchall()]
        if "connection_valid" not in komga_columns:
            c.execute(
                "ALTER TABLE komga_sync_config ADD COLUMN connection_valid INTEGER DEFAULT 0"
            )

        # Kavita reading sync. The server URL is a setting; these hold the
        # per-library path prefixes, each user's own Kavita auth key, and the
        # log of what has been imported for whom.
        c.execute("""
            CREATE TABLE IF NOT EXISTS kavita_library_mappings (
                library_id INTEGER NOT NULL PRIMARY KEY,
                kavita_path_prefix TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (library_id) REFERENCES libraries(id) ON DELETE CASCADE
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS kavita_user_links (
                user_id INTEGER NOT NULL PRIMARY KEY,
                credentials_encrypted BLOB,
                credentials_nonce BLOB,
                kavita_username TEXT,
                connection_valid INTEGER DEFAULT 1,
                last_sync TIMESTAMP,
                last_sync_read_count INTEGER DEFAULT 0,
                last_sync_progress_count INTEGER DEFAULT 0,
                last_error TEXT,
                last_sync_detail TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        c.execute("PRAGMA table_info(kavita_user_links)")
        if "last_sync_detail" not in [col[1] for col in c.fetchall()]:
            c.execute("ALTER TABLE kavita_user_links ADD COLUMN last_sync_detail TEXT")
        c.execute("""
            CREATE TABLE IF NOT EXISTS kavita_sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kavita_chapter_id TEXT NOT NULL,
                kavita_path TEXT NOT NULL,
                clu_path TEXT,
                sync_type TEXT NOT NULL,
                synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, kavita_chapter_id, sync_type),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # Create unified schedules table
        c.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                name TEXT PRIMARY KEY,
                frequency TEXT NOT NULL DEFAULT 'disabled',
                time TEXT NOT NULL DEFAULT '02:00',
                weekday INTEGER DEFAULT 0,
                last_run TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migration: Populate schedules from legacy tables if empty
        c.execute("SELECT COUNT(*) FROM schedules")
        if c.fetchone()[0] == 0:
            # Migrate rebuild_schedule
            c.execute(
                "SELECT frequency, time, weekday, last_rebuild FROM rebuild_schedule WHERE id = 1"
            )
            row = c.fetchone()
            if row:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday, last_run) VALUES (?, ?, ?, ?, ?)",
                    ("rebuild", row[0], row[1], row[2], row[3]),
                )
            else:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
                    ("rebuild", "disabled", "02:00", 0),
                )

            # Migrate sync_schedule
            c.execute(
                "SELECT frequency, time, weekday, last_sync FROM sync_schedule WHERE id = 1"
            )
            row = c.fetchone()
            if row:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday, last_run) VALUES (?, ?, ?, ?, ?)",
                    ("sync", row[0], row[1], row[2], row[3]),
                )
            else:
                sync_time = f"{random.randint(0, 23):02d}:{random.randint(0, 59):02d}"
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
                    ("sync", "disabled", sync_time, 0),
                )

            # Migrate getcomics_schedule
            c.execute(
                "SELECT frequency, time, weekday, last_run FROM getcomics_schedule WHERE id = 1"
            )
            row = c.fetchone()
            if row:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday, last_run) VALUES (?, ?, ?, ?, ?)",
                    ("getcomics", row[0], row[1], row[2], row[3]),
                )
            else:
                gc_time = f"{random.randint(0, 23):02d}:{random.randint(0, 59):02d}"
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
                    ("getcomics", "disabled", gc_time, 0),
                )

            # Migrate weekly_packs_config (map enabled -> frequency)
            c.execute(
                "SELECT enabled, weekday, time, last_run FROM weekly_packs_config WHERE id = 1"
            )
            row = c.fetchone()
            if row:
                freq = "weekly" if row[0] else "disabled"
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday, last_run) VALUES (?, ?, ?, ?, ?)",
                    ("weekly_packs", freq, row[2], row[1], row[3]),
                )
            else:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
                    ("weekly_packs", "disabled", "10:00", 2),
                )

            # Migrate komga_sync_config
            c.execute(
                "SELECT frequency, time, weekday, last_sync FROM komga_sync_config WHERE id = 1"
            )
            row = c.fetchone()
            if row:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday, last_run) VALUES (?, ?, ?, ?, ?)",
                    (
                        "komga",
                        row[0] or "disabled",
                        row[1] or "05:00",
                        row[2] or 0,
                        row[3],
                    ),
                )
            else:
                c.execute(
                    "INSERT INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
                    ("komga", "disabled", "05:00", 0),
                )

            app_logger.info(
                "Migrated schedule data from legacy tables to unified schedules table"
            )

        # Schedules added after the legacy-table migration above get their
        # row here, so an existing install has one too.
        c.execute(
            "INSERT OR IGNORE INTO schedules (name, frequency, time, weekday) VALUES (?, ?, ?, ?)",
            ("kavita", "disabled", "05:30", 0),
        )

        # Migration: Randomize default schedule times to reduce API thundering herd
        for sched_name, default_time in [('sync', '03:00'), ('getcomics', '03:00')]:
            c.execute("SELECT time FROM schedules WHERE name = ?", (sched_name,))
            row = c.fetchone()
            if row and row[0] == default_time:
                new_time = f"{random.randint(0, 23):02d}:{random.randint(0, 59):02d}"
                c.execute("UPDATE schedules SET time = ? WHERE name = ?", (new_time, sched_name))
                app_logger.info(
                    f"Randomized {sched_name} schedule time from {default_time} to {new_time} "
                    "(reduces API thundering herd)"
                )

        # Migration: Auto-create default library if table is empty and /data exists
        c.execute("SELECT COUNT(*) FROM libraries")
        if c.fetchone()[0] == 0:
            # Check if /data exists (Docker mount) or use first available path
            if os.path.exists("/data"):
                c.execute("""
                    INSERT INTO libraries (name, path, enabled)
                    VALUES ('Library', '/data', 1)
                """)
                app_logger.info("Created default library with path /data")

        # ---------------------------------------------------------------------
        # Multi-user support (RBAC + per-user data isolation)
        #
        # Roles are a plain TEXT column with a CHECK constraint (reader < clerk
        # < owner) rather than a separate roles table — three fixed roles are
        # cleaner as an ordered map in Python. See core/auth.py.
        # ---------------------------------------------------------------------
        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT,
                role          TEXT NOT NULL DEFAULT 'reader'
                                 CHECK (role IN ('reader', 'clerk', 'owner')),
                display_name  TEXT,
                email         TEXT,
                is_active     INTEGER DEFAULT 1,
                needs_setup   INTEGER DEFAULT 0,
                created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_login_at TIMESTAMP,
                auth_source   TEXT NOT NULL DEFAULT 'local'
            )
        """)
        # 'sso' marks an account created by a reverse proxy's identity header
        # (core/sso.py): its role follows the proxy's groups. Every account
        # that predates the column is 'local'.
        c.execute("PRAGMA table_info(users)")
        if "auth_source" not in [row[1] for row in c.fetchall()]:
            c.execute(
                "ALTER TABLE users ADD COLUMN auth_source TEXT NOT NULL DEFAULT 'local'"
            )

        # Per-user library access grants. Absence of a row = no access for
        # non-owners; owners bypass this table entirely (see core/auth.py).
        c.execute("""
            CREATE TABLE IF NOT EXISTS library_permissions (
                user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                library_id INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
                PRIMARY KEY (user_id, library_id)
            )
        """)

        # Per-user folder-level access grants (refines library_permissions).
        # A grant on a folder covers that folder and every descendant. A granted
        # library with NO folder rows shows nothing (folder picks are required);
        # a grant equal to the library root path = the whole library. Owners
        # bypass this entirely (see core/auth.py.folder_access_level).
        #
        # One-time backfill: the first time this table is created, seed a root
        # grant for every existing (user, library) so current accounts keep the
        # "whole library" access they had before folder scoping existed.
        c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='user_folder_permissions'"
        )
        _ufp_new = c.fetchone() is None
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_folder_permissions (
                user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                folder_path TEXT    NOT NULL,
                PRIMARY KEY (user_id, folder_path)
            )
        """)
        if _ufp_new:
            c.execute("""
                INSERT OR IGNORE INTO user_folder_permissions (user_id, folder_path)
                SELECT lp.user_id, l.path
                FROM library_permissions lp
                JOIN libraries l ON l.id = lp.library_id
            """)

        # Per-user long-lived bearer tokens for the /api/v1 client. Only the
        # sha256 hash of the token is stored, never the plaintext.
        c.execute("""
            CREATE TABLE IF NOT EXISTS api_tokens (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash   TEXT NOT NULL UNIQUE,
                name         TEXT,
                created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_used_at TIMESTAMP
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens(user_id)"
        )

        # Per-user overrides of the settings in user_preferences (which, despite
        # its name, is a single global key/value store). A missing row means
        # "follow the site default" — that is why this needs no backfill. See
        # get_user_setting() for the resolution order.
        # No FK to users, for the same reason as user_favorite_publishers below.
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id    INTEGER   NOT NULL,
                key        TEXT      NOT NULL,
                value      TEXT      NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, key)
            )
        """)

        # publishers is a SHARED metadata table, so a per-user "favorite" flag
        # can't live on it — this join table carries the per-user state instead.
        # No FK to users (matches the other personal-data tables): favorites are
        # written in implicit-owner mode where user_id=1 may pre-date the seeded
        # owner row, so a FK would spuriously fail.
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_favorite_publishers (
                user_id      INTEGER NOT NULL,
                publisher_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, publisher_id)
            )
        """)
        # Rebuild an earlier feature-branch schema that declared a FK to users.
        try:
            if c.execute("PRAGMA foreign_key_list(user_favorite_publishers)").fetchall():
                c.execute(
                    "CREATE TABLE user_favorite_publishers__new "
                    "(user_id INTEGER NOT NULL, publisher_id INTEGER NOT NULL, "
                    "PRIMARY KEY (user_id, publisher_id))"
                )
                c.execute(
                    "INSERT OR IGNORE INTO user_favorite_publishers__new "
                    "SELECT user_id, publisher_id FROM user_favorite_publishers"
                )
                c.execute("DROP TABLE user_favorite_publishers")
                c.execute(
                    "ALTER TABLE user_favorite_publishers__new "
                    "RENAME TO user_favorite_publishers"
                )
        except sqlite3.OperationalError:
            pass

        # One-time backfill: existing shared publisher favorites (publishers.favorite=1)
        # become the Store Owner's per-user favorites. Guarded so it runs once.
        c.execute("SELECT value FROM user_preferences WHERE key = 'pub_favorites_migrated'")
        if not c.fetchone():
            try:
                c.execute(
                    "INSERT OR IGNORE INTO user_favorite_publishers (user_id, publisher_id) "
                    "SELECT 1, id FROM publishers WHERE favorite = 1"
                )
                c.execute(
                    "INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at) "
                    "VALUES ('pub_favorites_migrated', 'true', 'migration', CURRENT_TIMESTAMP)"
                )
                app_logger.info("Migrated shared publisher favorites to the Store Owner")
            except sqlite3.OperationalError:
                pass  # publishers table may not exist yet on a brand-new DB

        # Per-user scoping for reading data (one-time table rebuilds). Existing
        # rows are attributed to the Store Owner (user_id=1). No FK to users is
        # added on these high-churn tables to avoid ordering/lock constraints.
        _rebuild_add_user_scope(
            c, "issues_read",
            """
            CREATE TABLE issues_read__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                issue_path TEXT NOT NULL,
                read_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                page_count INTEGER DEFAULT 0,
                time_spent INTEGER DEFAULT 0,
                writer TEXT DEFAULT '',
                penciller TEXT DEFAULT '',
                characters TEXT DEFAULT '',
                publisher TEXT DEFAULT '',
                hide INTEGER DEFAULT 0,
                UNIQUE(user_id, issue_path)
            )
            """,
            {"id", "user_id", "issue_path", "read_at", "page_count", "time_spent",
             "writer", "penciller", "characters", "publisher", "hide"},
            [
                "CREATE INDEX IF NOT EXISTS idx_issues_read_path ON issues_read(issue_path)",
                "CREATE INDEX IF NOT EXISTS idx_issues_read_user ON issues_read(user_id)",
                # Every reading stat is "this user's reads in a period".
                "CREATE INDEX IF NOT EXISTS idx_issues_read_user_read_at ON issues_read(user_id, read_at)",
            ],
        )
        _rebuild_add_user_scope(
            c, "reading_positions",
            """
            CREATE TABLE reading_positions__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                comic_path TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                total_pages INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                time_spent INTEGER DEFAULT 0,
                UNIQUE(user_id, comic_path)
            )
            """,
            {"id", "user_id", "comic_path", "page_number", "total_pages",
             "updated_at", "time_spent"},
            [
                "CREATE INDEX IF NOT EXISTS idx_reading_positions_path ON reading_positions(comic_path)",
                "CREATE INDEX IF NOT EXISTS idx_reading_positions_user ON reading_positions(user_id)",
            ],
        )
        _rebuild_add_user_scope(
            c, "favorite_series",
            """
            CREATE TABLE favorite_series__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                series_path TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, series_path)
            )
            """,
            {"id", "user_id", "series_path", "created_at"},
            [
                "CREATE INDEX IF NOT EXISTS idx_favorite_series_path ON favorite_series(series_path)",
                "CREATE INDEX IF NOT EXISTS idx_favorite_series_user ON favorite_series(user_id)",
            ],
        )
        _rebuild_add_user_scope(
            c, "to_read",
            """
            CREATE TABLE to_read__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                path TEXT NOT NULL,
                type TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, path)
            )
            """,
            {"id", "user_id", "path", "type", "created_at"},
            [
                "CREATE INDEX IF NOT EXISTS idx_to_read_path ON to_read(path)",
                "CREATE INDEX IF NOT EXISTS idx_to_read_user ON to_read(user_id)",
            ],
        )

        # Every reading stat is "this user's reads in a period". Created here,
        # unconditionally: the rebuild above is a no-op once user_id exists, so
        # an index listed only there never reaches an already-migrated install.
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issues_read_user_read_at"
            " ON issues_read(user_id, read_at)"
        )

        # Reading sessions: one row per sitting (see core/reading_sessions.py).
        # No foreign key to users, like the other per-user tables here.
        # comic_path is byte-exact and followed on rename by
        # move_path_references. Timestamps are server UTC.
        c.execute("""
            CREATE TABLE IF NOT EXISTS reading_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                comic_path TEXT NOT NULL,
                client_session_id TEXT,
                started_at TIMESTAMP NOT NULL,
                ended_at TIMESTAMP NOT NULL,
                active_seconds INTEGER NOT NULL DEFAULT 0,
                start_page INTEGER,
                end_page INTEGER,
                max_page INTEGER,
                total_pages INTEGER,
                finished INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'web'
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reading_sessions_user_started"
            " ON reading_sessions(user_id, started_at)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_reading_sessions_user_path"
            " ON reading_sessions(user_id, comic_path, ended_at)"
        )

        # Bulk metadata processing tables (used by routes/bulk_metadata.py)
        # Job header — one row per "Fetch Metadata" run.
        c.execute("""
            CREATE TABLE IF NOT EXISTS bulk_metadata_job (
                id TEXT PRIMARY KEY,
                started_at INTEGER NOT NULL,
                finished_at INTEGER,
                status TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_payload TEXT NOT NULL,
                library_id INTEGER,
                overwrite_existing INTEGER DEFAULT 0,
                total_folders INTEGER DEFAULT 0,
                total_files INTEGER DEFAULT 0,
                auto_accepted INTEGER DEFAULT 0,
                needs_review INTEGER DEFAULT 0,
                errors INTEGER DEFAULT 0,
                skipped INTEGER DEFAULT 0
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bulk_job_started ON bulk_metadata_job(started_at DESC)"
        )

        # Audit log — every metadata write done by a bulk job (and by review resolutions).
        # prior_xml is the bytes of any ComicInfo.xml that existed before the write
        # (NULL when the file had no metadata), enabling a true revert.
        c.execute("""
            CREATE TABLE IF NOT EXISTS bulk_metadata_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                folder_path TEXT NOT NULL,
                provider TEXT,
                series_id TEXT,
                issue_id TEXT,
                series_name TEXT,
                issue_number TEXT,
                year INTEGER,
                matched_via TEXT,
                prior_xml BLOB,
                new_xml BLOB,
                written_at INTEGER NOT NULL,
                reverted_at INTEGER,
                FOREIGN KEY (job_id) REFERENCES bulk_metadata_job(id)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bulk_audit_job ON bulk_metadata_audit(job_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bulk_audit_file ON bulk_metadata_audit(file_path)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bulk_audit_written ON bulk_metadata_audit(written_at DESC)"
        )

        # Review queue — folders or files the orchestrator could not auto-resolve.
        # candidates is JSON of provider matches the user can pick from.
        c.execute("""
            CREATE TABLE IF NOT EXISTS bulk_metadata_review (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                folder_path TEXT NOT NULL,
                file_path TEXT,
                parsed_series TEXT,
                parsed_issue TEXT,
                parsed_year INTEGER,
                reason TEXT NOT NULL,
                candidates TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                resolved_at INTEGER,
                FOREIGN KEY (job_id) REFERENCES bulk_metadata_job(id)
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bulk_review_job ON bulk_metadata_review(job_id, status)"
        )

        # Guided Setup: decide once whether this install redirects to /setup
        # (core/setup_state.py). Not from the libraries table -- the /data seed
        # above fills it on every fresh install. A database that had tables
        # before this run predates the wizard and is never redirected.
        c.execute(
            "INSERT OR IGNORE INTO user_preferences (key, value, category, updated_at) "
            "VALUES ('guided_setup_state', ?, 'onboarding', CURRENT_TIMESTAMP)",
            ('"none"' if _fresh_db else '"upgraded"',),  # JSON-encoded, as set_user_preference stores
        )

        conn.commit()

        # Check whether the normalised tag table needs a one-shot backfill from
        # the existing ci_* columns. We do NOT run it synchronously here —
        # on large libraries it blocks startup for minutes. Instead we kick
        # off a daemon thread after init_db() returns (see below). The
        # backfill is idempotent and safe alongside the metadata scanner.
        _t0 = time.monotonic()
        c.execute(
            "SELECT 1 FROM file_index WHERE type = 'file'"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM file_metadata_tags WHERE file_path = file_index.path"
            " ) AND ("
            " ci_writer IS NOT NULL AND ci_writer != ''"
            " OR ci_penciller IS NOT NULL AND ci_penciller != ''"
            " OR ci_characters IS NOT NULL AND ci_characters != ''"
            " OR ci_genre IS NOT NULL AND ci_genre != ''"
            " OR ci_inker IS NOT NULL AND ci_inker != ''"
            " OR ci_colorist IS NOT NULL AND ci_colorist != ''"
            " OR ci_letterer IS NOT NULL AND ci_letterer != ''"
            " OR ci_coverartist IS NOT NULL AND ci_coverartist != ''"
            " ) LIMIT 1"
        )
        _needs_tag_backfill = c.fetchone() is not None
        _elapsed = time.monotonic() - _t0
        if _elapsed > 1:
            app_logger.info(f"Tag backfill check took {_elapsed:.1f}s")

        # One-shot data migrations are gated on PRAGMA user_version — a
        # built-in header field, free to read, so startup stays cheap. A
        # bracket predicate can't serve as the guard: values we intentionally
        # keep ("[uncredited]") match it forever, so it would never go quiet.
        c.execute("PRAGMA user_version")
        _needs_credit_normalization = (
            (c.fetchone()[0] or 0) < CURRENT_DATA_MIGRATION_VERSION
        )
        if _needs_credit_normalization:
            # A database with no rows has no legacy data to clean, so mark the
            # migration done now rather than spawning a thread to discover
            # that (fresh installs and every test database land here).
            c.execute(
                "SELECT 1 WHERE EXISTS (SELECT 1 FROM file_index LIMIT 1)"
                " OR EXISTS (SELECT 1 FROM issues_read LIMIT 1)"
            )
            if c.fetchone() is None:
                c.execute(f"PRAGMA user_version = {CURRENT_DATA_MIGRATION_VERSION}")
                _needs_credit_normalization = False

        conn.close()
        # A new/re-initialised DB invalidates any cached metadata browser
        # results from a previous connection (important for test isolation).
        invalidate_metadata_browser_cache()
        global _tags_table_complete
        _tags_table_complete = False
        app_logger.info("Database initialized successfully")

        # Run ANALYZE in a background thread so it doesn't block startup.
        # Fresh stats help the query planner but aren't urgent.
        def _background_analyze():
            try:
                _conn = get_db_connection()
                if _conn:
                    _t0 = time.monotonic()
                    _conn.execute("ANALYZE")
                    _conn.commit()
                    _conn.close()
                    _elapsed = time.monotonic() - _t0
                    app_logger.info(f"Background ANALYZE completed in {_elapsed:.1f}s")
            except Exception as e:
                app_logger.debug(f"Background ANALYZE skipped: {e}")

        global _analyze_thread
        _analyze_thread = threading.Thread(target=_background_analyze, daemon=True)
        _analyze_thread.start()

        if _needs_tag_backfill or _needs_credit_normalization:
            app_logger.info(
                "Background metadata backfill needed — running in background "
                f"(tags={_needs_tag_backfill}, "
                f"credit_normalization={_needs_credit_normalization})"
            )
            _start_backfill_tags_async(
                normalize_credits=_needs_credit_normalization
            )

        return True
    except Exception as e:
        app_logger.error(f"Failed to initialize database: {e}")
        return False


def _guard(exc, context):
    """Report a SQLite failure without changing it. Never raises."""
    try:
        from core.db_health import note_db_error

        note_db_error(exc, context)
    except Exception:
        pass


class _GuardedCursor(sqlite3.Cursor):
    """A cursor that reports corruption instead of letting it be swallowed.

    Almost every function in this module ends in ``except Exception: log and
    return []``. That is deliberate -- a database hiccup must not take down a
    download worker -- but it meant a malformed database produced one opaque
    log line per call and nothing else, for 78 minutes, while the app reported
    success over writes that never landed.

    Wrapping the cursor is what makes that impossible without editing ~350 call
    sites. **The fetch methods matter as much as execute**: on a large table
    scan SQLite does not touch the damaged page until rows are pulled, so the
    corruption surfaces at ``fetchall()``, not at ``execute()``.

    This observes only. The exception is re-raised unchanged, so no caller's
    behaviour changes.
    """

    def execute(self, *args, **kwargs):
        try:
            return super().execute(*args, **kwargs)
        except sqlite3.Error as e:
            _guard(e, "execute")
            raise

    def executemany(self, *args, **kwargs):
        try:
            return super().executemany(*args, **kwargs)
        except sqlite3.Error as e:
            _guard(e, "executemany")
            raise

    def executescript(self, *args, **kwargs):
        try:
            return super().executescript(*args, **kwargs)
        except sqlite3.Error as e:
            _guard(e, "executescript")
            raise

    def fetchone(self):
        try:
            return super().fetchone()
        except sqlite3.Error as e:
            _guard(e, "fetchone")
            raise

    def fetchall(self):
        try:
            return super().fetchall()
        except sqlite3.Error as e:
            _guard(e, "fetchall")
            raise

    def fetchmany(self, *args, **kwargs):
        try:
            return super().fetchmany(*args, **kwargs)
        except sqlite3.Error as e:
            _guard(e, "fetchmany")
            raise

    def __next__(self):
        try:
            return super().__next__()
        except sqlite3.Error as e:
            _guard(e, "iterate")
            raise


class _GuardedConnection(sqlite3.Connection):
    """Connection whose cursors report corruption. See ``_GuardedCursor``.

    ``Connection.execute()`` is documented as a shortcut that calls
    ``cursor()``, so overriding ``cursor()`` covers it; ``commit()`` is wrapped
    because that is where a write fails.
    """

    def cursor(self, factory=None):
        return super().cursor(factory or _GuardedCursor)

    def commit(self):
        try:
            return super().commit()
        except sqlite3.Error as e:
            _guard(e, "commit")
            raise


def get_db_connection():
    """Get a connection to the SQLite database.

    ``journal_mode=WAL`` is persisted in the file header by ``init_db()`` and
    is not re-set here. ``synchronous`` is stated explicitly rather than left
    implicit: it is per-connection (unlike the journal mode), FULL is the
    correct value for a database that is routinely killed mid-write by an
    unclean container stop, and the Database tab reports what is actually in
    force -- which is only meaningful if we set it on purpose.
    """
    conn = None
    try:
        conn = sqlite3.connect(
            get_db_path(), timeout=30, factory=_GuardedConnection
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=FULL")
        # Enable foreign key enforcement for ON DELETE CASCADE
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
    except Exception as e:
        # sqlite3.connect() succeeds lazily; a PRAGMA is often the first
        # statement to touch the file, so on a damaged database this is where
        # the failure lands -- with a real connection object already created.
        # Returning None without closing it leaks an open handle on exactly the
        # database we are least able to afford one on: it pins a WAL read mark
        # so nothing can checkpoint, and on Windows it blocks the os.replace
        # that installs a repaired copy.
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        app_logger.error(f"Failed to connect to database: {e}")
        _guard(e, "connect")
        return None


@contextmanager
def db_conn():
    """A connection that is closed on every path, including exceptions.

    The dominant pattern in this module puts ``conn.close()`` *inside* the
    ``try``, so every swallowed exception leaks a connection to the garbage
    collector. A leaked read connection pins a WAL read mark, which blocks
    auto-checkpoint, which lets the ``-wal`` grow without bound -- and during a
    corruption episode *every* call throws, so every call leaks. That is a
    feedback loop, and it is why the WAL has no upper size today.

    Use this in new code. Existing call sites are being converted where they
    are hot rather than all at once.

    Yields None when the connection could not be opened, matching
    ``get_db_connection()``'s contract so callers keep their null check.
    """
    conn = get_db_connection()
    try:
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def wait_for_background_analyze(timeout: float = 10.0) -> bool:
    """Block until the ANALYZE thread ``init_db()`` started has finished.

    That thread keeps writing to the database after ``init_db()`` returns, and
    an open connection committing after the file has been replaced flushes its
    cached pages back over the new contents. Anything that swaps the file out
    or inspects it for corruption has to be able to wait for quiet first.

    Returns True when no ANALYZE thread is still running (including the case
    where none was ever started), False if it outlived ``timeout``.
    """
    thread = _analyze_thread
    if thread is None:
        return True
    thread.join(timeout)
    return not thread.is_alive()


def wait_for_background_writers(timeout: float = 10.0) -> bool:
    """Block until the long-lived background writer threads are quiet.

    ``wait_for_background_analyze`` covers ANALYZE only, but it is not the only
    thread holding a connection open across the moment the file is replaced:
    ``_start_backfill_tags_async`` runs bulk UPDATEs over ``file_index``,
    ``file_metadata_tags`` and ``issues_read`` on its own connection and can
    easily outlive a restore.

    Everything else in the app opens a connection per call, so it self-heals
    after a swap. These two do not, which is exactly the hazard
    ``wait_for_background_analyze``'s docstring describes.

    Returns True when both are quiet (including "never started"), False if
    either outlived ``timeout``. Callers proceed either way -- a restore that
    refuses to run is worse than one that races a backfill -- but they log.
    """
    deadline = time.monotonic() + timeout
    ok = wait_for_background_analyze(timeout)

    thread = _backfill_thread
    if thread is not None:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(remaining)
        if thread.is_alive():
            ok = False
    return ok


def check_integrity(db_path: Optional[str] = None, quick: bool = True):
    """Check a SQLite database for structural corruption.

    Runs ``PRAGMA quick_check`` (fast; detects the "database disk image is
    malformed" class of corruption) or ``PRAGMA integrity_check`` when
    ``quick=False`` (thorough but slow on large DBs). A malformed DB raises
    ``sqlite3.DatabaseError`` on open/execute; that is caught and reported as a
    failure rather than propagated.

    Args:
        db_path: DB file to check. Defaults to the live DB (``get_db_path()``).
        quick: Use ``quick_check`` (default) instead of full ``integrity_check``.

    Returns:
        (ok: bool, message: str). ``message`` is ``"ok"`` on success, otherwise
        the first corruption line or the SQLite error text.
    """
    if db_path is None:
        db_path = get_db_path()
    if not os.path.exists(db_path):
        # A missing DB isn't "corrupt" — it just doesn't exist yet.
        return True, "ok"
    pragma = "quick_check" if quick else "integrity_check"
    conn = None
    try:
        # A normal read-write open (not mode=ro): a WAL-mode DB cannot be opened
        # read-only without write access to its -wal/-shm sidecars, which would
        # falsely flag a healthy live DB as corrupt. quick_check itself writes
        # nothing. timeout=5 sets a busy timeout so a concurrent writer doesn't
        # trip a spurious "database is locked".
        conn = sqlite3.connect(db_path, timeout=5)
        rows = conn.execute(f"PRAGMA {pragma}").fetchall()
        # A healthy DB returns a single row: ("ok",).
        if len(rows) == 1 and rows[0][0] == "ok":
            return True, "ok"
        message = "; ".join(str(r[0]) for r in rows) if rows else "unknown integrity failure"
        return False, message
    except sqlite3.DatabaseError as e:
        # Includes "database disk image is malformed" and "file is not a database".
        return False, str(e)
    except Exception as e:
        app_logger.warning(f"Integrity check on {db_path} could not run: {e}")
        return False, str(e)
    finally:
        if conn is not None:
            conn.close()


# =============================================================================
# Database Backup Functions
# =============================================================================


def _file_md5(filepath):
    """MD5 of a file (fast change/dedup fingerprint, not for security).

    **Never call this on the live database**, or open its ``.db``/``-wal``/
    ``-shm`` any other way than through SQLite. Closing any descriptor on a
    file drops every POSIX lock this process holds on it, SQLite's included.
    ``monitor.py`` then takes itself for the last user of the database and
    deletes the WAL this process is still writing to. Hash a
    ``_consistent_snapshot`` instead.
    """
    h = hashlib.md5(usedforsecurity=False)
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


# Reading and deflating the whole database, on what may be a slow volume.
_QUARANTINE_TIMEOUT_SECONDS = 900


def _quarantine_corrupt_db(db_path: str, max_snapshots: int = 3):
    """Snapshot a corrupt DB to a non-rotating ``comic_utils_corrupt_*.zip``.

    Deduplicated by DB hash so repeated startups with the same corrupt file
    don't accumulate copies. These snapshots use a distinct prefix so
    ``_cleanup_old_backups`` never evicts good backups and ``list_backups()``
    never offers them for restore. Returns the snapshot name, or None when a
    snapshot for this exact corrupt DB already exists / on failure.

    This has to be a raw copy (the backup API can refuse a malformed source),
    so ``core/db_raw_snapshot.py`` makes it in a child process: reading the
    live files here would drop SQLite's locks on them. See ``_file_md5``.
    """
    partial = None
    try:
        cache_dir = os.path.dirname(db_path)
        marker = os.path.join(cache_dir, ".db_corrupt_hash")
        known_hash = ""
        if os.path.exists(marker):
            with open(marker, "r") as f:
                known_hash = f.read().strip()

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        snap_name = f"comic_utils_corrupt_{timestamp}.zip"
        snap_path = os.path.join(cache_dir, snap_name)
        partial = snap_path + ".partial"
        script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "db_raw_snapshot.py"
        )
        proc = subprocess.run(
            [sys.executable, "-I", script],
            input=json.dumps(
                {"db": db_path, "dest": snap_path, "known_hash": known_hash}
            ),
            capture_output=True, text=True, timeout=_QUARANTINE_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[-500:] or f"exit {proc.returncode}")
        outcome = json.loads(proc.stdout)
        if not outcome["written"]:
            return None  # Already quarantined this exact corrupt DB.

        with open(marker, "w") as f:
            f.write(outcome["hash"])

        # Keep only the newest few corrupt snapshots.
        snaps = sorted(
            (n for n in os.listdir(cache_dir)
             if n.startswith("comic_utils_corrupt_") and n.endswith(".zip")),
            reverse=True,
        )
        for stale in snaps[max_snapshots:]:
            try:
                os.remove(os.path.join(cache_dir, stale))
            except OSError:
                pass

        app_logger.warning(f"Corrupt database quarantined to {snap_name}")
        return snap_name
    except Exception as e:
        app_logger.error(f"Could not quarantine corrupt database: {e}")
        return None
    finally:
        if partial and os.path.exists(partial):
            try:
                os.remove(partial)
            except OSError:
                pass


def _consistent_snapshot(db_path: str, dest_path: str):
    """Copy ``db_path`` to ``dest_path`` using SQLite's online backup API.

    Not a file copy. The old code ran ``zipfile.write()`` straight over the
    live database, reading the ``.db``, the ``-wal`` and the ``-shm`` at three
    different instants while 8 request threads and ~25 daemon threads wrote to
    it -- and then ran that at boot, concurrently with ANALYZE, the tag
    backfill, the index build and the metadata scanner, i.e. at peak write
    load. A ``.db`` captured mid-checkpoint is only consistent with the
    matching WAL, and a torn pair reads back as "database disk image is
    malformed". Backups made that way fail you at the one moment you need them.

    ``pages=-1`` copies the whole database in a single step under one read
    transaction. The incremental form restarts from page 1 whenever a writer
    commits, so on a busy library it can loop for as long as writes keep
    arriving -- a "Back up now" button that never returns. One step blocks
    writers briefly instead, which is the right trade here.

    The result is fully checkpointed, so it needs no sidecars.
    """
    source = sqlite3.connect(db_path, timeout=30)
    try:
        source.execute("PRAGMA busy_timeout=30000")
        dest = sqlite3.connect(dest_path)
        try:
            source.backup(dest, pages=-1)
        finally:
            dest.close()
    finally:
        source.close()


def _next_free_backup_name(backup_dir: str, when: Optional[datetime] = None) -> str:
    """A backup filename that does not already exist.

    Names carry a second-resolution timestamp, and three snapshots can easily
    land inside one second: a manual backup, the pre-restore snapshot that
    ``swap_in_database`` takes, and a salvage apply immediately after. Two of
    them silently overwrote each other. Step forward a second at a time rather
    than adding a suffix -- the name has to keep matching
    ``_BACKUP_FILENAME_RE``, which is the path-traversal guard, and stay
    lexically sortable, which is how ``list_backups`` orders.
    """
    moment = when or datetime.now()
    for _ in range(120):
        name = f"comic_utils_backup_{moment.strftime('%Y%m%d_%H%M%S')}.zip"
        if not os.path.exists(os.path.join(backup_dir, name)):
            return name
        moment = moment.fromtimestamp(moment.timestamp() + 1)
    raise RuntimeError("Could not find a free backup filename")


def backup_database(max_backups: int = 3, force: bool = False,
                    known_integrity: Optional[bool] = None):
    """
    Create a ZIP backup of the database if it has changed since last backup.

    The archive holds one member, ``comic_utils.db``, produced by
    ``_consistent_snapshot``. That member name is the restore contract -- do
    not rename it. ``-wal``/``-shm`` are deliberately **not** archived: a
    backup-API snapshot is already checkpointed, so a sidecar could only ever
    disagree with it, and restoring a disagreeing pair is corruption.

    Args:
        max_backups: Maximum number of backups to retain (default 3)
        force: When True, skip the unchanged-since-last-backup hash check.
        known_integrity: The result of a ``check_integrity`` the caller has
            *already* run on this same DB. Supplying it skips the check below.
            ``PRAGMA quick_check`` is a full scan of the file, and startup ran
            one moments before calling here (``app.py``), so without this the
            boot paid for two. ``None`` means "no recent result" and the check
            runs as normal.

    Returns:
        Backup filename (str) on success, None if skipped, False on error.
    """
    try:
        db_path = get_db_path()
        if not os.path.exists(db_path):
            app_logger.info("Database does not exist yet, skipping backup")
            return None

        # Never let a corrupt DB rotate away known-good backups. If the live DB
        # is malformed, quarantine it to a NON-rotating snapshot instead of
        # creating a normal (rotating) backup -- the retained "good" ZIPs stay
        # intact for a manual restore. Returning the quarantine name (or None)
        # keeps restore_database's pre-restore snapshot from aborting.
        if known_integrity is None:
            ok, integrity_msg = check_integrity(db_path)
        else:
            ok, integrity_msg = known_integrity, "reported by caller"

        if not ok:
            app_logger.warning(
                f"Database is corrupt ({integrity_msg}); skipping rotating backup so "
                "existing good backups are preserved. Restore one from Config -> Database."
            )
            return _quarantine_corrupt_db(db_path)

        cache_dir = os.path.dirname(db_path)

        hash_file = os.path.join(cache_dir, ".db_backup_hash")

        backup_name = _next_free_backup_name(cache_dir)
        backup_path = os.path.join(cache_dir, backup_name)

        # Snapshot to a temp file first, then hash and archive that. Nothing
        # may read the live file directly: see _file_md5. Hashing the snapshot
        # also sees commits that are still only in the WAL.
        snapshot_path = os.path.join(cache_dir, f".{backup_name}.snapshot")
        if os.path.exists(snapshot_path):
            os.remove(snapshot_path)
        try:
            try:
                _consistent_snapshot(db_path, snapshot_path)
            except sqlite3.DatabaseError as e:
                # The backup API refuses a malformed source. That makes it a
                # second corruption detector -- but the generic handler below
                # would flatten it to a bare False, and restore_database treats
                # False as "cannot snapshot, abort", which would block the
                # restore the user now urgently needs. Quarantine instead.
                app_logger.error(
                    f"Consistent snapshot failed, database appears corrupt: {e}"
                )
                from core.db_health import note_db_error

                note_db_error(e, "backup_database")
                return _quarantine_corrupt_db(db_path)

            current_hash = _file_md5(snapshot_path)

            # Check last backup hash unless caller forced
            if not force and os.path.exists(hash_file):
                with open(hash_file, "r") as f:
                    last_hash = f.read().strip()
                if last_hash == current_hash:
                    app_logger.debug("Database unchanged since last backup, skipping")
                    return None

            with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(snapshot_path, "comic_utils.db")
        finally:
            if os.path.exists(snapshot_path):
                try:
                    os.remove(snapshot_path)
                except OSError:
                    pass

        app_logger.info(f"Database backup created: {backup_name}")

        # Save current hash
        with open(hash_file, "w") as f:
            f.write(current_hash)

        # Cleanup old backups (keep only max_backups most recent)
        _cleanup_old_backups(cache_dir, max_backups)

        return backup_name

    except Exception as e:
        app_logger.error(f"Database backup failed: {e}")
        return False


_BACKUP_FILENAME_RE = re.compile(r"^comic_utils_backup_\d{8}_\d{6}\.zip$")


def list_backups():
    """Return a list of dicts describing every backup ZIP in the DB directory.

    Each dict: {filename, size, modified_at} sorted newest-first.
    """
    db_path = get_db_path()
    backup_dir = os.path.dirname(db_path)
    items = []
    if not os.path.isdir(backup_dir):
        return items
    for name in os.listdir(backup_dir):
        if not _BACKUP_FILENAME_RE.match(name):
            continue
        full = os.path.join(backup_dir, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        items.append({
            "filename": name,
            "size": st.st_size,
            "modified_at": st.st_mtime,
        })
    # Sort by filename — names embed YYYYMMDD_HHMMSS, so lexical desc = newest first.
    # Falls back gracefully if mtimes match at filesystem resolution (Windows).
    items.sort(key=lambda d: d["filename"], reverse=True)
    return items


def delete_backup(filename: str):
    """Delete a single backup ZIP. Returns the deleted filename.

    Raises ValueError on a malformed filename, FileNotFoundError if missing.
    """
    if not _BACKUP_FILENAME_RE.match(filename):
        raise ValueError(f"Invalid backup filename: {filename}")
    db_path = get_db_path()
    backup_dir = os.path.dirname(db_path)
    target = os.path.join(backup_dir, filename)
    if not os.path.exists(target):
        raise FileNotFoundError(filename)
    os.remove(target)
    app_logger.info(f"Backup deleted: {filename}")
    return filename


def get_backup_path(filename: str) -> str:
    """Resolve a backup filename to its full filesystem path. Raises ValueError
    on a malformed filename, FileNotFoundError if missing. Used by the download
    route to safely locate a file inside the backup directory."""
    if not _BACKUP_FILENAME_RE.match(filename):
        raise ValueError(f"Invalid backup filename: {filename}")
    db_path = get_db_path()
    backup_dir = os.path.dirname(db_path)
    target = os.path.join(backup_dir, filename)
    if not os.path.exists(target):
        raise FileNotFoundError(filename)
    return target


def _replace_with_retry(source: str, dest: str, reason: str, attempts: int = 5):
    """``os.replace`` that survives a leaked connection on Windows.

    POSIX replaces a file happily while others hold it open, but Windows
    refuses with ``EACCES``. That distinction matters here rather than being
    trivia, because a damaged database is precisely when leaked handles are
    most likely: this module closes connections *inside* the ``try`` in ~290
    functions, so while the database is failing, every call leaks one.

    Leaked connections are only reclaimed when the garbage collector finalises
    them, so collecting first is not a superstition -- it is the actual remedy.
    Retries are bounded and the final failure propagates.
    """
    import gc

    last = None
    for attempt in range(attempts):
        try:
            os.replace(source, dest)
            return
        except OSError as e:
            last = e
            if attempt == 0:
                gc.collect()
            else:
                time.sleep(0.2 * attempt)
    raise RuntimeError(
        f"Could not install the new database during {reason}: {last}. "
        "Something still has the old file open; restarting the app and trying "
        "again will clear it."
    )


def swap_in_database(new_db_path: str, reason: str = "restore"):
    """Install ``new_db_path`` as the live database. The only way to do this.

    Restore, Compact and the salvage apply all come through here. A second copy
    of this sequence is precisely how the stale-WAL bug got written: the old
    restore path validated one database and then moved a *different* WAL over
    it.

    The order is load-bearing:

    1. **Quiesce.** ANALYZE and the metadata-tags backfill hold connections
       open across the swap. An open connection committing after the file has
       been replaced flushes its cached pages over the new contents -- the
       exact hazard ``wait_for_background_analyze`` was written for and, until
       now, was never called from production code for.
    2. **Verify before destroying anything.** A partly-readable original is
       worth more than a broken replacement.
    3. **Snapshot.** ``backup_database`` already does the right thing on a
       corrupt source: it declines to rotate and quarantines instead. Abort
       only on a hard failure (``False``), exactly as restore always has.
    4. **Delete the live sidecars, and never install any.** The ``-wal`` beside
       the old database describes pages in the *old* file. Replaying it over
       the new one is corruption on purpose. SQLite rebuilds both sidecars on
       the next open.
    5. **Replace**, then re-assert WAL: journal mode travels in the file
       header, so an incoming database carries whatever mode it was built with
       (``VACUUM INTO`` output, for instance, is not in WAL mode).

    Raises RuntimeError on any failure, having left the live database alone.
    """
    db_path = get_db_path()

    if not os.path.exists(new_db_path):
        raise RuntimeError(f"Replacement database not found: {new_db_path}")

    if not wait_for_background_writers(timeout=15.0):
        app_logger.warning(
            f"Database {reason}: background writers were still running after "
            "15s; proceeding anyway."
        )

    ok, integrity_msg = check_integrity(new_db_path)
    if not ok:
        raise RuntimeError(
            f"The replacement database is itself corrupt ({integrity_msg}); "
            f"{reason} aborted."
        )

    pre_swap = backup_database(max_backups=99, force=True)
    if pre_swap is False:
        raise RuntimeError(
            f"Could not create a safety snapshot before the {reason}; aborting."
        )

    for suffix in ("-wal", "-shm"):
        side = db_path + suffix
        if os.path.exists(side):
            try:
                os.remove(side)
            except OSError as e:
                app_logger.warning(f"Could not remove existing {side}: {e}")

    _replace_with_retry(new_db_path, db_path, reason)

    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        app_logger.warning(f"Could not re-assert WAL mode after {reason}: {e}")

    # The hash markers describe a file that no longer exists.
    backup_dir = os.path.dirname(db_path)
    for marker in (".db_backup_hash", ".db_corrupt_hash"):
        try:
            marker_path = os.path.join(backup_dir, marker)
            if os.path.exists(marker_path):
                os.remove(marker_path)
        except OSError:
            pass

    try:
        import core.app_state as app_state
        from core.db_health import clear_db_errors

        app_state.set_db_integrity(True, None)
        clear_db_errors()
    except Exception:
        pass

    app_logger.info(f"Database replaced ({reason}); snapshot: {pre_swap}")
    return {"success": True, "pre_swap_backup": pre_swap, "reason": reason}


def restore_database(filename: str):
    """Restore the database from a previous backup ZIP.

    Extracts the backup's ``comic_utils.db`` member to a sibling temp file and
    hands it to ``swap_in_database``, which owns quiescing, verification, the
    pre-restore snapshot and the replace.

    **Only the main database member is extracted.** Backups written before the
    switch to the SQLite backup API also contain ``-wal``/``-shm``, captured at
    a different instant from the ``.db`` beside them by a plain
    ``zipfile.write()`` of a live file. Installing such a WAL over the restored
    database replays pages belonging to a different snapshot, which is one of
    the ways this database became malformed in the first place. SQLite rebuilds
    both sidecars on the next open, so there is nothing to lose by dropping
    them.

    Returns dict {success, message, pre_restore_backup}. Raises ValueError
    on invalid filename, FileNotFoundError if the backup is missing.
    """
    if not _BACKUP_FILENAME_RE.match(filename):
        raise ValueError(f"Invalid backup filename: {filename}")

    db_path = get_db_path()
    backup_dir = os.path.dirname(db_path)
    backup_path = os.path.join(backup_dir, filename)
    if not os.path.exists(backup_path):
        raise FileNotFoundError(filename)

    app_logger.info(f"Restoring database from {filename}")

    # Staged as a sibling of the live DB so the final os.replace is same
    # filesystem, and therefore atomic.
    staged = db_path + ".restoring"
    if os.path.exists(staged):
        os.remove(staged)
    try:
        with zipfile.ZipFile(backup_path, "r") as zf:
            if "comic_utils.db" not in zf.namelist():
                raise RuntimeError(
                    f"Backup {filename} did not contain comic_utils.db"
                )
            with zf.open("comic_utils.db") as src, open(staged, "wb") as dst:
                shutil.copyfileobj(src, dst)

        try:
            result = swap_in_database(staged, reason="restore")
        except RuntimeError as e:
            # swap_in_database reports a corrupt replacement in its own words;
            # name the backup so the user knows which one to stop trusting.
            raise RuntimeError(f"Restore from {filename} failed: {e}") from e

        app_logger.info(f"Database restored from {filename}")
        return {
            "success": True,
            "message": f"Database restored from {filename}",
            "pre_restore_backup": result.get("pre_swap_backup"),
        }
    finally:
        if os.path.exists(staged):
            try:
                os.remove(staged)
            except OSError:
                pass


def get_database_stats():
    """Snapshot of database file sizes, page accounting and per-table row counts.

    Returns dict suitable for jsonify; never raises.

    ``integrity`` is a live ``quick_check``. ``last_known_integrity`` is the
    latched state from ``app_state`` -- set by the startup check, by the
    library scan and by the guarded connection factory. Both are reported
    because they answer different questions: ``quick_check`` does not read
    every page, so a database that threw "malformed" an hour ago can still
    pass it. The UI must show the badge red if *either* is bad, and a passing
    quick_check must never silently clear a latched failure.

    ``storage`` is the highest-value field here. A database on a network
    filesystem is the commonest cause of the corruption this page exists to
    report, and no button on this page can fix it.
    """
    stats = {
        "db_path": None,
        "db_size": 0,
        "wal_size": 0,
        "shm_size": 0,
        "tables": [],
        "total_rows": 0,
        "integrity": {"ok": True, "error": None},
        "last_known_integrity": {"ok": True, "error": None, "checked_at": 0},
        "storage": None,
        "pages": None,
        "errors": [],
        "error_summary": None,
        "error": None,
    }
    try:
        db_path = get_db_path()
        stats["db_path"] = db_path

        try:
            from core.db_health import (
                describe_storage, error_summary, recent_db_errors,
            )
            import core.app_state as app_state

            stats["storage"] = describe_storage(os.path.dirname(db_path))
            stats["last_known_integrity"] = app_state.get_db_integrity()
            stats["errors"] = recent_db_errors(limit=20)
            stats["error_summary"] = error_summary()
        except Exception as e:
            app_logger.debug(f"Could not attach db health info: {e}")

        if os.path.exists(db_path):
            stats["db_size"] = os.path.getsize(db_path)
            ok, integrity_msg = check_integrity(db_path)
            stats["integrity"] = {"ok": ok, "error": None if ok else integrity_msg}
            try:
                import core.app_state as app_state

                if not ok:
                    app_state.set_db_integrity(False, integrity_msg)
            except Exception:
                pass
        for suffix, key in (("-wal", "wal_size"), ("-shm", "shm_size")):
            side = db_path + suffix
            if os.path.exists(side):
                stats[key] = os.path.getsize(side)

        if not os.path.exists(db_path):
            return stats

        try:
            from core.db_maintenance import get_page_stats

            stats["pages"] = get_page_stats(db_path)
        except Exception as e:
            app_logger.debug(f"Could not read page stats: {e}")

        conn = sqlite3.connect(db_path, timeout=5)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            tables = [row[0] for row in cur.fetchall()]
            for table in tables:
                try:
                    cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                    count = cur.fetchone()[0]
                except sqlite3.Error:
                    count = None
                stats["tables"].append({"name": table, "rows": count})
                if isinstance(count, int):
                    stats["total_rows"] += count
        finally:
            conn.close()
        return stats
    except Exception as e:
        app_logger.error(f"get_database_stats failed: {e}")
        stats["error"] = str(e)
        return stats


# Quarantine snapshots get their own pattern and their own accessor.
#
# Do NOT widen _BACKUP_FILENAME_RE to cover these. That regex is doing three
# jobs at once: it is the path-traversal guard for delete/download/restore, it
# is what keeps _cleanup_old_backups from rotating a corrupt snapshot away, and
# it is what stops restore_database ever installing one. Widening it would let
# a user restore a known-corrupt file over a healthy database.
_QUARANTINE_FILENAME_RE = re.compile(r"^comic_utils_corrupt_\d{8}_\d{6}\.zip$")


def list_quarantine_snapshots():
    """Corrupt-database snapshots kept for forensics, newest first.

    These are written by ``_quarantine_corrupt_db`` when a backup is attempted
    on a malformed database. They are deliberately never offered for restore --
    they contain the broken file -- but they are the only copy of what was lost,
    so the page lists them for download.
    """
    db_path = get_db_path()
    backup_dir = os.path.dirname(db_path)
    items = []
    if not os.path.isdir(backup_dir):
        return items
    for name in os.listdir(backup_dir):
        if not _QUARANTINE_FILENAME_RE.match(name):
            continue
        full = os.path.join(backup_dir, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        items.append({
            "filename": name,
            "size": st.st_size,
            "modified_at": st.st_mtime,
        })
    items.sort(key=lambda d: d["filename"], reverse=True)
    return items


def get_quarantine_path(filename: str) -> str:
    """Resolve a quarantine snapshot name to its path. Same guard discipline as
    ``get_backup_path``, against its own pattern."""
    if not _QUARANTINE_FILENAME_RE.match(filename):
        raise ValueError(f"Invalid quarantine filename: {filename}")
    backup_dir = os.path.dirname(get_db_path())
    target = os.path.join(backup_dir, filename)
    if not os.path.exists(target):
        raise FileNotFoundError(filename)
    return target


def _cleanup_old_backups(cache_dir: str, max_backups: int):
    """Remove old backup files, keeping only the most recent ones."""
    try:
        # Find all backup files
        backup_files = [
            f
            for f in os.listdir(cache_dir)
            if f.startswith("comic_utils_backup_") and f.endswith(".zip")
        ]

        if len(backup_files) <= max_backups:
            return

        # Sort by name (timestamp in name ensures chronological order)
        backup_files.sort(reverse=True)

        # Delete oldest backups beyond max_backups
        for old_backup in backup_files[max_backups:]:
            old_path = os.path.join(cache_dir, old_backup)
            os.remove(old_path)
            app_logger.info(f"Removed old backup: {old_backup}")

    except Exception as e:
        app_logger.warning(f"Error cleaning up old backups: {e}")


# =============================================================================
# Libraries CRUD Operations
# =============================================================================


def get_libraries(enabled_only=True):
    """
    Get all libraries.

    Args:
        enabled_only: If True, only return enabled libraries (default True)

    Returns:
        List of dictionaries with id, name, path, enabled, created_at
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        if enabled_only:
            c.execute(
                "SELECT id, name, path, enabled, created_at FROM libraries WHERE enabled = 1 ORDER BY name"
            )
        else:
            c.execute(
                "SELECT id, name, path, enabled, created_at FROM libraries ORDER BY name"
            )

        results = [dict(row) for row in c.fetchall()]
        conn.close()
        return results
    except Exception as e:
        app_logger.error(f"Error getting libraries: {e}")
        return []


def get_library_by_id(library_id):
    """
    Get a library by its ID.

    Args:
        library_id: The library ID

    Returns:
        Dictionary with library data, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            "SELECT id, name, path, enabled, created_at FROM libraries WHERE id = ?",
            (library_id,),
        )
        row = c.fetchone()
        conn.close()

        return dict(row) if row else None
    except Exception as e:
        app_logger.error(f"Error getting library by ID {library_id}: {e}")
        return None


def add_library(name, path):
    """
    Add a new library.

    Args:
        name: Display name for the library
        path: Root path for the library (must be unique)

    Returns:
        The new library ID, or None on error
    """
    try:
        # Normalize the path
        normalized_path = os.path.normpath(path)

        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            """
            INSERT INTO libraries (name, path, enabled)
            VALUES (?, ?, 1)
        """,
            (name, normalized_path),
        )

        library_id = c.lastrowid
        conn.commit()
        conn.close()

        app_logger.info(f"Added library '{name}' with path {normalized_path}")
        return library_id
    except sqlite3.IntegrityError:
        app_logger.error(f"Library with path {path} already exists")
        return None
    except Exception as e:
        app_logger.error(f"Error adding library: {e}")
        return None


def update_library(library_id, name=None, path=None, enabled=None):
    """
    Update a library.

    Args:
        library_id: The library ID to update
        name: New name (optional)
        path: New path (optional)
        enabled: New enabled state (optional)

    Returns:
        True if successful, False otherwise
    """
    try:
        ALLOWED_COLUMNS = {"name", "path", "enabled"}
        updates = []
        params = []

        if name is not None:
            updates.append("name")
            params.append(name)
        if path is not None:
            updates.append("path")
            params.append(os.path.normpath(path))
        if enabled is not None:
            updates.append("enabled")
            params.append(1 if enabled else 0)

        if not updates:
            return True  # Nothing to update

        if not all(col in ALLOWED_COLUMNS for col in updates):
            app_logger.error("Invalid column in library update")
            return False

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params.append(library_id)

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("UPDATE libraries SET " + set_clause + " WHERE id = ?", params)

        conn.commit()
        conn.close()

        app_logger.info(f"Updated library ID {library_id}")
        return True
    except sqlite3.IntegrityError:
        app_logger.error(f"Cannot update library - path already exists")
        return False
    except Exception as e:
        app_logger.error(f"Error updating library {library_id}: {e}")
        return False


def delete_library(library_id):
    """
    Delete a library.

    Args:
        library_id: The library ID to delete

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM libraries WHERE id = ?", (library_id,))

        conn.commit()
        conn.close()

        app_logger.info(f"Deleted library ID {library_id}")
        return True
    except Exception as e:
        app_logger.error(f"Error deleting library {library_id}: {e}")
        return False


def log_recent_file(file_path, file_name=None, file_size=None):
    """
    Log a recently added file to the database with rotation (keep only last 100).

    Args:
        file_path: Full path to the file
        file_name: Name of the file (optional, will extract from path if not provided)
        file_size: Size of the file in bytes (optional, will calculate if not provided)
    """
    try:
        if file_name is None:
            file_name = os.path.basename(file_path)

        if file_size is None and os.path.exists(file_path):
            file_size = os.path.getsize(file_path)

        conn = get_db_connection()
        if not conn:
            app_logger.error("Could not get database connection to log recent file")
            return False

        c = conn.cursor()

        # Check if file already exists
        c.execute("SELECT id FROM recent_files WHERE file_path = ?", (file_path,))
        existing = c.fetchone()

        if existing:
            # Update existing entry with new timestamp
            c.execute(
                """
                UPDATE recent_files
                SET file_name = ?, file_size = ?, added_at = CURRENT_TIMESTAMP
                WHERE file_path = ?
            """,
                (file_name, file_size, file_path),
            )
        else:
            # Insert new file
            c.execute(
                """
                INSERT INTO recent_files (file_path, file_name, file_size)
                VALUES (?, ?, ?)
            """,
                (file_path, file_name, file_size),
            )

        # Count total files
        c.execute("SELECT COUNT(*) FROM recent_files")
        count = c.fetchone()[0]

        # If we have more than 100, delete the oldest ones
        if count > 100:
            c.execute(
                """
                DELETE FROM recent_files
                WHERE id IN (
                    SELECT id FROM recent_files
                    ORDER BY added_at ASC
                    LIMIT ?
                )
            """,
                (count - 100,),
            )

        conn.commit()
        conn.close()
        app_logger.debug(f"Logged recent file: {file_name}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to log recent file {file_path}: {e}")
        return False


def get_recent_files(limit=100):
    """
    Get the most recently added files to the library (by first indexed date).

    This returns files ordered by when they were first added to the index,
    not by file modification time. Renamed/updated files keep their original
    indexed date and won't appear at the top of the list.

    Args:
        limit: Maximum number of files to return (default 100)

    Returns:
        List of dictionaries containing file information, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            app_logger.error(
                "Could not get database connection to retrieve recent files"
            )
            return []

        c = conn.cursor()

        # Only show files that live inside a known library path.
        # This automatically excludes downloads/temp folders without a fragile blocklist.
        libraries = get_libraries(enabled_only=True)
        lib_paths = [lib["path"] for lib in libraries if lib.get("path")]

        if lib_paths:
            lib_clauses = " OR ".join(["path LIKE ?"] * len(lib_paths))
            lib_params = [f"{p}/%" for p in lib_paths]
            c.execute(
                f"""
                SELECT path as file_path, name as file_name, size as file_size,
                       datetime(first_indexed_at, 'unixepoch', 'localtime') as added_at
                FROM file_index
                WHERE type = 'file'
                AND (name LIKE '%.cbz' OR name LIKE '%.cbr')
                AND first_indexed_at IS NOT NULL
                AND ({lib_clauses})
                ORDER BY first_indexed_at DESC
                LIMIT ?
            """,
                lib_params + [limit],
            )
        else:
            # Fallback: exclude both TARGET and WATCH download folders
            from core.config import get_target_dir, get_watch_dir
            target = get_target_dir() or "/data/downloads/processed"
            watch = get_watch_dir() or "/downloads/temp"
            c.execute(
                """
                SELECT path as file_path, name as file_name, size as file_size,
                       datetime(first_indexed_at, 'unixepoch', 'localtime') as added_at
                FROM file_index
                WHERE type = 'file'
                AND (name LIKE '%.cbz' OR name LIKE '%.cbr')
                AND first_indexed_at IS NOT NULL
                AND parent NOT LIKE ?
                AND parent NOT LIKE ?
                ORDER BY first_indexed_at DESC
                LIMIT ?
            """,
                (f"{target}%", f"{watch}%", limit),
            )

        rows = c.fetchall()
        conn.close()

        # Convert to list of dictionaries
        files = []
        for row in rows:
            files.append(
                {
                    "file_path": row["file_path"],
                    "file_name": row["file_name"],
                    "file_size": row["file_size"],
                    "added_at": row["added_at"],
                }
            )

        return files

    except Exception as e:
        app_logger.error(f"Failed to retrieve recent files: {e}")
        return []


RECENT_FILES_WINDOW_DAYS = 30


def get_recent_files_paginated(offset=0, limit=50, allowed_prefixes=None):
    """
    Paginated sibling of get_recent_files — returns (rows, total).

    Restricted to files indexed within the last RECENT_FILES_WINDOW_DAYS
    days (currently 30). Same library/downloads filter as the unpaginated
    helper. SELECTs `id` too so the API can return file_index.id for
    client drill-through.

    allowed_prefixes applies per-user folder scope, as in metadata_browse
    (None = unrestricted, [] = nothing).
    """
    if allowed_prefixes is not None and not allowed_prefixes:
        return [], 0
    try:
        import time

        conn = get_db_connection()
        if not conn:
            return [], 0

        prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
        scope_sql = f" AND {prefix_clause}" if prefix_clause else ""

        cutoff = time.time() - (RECENT_FILES_WINDOW_DAYS * 86400)
        c = conn.cursor()
        libraries = get_libraries(enabled_only=True)
        lib_paths = [lib["path"] for lib in libraries if lib.get("path")]

        if lib_paths:
            lib_clauses = " OR ".join(["path LIKE ?"] * len(lib_paths))
            lib_params = [f"{p}/%" for p in lib_paths]
            where = (
                "type = 'file' "
                "AND (name LIKE '%.cbz' OR name LIKE '%.cbr') "
                "AND first_indexed_at IS NOT NULL "
                "AND first_indexed_at >= ? "
                f"AND ({lib_clauses})"
                f"{scope_sql}"
            )
            params = [cutoff] + lib_params + prefix_params
            c.execute(f"SELECT COUNT(*) FROM file_index WHERE {where}", params)
            total = c.fetchone()[0] or 0
            c.execute(
                f"""
                SELECT id, path as file_path, name as file_name, size as file_size,
                       datetime(first_indexed_at, 'unixepoch', 'localtime') as added_at
                FROM file_index
                WHERE {where}
                ORDER BY first_indexed_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            )
        else:
            from core.config import get_target_dir, get_watch_dir
            target = get_target_dir() or "/data/downloads/processed"
            watch = get_watch_dir() or "/downloads/temp"
            where = (
                "type = 'file' "
                "AND (name LIKE '%.cbz' OR name LIKE '%.cbr') "
                "AND first_indexed_at IS NOT NULL "
                "AND first_indexed_at >= ? "
                "AND parent NOT LIKE ? AND parent NOT LIKE ?"
                f"{scope_sql}"
            )
            params = [cutoff, f"{target}%", f"{watch}%"] + prefix_params
            c.execute(f"SELECT COUNT(*) FROM file_index WHERE {where}", params)
            total = c.fetchone()[0] or 0
            c.execute(
                f"""
                SELECT id, path as file_path, name as file_name, size as file_size,
                       datetime(first_indexed_at, 'unixepoch', 'localtime') as added_at
                FROM file_index
                WHERE {where}
                ORDER BY first_indexed_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            )

        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows, total

    except Exception as e:
        app_logger.error(f"Failed to retrieve paginated recent files: {e}")
        return [], 0


#########################
#   File Index Functions #
#########################


def get_file_index_from_db():
    """
    Load the file index from the database.

    Returns:
        List of dictionaries containing file index entries, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            app_logger.error("Could not get database connection to retrieve file index")
            return []

        c = conn.cursor()
        c.execute("""
            SELECT name, path, type, size, parent
            FROM file_index
            ORDER BY type DESC, name ASC
        """)

        rows = c.fetchall()
        conn.close()

        # Convert to list of dictionaries
        index = []
        for row in rows:
            entry = {
                "name": row["name"],
                "path": row["path"],
                "type": row["type"],
                "parent": row["parent"],
            }
            if row["size"] is not None:
                entry["size"] = row["size"]
            index.append(entry)

        app_logger.info(f"Loaded {len(index)} entries from file index database")
        return index

    except Exception as e:
        app_logger.error(f"Failed to retrieve file index: {e}")
        return []


def get_directory_children(parent_path, max_retries=3):
    """
    Get all direct children of a directory from file_index.
    Used for fast directory browsing without filesystem access.

    Args:
        parent_path: The parent directory path to query
        max_retries: Number of times to retry on database lock

    Returns:
        Tuple of (directories, files) where each is a list of dictionaries
    """
    import time

    for attempt in range(max_retries):
        conn = None
        try:
            conn = get_db_connection()
            if not conn:
                app_logger.error(
                    "Could not get database connection for directory children"
                )
                return [], []

            c = conn.cursor()
            c.execute(
                """
                SELECT name, path, type, size, has_thumbnail, has_comicinfo,
                       ci_number
                FROM file_index
                WHERE parent = ?
                ORDER BY type DESC, name COLLATE NOCASE ASC
            """,
                (parent_path,),
            )

            rows = c.fetchall()
            conn.close()

            directories = []
            files = []
            for row in rows:
                entry = {"name": row["name"], "path": row["path"], "type": row["type"]}
                if row["type"] == "directory":
                    entry["has_thumbnail"] = (
                        bool(row["has_thumbnail"]) if row["has_thumbnail"] else False
                    )
                    directories.append(entry)
                else:
                    entry["size"] = row["size"] if row["size"] else 0
                    entry["has_comicinfo"] = row["has_comicinfo"]
                    # ComicInfo <Number>, raw, for the grid's issue badge.
                    # Passed through as stored (like has_comicinfo above);
                    # routes.collection._badge_issue_number decides what blank
                    # means at the API boundary, for this route and
                    # /api/browse-recursive alike.
                    entry["ci_number"] = row["ci_number"]
                    files.append(entry)

            return directories, files

        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                app_logger.warning(
                    f"Database locked, retrying ({attempt + 1}/{max_retries})..."
                )
                if conn:
                    conn.close()
                time.sleep(0.5 * (attempt + 1))  # Exponential backoff
                continue
            app_logger.error(f"Failed to get directory children for {parent_path}: {e}")
            return [], []
        except Exception as e:
            app_logger.error(f"Failed to get directory children for {parent_path}: {e}")
            if conn:
                conn.close()
            return [], []


def save_file_index_to_db(file_index):
    """
    Save the entire file index to the database (batch operation).

    Uses chunked inserts to avoid holding a write lock for too long,
    which prevents "database is locked" errors from concurrent threads.

    Args:
        file_index: List of dictionaries with keys: name, path, type, size, parent, has_thumbnail

    Returns:
        True if successful, False otherwise
    """
    import time

    current_time = time.time()

    # One row per path. A walk can yield a path twice -- nested or
    # overlapping library roots -- and a plain INSERT then raised
    # ``UNIQUE constraint failed: file_index.path`` *after* the DELETE below
    # had committed: the index was left empty and, with the old close()
    # inside the try, the connection was abandoned holding the write lock
    # (#722, the #723 shape). First occurrence wins.
    records = []
    seen = set()
    duplicates = 0
    for entry in file_index:
        try:
            path = entry["path"]
            if path in seen:
                duplicates += 1
                continue
            records.append((
                entry["name"],
                path,
                entry["type"],
                entry.get("size"),
                entry["parent"],
                entry.get("has_thumbnail", 0),
                entry.get("modified_at"),
                current_time,
            ))
            seen.add(path)
        except Exception:
            continue
    if duplicates:
        app_logger.debug(
            f"File index save: skipped {duplicates} duplicate path(s) from the walk"
        )

    try:
        with db_conn() as conn:
            if not conn:
                app_logger.error("Could not get database connection to save file index")
                return False

            c = conn.cursor()

            # Clear existing index
            c.execute("DELETE FROM file_index")
            conn.commit()

            CHUNK_SIZE = 5000
            total_saved = 0

            for i in range(0, len(records), CHUNK_SIZE):
                chunk = records[i:i + CHUNK_SIZE]
                # DO NOTHING as well as the de-dup above: a watcher event
                # can add a path between the DELETE and this chunk.
                c.executemany(
                    """INSERT INTO file_index (name, path, type, size, parent, has_thumbnail, modified_at, first_indexed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(path) DO NOTHING""",
                    chunk,
                )
                conn.commit()
                total_saved += len(chunk)

            # Full rewrite wipes tag rows; metadata scan repopulates on next pass.
            c.execute("DELETE FROM file_metadata_tags")
            conn.commit()
        invalidate_metadata_browser_cache()

        app_logger.info(f"Saved {total_saved} entries to file index database")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save file index: {e}")
        return False


def get_path_counts(path):
    """
    Get recursive folder and file counts for a path using file_index.

    Args:
        path: Directory path (e.g., '/data/Marvel')

    Returns:
        Tuple of (folder_count, file_count) or (0, 0) on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return (0, 0)

        c = conn.cursor()
        # Use path prefix to count all descendants (recursive)
        # Ensure trailing slash to avoid matching partial names (e.g., /data/Marvel vs /data/MarvelMax)
        path_prefix = path.rstrip("/") + "/"

        c.execute(
            """
            SELECT
                SUM(CASE WHEN type = 'directory' THEN 1 ELSE 0 END) as folder_count,
                SUM(CASE WHEN type = 'file' THEN 1 ELSE 0 END) as file_count
            FROM file_index
            WHERE path LIKE ? || '%'
        """,
            (path_prefix,),
        )

        row = c.fetchone()
        conn.close()

        if row:
            return (row["folder_count"] or 0, row["file_count"] or 0)
        return (0, 0)

    except Exception as e:
        app_logger.error(f"Failed to get path counts for '{path}': {e}")
        return (0, 0)


def get_path_counts_batch(paths):
    """
    Get recursive folder and file counts for multiple paths in ONE query.
    Much faster than calling get_path_counts() N times.

    Args:
        paths: List of directory paths (e.g., ['/data/Marvel', '/data/DC'])

    Returns:
        Dict mapping path -> (folder_count, file_count)
    """
    if not paths:
        return {}

    try:
        conn = get_db_connection()
        if not conn:
            return {p: (0, 0) for p in paths}

        c = conn.cursor()
        results = {}

        # Process in batches of 100 to avoid SQLite parameter limits
        BATCH_SIZE = 100
        for i in range(0, len(paths), BATCH_SIZE):
            batch = paths[i : i + BATCH_SIZE]
            path_prefixes = [p.rstrip("/") + "/" for p in batch]

            # Build UNION ALL query for batch - one query instead of N
            query_parts = []
            params = []
            for path, prefix in zip(batch, path_prefixes):
                query_parts.append("""
                    SELECT ? as path,
                        SUM(CASE WHEN type = 'directory' THEN 1 ELSE 0 END) as folder_count,
                        SUM(CASE WHEN type = 'file' THEN 1 ELSE 0 END) as file_count
                    FROM file_index WHERE path LIKE ? || '%'
                """)
                params.extend([path, prefix])

            c.execute(" UNION ALL ".join(query_parts), params)
            for row in c.fetchall():
                results[row["path"]] = (
                    row["folder_count"] or 0,
                    row["file_count"] or 0,
                )

        conn.close()

        # Fill missing paths with (0, 0)
        for p in paths:
            if p not in results:
                results[p] = (0, 0)

        return results

    except Exception as e:
        app_logger.error(f"Failed to get batch path counts: {e}")
        return {p: (0, 0) for p in paths}


def update_file_index_entry(path, name=None, new_path=None, parent=None, size=None, modified_at=None):
    """
    Update a single file index entry incrementally.

    Args:
        path: Current path of the entry (used to find the record)
        name: New name (optional)
        new_path: New path (optional, for move/rename operations)
        parent: New parent path (optional)
        size: New size (optional)
        modified_at: New modification timestamp (optional)
    """
    # Build UPDATE query dynamically based on provided fields
    ALLOWED_COLUMNS = {"name", "path", "parent", "size", "modified_at"}
    updates = []
    params = []

    if name is not None:
        updates.append("name")
        params.append(name)

    if new_path is not None:
        updates.append("path")
        params.append(new_path)

    if parent is not None:
        updates.append("parent")
        params.append(parent)

    if size is not None:
        updates.append("size")
        params.append(size)

    if modified_at is not None:
        updates.append("modified_at")
        params.append(modified_at)

    if not updates:
        return True  # Nothing to update

    if not all(col in ALLOWED_COLUMNS for col in updates):
        app_logger.error("Invalid column in file index update")
        return False

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    set_clause += ", last_updated = CURRENT_TIMESTAMP"
    params.append(path)  # WHERE clause parameter

    # db_conn(), never get_db_connection() with close() inside the try. An
    # exception here used to abandon the connection with its implicit write
    # transaction still open, and the abandoned connection outlives this frame
    # in a reference cycle -- holding the WAL write lock until the cyclic GC
    # happens to run. Every other writer then burned its 30s busy_timeout and
    # failed with "database is locked" (#723: 93 failures in 12 minutes).
    try:
        with db_conn() as conn:
            if not conn:
                return False

            c = conn.cursor()

            # A rename onto a path that is already indexed: the file has
            # already been renamed on disk, so the row at the destination
            # describes a file that is no longer there. Drop it -- only when a
            # source row exists to take its place -- or UNIQUE(path) aborts the
            # rename and the index keeps the stale row. Same rule as
            # move_indexed_path.
            if new_path is not None and new_path != path:
                c.execute(
                    "DELETE FROM file_index WHERE path = ? AND EXISTS "
                    "(SELECT 1 FROM file_index WHERE path = ?)",
                    (new_path, path),
                )

            c.execute("UPDATE file_index SET " + set_clause + " WHERE path = ?", params)
            # Capture immediately: this is the result being reported, and every
            # follow-up statement below overwrites cursor.rowcount.
            rows_affected = c.rowcount

            # Follow the rename everywhere else the old path is stored as a bare
            # string -- tags, per-user reading data, reading-list mappings. This is
            # the choke point for renames from routes/files.py, routes/metadata.py,
            # cbz_ops/smart_rename.py and bulk metadata. Directory moves and
            # CBR->CBZ conversion bypass it and call move_path_references()
            # themselves.
            #
            # Our own connection is passed in on purpose: opening a second one here
            # would block on the WAL writer lock this transaction is already
            # holding, for the full busy_timeout, and then fail -- on every rename.
            if new_path is not None and new_path != path:
                move_path_references(path, new_path, conn=conn)

            conn.commit()
        invalidate_metadata_browser_cache()

        if rows_affected > 0:
            app_logger.debug(f"Updated file index entry: {path}")
            return True
        else:
            app_logger.warning(f"File index entry not found for update: {path}")
            return False

    except Exception as e:
        app_logger.error(f"Failed to update file index entry {path}: {e}")
        return False


def set_directory_has_thumbnail(path, has_thumbnail=True):
    """Flip the cached ``has_thumbnail`` flag for an indexed directory.

    ``/api/browse`` reads this flag rather than stat-ing the filesystem, so a
    folder.png created after the last index pass stays invisible until the flag
    is updated. Every folder-thumbnail write calls this so the art shows up on
    the next page load instead of the next full scan.

    Returns True when a row was updated (False when the directory is not
    indexed yet — harmless, the next scan will pick it up).
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False

            c = conn.cursor()
            c.execute(
                "UPDATE file_index SET has_thumbnail = ?, "
                "last_updated = CURRENT_TIMESTAMP "
                "WHERE path = ? AND type = 'directory'",
                (1 if has_thumbnail else 0, path),
            )
            rows_affected = c.rowcount
            conn.commit()
        return rows_affected > 0

    except Exception as e:
        app_logger.error(f"Failed to set has_thumbnail for {path}: {e}")
        return False


def add_file_index_entry(
    name, path, entry_type, size=None, parent=None, has_thumbnail=0, modified_at=None
):
    """
    Add a new entry to the file index.

    Args:
        name: File or directory name
        path: Full path
        entry_type: 'file' or 'directory'
        size: File size in bytes (optional, None for directories)
        parent: Parent directory path (optional)
        has_thumbnail: 1 if directory has folder.png/jpg, 0 otherwise (optional)
        modified_at: Modification timestamp (optional)

    Returns:
        True if successful, False otherwise
    """
    import time

    # The index is the library. A path under WATCH or TARGET is a download in
    # transit: indexing it puts it in front of the health scan, the duplicate
    # search and Missing XML, and rows outside every library root are never
    # pruned by a sync. This is the one choke point for single-row adds (the
    # CBR->CBZ conversion, combine/split, the file watcher, a moved-in folder).
    try:
        from helpers.library import is_staging_path

        if is_staging_path(path, is_dir=(entry_type == "directory")):
            return False
    except Exception as e:
        app_logger.debug(f"Staging check failed for {path}: {e}")

    try:
        with db_conn() as conn:
            if not conn:
                return False

            c = conn.cursor()

            # Use ON CONFLICT to preserve first_indexed_at for existing entries
            c.execute(
                """
                INSERT INTO file_index (name, path, type, size, parent, has_thumbnail, modified_at, first_indexed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    name = excluded.name,
                    type = excluded.type,
                    size = excluded.size,
                    parent = excluded.parent,
                    has_thumbnail = excluded.has_thumbnail,
                    modified_at = excluded.modified_at
            """,
                (
                    name,
                    path,
                    entry_type,
                    size,
                    parent,
                    has_thumbnail,
                    modified_at,
                    time.time(),
                ),
            )

            conn.commit()
        invalidate_metadata_browser_cache()

        app_logger.debug(f"Added file index entry: {path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to add file index entry {path}: {e}")
        return False


def delete_file_index_entry(path):
    """
    Delete an entry from the file index.

    Args:
        path: Full path of the entry to delete

    Returns:
        True if successful, False otherwise
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False

            c = conn.cursor()

            # Delete the entry
            c.execute("DELETE FROM file_index WHERE path = ?", (path,))

            # Also delete any children (for directories)
            c.execute(
                "DELETE FROM file_index WHERE parent = ? OR path LIKE ?",
                (path, f"{path}/%"),
            )

            # Drop normalised tag rows for this path + its descendants.
            c.execute("DELETE FROM file_metadata_tags WHERE file_path = ?", (path,))
            c.execute(
                "DELETE FROM file_metadata_tags WHERE file_path LIKE ?",
                (f"{path}/%",),
            )

            conn.commit()
            rows_affected = c.rowcount
        invalidate_metadata_browser_cache()

        if rows_affected > 0:
            app_logger.debug(f"Deleted {rows_affected} file index entries for: {path}")
            return True
        else:
            app_logger.warning(f"File index entry not found for deletion: {path}")
            return False

    except Exception as e:
        app_logger.error(f"Failed to delete file index entry {path}: {e}")
        return False


def move_indexed_path(old_path, new_path, is_dir):
    """Follow a move within the libraries: the index rows and every path reference.

    The one body behind ``app.update_index_on_move``'s within-library branch and
    the file watcher's ``on_moved``. The watcher used to only add the
    destination, so a series moved outside CLU was indexed at both paths, and
    every issue showed up as a Library Health duplicate of itself (#693).

    The source rows are the ones kept, because they carry the scanned
    metadata. Any row already at the destination is dropped first: the
    ``UNIQUE(path)`` conflict would otherwise abort the whole rewrite and leave
    the source behind.

    Returns:
        Number of index rows moved. Never raises.
    """
    if not old_path or not new_path or old_path == new_path:
        return 0
    try:
        with db_conn() as conn:
            if not conn:
                return 0
            c = conn.cursor()
            old_like, new_like = _like_prefix(old_path), _like_prefix(new_path)
            name = os.path.basename(new_path)
            parent = os.path.dirname(new_path)

            if is_dir:
                # Destination rows that a source row is about to land on.
                c.execute(
                    "DELETE FROM file_index WHERE (path = ? OR path LIKE ? ESCAPE '\\') "
                    "AND (? || SUBSTR(path, ?)) IN (SELECT path FROM file_index "
                    "WHERE path = ? OR path LIKE ? ESCAPE '\\')",
                    (new_path, new_like, old_path, len(new_path) + 1, old_path, old_like),
                )
            else:
                c.execute(
                    "DELETE FROM file_index WHERE path = ? AND EXISTS "
                    "(SELECT 1 FROM file_index WHERE path = ?)",
                    (new_path, old_path),
                )

            c.execute(
                "UPDATE file_index SET path = ?, name = ?, parent = ?, "
                "last_updated = CURRENT_TIMESTAMP WHERE path = ?",
                (new_path, name, parent, old_path),
            )
            moved = c.rowcount
            if is_dir:
                c.execute(
                    "UPDATE file_index SET path = ? || SUBSTR(path, ?), "
                    "parent = ? || SUBSTR(parent, ?) "
                    "WHERE path LIKE ? ESCAPE '\\'",
                    (new_path, len(old_path) + 1, new_path, len(old_path) + 1, old_like),
                )
                moved += c.rowcount
            # Own connection passed in: a second one would wait on this
            # transaction's writer lock for the whole busy_timeout.
            move_path_references(old_path, new_path, is_dir=is_dir, conn=conn)
            conn.commit()
        invalidate_metadata_browser_cache()
        return moved
    except Exception as e:
        app_logger.error(f"Failed to move index entries {old_path} -> {new_path}: {e}")
        return 0


def _like_prefix(path):
    """``LIKE`` pattern for everything under *path*, for use with ``ESCAPE '\\'``.

    Unescaped, ``_`` and ``%`` in a folder name are wildcards, so the subtree of
    ``/data/X_Men`` would also take in ``/data/X-Men``.
    """
    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}/%"


def prune_vanished_index_dirs():
    """Drop indexed folders that are provably gone, with everything under them.

    The file watcher misses events on Docker/Unraid volumes, and the full
    index rebuild is an opt-in schedule, so a folder deleted outside CLU
    used to stay in ``file_index`` for good. Its comics kept showing up on
    Missing XML and as Library Health duplicates of the copies they were
    moved to (#693).

    This costs one ``stat`` per indexed folder, not one per comic. A folder
    only counts as gone when its library root is mounted (non-empty), per
    ``helpers.library.is_path_provably_gone``, so a NAS that is asleep looks
    like "could not tell", not "everything was deleted". Removal is a
    detected deletion, the same as the watcher's, so reading-list matches
    under the folder become gaps again.

    Returns:
        ``{"dirs": N, "rows": N}``. Never raises.
    """
    from helpers.library import get_library_roots, is_root_mounted

    out = {"dirs": 0, "rows": 0}
    try:
        roots = [
            os.path.normpath(r) for r in get_library_roots() if is_root_mounted(r)
        ]
        if not roots:
            return out

        with db_conn() as conn:
            if not conn:
                return out
            candidates = [
                row[0]
                for row in conn.execute(
                    "SELECT path FROM file_index WHERE type = 'directory' "
                    "UNION SELECT DISTINCT parent FROM file_index "
                    "WHERE type = 'file' AND parent IS NOT NULL"
                ).fetchall()
                if row[0]
            ]

            def under_mounted_root(p):
                n = os.path.normpath(p)
                return any(n != r and n.startswith(r + os.sep) for r in roots)

            # Shortest first, so a vanished folder's subfolders are skipped
            # rather than stat'ed and deleted one by one.
            vanished = []
            for d in sorted(set(candidates), key=len):
                if any(d.startswith(v + "/") for v in vanished):
                    continue
                if not under_mounted_root(d) or os.path.exists(d):
                    continue
                vanished.append(d)

            if not vanished:
                return out

            c = conn.cursor()
            for d in vanished:
                prefix = _like_prefix(d)
                c.execute(
                    "DELETE FROM file_index WHERE path = ? "
                    "OR path LIKE ? ESCAPE '\\'",
                    (d, prefix),
                )
                out["rows"] += c.rowcount
                c.execute(
                    "DELETE FROM file_metadata_tags WHERE file_path = ? "
                    "OR file_path LIKE ? ESCAPE '\\'",
                    (d, prefix),
                )
                clear_path_references(d, conn=conn)
            conn.commit()
            out["dirs"] = len(vanished)

        invalidate_metadata_browser_cache()
        app_logger.info(
            f"Pruned {out['dirs']} vanished folder(s) from the file index "
            f"({out['rows']} rows)"
        )
        for d in vanished:
            app_logger.debug(f"Pruned vanished folder from index: {d}")
    except Exception as e:
        app_logger.error(f"Failed to prune vanished folders from the file index: {e}")
    return out


def delete_file_index_entries(paths, dir_paths=None):
    """
    Batch-delete multiple entries from the file index in a single transaction.

    Args:
        paths: List of full paths to delete
        dir_paths: Optional subset of paths that are directories (need children cleanup)

    Returns:
        Number of rows deleted
    """
    if not paths:
        return 0
    try:
        conn = get_db_connection()
        if not conn:
            return 0

        c = conn.cursor()
        total_deleted = 0

        # Delete exact path entries
        c.executemany("DELETE FROM file_index WHERE path = ?", [(p,) for p in paths])
        total_deleted += c.rowcount
        c.executemany(
            "DELETE FROM file_metadata_tags WHERE file_path = ?",
            [(p,) for p in paths],
        )

        # Delete children only for directory paths
        if dir_paths:
            for dp in dir_paths:
                c.execute(
                    "DELETE FROM file_index WHERE parent = ? OR path LIKE ?",
                    (dp, f"{dp}/%"),
                )
                total_deleted += c.rowcount
                c.execute(
                    "DELETE FROM file_metadata_tags WHERE file_path LIKE ?",
                    (f"{dp}/%",),
                )

        conn.commit()
        conn.close()
        invalidate_metadata_browser_cache()

        if total_deleted > 0:
            app_logger.debug(
                f"Batch-deleted {total_deleted} file index entries for {len(paths)} paths"
            )
        return total_deleted

    except Exception as e:
        app_logger.error(f"Failed to batch-delete file index entries: {e}")
        return 0


def clear_file_index_from_db():
    """
    Clear all entries from the file index database.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM file_index")
        c.execute("DELETE FROM file_metadata_tags")

        conn.commit()
        rows_affected = c.rowcount
        conn.close()
        invalidate_metadata_browser_cache()

        app_logger.info(f"Cleared {rows_affected} entries from file index database")
        return True

    except Exception as e:
        app_logger.error(f"Failed to clear file index database: {e}")
        return False


def sync_file_index_incremental(filesystem_entries, walked_roots=None):
    """
    Incrementally sync file_index with filesystem.

    - Adds new entries (files in filesystem but not in DB)
    - Removes orphaned entries (files in DB but not in filesystem)
    - Preserves existing entries (keeps metadata intact)

    Args:
        filesystem_entries: List of dicts with {path, name, type, size, parent, has_thumbnail, modified_at}
        walked_roots: The library roots the scan actually walked. When given,
            only rows under them can be removed. A root the scan skipped
            (unmounted, asleep) contributed no entries, and without this every
            one of its rows read as deleted, metadata included.

    Returns:
        Dict with counts: {'added': N, 'removed': N, 'unchanged': N, 'new_paths': [...]}
    """
    try:
        with db_conn() as conn:
            if not conn:
                return {"added": 0, "removed": 0, "unchanged": 0, "new_paths": []}

            c = conn.cursor()

            # Get all current paths in DB
            c.execute("SELECT path FROM file_index")
            db_paths = set(row[0] for row in c.fetchall())

            # Get all paths from filesystem scan
            fs_paths = set(entry["path"] for entry in filesystem_entries)

            # Find differences
            new_paths = fs_paths - db_paths  # In filesystem, not in DB -> ADD
            removed_paths = db_paths - fs_paths  # In DB, not in filesystem -> REMOVE
            existing_paths = fs_paths & db_paths  # In both -> KEEP (preserve metadata)

            if walked_roots is not None:
                # Trailing "/" so /data/Batman never claims /data/Batman Beyond.
                prefixes = tuple(r.rstrip("/") + "/" for r in walked_roots)
                removed_paths = {p for p in removed_paths if p.startswith(prefixes)}

            # Remove orphaned entries
            if removed_paths:
                for path in removed_paths:
                    c.execute("DELETE FROM file_index WHERE path = ?", (path,))
                    c.execute(
                        "DELETE FROM file_metadata_tags WHERE file_path = ?",
                        (path,),
                    )
                app_logger.info(
                    f"Removed {len(removed_paths)} orphaned entries from file_index"
                )

            # Add new entries
            import time

            current_time = time.time()
            new_entries = [e for e in filesystem_entries if e["path"] in new_paths]
            for entry in new_entries:
                # Use ON CONFLICT to preserve first_indexed_at for existing entries
                c.execute(
                    """
                    INSERT INTO file_index (name, path, type, size, parent, has_thumbnail, modified_at, first_indexed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        name = excluded.name,
                        type = excluded.type,
                        size = excluded.size,
                        parent = excluded.parent,
                        has_thumbnail = excluded.has_thumbnail,
                        modified_at = excluded.modified_at
                """,
                    (
                        entry["name"],
                        entry["path"],
                        entry["type"],
                        entry.get("size"),
                        entry.get("parent"),
                        entry.get("has_thumbnail", 0),
                        entry.get("modified_at"),
                        current_time,
                    ),
                )

            conn.commit()

        if new_paths or removed_paths:
            invalidate_metadata_browser_cache()

        if new_paths:
            app_logger.info(f"Added {len(new_paths)} new entries to file_index")

        return {
            "added": len(new_paths),
            "removed": len(removed_paths),
            "unchanged": len(existing_paths),
            "new_paths": list(new_paths),
        }

    except Exception as e:
        app_logger.error(f"Failed to sync file index incrementally: {e}")
        return {"added": 0, "removed": 0, "unchanged": 0, "new_paths": []}


def search_file_index(query, limit=100):
    """
    Search the file index for entries matching the query.

    Args:
        query: Search query string
        limit: Maximum number of results to return

    Returns:
        List of matching entries
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()

        # Search with LIKE for partial matching (case-insensitive). The WHERE
        # clause filters by substring; the ORDER BY ranks matches by relevance
        # so that names beginning with the query (and shorter/tighter matches)
        # rank above ones where the query appears mid-string. Ranking is
        # computed only over the already-filtered, limited rows so cost is
        # negligible.
        c.execute(
            """
            SELECT name, path, type, size, parent
            FROM file_index
            WHERE LOWER(name) LIKE LOWER(?)
            ORDER BY
                type DESC,
                CASE WHEN LOWER(name) LIKE LOWER(? || '%') THEN 0 ELSE 1 END,
                INSTR(LOWER(name), LOWER(?)),
                LENGTH(name),
                name ASC
            LIMIT ?
        """,
            (f"%{query}%", query, query, limit),
        )

        rows = c.fetchall()
        conn.close()

        # Convert to list of dictionaries
        results = []
        for row in rows:
            entry = {
                "name": row["name"],
                "path": row["path"],
                "type": row["type"],
                "parent": row["parent"],
            }
            if row["size"] is not None:
                entry["size"] = row["size"]
            results.append(entry)

        return results

    except Exception as e:
        app_logger.error(f"Failed to search file index: {e}")
        return []


def search_file_index_all_words(query, limit=100):
    """Entries whose name contains every word of ``query``, in any order.

    The fallback for a query built from a rename pattern the file does not
    follow exactly: "Armageddon X-Men CGD 2026 001" is not a substring of
    "Armageddon X-Men CGD 2026 - 001 (July, 2026).cbz", but every word is in
    it. Punctuation-only words ("-") are dropped; with no words left the
    result is empty rather than the whole index.
    """
    words = [w for w in (query or "").split() if any(c.isalnum() for c in w)]
    if not words:
        return []
    words = words[:10]
    try:
        with db_conn() as conn:
            if not conn:
                return []
            where = " AND ".join("LOWER(name) LIKE LOWER(?)" for _ in words)
            rows = conn.execute(
                f"""
                SELECT name, path, type, size, parent
                FROM file_index
                WHERE {where}
                ORDER BY type DESC, LENGTH(name), name ASC
                LIMIT ?
                """,
                [f"%{w}%" for w in words] + [limit],
            ).fetchall()
        results = []
        for row in rows:
            entry = {
                "name": row["name"],
                "path": row["path"],
                "type": row["type"],
                "parent": row["parent"],
            }
            if row["size"] is not None:
                entry["size"] = row["size"]
            results.append(entry)
        return results
    except Exception as e:
        app_logger.error(f"Failed to search file index by words: {e}")
        return []


def find_file_index_paths_by_name(filename, limit=5):
    """
    Find indexed files whose name matches `filename` exactly.

    Unlike search_file_index(), this does no substring matching: the caller
    wants the file literally called `filename`, not one containing it.

    Returns every match up to `limit` rather than just the first, so callers
    can detect an ambiguous filename (the same name in two libraries) instead
    of silently acting on an arbitrary row.

    Args:
        filename: Full filename including extension, e.g. 'Spider-Man 001.cbz'
        limit: Maximum number of matches to return

    Returns:
        List of paths, ordered deterministically. Empty list on no match.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()

        # Exact first: idx_file_index_name has no COLLATE NOCASE, so only this
        # query can use it as an index seek. The case-insensitive retry scans,
        # and is reached only for genuinely re-cased filenames -- /data is
        # case-insensitive, so those must still match.
        c.execute(
            """
            SELECT path FROM file_index
            WHERE name = ? AND type = 'file'
            ORDER BY path
            LIMIT ?
        """,
            (filename, limit),
        )
        rows = c.fetchall()

        if not rows:
            c.execute(
                """
                SELECT path FROM file_index
                WHERE name = ? COLLATE NOCASE AND type = 'file'
                ORDER BY path
                LIMIT ?
            """,
                (filename, limit),
            )
            rows = c.fetchall()

        conn.close()
        return [row["path"] for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to look up file index by name: {e}")
        return []


def issue_identity_key(number):
    """An issue number in comparable form: lowercase, trimmed, leading zeros
    off the integer part. "001" -> "1", "050.LR" -> "50.lr", "0" -> "0".

    Equality on this is the rule for "same issue". SQLite's CAST is not: it
    reads the numeric prefix, so CAST('50.LR' AS REAL) = 50 and a variant
    issue matched the regular one.

    Not interchangeable with ``helpers.collection.issue_match_key``: both were
    called ``normalize_issue_number`` once and they disagree on purpose (this
    one lowercases, drops a leading "#" and a trailing ".", and maps empty to
    ""; that one folds unicode dashes, keeps case and maps empty to "0").
    ``tests/unit/test_issue_number_keys.py`` tabulates the differences.
    """
    text = str(number or "").strip().lower().lstrip("#").strip()
    # The sign is part of the number: "#-1" is its own issue, never #1.
    m = re.match(r"^(-?)0*(\d+)(.*)$", text)
    if m:
        text = m.group(1) + m.group(2) + m.group(3)
    return text.rstrip(".")


def _series_like_pattern(series):
    """A LIKE pattern matching ``series`` whatever its punctuation and spacing.

    Every run of non-word characters becomes a wildcard, so "Amazing
    Spider-Man: Sins Rising" finds "Amazing Spider-Man: Sins Rising" as well
    as "Amazing Spider Man - Sins Rising". Normalising the column in SQL
    instead cannot work: SQLite has no way to collapse the double space that
    ": " leaves behind, so a single-spaced needle never matched a name with a
    colon in it.

    The pattern is NOT lowercased here: the query folds both sides with
    SQLite's ``LOWER()``, which only folds ASCII. Lowercasing one side in
    Python (Unicode-aware) would leave "Élektra" in the column against
    "élektra" in the needle, and LIKE is case-sensitive outside ASCII.
    """
    words = re.findall(r"\w+", series or "")
    return "%" + "%".join(words) + "%" if words else None


def search_by_comic_metadata(series, number, volume=None, year=None, publisher=None, limit=20):
    """
    Search file_index using ComicInfo.xml metadata columns.

    The SQL is a coarse filter -- series words in order, numeric-ish issue
    match -- and the issue number is then checked exactly in Python with
    :func:`issue_identity_key`. Series identity is left to the caller,
    which already applies ``series_names_compatible``.

    ``limit`` is applied AFTER the exact check, never in SQL: the series
    filter is word-wildcarded, so "X-Men" #1 also returns every "Uncanny
    X-Men" and "All-New X-Men" #1, and a SQL LIMIT could fill up with those
    before "X-Men 001" sorted in. Rows come back closest name first.
    Returns list of dicts with name, path, type, parent, size, and ci_* fields.
    """
    pattern = _series_like_pattern(series)
    wanted = issue_identity_key(number)
    if not pattern or not wanted:
        return []
    try:
        with db_conn() as conn:
            if not conn:
                return []
            rows = conn.execute(
                """
                SELECT name, path, type, size, parent,
                       ci_series, ci_number, ci_volume, ci_year, ci_publisher
                FROM file_index
                WHERE has_comicinfo = 1
                  AND type = 'file'
                  AND LOWER(ci_series) LIKE LOWER(?)
                  AND (
                      -- CAST of a blank or non-numeric value is 0, so the
                      -- numeric arm needs a number (or a signed one) to read.
                      (CAST(ci_number AS REAL) = CAST(? AS REAL)
                       AND (TRIM(ci_number) GLOB '[0-9]*'
                            OR TRIM(ci_number) GLOB '-[0-9]*'))
                      OR LOWER(TRIM(ci_number)) = LOWER(TRIM(?))
                  )
                ORDER BY LOWER(ci_series) = LOWER(?) DESC,
                         LENGTH(ci_series) ASC,
                         name ASC
                """,
                (pattern, number, number, (series or "").strip()),
            ).fetchall()

        results = []
        for row in rows:
            if issue_identity_key(row["ci_number"]) != wanted:
                continue
            results.append({
                "name": row["name"],
                "path": row["path"],
                "type": row["type"],
                "parent": row["parent"],
                "size": row["size"],
                "ci_series": row["ci_series"],
                "ci_number": row["ci_number"],
                "ci_volume": row["ci_volume"],
                "ci_year": row["ci_year"],
                "ci_publisher": row["ci_publisher"],
            })
            if len(results) >= limit:
                break
        return results

    except Exception as e:
        app_logger.error(f"Failed to search file index by metadata: {e}")
        return []


# ============================================
# File Index Metadata Scanning Functions
# ============================================


def update_file_metadata(file_id, metadata_dict, scanned_at, has_comicinfo=None):
    """
    Update ComicInfo.xml metadata columns for a file_index entry.

    Args:
        file_id: ID of the file_index entry
        metadata_dict: Dict with keys like 'ci_title', 'ci_writer', etc.
        scanned_at: Unix timestamp of when scan completed
        has_comicinfo: 1 if ComicInfo.xml present, 0 if not, None to skip

    Returns:
        True if successful, False otherwise
    """
    # db_conn(), not close() inside the try: an exception after the first
    # write would abandon the connection with its implicit transaction open,
    # holding the WAL write lock until the cyclic GC runs (#723).
    try:
        with db_conn() as conn:
            if not conn:
                return False

            # Strip "[3258]"-style provider IDs from credit columns before they
            # reach either file_index or file_metadata_tags.
            metadata_dict = _normalize_ci_metadata(metadata_dict)

            c = conn.cursor()
            c.execute(
                """
                UPDATE file_index
                SET ci_title = ?, ci_series = ?, ci_number = ?, ci_count = ?,
                    ci_volume = ?, ci_year = ?, ci_writer = ?, ci_penciller = ?,
                    ci_inker = ?, ci_colorist = ?, ci_letterer = ?, ci_coverartist = ?,
                    ci_publisher = ?, ci_genre = ?, ci_characters = ?,
                    ci_metronid = ?, ci_provider = ?, ci_cvid = ?, ci_summary = ?,
                    metadata_scanned_at = ?, has_comicinfo = ?
                WHERE id = ?
            """,
                (
                    metadata_dict.get("ci_title", ""),
                    metadata_dict.get("ci_series", ""),
                    metadata_dict.get("ci_number", ""),
                    metadata_dict.get("ci_count", ""),
                    metadata_dict.get("ci_volume", ""),
                    metadata_dict.get("ci_year", ""),
                    metadata_dict.get("ci_writer", ""),
                    metadata_dict.get("ci_penciller", ""),
                    metadata_dict.get("ci_inker", ""),
                    metadata_dict.get("ci_colorist", ""),
                    metadata_dict.get("ci_letterer", ""),
                    metadata_dict.get("ci_coverartist", ""),
                    metadata_dict.get("ci_publisher", ""),
                    metadata_dict.get("ci_genre", ""),
                    metadata_dict.get("ci_characters", ""),
                    # This path has just read the XML, so it is the authority: 0
                    # records "read it, no MetronId there" and keeps the file out of
                    # the backfill queue.
                    _as_metron_id(metadata_dict.get("ci_metronid")) or 0,
                    # '' = read, no recognisable provider (see the migration).
                    metadata_dict.get("ci_provider") or "",
                    _as_metron_id(metadata_dict.get("ci_cvid")) or 0,
                    # '' = read, no <Summary>; keeps the file out of the backfill.
                    str(metadata_dict.get("ci_summary") or ""),
                    scanned_at,
                    has_comicinfo if has_comicinfo is not None else 0,
                    file_id,
                ),
            )

            # Refresh the normalised tag rows for the metadata browser.
            c.execute("SELECT path FROM file_index WHERE id = ?", (file_id,))
            row = c.fetchone()
            if row and row[0]:
                _sync_tags_for_file(conn, row[0], metadata_dict)

            conn.commit()
        invalidate_metadata_browser_cache()
        return True

    except Exception as e:
        app_logger.error(f"Failed to update file metadata for id {file_id}: {e}")
        return False


def update_metadata_scanned_at(file_id, scanned_at, clear_has_comicinfo=False):
    """
    Mark a file as scanned without updating metadata fields.

    Args:
        file_id: ID of the file_index entry
        scanned_at: Unix timestamp (or None)
        clear_has_comicinfo: If True, also set has_comicinfo=0. Pass True only
            when the absence of ComicInfo.xml is definitive (file missing,
            corrupt ZIP). Leave False for transient errors so a previously
            correct has_comicinfo=1 isn't flipped to 0 by a one-off failure.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        if clear_has_comicinfo:
            c.execute(
                "UPDATE file_index SET metadata_scanned_at = ?, has_comicinfo = 0 WHERE id = ?",
                (scanned_at, file_id),
            )
        else:
            c.execute(
                "UPDATE file_index SET metadata_scanned_at = ? WHERE id = ?",
                (scanned_at, file_id),
            )

        conn.commit()
        conn.close()
        return True

    except Exception as e:
        app_logger.error(f"Failed to update metadata_scanned_at for id {file_id}: {e}")
        return False


def get_files_missing_comicinfo(path=None):
    """
    Get all comic files where has_comicinfo = 0 (confirmed no ComicInfo.xml).

    Args:
        path: Optional path prefix to filter results (e.g. '/data/Comics')

    Returns:
        List of dicts with name, path, size, has_comicinfo, has_thumbnail
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        if path:
            c.execute(
                """
                SELECT name, path, size, has_comicinfo, has_thumbnail
                FROM file_index
                WHERE has_comicinfo = 0
                  AND type = 'file'
                  AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
                  AND path LIKE ?
                ORDER BY name COLLATE NOCASE ASC
            """,
                (path + "%",),
            )
        else:
            c.execute("""
                SELECT name, path, size, has_comicinfo, has_thumbnail
                FROM file_index
                WHERE has_comicinfo = 0
                  AND type = 'file'
                  AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
                ORDER BY name COLLATE NOCASE ASC
            """)

        rows = c.fetchall()
        conn.close()

        return [
            {
                "name": row["name"],
                "path": row["path"],
                "size": row["size"],
                "has_comicinfo": row["has_comicinfo"],
                "has_thumbnail": bool(row["has_thumbnail"])
                if row["has_thumbnail"]
                else False,
            }
            for row in rows
        ]

    except Exception as e:
        app_logger.error(f"Failed to get files missing comicinfo: {e}")
        return []


def count_files_recursive(path_prefix, allowed_prefixes=None):
    """How many files lie under path_prefix, with no search or letter: the
    "of N" in All Books' "Showing 3 of 1,204 files". Asked of the server each
    time rather than remembered by the page, so indexing since the page loaded
    is reflected. Same path and folder-scope rules as
    get_files_recursive_paged."""
    like_path = path_prefix.rstrip("/\\") + os.sep + "%"
    clauses = ["type = 'file'", "path LIKE ?"]
    params = [like_path]
    prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
    if prefix_clause is not None:
        clauses.append(prefix_clause)
        params.extend(prefix_params)
    try:
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM file_index WHERE " + " AND ".join(clauses), params)
            return c.fetchone()[0]
    except Exception as e:
        app_logger.error(f"Error counting files under {path_prefix}: {e}")
        return None


def get_files_recursive_paged(
    path_prefix,
    offset=0,
    limit=21,
    letter=None,
    search=None,
    max_retries=3,
    allowed_prefixes=None,
):
    """
    Return a paged slice of file rows under path_prefix from file_index, plus
    the total count and the set of distinct first-letter buckets present
    under that path/search context.

    Used by /api/browse-recursive to serve the "All Books" view with
    server-side pagination, search, and letter filtering — replacing the old
    full-tree os.walk that timed out behind Cloudflare on large libraries.

    Args:
        path_prefix: Directory path. Matches files whose path starts with
            ``path_prefix + os.sep`` so '/data/Marvel' won't accidentally
            match '/data/MarvelOther'.
        offset: Pagination offset (clamped to >= 0).
        limit: Page size (clamped to 1-500).
        letter: Optional first-letter filter — 'A'-'Z' or '#' (non-alpha bucket).
        search: Optional case-insensitive substring against name and ci_series.
            LIKE wildcards in the input are escaped.
        max_retries: Retries on SQLite "database is locked" errors.

    Returns:
        Tuple ``(rows, total, letters)``:
            * ``rows`` — list of dicts for the current page, each containing
              name, path, size, modified_at, has_thumbnail, has_comicinfo,
              ci_series, ci_number, ci_year.
            * ``total`` — count of rows matching path/letter/search.
            * ``letters`` — sorted list of first-letter buckets present under
              path/search (NOT filtered by letter, so the filter bar shows
              all available buckets). Non-alpha letters collapse to '#'.
    """
    offset = max(0, int(offset or 0))
    limit = max(1, min(500, int(limit or 21)))

    normalized = path_prefix.rstrip("/\\")
    like_path = normalized + os.sep + "%"

    # Base WHERE shared by all three queries
    base_clauses = ["type = 'file'", "path LIKE ?"]
    base_params = [like_path]

    # Search filter — escape LIKE wildcards in user input
    if search and search.strip():
        s = search.strip().lower()
        s = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        s_pattern = f"%{s}%"
        base_clauses.append(
            "(LOWER(name) LIKE ? ESCAPE '\\' "
            "OR LOWER(IFNULL(ci_series, '')) LIKE ? ESCAPE '\\')"
        )
        base_params.extend([s_pattern, s_pattern])

    # Per-user folder scope (None = unrestricted, [] = nothing). Folded into the
    # base WHERE so the page, count, and letters queries stay consistent.
    prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
    if prefix_clause is not None:
        base_clauses.append(prefix_clause)
        base_params.extend(prefix_params)

    # Letters query uses base WHERE (no letter filter) so the filter bar
    # always shows all available buckets.
    letters_where_sql = " AND ".join(base_clauses)
    letters_params = list(base_params)

    # Page + count queries add the letter filter (if any)
    paged_clauses = list(base_clauses)
    paged_params = list(base_params)
    if letter:
        if letter == "#":
            paged_clauses.append(
                "SUBSTR(COALESCE(NULLIF(TRIM(ci_series), ''), name), 1, 1) "
                "GLOB '[^A-Za-z]'"
            )
        elif len(letter) == 1 and letter.isalpha():
            paged_clauses.append(
                "UPPER(SUBSTR(COALESCE(NULLIF(TRIM(ci_series), ''), name), 1, 1)) = ?"
            )
            paged_params.append(letter.upper())
    paged_where_sql = " AND ".join(paged_clauses)

    # Series first (the letter bar is keyed on it), then the parent folder,
    # then the issue number. Two volumes of one series share ci_series and
    # overlap in cover years, so sorting on ci_year before the folder
    # interleaved them (v1998 #49 landing between v2002 #7 and #8). The
    # folder is path minus its basename; year only breaks ties within it.
    order_sql = (
        "ORDER BY "
        "COALESCE(NULLIF(LOWER(TRIM(ci_series)), ''), LOWER(name)) ASC, "
        "LOWER(SUBSTR(path, 1, LENGTH(path) - LENGTH(name))) ASC, "
        "COALESCE(CAST(NULLIF(ci_number, '') AS REAL), 0) ASC, "
        "COALESCE(CAST(NULLIF(ci_year, '') AS INTEGER), 0) ASC, "
        "LOWER(name) ASC"
    )

    for attempt in range(max_retries):
        conn = None
        try:
            conn = get_db_connection()
            if not conn:
                app_logger.error(
                    "Could not get database connection for recursive paged listing"
                )
                return [], 0, []

            c = conn.cursor()

            # 1) Page slice
            c.execute(
                f"""
                SELECT name, path, size, modified_at, has_thumbnail, has_comicinfo,
                       ci_series, ci_number, ci_year
                FROM file_index
                WHERE {paged_where_sql}
                {order_sql}
                LIMIT ? OFFSET ?
                """,
                (*paged_params, limit, offset),
            )
            rows = [dict(r) for r in c.fetchall()]

            # 2) Total count for the same filtered set
            c.execute(
                f"SELECT COUNT(*) FROM file_index WHERE {paged_where_sql}",
                paged_params,
            )
            total = c.fetchone()[0]

            # 3) Distinct first letters across path/search (no letter filter)
            c.execute(
                f"""
                SELECT DISTINCT
                    UPPER(SUBSTR(COALESCE(NULLIF(TRIM(ci_series), ''), name), 1, 1))
                    AS letter
                FROM file_index
                WHERE {letters_where_sql}
                """,
                letters_params,
            )
            buckets = set()
            for row in c.fetchall():
                ch = row[0]
                if not ch:
                    continue
                if ch.isalpha():
                    buckets.add(ch.upper())
                else:
                    buckets.add("#")
            # '#' last
            letters = sorted(buckets, key=lambda x: (x == "#", x))

            conn.close()
            return rows, total, letters

        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                app_logger.warning(
                    f"Database locked, retrying recursive paged listing "
                    f"({attempt + 1}/{max_retries})..."
                )
                if conn:
                    conn.close()
                time.sleep(0.5 * (attempt + 1))
                continue
            app_logger.error(
                f"Failed to get paged recursive files for {path_prefix}: {e}"
            )
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
            return [], 0, []
        except Exception as e:
            app_logger.error(
                f"Failed to get paged recursive files for {path_prefix}: {e}"
            )
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
            return [], 0, []

    return [], 0, []


def set_has_comicinfo(file_path, value=1):
    """Set has_comicinfo flag for a file by path. Used after writing ComicInfo.xml."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE file_index SET has_comicinfo = ? WHERE path = ?", (value, file_path)
        )
        conn.commit()
        conn.close()
        return c.rowcount > 0
    except Exception as e:
        app_logger.error(f"Failed to set has_comicinfo for {file_path}: {e}")
        return False


def _cvid_for_index(comicinfo_dict, authoritative=False):
    """ci_cvid for update_file_index_from_comicinfo: the id, 0 when the dict
    is the whole archive and names none, else None (leave it to the scanner)."""
    from core.comicinfo import comicvine_issue_id
    cvid = comicvine_issue_id(comicinfo_dict.get("Web"), comicinfo_dict.get("Notes"))
    if cvid:
        return cvid
    return 0 if authoritative else None


def _summary_for_index(comicinfo_dict, authoritative):
    """ci_summary for update_file_index_from_comicinfo: the text when the dict
    names a Summary, '' when the archive was replaced with a dict that has
    none, else None (unknown, left for the scanner to read from the XML)."""
    if "Summary" in comicinfo_dict:
        return str(comicinfo_dict.get("Summary") or "")
    return "" if authoritative else None


def update_file_index_from_comicinfo(file_path, comicinfo_dict, authoritative=False):
    """
    Update file_index name and ci_ columns from a ComicInfo-style metadata dict.

    Maps ComicInfo keys (Title, Series, Number, etc.) to ci_ database columns.
    Also sets has_comicinfo=1, metadata_scanned_at to the current time, and
    modified_at to the file's mtime (see below).

    Args:
        file_path: Path as stored in file_index (used for WHERE clause and name)
        comicinfo_dict: Dict with ComicInfo keys (Title, Series, Number, etc.)
        authoritative: True when the archive was REPLACED with exactly this
            dict (no merge), so a missing MetronId means the file has none and
            ci_metronid is written as 0 rather than left to COALESCE.

    Returns:
        True if a row was updated, False otherwise
    """
    import os
    import time as _time

    name = os.path.basename(file_path)
    app_logger.info(
        f"update_file_index_from_comicinfo: updating '{name}' (path={file_path})"
    )

    # db_conn(), not close() inside the try: an exception after the first
    # write would abandon the connection with its implicit transaction open,
    # holding the WAL write lock until the cyclic GC runs (#723).
    try:
        with db_conn() as conn:
            if not conn:
                app_logger.warning(
                    "update_file_index_from_comicinfo: no DB connection"
                )
                return False

            c = conn.cursor()

            # Log the metadata values being written
            ci_series = str(comicinfo_dict.get("Series", "") or "")
            ci_number = str(comicinfo_dict.get("Number", "") or "")
            ci_title = str(comicinfo_dict.get("Title", "") or "")
            ci_count = str(comicinfo_dict.get("Count", "") or "")
            ci_volume = str(comicinfo_dict.get("Volume", "") or "")
            ci_year = str(comicinfo_dict.get("Year", "") or "")
            # Credit/character/genre lists are provider-ID-stripped on the way in.
            ci_writer = normalize_credit_list(comicinfo_dict.get("Writer", ""))
            ci_penciller = normalize_credit_list(comicinfo_dict.get("Penciller", ""))
            ci_inker = normalize_credit_list(comicinfo_dict.get("Inker", ""))
            ci_colorist = normalize_credit_list(comicinfo_dict.get("Colorist", ""))
            ci_letterer = normalize_credit_list(comicinfo_dict.get("Letterer", ""))
            ci_coverartist = normalize_credit_list(comicinfo_dict.get("CoverArtist", ""))
            ci_publisher = strip_provider_ids(comicinfo_dict.get("Publisher", ""))
            ci_genre = normalize_credit_list(comicinfo_dict.get("Genre", ""))
            ci_characters = normalize_credit_list(comicinfo_dict.get("Characters", ""))
            scanned_at = time.time()

            # Every caller reaches here immediately after rewriting the archive, and
            # writing ComicInfo rebuilds the whole file (open_zip_for_write assembles
            # a new archive and moves it into place), so the on-disk mtime has just
            # jumped to now. Nothing else recorded that: the file_watcher misses
            # events on the data mount and a directory sync may be days away, which
            # left modified_at holding the file's *pre-tagging* mtime. A back issue
            # re-tagged today then looked months old to everything keying on
            # recency -- the credit backfill's window (core/credit_backfill.py) and
            # the scanner's metadata_scanned_at < modified_at rescan trigger both
            # read it. Callers pass the path as stored in file_index; when that
            # can't be stat'ed, COALESCE below leaves the column as it was rather
            # than guessing.
            try:
                file_mtime = os.path.getmtime(file_path)
            except (OSError, ValueError):
                file_mtime = None

            app_logger.info(
                f"update_file_index_from_comicinfo: series={ci_series}, "
                f"number={ci_number}, title={ci_title}, year={ci_year}, "
                f"publisher={ci_publisher}, writer={ci_writer}"
            )

            c.execute(
                """
                UPDATE file_index
                SET name = ?,
                    ci_title = ?, ci_series = ?, ci_number = ?, ci_count = ?,
                    ci_volume = ?, ci_year = ?, ci_writer = ?, ci_penciller = ?,
                    ci_inker = ?, ci_colorist = ?, ci_letterer = ?, ci_coverartist = ?,
                    ci_publisher = ?, ci_genre = ?, ci_characters = ?,
                    has_comicinfo = 1, metadata_scanned_at = ?,
                    modified_at = COALESCE(?, modified_at),
                    ci_metronid = COALESCE(?, ci_metronid),
                    ci_provider = COALESCE(?, ci_provider),
                    ci_cvid = COALESCE(?, ci_cvid),
                    ci_summary = COALESCE(?, ci_summary)
                WHERE path = ?
                """,
                (
                    name,
                    ci_title, ci_series, ci_number, ci_count,
                    ci_volume, ci_year, ci_writer, ci_penciller,
                    ci_inker, ci_colorist, ci_letterer, ci_coverartist,
                    ci_publisher, ci_genre, ci_characters,
                    scanned_at,
                    file_mtime,
                    # COALESCE, not a plain write: a ComicVine re-tag of a
                    # Metron-tagged file supplies no MetronId, but merge_comicinfo_bytes
                    # carries the existing <MetronId> forward into the archive. Writing
                    # 0 here would contradict the file. Left NULL, the scanner picks it
                    # up and reads the truth out of the XML.
                    _as_metron_id(comicinfo_dict.get("MetronId")) or (0 if authoritative else None),
                    # Same COALESCE reasoning: no Notes in the dict means we do not
                    # know, so leave the column for the scanner to read from the XML.
                    _provider_for_index(comicinfo_dict.get("Notes")),
                    # Same COALESCE reasoning as ci_metronid: a merge may carry an
                    # existing CV id forward that this dict does not name.
                    _cvid_for_index(comicinfo_dict, authoritative),
                    # Same again: a dict that does not name a Summary says
                    # nothing about the one a merge kept in the archive.
                    _summary_for_index(comicinfo_dict, authoritative),
                    file_path,
                ),
            )

            _sync_tags_for_file(conn, file_path, {
                "ci_writer": ci_writer,
                "ci_penciller": ci_penciller,
                "ci_inker": ci_inker,
                "ci_colorist": ci_colorist,
                "ci_letterer": ci_letterer,
                "ci_coverartist": ci_coverartist,
                "ci_characters": ci_characters,
                "ci_genre": ci_genre,
            })

            conn.commit()
            affected = c.rowcount
        invalidate_metadata_browser_cache()

        if affected > 0:
            app_logger.info(
                f"update_file_index_from_comicinfo: updated {affected} row(s) for {name}"
            )
        else:
            app_logger.warning(
                f"update_file_index_from_comicinfo: 0 rows affected — "
                f"path not found in file_index: {file_path}"
            )
        return affected > 0

    except Exception as e:
        app_logger.error(
            f"Failed to update file_index from comicinfo for {file_path}: {e}"
        )
        return False


def get_files_needing_metadata_scan(limit=1000):
    """
    Get files that need metadata scanning.

    Criteria:
    - type = 'file'
    - path ends with .cbz or .zip
    - metadata_scanned_at IS NULL OR metadata_scanned_at < modified_at

    Args:
        limit: Maximum number of files to return

    Returns:
        List of dicts with id, path, modified_at
    """
    # The loudest line in a corruption episode: the metadata scanner polls this
    # every 30 seconds, so a malformed database produced two log lines a minute
    # for 78 minutes and nothing else. db_conn() closes on every path, which is
    # what stops each of those attempts leaking a connection and blocking the
    # WAL from ever checkpointing.
    try:
        with db_conn() as conn:
            if not conn:
                return []

            c = conn.cursor()
            c.execute(
                """
                SELECT id, path, modified_at
                FROM file_index
                WHERE type = 'file'
                AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
                AND (metadata_scanned_at IS NULL OR metadata_scanned_at < modified_at)
                AND (has_comicinfo IS NULL OR has_comicinfo != 1)
                ORDER BY modified_at DESC
                LIMIT ?
            """,
                (limit,),
            )

            rows = c.fetchall()

            return [
                {"id": r["id"], "path": r["path"], "modified_at": r["modified_at"]}
                for r in rows
            ]

    except Exception as e:
        app_logger.error(f"Failed to get files needing metadata scan: {e}")
        return []


def get_files_with_missing_comicinfo_for_rescan(limit=10000):
    """
    Return file_index rows where has_comicinfo=0, regardless of metadata_scanned_at.

    Use this for a user-initiated force rescan of suspected-missing-XML files,
    e.g. when ComicInfo.xml was added externally without bumping mtime — the
    normal `get_files_needing_metadata_scan` query would skip those files.

    Args:
        limit: Maximum number of files to return

    Returns:
        List of dicts with id, path, modified_at
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT id, path, modified_at
            FROM file_index
            WHERE type = 'file'
            AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
            AND (has_comicinfo IS NULL OR has_comicinfo = 0)
            ORDER BY modified_at DESC
            LIMIT ?
            """,
            (limit,),
        )

        rows = c.fetchall()
        conn.close()

        return [
            {"id": r["id"], "path": r["path"], "modified_at": r["modified_at"]}
            for r in rows
        ]

    except Exception as e:
        app_logger.error(f"Failed to get files for missing-XML rescan: {e}")
        return []


def get_files_needing_metronid_backfill(limit=1000):
    """Return already-scanned comics whose ci_metronid has never been read.

    ci_metronid is written by every scan from here on, but existing rows
    predate the column. Rather than invalidating the whole library at migration
    time -- ``get_files_needing_metadata_scan`` skips anything with
    has_comicinfo=1, so clearing metadata_scanned_at would not have re-queued
    these anyway -- the scanner's queue monitor drains this query in batches
    whenever it has nothing else to do. Each scan writes an id or 0, so the
    result set shrinks to empty and stays there.

    Args:
        limit: Maximum number of files to return

    Returns:
        List of dicts with id, path, modified_at
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT id, path, modified_at
            FROM file_index
            WHERE type = 'file'
            AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
            AND has_comicinfo = 1
            AND (ci_metronid IS NULL OR ci_cvid IS NULL OR ci_summary IS NULL)
            ORDER BY modified_at DESC
            LIMIT ?
            """,
            (limit,),
        )

        rows = c.fetchall()
        conn.close()

        return [
            {"id": r["id"], "path": r["path"], "modified_at": r["modified_at"]}
            for r in rows
        ]

    except Exception as e:
        app_logger.error(f"Failed to get files needing ci_metronid backfill: {e}")
        return []


def find_files_by_metron_ids(issue_ids):
    """Map Metron issue ids onto the files tagged from them.

    This is the join that lets a sweep start from Metron's "issues modified
    since X" feed instead of guessing from local timestamps.

    Args:
        issue_ids: Iterable of Metron issue ids

    Returns:
        Dict of ``{issue_id: [path, ...]}``. A id the library doesn't have is
        absent; duplicates (the same issue owned twice) keep every path.
    """
    wanted = []
    for raw in issue_ids or []:
        parsed = _as_metron_id(raw)
        if parsed is not None:
            wanted.append(parsed)
    if not wanted:
        return {}

    found = {}
    try:
        conn = get_db_connection()
        if not conn:
            return {}

        # SQLite caps host parameters (999 on older builds), and a busy week on
        # Metron is easily more ids than that.
        chunk = 500
        for start in range(0, len(wanted), chunk):
            batch = wanted[start:start + chunk]
            placeholders = ",".join("?" * len(batch))
            rows = conn.execute(
                f"""
                SELECT path, ci_metronid FROM file_index
                WHERE type = 'file'
                  AND ci_metronid IN ({placeholders})
                """,
                batch,
            ).fetchall()
            for row in rows:
                found.setdefault(row["ci_metronid"], []).append(row["path"])
        conn.close()
        return found

    except Exception as e:
        app_logger.error(f"Failed to map Metron issue ids to files: {e}")
        return {}



def list_comic_dirs():
    """Every directory in the file index, as paths -- or None when the index
    could not be read. An empty list means "no folders"; the caller caches
    it, so a failed read must not look the same."""
    try:
        with db_conn() as conn:
            if not conn:
                return None
            return [r["path"] for r in conn.execute(
                "SELECT path FROM file_index WHERE type = 'directory'"
            ).fetchall()]
    except Exception as e:
        app_logger.error(f"Failed to list indexed directories: {e}")
        return None


def files_in_dirs(dirs):
    """The indexed files directly inside ``dirs``, with their ComicInfo
    number and year. Used to pick one issue out of a folder identified by its
    cvinfo."""
    dirs = list(dirs or [])
    if not dirs:
        return []
    out = []
    try:
        with db_conn() as conn:
            if not conn:
                return []
            for start in range(0, len(dirs), 500):
                batch = dirs[start:start + 500]
                placeholders = ",".join("?" * len(batch))
                out.extend(dict(r) for r in conn.execute(
                    f"""
                    SELECT name, path, parent, ci_series, ci_number, ci_year,
                           ci_volume
                    FROM file_index
                    WHERE type = 'file' AND parent IN ({placeholders})
                    """,
                    batch,
                ).fetchall())
        return out
    except Exception as e:
        app_logger.error(f"Failed to list files in folders: {e}")
        return []


def find_files_by_cv_ids(issue_ids):
    """``{cv issue id: [path, ...]}`` for the files tagged from those ids.

    The ComicVine twin of :func:`find_files_by_metron_ids`, joined on
    ``file_index.ci_cvid``.
    """
    wanted = [p for p in (_as_metron_id(r) for r in (issue_ids or [])) if p]
    if not wanted:
        return {}
    found = {}
    try:
        with db_conn() as conn:
            if not conn:
                return {}
            for start in range(0, len(wanted), 500):
                batch = wanted[start:start + 500]
                placeholders = ",".join("?" * len(batch))
                rows = conn.execute(
                    f"""
                    SELECT path, ci_cvid FROM file_index
                    WHERE type = 'file' AND ci_cvid IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for row in rows:
                    found.setdefault(row["ci_cvid"], []).append(row["path"])
        return found
    except Exception as e:
        app_logger.error(f"Failed to map ComicVine issue ids to files: {e}")
        return {}

def get_metadata_scan_stats():
    """
    Get statistics for metadata scanning progress.

    Returns:
        Dict with total, scanned, pending counts
    """
    try:
        conn = get_db_connection()
        if not conn:
            return {"total": 0, "scanned": 0, "pending": 0}

        c = conn.cursor()

        # Total CBZ/ZIP files
        c.execute("""
            SELECT COUNT(*) as count FROM file_index
            WHERE type = 'file'
            AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
        """)
        total = c.fetchone()["count"]

        # Files needing scan
        c.execute("""
            SELECT COUNT(*) as count FROM file_index
            WHERE type = 'file'
            AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
            AND (metadata_scanned_at IS NULL OR metadata_scanned_at < modified_at)
        """)
        pending = c.fetchone()["count"]

        conn.close()

        return {"total": total, "scanned": total - pending, "pending": pending}

    except Exception as e:
        app_logger.error(f"Failed to get metadata scan stats: {e}")
        return {"total": 0, "scanned": 0, "pending": 0}


def get_file_index_entry_by_path(path):
    """
    Get a file_index entry by its path.

    Args:
        path: The file path to look up

    Returns:
        Dict with file_index entry data, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            "SELECT id, path, modified_at FROM file_index WHERE path = ?", (path,)
        )
        row = c.fetchone()
        conn.close()

        if row:
            return {
                "id": row["id"],
                "path": row["path"],
                "modified_at": row["modified_at"],
            }
        return None

    except Exception as e:
        app_logger.error(f"Failed to get file_index entry for {path}: {e}")
        return None


#########################
#   Unified Schedules   #
#########################


def get_schedule(name):
    """
    Get schedule configuration by name from the unified schedules table.

    Args:
        name: Schedule name ('rebuild', 'sync', 'getcomics', 'weekly_packs', 'komga')

    Returns:
        Dict with frequency, time, weekday, last_run, or None on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute(
            "SELECT frequency, time, weekday, last_run FROM schedules WHERE name = ?",
            (name,),
        )
        row = c.fetchone()
        conn.close()
        if row:
            return {
                "frequency": row["frequency"],
                "time": row["time"],
                "weekday": row["weekday"],
                "last_run": row["last_run"],
            }
        return None
    except Exception as e:
        app_logger.error(f"Failed to get schedule '{name}': {e}")
        return None


def save_schedule(name, frequency, time, weekday=0):
    """
    Save schedule configuration by name to the unified schedules table.

    Args:
        name: Schedule name
        frequency: 'disabled', 'daily', or 'weekly'
        time: Time in HH:MM format
        weekday: Day of week (0=Monday, 6=Sunday)

    Returns:
        True if successful
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            """
            INSERT INTO schedules (name, frequency, time, weekday, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(name) DO UPDATE SET
                frequency = excluded.frequency,
                time = excluded.time,
                weekday = excluded.weekday,
                updated_at = CURRENT_TIMESTAMP
        """,
            (name, frequency, time, weekday),
        )
        conn.commit()
        conn.close()
        app_logger.info(f"Saved schedule '{name}': {frequency} at {time}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to save schedule '{name}': {e}")
        return False


def update_schedule_last_run(name):
    """
    Update the last_run timestamp for a schedule.

    Args:
        name: Schedule name

    Returns:
        True if successful
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE schedules SET last_run = CURRENT_TIMESTAMP WHERE name = ?", (name,)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update last run for schedule '{name}': {e}")
        return False


# Backward-compatible wrappers for rebuild schedule
def get_rebuild_schedule():
    """Get the current file index rebuild schedule."""
    s = get_schedule("rebuild")
    if s:
        s["last_rebuild"] = s.pop("last_run")
    return s


def save_rebuild_schedule(frequency, time, weekday=0):
    """Save the file index rebuild schedule."""
    return save_schedule("rebuild", frequency, time, weekday)


def update_last_rebuild():
    """Update the last_rebuild timestamp to current time."""
    return update_schedule_last_run("rebuild")


# Backward-compatible wrappers for sync schedule
def get_sync_schedule():
    """Get the current series sync schedule."""
    s = get_schedule("sync")
    if s:
        s["last_sync"] = s.pop("last_run")
    return s


def save_sync_schedule(frequency, time, weekday=0):
    """Save the series sync schedule."""
    return save_schedule("sync", frequency, time, weekday)


def update_last_sync():
    """Update the last_sync timestamp to current time."""
    return update_schedule_last_run("sync")


# Backward-compatible wrappers for getcomics schedule
def get_getcomics_schedule():
    """Get the GetComics auto-download schedule."""
    return get_schedule("getcomics")


def save_getcomics_schedule(frequency, time, weekday=0):
    """Save the GetComics auto-download schedule."""
    return save_schedule("getcomics", frequency, time, weekday)


def update_last_getcomics_run():
    """Update the last_run timestamp for GetComics auto-download."""
    return update_schedule_last_run("getcomics")


#########################
#   Weekly Packs        #
#########################


def get_weekly_packs_config():
    """
    Get the Weekly Packs configuration.
    Reads non-schedule fields from weekly_packs_config, schedule fields from schedules table.
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute("""
            SELECT enabled, format, publishers, retry_enabled, last_successful_pack, start_date
            FROM weekly_packs_config WHERE id = 1
        """)
        row = c.fetchone()
        conn.close()

        if not row:
            return None

        sched = get_schedule("weekly_packs")

        return {
            "enabled": bool(row["enabled"]),
            "format": row["format"],
            "publishers": json.loads(row["publishers"]) if row["publishers"] else [],
            "retry_enabled": bool(row["retry_enabled"]),
            "last_successful_pack": row["last_successful_pack"],
            "start_date": row["start_date"],
            "weekday": sched["weekday"] if sched else 2,
            "time": sched["time"] if sched else "10:00",
            "last_run": sched["last_run"] if sched else None,
        }

    except Exception as e:
        app_logger.error(f"Failed to get weekly packs config: {e}")
        return None


def save_weekly_packs_config(
    enabled, format_pref, publishers, weekday, time, retry_enabled, start_date=None
):
    """
    Save the Weekly Packs configuration.
    Non-schedule fields go to weekly_packs_config, schedule fields go to schedules table.
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            UPDATE weekly_packs_config
            SET enabled = ?, format = ?, publishers = ?,
                retry_enabled = ?, start_date = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
        """,
            (
                int(enabled),
                format_pref,
                json.dumps(publishers),
                int(retry_enabled),
                start_date,
            ),
        )

        conn.commit()
        conn.close()

        # Save schedule fields to unified table
        freq = "weekly" if enabled else "disabled"
        save_schedule("weekly_packs", freq, time, weekday)

        app_logger.info(
            f"Saved weekly packs config: enabled={enabled}, format={format_pref}, publishers={publishers}"
        )
        return True

    except Exception as e:
        app_logger.error(f"Failed to save weekly packs config: {e}")
        return False


def update_last_weekly_packs_run(pack_date=None):
    """
    Update the last_run timestamp for Weekly Packs and optionally the last successful pack date.
    """
    try:
        update_schedule_last_run("weekly_packs")

        if pack_date:
            conn = get_db_connection()
            if conn:
                c = conn.cursor()
                c.execute(
                    """
                    UPDATE weekly_packs_config
                    SET last_successful_pack = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (pack_date,),
                )
                conn.commit()
                conn.close()

        app_logger.info(
            f"Updated last weekly packs run timestamp (pack_date={pack_date})"
        )
        return True

    except Exception as e:
        app_logger.error(f"Failed to update last weekly packs run timestamp: {e}")
        return False


def log_weekly_pack_download(
    pack_date, publisher, format_pref, download_url, status="queued", download_id=None
):
    """
    Record a weekly pack download attempt in history.

    Args:
        pack_date: Date of the pack (e.g., "2026-01-14")
        publisher: Publisher name ('DC', 'Marvel', 'Image', 'INDIE')
        format_pref: Format ('JPG' or 'WEBP')
        download_url: The PIXELDRAIN download URL
        status: Download status ('queued', 'downloading', 'completed', 'failed')
        download_id: The api.download_progress key for this download. Passing
            None deliberately PRESERVES any id already on the row — that is what
            lets api.py's status writes (which only know the pack's natural key)
            update the row without losing the link to live progress.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        # ON CONFLICT rather than INSERT OR REPLACE: the latter is a DELETE +
        # INSERT, so it renumbers `id` and wipes columns the caller didn't pass
        # (notably download_id).
        c.execute(
            """
            INSERT INTO weekly_packs_history
                (pack_date, publisher, format, download_url, status, downloaded_at, download_id)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
            ON CONFLICT(pack_date, publisher, format) DO UPDATE SET
                status        = excluded.status,
                download_url  = excluded.download_url,
                downloaded_at = CURRENT_TIMESTAMP,
                download_id   = COALESCE(excluded.download_id, weekly_packs_history.download_id)
        """,
            (pack_date, publisher, format_pref, download_url, status, download_id),
        )

        conn.commit()
        conn.close()

        app_logger.info(
            f"Logged weekly pack download: {pack_date} {publisher} {format_pref} - {status}"
        )
        return True

    except Exception as e:
        app_logger.error(f"Failed to log weekly pack download: {e}")
        return False


def update_weekly_pack_status(
    pack_date, publisher, format_pref, status, touch_timestamp=True
):
    """
    Update the status of a weekly pack download.

    Args:
        pack_date: Date of the pack (e.g., "2026-01-14")
        publisher: Publisher name ('DC', 'Marvel', 'Image', 'INDIE')
        format_pref: Format ('JPG' or 'WEBP')
        status: New status ('queued', 'downloading', 'completed', 'failed',
            'cancelled', 'interrupted')
        touch_timestamp: Whether to bump downloaded_at. Reconciliation passes
            False — get_weekly_packs_history orders by downloaded_at, so a
            background sweep that touched it would reshuffle the UI and turn the
            "Downloaded" column into "last time we looked at this row".

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        if touch_timestamp:
            c.execute(
                """
                UPDATE weekly_packs_history
                SET status = ?, downloaded_at = CURRENT_TIMESTAMP
                WHERE pack_date = ? AND publisher = ? AND format = ?
            """,
                (status, pack_date, publisher, format_pref),
            )
        else:
            c.execute(
                """
                UPDATE weekly_packs_history
                SET status = ?
                WHERE pack_date = ? AND publisher = ? AND format = ?
            """,
                (status, pack_date, publisher, format_pref),
            )

        conn.commit()
        conn.close()

        return True

    except Exception as e:
        app_logger.error(f"Failed to update weekly pack status: {e}")
        return False


def is_weekly_pack_downloaded(pack_date: str, publisher: str, format_pref: str) -> bool:
    """
    Check if a specific weekly pack has already been downloaded.

    Args:
        pack_date: Pack date in YYYY.MM.DD format
        publisher: Publisher name (DC, Marvel, Image, INDIE)
        format_pref: Format (JPG or WEBP)

    Returns:
        True if already downloaded or genuinely in flight ('queued',
        'downloading', 'completed'), False otherwise.

    The whitelist is deliberate: any other status ('failed', 'cancelled',
    'interrupted') leaves the pack eligible for re-download. Stuck rows are
    healed into one of those by reconcile_weekly_pack_history() before the
    scheduler consults this function.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            SELECT COUNT(*) FROM weekly_packs_history
            WHERE pack_date = ? AND publisher = ? AND format = ?
            AND status IN ('queued', 'completed', 'downloading')
        """,
            (pack_date, publisher, format_pref),
        )
        count = c.fetchone()[0]
        conn.close()

        return count > 0

    except Exception as e:
        app_logger.error(f"Failed to check weekly pack status: {e}")
        return False


def get_stale_weekly_pack_rows(stale_after_seconds=900):
    """
    Get every weekly pack row still sitting in a non-terminal status.

    Used by reconcile_weekly_pack_history() to true the history table up against
    live download progress.

    Args:
        stale_after_seconds: Age past which a row with no download_id is
            considered orphaned. Rows written by api.py carry no id, so a young
            id-less row may belong to a download that is actually running.

    Returns:
        List of dicts with pack_date, publisher, format, status, download_id and
        is_stale (bool), or empty list on error.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        # Staleness is computed in SQL: downloaded_at is CURRENT_TIMESTAMP (UTC),
        # so comparing against a local datetime.now() would be off by the host's
        # UTC offset.
        c.execute(
            """
            SELECT pack_date, publisher, format, status, download_id,
                   CASE WHEN downloaded_at <= datetime('now', ?) THEN 1 ELSE 0 END AS is_stale
            FROM weekly_packs_history
            WHERE status IN ('queued', 'downloading')
        """,
            (f"-{int(stale_after_seconds)} seconds",),
        )
        rows = c.fetchall()
        conn.close()

        return [
            {
                "pack_date": row[0],
                "publisher": row[1],
                "format": row[2],
                "status": row[3],
                "download_id": row[4],
                "is_stale": bool(row[5]),
            }
            for row in rows
        ]

    except Exception as e:
        app_logger.error(f"Failed to get stale weekly pack rows: {e}")
        return []


def get_weekly_packs_history(limit=20):
    """
    Get recent weekly pack download history.

    Args:
        limit: Maximum number of records to return

    Returns:
        List of dictionaries with pack download history, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT pack_date, publisher, format, download_url, status, downloaded_at, download_id
            FROM weekly_packs_history
            ORDER BY downloaded_at DESC
            LIMIT ?
        """,
            (limit,),
        )
        rows = c.fetchall()
        conn.close()

        return [
            {
                "pack_date": row[0],
                "publisher": row[1],
                "format": row[2],
                "download_url": row[3],
                "status": row[4],
                "downloaded_at": row[5],
                "download_id": row[6],
            }
            for row in rows
        ]

    except Exception as e:
        app_logger.error(f"Failed to get weekly packs history: {e}")
        return []


#########################
#   Browse Cache        #
#########################


def get_browse_cache(path):
    """
    Get cached browse result for a path.

    Args:
        path: Directory path

    Returns:
        Dictionary with browse result, or None if not cached
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            """
            SELECT result, updated_at
            FROM browse_cache
            WHERE path = ?
        """,
            (path,),
        )

        row = c.fetchone()
        conn.close()

        if row:
            return json.loads(row["result"])
        return None

    except Exception as e:
        app_logger.error(f"Failed to get browse cache for '{path}': {e}")
        return None


def save_browse_cache(path, result):
    """
    Save browse result to cache with retry logic for database locks.

    Args:
        path: Directory path
        result: Dictionary with browse result

    Returns:
        True if successful, False otherwise
    """
    import json
    import time

    max_retries = 3
    retry_delay = 0.5  # seconds

    for attempt in range(max_retries):
        try:
            # db_conn(): a failed write must not keep the WAL write lock (#723).
            with db_conn() as conn:
                if not conn:
                    return False

                c = conn.cursor()
                c.execute(
                    """
                    INSERT OR REPLACE INTO browse_cache (path, result, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                """,
                    (path, json.dumps(result)),
                )

                conn.commit()

            app_logger.debug(f"Saved browse cache for: {path}")
            return True

        except sqlite3.OperationalError as e:
            if "database is locked" in str(e) and attempt < max_retries - 1:
                app_logger.warning(
                    f"Database locked, retrying save_browse_cache for '{path}' (attempt {attempt + 1}/{max_retries})"
                )
                time.sleep(retry_delay * (attempt + 1))  # Exponential backoff
                continue
            app_logger.error(f"Failed to save browse cache for '{path}': {e}")
            return False
        except Exception as e:
            app_logger.error(f"Failed to save browse cache for '{path}': {e}")
            return False

    return False


def invalidate_browse_cache(path):
    """
    Invalidate browse cache for a specific path.

    Args:
        path: Directory path to invalidate

    Returns:
        True if successful, False otherwise
    """
    # db_conn(), not close() inside the try: an exception after the first
    # write would abandon the connection with its implicit transaction open,
    # holding the WAL write lock until the cyclic GC runs (#723).
    try:
        with db_conn() as conn:
            if not conn:
                return False

            c = conn.cursor()

            # Delete the specific path
            c.execute("DELETE FROM browse_cache WHERE path = ?", (path,))

            # Also delete parent path (so parent sees new subdirectory)
            parent = os.path.dirname(path)
            if parent:
                c.execute("DELETE FROM browse_cache WHERE path = ?", (parent,))

            # Delete any child paths
            c.execute("DELETE FROM browse_cache WHERE path LIKE ?", (f"{path}/%",))

            conn.commit()
            rows_affected = c.rowcount

        if rows_affected > 0:
            app_logger.debug(
                f"Invalidated {rows_affected} browse cache entries for: {path}"
            )
        return True

    except Exception as e:
        app_logger.error(f"Failed to invalidate browse cache for '{path}': {e}")
        return False


def clear_browse_cache():
    """
    Clear all browse cache entries.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM browse_cache")

        conn.commit()
        count = c.rowcount
        conn.close()

        app_logger.info(f"Cleared browse cache ({count} entries)")
        return True

    except Exception as e:
        app_logger.error(f"Failed to clear browse cache: {e}")
        return False


# =============================================================================
# Favorite Publishers CRUD Operations (using publishers table)
# =============================================================================


def set_publisher_favorite(publisher_path, favorite=True, user_id=None):
    """
    Set or unset a publisher as a favorite of the current (or given) user.

    Favorites live in the per-user ``user_favorite_publishers`` join table (the
    ``publishers`` table is shared metadata). If the publisher row doesn't exist
    yet and we're favoriting, a local-only publisher row is created so the join
    has something to reference.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()

        # Resolve the publisher id for this path.
        c.execute("SELECT id FROM publishers WHERE path = ?", (publisher_path,))
        existing = c.fetchone()
        if existing:
            pub_id = existing[0]
        elif favorite:
            # Create a local-only publisher (negative id) to reference.
            c.execute("SELECT MIN(id) FROM publishers")
            min_id = c.fetchone()[0]
            pub_id = (min_id - 1) if min_id and min_id < 0 else -1
            import os

            name = os.path.basename(publisher_path.rstrip("/\\")) or publisher_path
            c.execute(
                "INSERT INTO publishers (id, name, path, created_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (pub_id, name, publisher_path),
            )
        else:
            # Unfavoriting a path with no publisher row: nothing to do.
            conn.close()
            return True

        if favorite:
            c.execute(
                "INSERT OR IGNORE INTO user_favorite_publishers (user_id, publisher_id) "
                "VALUES (?, ?)",
                (uid, pub_id),
            )
        else:
            c.execute(
                "DELETE FROM user_favorite_publishers WHERE user_id = ? AND publisher_id = ?",
                (uid, pub_id),
            )

        conn.commit()
        conn.close()

        action = "Added" if favorite else "Removed"
        app_logger.info(f"{action} favorite publisher: {publisher_path} (user {uid})")
        return True

    except Exception as e:
        app_logger.error(f"Failed to set favorite publisher '{publisher_path}': {e}")
        return False


def add_favorite_publisher(publisher_path, user_id=None):
    """Add a publisher to the current (or given) user's favorites."""
    return set_publisher_favorite(publisher_path, favorite=True, user_id=user_id)


def remove_favorite_publisher(publisher_path, user_id=None):
    """Remove a publisher from the current (or given) user's favorites."""
    return set_publisher_favorite(publisher_path, favorite=False, user_id=user_id)


def get_favorite_publishers(user_id=None):
    """
    Get the current (or given) user's favorite publishers.

    Returns:
        List of dicts with publisher_path, name, and created_at, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute("""
            SELECT p.id, p.name, p.path as publisher_path, p.created_at
            FROM user_favorite_publishers ufp
            JOIN publishers p ON p.id = ufp.publisher_id
            WHERE ufp.user_id = ? AND p.path IS NOT NULL
            ORDER BY p.path
        """, (uid,))
        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get favorite publishers: {e}")
        return []


def get_favorite_publishers_paginated(offset=0, limit=50, user_id=None):
    """
    Paginated sibling of get_favorite_publishers — returns (rows, total).
    """
    try:
        conn = get_db_connection()
        if not conn:
            return [], 0

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT COUNT(*) FROM user_favorite_publishers ufp "
            "JOIN publishers p ON p.id = ufp.publisher_id "
            "WHERE ufp.user_id = ? AND p.path IS NOT NULL",
            (uid,),
        )
        total = c.fetchone()[0] or 0

        c.execute(
            """
            SELECT p.id, p.name, p.path as publisher_path, p.created_at
            FROM user_favorite_publishers ufp
            JOIN publishers p ON p.id = ufp.publisher_id
            WHERE ufp.user_id = ? AND p.path IS NOT NULL
            ORDER BY p.path
            LIMIT ? OFFSET ?
            """,
            (uid, limit, offset),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows, total

    except Exception as e:
        app_logger.error(f"Failed to get paginated favorite publishers: {e}")
        return [], 0


def is_favorite_publisher(publisher_path, user_id=None):
    """
    Check if a publisher is favorited by the current (or given) user.

    Args:
        publisher_path: Full path to the publisher folder

    Returns:
        True if favorited, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            SELECT 1
            FROM user_favorite_publishers ufp
            JOIN publishers p ON p.id = ufp.publisher_id
            WHERE p.path = ? AND ufp.user_id = ?
            """,
            (publisher_path, uid),
        )
        result = c.fetchone()
        conn.close()

        return result is not None

    except Exception as e:
        app_logger.error(f"Failed to check favorite publisher '{publisher_path}': {e}")
        return False


def get_publisher_by_path(publisher_path):
    """
    Get a publisher by its local path.

    Args:
        publisher_path: Full path to the publisher folder

    Returns:
        Dict with publisher info, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        uid = _resolve_user_id(None)
        c = conn.cursor()
        c.execute(
            """
            SELECT p.id, p.name, p.path,
                   CASE WHEN ufp.publisher_id IS NOT NULL THEN 1 ELSE 0 END AS favorite,
                   p.created_at
            FROM publishers p
            LEFT JOIN user_favorite_publishers ufp
                   ON ufp.publisher_id = p.id AND ufp.user_id = ?
            WHERE p.path = ?
            """,
            (uid, publisher_path),
        )
        row = c.fetchone()
        conn.close()

        return dict(row) if row else None

    except Exception as e:
        app_logger.error(f"Failed to get publisher by path '{publisher_path}': {e}")
        return None


def save_publisher_path(publisher_path, name=None, publisher_id=None):
    """
    Save or update a publisher by path. Can optionally link to Metron publisher ID.

    Args:
        publisher_path: Full path to the publisher folder
        name: Optional publisher name (extracted from path if not provided)
        publisher_id: Optional Metron publisher ID to link with

    Returns:
        True if successful, False otherwise
    """
    try:
        import os

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()

        # Extract name from path if not provided
        if not name:
            name = os.path.basename(publisher_path.rstrip("/\\")) or publisher_path

        if publisher_id:
            # Update existing Metron publisher with path
            c.execute(
                """
                UPDATE publishers SET path = ?, name = COALESCE(?, name)
                WHERE id = ?
            """,
                (publisher_path, name, publisher_id),
            )

            if c.rowcount == 0:
                # Publisher doesn't exist, create it
                c.execute(
                    """
                    INSERT INTO publishers (id, name, path, created_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                    (publisher_id, name, publisher_path),
                )
        else:
            # Check if already exists by path
            c.execute("SELECT id FROM publishers WHERE path = ?", (publisher_path,))
            existing = c.fetchone()

            if existing:
                c.execute(
                    "UPDATE publishers SET name = ? WHERE path = ?",
                    (name, publisher_path),
                )
            else:
                # Create new local-only publisher with negative ID
                c.execute("SELECT MIN(id) FROM publishers")
                min_id = c.fetchone()[0]
                new_id = (min_id - 1) if min_id and min_id < 0 else -1

                c.execute(
                    """
                    INSERT INTO publishers (id, name, path, created_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                """,
                    (new_id, name, publisher_path),
                )

        conn.commit()
        conn.close()

        app_logger.info(f"Saved publisher path: {publisher_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save publisher path '{publisher_path}': {e}")
        return False


# =============================================================================
# Favorite Series CRUD Operations
# =============================================================================


def add_favorite_series(series_path, user_id=None):
    """
    Add a series to the current (or given) user's favorites.

    Args:
        series_path: Full path to the series folder

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            INSERT OR IGNORE INTO favorite_series (user_id, series_path)
            VALUES (?, ?)
        """,
            (uid, series_path),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Added favorite series: {series_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to add favorite series '{series_path}': {e}")
        return False


def remove_favorite_series(series_path, user_id=None):
    """
    Remove a series from the current (or given) user's favorites.

    Args:
        series_path: Full path to the series folder

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "DELETE FROM favorite_series WHERE series_path = ? AND user_id = ?",
            (series_path, uid),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Removed favorite series: {series_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to remove favorite series '{series_path}': {e}")
        return False


def get_favorite_series(user_id=None):
    """
    Get all favorite series for the current (or given) user.

    Returns:
        List of dicts with series_path and created_at, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT series_path, created_at FROM favorite_series "
            "WHERE user_id = ? ORDER BY series_path",
            (uid,),
        )
        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get favorite series: {e}")
        return []


def is_favorite_series(series_path, user_id=None):
    """
    Check if a series is favorited by the current (or given) user.

    Args:
        series_path: Full path to the series folder

    Returns:
        True if favorited, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM favorite_series WHERE series_path = ? AND user_id = ?",
            (series_path, uid),
        )
        result = c.fetchone()
        conn.close()

        return result is not None

    except Exception as e:
        app_logger.error(f"Failed to check favorite series '{series_path}': {e}")
        return False


# =============================================================================
# Issues Read CRUD Operations
# =============================================================================


def mark_issue_read(
    issue_path,
    read_at=None,
    page_count=0,
    time_spent=0,
    writer="",
    penciller="",
    characters="",
    publisher="",
    user_id=None,
):
    """
    Mark an issue as read.

    Args:
        issue_path: Full path to the issue file
        read_at: Optional ISO timestamp string (e.g. "2024-01-15T14:30:00").
                 If None, uses CURRENT_TIMESTAMP.
        page_count: Number of pages in the issue (optional)
        time_spent: Time spent reading in seconds (optional)
        writer: Writer(s) from ComicInfo.xml (comma-separated if multiple)
        penciller: Penciller(s) from ComicInfo.xml (comma-separated if multiple)
        characters: Characters from ComicInfo.xml (comma-separated)
        publisher: Publisher from ComicInfo.xml

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()

        # Strip provider IDs so Insights trend counts don't fragment.
        writer = normalize_credit_list(writer)
        penciller = normalize_credit_list(penciller)
        characters = normalize_credit_list(characters)
        publisher = strip_provider_ids(publisher)

        if read_at:
            c.execute(
                """
                INSERT OR REPLACE INTO issues_read
                (user_id, issue_path, read_at, page_count, time_spent, writer, penciller, characters, publisher)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    uid,
                    issue_path,
                    read_at,
                    page_count,
                    time_spent,
                    writer,
                    penciller,
                    characters,
                    publisher,
                ),
            )
        else:
            c.execute(
                """
                INSERT OR REPLACE INTO issues_read
                (user_id, issue_path, read_at, page_count, time_spent, writer, penciller, characters, publisher)
                VALUES (?, ?, CURRENT_TIMESTAMP, ?, ?, ?, ?, ?, ?)
            """,
                (
                    uid,
                    issue_path,
                    page_count,
                    time_spent,
                    writer,
                    penciller,
                    characters,
                    publisher,
                ),
            )

        conn.commit()
        conn.close()

        app_logger.info(f"Marked issue as read: {issue_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to mark issue as read '{issue_path}': {e}")
        return False


def unmark_issue_read(issue_path, user_id=None):
    """
    Remove read status from an issue.

    Args:
        issue_path: Full path to the issue file

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "DELETE FROM issues_read WHERE issue_path = ? AND user_id = ?",
            (issue_path, uid),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Unmarked issue as read: {issue_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to unmark issue as read '{issue_path}': {e}")
        return False


def hide_issue_from_history(issue_path, user_id=None):
    """
    Hide a read issue from timeline and wrapped views while keeping it for stats.

    Args:
        issue_path: Full path to the issue file

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "UPDATE issues_read SET hide = 1 WHERE issue_path = ? AND user_id = ?",
            (issue_path, uid),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Hidden issue from history: {issue_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to hide issue from history '{issue_path}': {e}")
        return False


def unhide_issue_from_history(issue_path, user_id=None):
    """
    Unhide a read issue, restoring it to timeline and wrapped views.

    Args:
        issue_path: Full path to the issue file

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "UPDATE issues_read SET hide = 0 WHERE issue_path = ? AND user_id = ?",
            (issue_path, uid),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Unhidden issue from history: {issue_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to unhide issue from history '{issue_path}': {e}")
        return False


def get_issues_read(user_id=None):
    """
    Get all read issues for the current (or given) user.

    Returns:
        List of dicts with issue_path and read_at, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT issue_path, read_at, page_count, time_spent FROM issues_read "
            "WHERE user_id = ? ORDER BY read_at DESC",
            (uid,),
        )
        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get read issues: {e}")
        return []


def get_reading_totals(user_id=None):
    """
    Get total pages read and total time spent for the current (or given) user.

    Returns:
        Dict with 'total_pages' and 'total_time' (in seconds)
    """
    try:
        conn = get_db_connection()
        if not conn:
            return {"total_pages": 0, "total_time": 0}

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT SUM(page_count), SUM(time_spent) FROM issues_read WHERE user_id = ?",
            (uid,),
        )
        row = c.fetchone()
        conn.close()

        total_pages = row[0] if row and row[0] else 0
        total_time = row[1] if row and row[1] else 0

        return {"total_pages": total_pages, "total_time": total_time}

    except Exception as e:
        app_logger.error(f"Failed to get reading totals: {e}")
        return {"total_pages": 0, "total_time": 0}


def get_reading_stats_by_year(year=None, user_id=None):
    """
    Get reading statistics for the current (or given) user, optionally by year.

    Args:
        year: Year to filter by (e.g., 2024), or None for all time

    Returns:
        Dict with 'total_read', 'total_pages', 'total_time' (in seconds)
    """
    try:
        conn = get_db_connection()
        if not conn:
            return {"total_read": 0, "total_pages": 0, "total_time": 0}

        uid = _resolve_user_id(user_id)
        c = conn.cursor()

        if year:
            # Filter by the user's local year, like every other reading stat.
            from core.user_time import localise_read_at_sql

            c.execute(
                localise_read_at_sql("""
                SELECT COUNT(*), COALESCE(SUM(page_count), 0), COALESCE(SUM(time_spent), 0)
                FROM issues_read
                WHERE user_id = ? AND strftime('%Y', read_at) = ?
            """),
                (uid, str(year)),
            )
        else:
            # All time
            c.execute(
                "SELECT COUNT(*), COALESCE(SUM(page_count), 0), COALESCE(SUM(time_spent), 0) "
                "FROM issues_read WHERE user_id = ?",
                (uid,),
            )

        row = c.fetchone()
        conn.close()

        return {
            "total_read": row[0] if row else 0,
            "total_pages": row[1] if row else 0,
            "total_time": row[2] if row else 0,
        }

    except Exception as e:
        app_logger.error(f"Failed to get reading stats by year: {e}")
        return {"total_read": 0, "total_pages": 0, "total_time": 0}


def get_reading_trends(field_name, year=None, limit=10, user_id=None):
    """
    Get top values for a metadata field (writer, penciller, characters, publisher).
    Splits comma-separated values and counts each occurrence.

    Args:
        field_name: Column name ('writer', 'penciller', 'characters', 'publisher')
        year: Optional year to filter by (e.g., 2024)
        limit: Maximum number of results to return (default 10)

    Returns:
        List of dicts: [{'name': 'Batman', 'count': 42}, ...]
    """
    # Validate field name to prevent SQL injection
    valid_fields = ["writer", "penciller", "characters", "publisher"]
    if field_name not in valid_fields:
        app_logger.warning(f"Invalid field name for reading trends: {field_name}")
        return []

    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()

        # Query all non-empty values for the field
        # field_name is validated against valid_fields above
        base = (
            "SELECT " + field_name + " FROM issues_read"
            " WHERE user_id = ?"
            " AND " + field_name + " != '' AND " + field_name + " IS NOT NULL"
        )
        if year:
            from core.user_time import localise_read_at_sql

            c.execute(
                localise_read_at_sql(base + " AND strftime('%Y', read_at) = ?"),
                (uid, str(year)),
            )
        else:
            c.execute(base, (uid,))

        rows = c.fetchall()
        conn.close()

        # Count occurrences of each value (splitting comma-separated).
        # split_credit_list strips "[3258]"-style provider IDs, so a person
        # counts once even if issues_read hasn't been backfilled yet.
        #
        # Keyed case-insensitively (keeping the first spelling seen) because
        # each entry links straight to /browse/<field>/<name>, which matches
        # COLLATE NOCASE — a case-split count here would disagree with the
        # number of comics the user then sees.
        counts = {}
        labels = {}
        for row in rows:
            value = row[0]
            if value:
                for item in split_credit_list(value):
                    key = item.casefold()
                    labels.setdefault(key, item)
                    counts[key] = counts.get(key, 0) + 1

        # Sort by count descending and return top N
        sorted_items = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:limit]
        return [{"name": labels[key], "count": count} for key, count in sorted_items]

    except Exception as e:
        app_logger.error(f"Failed to get reading trends for {field_name}: {e}")
        return []


# Browse-by-metadata categories. writer/penciller/characters are answered from
# file_metadata_tags via an indexed exact join (they are comma-separated lists);
# publisher is a scalar column and stays on file_index.
_BROWSE_FIELD_COLUMNS = {
    "writer": "ci_writer",
    "penciller": "ci_penciller",
    "characters": "ci_characters",
    "publisher": "ci_publisher",
}
_BROWSE_TAG_KINDS = {"writer", "penciller", "characters"}

_FILE_ROW_COLUMNS = (
    "name", "path", "size", "ci_series", "ci_number", "ci_year", "ci_publisher",
)
# Restrict to actual comic files. Two spellings because the browse queries
# alias file_index as `fi` while the tag-completeness probe does not.
_COMIC_FILE_CLAUSE = (
    "type = 'file'"
    " AND (LOWER(name) LIKE '%.cbz' OR LOWER(name) LIKE '%.cbr')"
)
_COMIC_FILE_CLAUSE_FI = (
    "fi.type = 'file'"
    " AND (LOWER(fi.name) LIKE '%.cbz' OR LOWER(fi.name) LIKE '%.cbr')"
)


# Sticky once True: every ci_* write path syncs file_metadata_tags, so a
# complete tag table cannot become incomplete again. Reset by init_db() so
# tests against a fresh database don't inherit another DB's answer.
_tags_table_complete = False


def _tags_are_complete(c):
    """True when file_metadata_tags covers every file that has credit data.

    Decides whether the exact tag join can be trusted. A file with no credits
    legitimately has no tag rows, so the probe looks for the real failure
    case — credits present in ci_* but nothing exploded into the tag table,
    which is what a mid-flight backfill looks like.
    """
    global _tags_table_complete
    if _tags_table_complete:
        return True

    credit_clause = " OR ".join(
        f"{col} IS NOT NULL AND {col} != ''" for col in _NORMALIZED_LIST_COLUMNS
    )
    c.execute(
        "SELECT 1 FROM file_index WHERE " + _COMIC_FILE_CLAUSE +
        " AND (" + credit_clause + ")"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM file_metadata_tags WHERE file_path = file_index.path"
        " ) LIMIT 1"
    )
    if c.fetchone() is None:
        _tags_table_complete = True
    return _tags_table_complete


def _browse_match_sql(field_name, value, select_expr, order_sql=""):
    """Build the (sql, params) pair matching `value` in `field_name`.

    Returns the exact-match form: an indexed join on file_metadata_tags for
    credit lists, or an exact NOCASE column compare for publisher.
    """
    if field_name in _BROWSE_TAG_KINDS:
        sql = (
            "SELECT " + select_expr +
            " FROM file_index fi"
            " JOIN file_metadata_tags t ON t.file_path = fi.path"
            " WHERE t.kind = ? AND t.value = ? COLLATE NOCASE"
            " AND " + _COMIC_FILE_CLAUSE_FI
            + order_sql
        )
        return sql, (field_name, value)

    sql = (
        "SELECT " + select_expr +
        " FROM file_index fi"
        " WHERE fi.ci_publisher = ? COLLATE NOCASE"
        " AND " + _COMIC_FILE_CLAUSE_FI
        + order_sql
    )
    return sql, (value,)


def _browse_fallback_sql(field_name, value, select_expr, order_sql=""):
    """Legacy substring-LIKE form, used only while the tag table is incomplete.

    Matches dirty rows by construction: `value` has already been normalized to
    "Ron Lim", and LIKE '%Ron Lim%' still finds a column reading
    "Ron Lim [3258]".
    """
    column = _BROWSE_FIELD_COLUMNS[field_name]
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    sql = (
        "SELECT " + select_expr +
        " FROM file_index fi"
        " WHERE " + _COMIC_FILE_CLAUSE_FI +
        " AND fi." + column + " LIKE ? ESCAPE '\\'"
        + order_sql
    )
    return sql, (f"%{escaped}%",)


def get_files_by_metadata(field_name, value, limit=50, offset=0):
    """
    Get comic files matching a specific metadata value from file_index.

    Args:
        field_name: 'writer', 'penciller', 'characters', 'publisher'
        value: The metadata value to search for (e.g., 'Stan Lee')
        limit: Results per page
        offset: Pagination offset

    Returns:
        Dict with 'files' list and 'total' count
    """
    if field_name not in _BROWSE_FIELD_COLUMNS:
        app_logger.warning(f"Invalid field name for metadata browse: {field_name}")
        return {"files": [], "total": 0}

    # Stale bookmarks and the CBZ-info modal still carry "Ron Lim [3258]".
    value = strip_provider_ids(value)
    if not value:
        return {"files": [], "total": 0}

    try:
        conn = get_db_connection()
        if not conn:
            return {"files": [], "total": 0}

        c = conn.cursor()

        # Use CAST for numeric sorting of issue numbers (handles "8" before "18")
        order_sql = (
            " ORDER BY fi.ci_series COLLATE NOCASE,"
            " CAST(fi.ci_number AS INTEGER) ASC, fi.ci_number ASC"
        )
        select_expr = ", ".join("fi." + col for col in _FILE_ROW_COLUMNS)

        # The exact join is only trustworthy once the tag table covers every
        # file with credits; until then the legacy substring match is used so
        # a mid-backfill browse returns a superset rather than a silent
        # fraction of the library.
        builder = (_browse_match_sql if _tags_are_complete(c)
                   else _browse_fallback_sql)

        count_sql, params = builder(field_name, value, "COUNT(*)")
        c.execute(count_sql, params)
        total = c.fetchone()[0]

        rows = []
        if total:
            sel_sql, params = builder(field_name, value, select_expr, order_sql)
            c.execute(sel_sql + " LIMIT ? OFFSET ?", params + (limit, offset))
            rows = c.fetchall()

        conn.close()

        files = []
        for row in rows:
            files.append(
                {
                    "name": row["name"],
                    "path": row["path"],
                    "size": row["size"],
                    "series": row["ci_series"] or "",
                    "number": row["ci_number"] or "",
                    "year": row["ci_year"] or "",
                    "publisher": row["ci_publisher"] or "",
                }
            )

        return {"files": files, "total": total}

    except Exception as e:
        app_logger.error(f"Failed to get files by metadata: {e}")
        return {"files": [], "total": 0}


def get_files_by_metadata_grouped(field_name, value):
    """
    Get comic files matching a metadata value, grouped appropriately.

    For characters/publisher: Single-level grouping by series
    For writer/penciller: Nested grouping - Publisher -> Series -> Files

    Args:
        field_name: 'writer', 'penciller', 'characters', 'publisher'
        value: The metadata value to search for

    Returns:
        Dict with 'groups' list, 'total' count, and 'nested' flag
    """
    if field_name not in _BROWSE_FIELD_COLUMNS:
        app_logger.warning(f"Invalid field name for metadata browse: {field_name}")
        return {"groups": [], "total": 0, "nested": False}

    # Writer/penciller use nested grouping (publisher -> series)
    use_nested = field_name in ("writer", "penciller")

    # Stale bookmarks and the CBZ-info modal still carry "Ron Lim [3258]".
    value = strip_provider_ids(value)
    if not value:
        return {"groups": [], "total": 0, "nested": use_nested}

    try:
        conn = get_db_connection()
        if not conn:
            return {"groups": [], "total": 0, "nested": use_nested}

        c = conn.cursor()

        # Query all matching files, ordered for grouping
        # Use CAST for numeric sorting of issue numbers (handles "8" before "18")
        order_sql = (
            " ORDER BY fi.ci_publisher COLLATE NOCASE, fi.ci_series COLLATE NOCASE,"
            " CAST(fi.ci_number AS INTEGER) ASC, fi.ci_number ASC"
        )
        select_expr = ", ".join("fi." + col for col in _FILE_ROW_COLUMNS)

        # See get_files_by_metadata: exact join once the tag table is complete,
        # legacy substring match while the backfill is still in flight.
        builder = (_browse_match_sql if _tags_are_complete(c)
                   else _browse_fallback_sql)
        query, params = builder(field_name, value, select_expr, order_sql)
        c.execute(query, params)
        rows = c.fetchall()

        conn.close()

        total = len(rows)

        if use_nested:
            # Nested grouping: Publisher -> Series -> Files
            publishers_dict = {}
            for row in rows:
                publisher = row["ci_publisher"] or ""
                series = row["ci_series"] or ""

                if publisher not in publishers_dict:
                    publishers_dict[publisher] = {}

                if series not in publishers_dict[publisher]:
                    publishers_dict[publisher][series] = []

                publishers_dict[publisher][series].append(
                    {
                        "name": row["name"],
                        "path": row["path"],
                        "size": row["size"],
                        "series": series,
                        "number": row["ci_number"] or "",
                        "year": row["ci_year"] or "",
                        "publisher": publisher,
                    }
                )

            # Convert to nested structure and sort
            groups = []
            for pub_name, series_dict in publishers_dict.items():
                series_list = [
                    {"name": s_name, "count": len(files), "files": files}
                    for s_name, files in series_dict.items()
                ]
                series_list.sort(key=lambda s: s["count"], reverse=True)

                pub_count = sum(s["count"] for s in series_list)
                groups.append(
                    {"name": pub_name, "count": pub_count, "series": series_list}
                )

            groups.sort(key=lambda g: g["count"], reverse=True)
            return {"groups": groups, "total": total, "nested": True}

        else:
            # Single-level grouping by series (for characters/publisher)
            groups_dict = {}
            for row in rows:
                series_name = row["ci_series"] or ""
                if series_name not in groups_dict:
                    groups_dict[series_name] = []

                groups_dict[series_name].append(
                    {
                        "name": row["name"],
                        "path": row["path"],
                        "size": row["size"],
                        "series": series_name,
                        "number": row["ci_number"] or "",
                        "year": row["ci_year"] or "",
                        "publisher": row["ci_publisher"] or "",
                    }
                )

            groups = [
                {"name": name, "count": len(files), "files": files}
                for name, files in groups_dict.items()
            ]
            groups.sort(key=lambda g: g["count"], reverse=True)

            return {"groups": groups, "total": total, "nested": False}

    except Exception as e:
        app_logger.error(f"Failed to get files by metadata grouped: {e}")
        return {"groups": [], "total": 0}


# =============================================================================
# Metadata Browser (faceted, Kavita-style)
# =============================================================================

# Columns we allow filtering/grouping on. Keys are public facet names;
# values are (column, is_list) where is_list means the column is a
# comma-separated list; list-kind facets are answered from
# file_metadata_tags (indexed join), scalar facets from ci_* columns.
_METADATA_FACET_COLUMNS = {
    "publisher":  ("ci_publisher",  False),
    "series":     ("ci_series",     False),
    "writer":     ("ci_writer",     True),
    "penciller":  ("ci_penciller",  True),
    "inker":      ("ci_inker",      True),
    "colorist":   ("ci_colorist",   True),
    "letterer":   ("ci_letterer",   True),
    "coverartist":("ci_coverartist",True),
    "characters": ("ci_characters", True),
    "genre":      ("ci_genre",      True),
}

# Ordered tuple of (kind, source_column) used by the tag populate/backfill
# helpers. `kind` matches the public facet name above.
_TAG_KINDS = [
    ("writer",      "ci_writer"),
    ("penciller",   "ci_penciller"),
    ("inker",       "ci_inker"),
    ("colorist",    "ci_colorist"),
    ("letterer",    "ci_letterer"),
    ("coverartist", "ci_coverartist"),
    ("characters",  "ci_characters"),
    ("genre",       "ci_genre"),
]

# Credit/character/genre columns are comma-separated lists of people or tags;
# external taggers append "[<provider id>]" to each entry. Normalised on every
# write so "Ron Lim" and "Ron Lim [3258]" never fragment into two people.
_NORMALIZED_LIST_COLUMNS = tuple(col for _, col in _TAG_KINDS)

# Scalar (single-value) columns that also carry provider IDs, e.g.
# "Marvel [31]". Not comma-split — a publisher name may contain a comma.
_NORMALIZED_SCALAR_COLUMNS = ("ci_publisher",)

# Every column touched by the credit normalisation, in file_index order.
_NORMALIZED_CI_COLUMNS = _NORMALIZED_LIST_COLUMNS + _NORMALIZED_SCALAR_COLUMNS


def _normalize_ci_value(column, value):
    """Normalise a single ci_* value according to its column's policy."""
    if column in _NORMALIZED_LIST_COLUMNS:
        return normalize_credit_list(value)
    if column in _NORMALIZED_SCALAR_COLUMNS:
        return strip_provider_ids(value)
    return value


def _as_metron_id(value):
    """Coerce a <MetronId> to a positive int, or None when there isn't one.

    Providers hand this over as an int, a string or not at all, and ComicInfo
    round-trips it as text.
    """
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return None
    return parsed if parsed > 0 else None


def _provider_for_index(notes):
    """The ci_provider value to store for ``notes``; None when Notes is absent.

    None (not '') is what lets the UPDATE's COALESCE leave the column alone, so
    the scanner can read the truth out of the XML. A Notes that is present but
    unrecognisable stores '' -- "read it, no provider".
    """
    if notes is None or not str(notes).strip():
        return None
    from core.comicinfo import provider_from_notes
    return provider_from_notes(notes) or ""


def get_files_needing_provider_backfill(limit=1000):
    """Already-scanned comics whose ci_provider has never been read.

    Same shape and reasoning as :func:`get_files_needing_metronid_backfill`:
    each scan writes a provider or '', so the result set shrinks to empty.
    """
    try:
        with db_conn() as conn:
            if not conn:
                return []
            c = conn.cursor()
            c.execute(
                """
                SELECT id, path, modified_at
                FROM file_index
                WHERE type = 'file'
                AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')
                AND has_comicinfo = 1
                AND ci_provider IS NULL
                ORDER BY modified_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [
                {"id": r["id"], "path": r["path"], "modified_at": r["modified_at"]}
                for r in c.fetchall()
            ]
    except Exception as e:
        app_logger.error(f"Failed to get files needing ci_provider backfill: {e}")
        return []


def get_providers_for_paths(paths):
    """Map each path to its stored ci_provider (None = unread, '' = none).

    Paths with no file_index row are absent from the result. Returns None when
    the database cannot be read.
    """
    out = {}
    try:
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            paths = list(paths)
            for i in range(0, len(paths), 500):
                chunk = paths[i:i + 500]
                c.execute(
                    f"SELECT path, has_comicinfo, ci_provider FROM file_index "
                    f"WHERE path IN ({','.join('?' * len(chunk))})",
                    chunk,
                )
                for r in c.fetchall():
                    out[r["path"]] = (
                        "" if not r["has_comicinfo"] else r["ci_provider"]
                    )
        return out
    except Exception as e:
        app_logger.error(f"Failed to read providers for paths: {e}")
        return None


def get_provider_state_for_paths(paths):
    """``{path: (has_comicinfo, ci_provider)}`` for the paths that are indexed.

    Unlike :func:`get_providers_for_paths` this keeps "no ComicInfo.xml" apart
    from "has ComicInfo.xml but no recognisable provider" (``ci_provider ==
    ''``), which is the one state a user may set a provider on. Returns None when
    the database cannot be read.
    """
    out = {}
    try:
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            paths = list(paths)
            for i in range(0, len(paths), 500):
                chunk = paths[i:i + 500]
                c.execute(
                    f"SELECT path, has_comicinfo, ci_provider FROM file_index "
                    f"WHERE path IN ({','.join('?' * len(chunk))})",
                    chunk,
                )
                for r in c.fetchall():
                    out[r["path"]] = (r["has_comicinfo"], r["ci_provider"])
        return out
    except Exception as e:
        app_logger.error(f"Failed to read provider state for paths: {e}")
        return None


def set_ci_provider(path, provider):
    """Record a file's provider in the index, after its Notes were rewritten."""
    try:
        with db_conn() as conn:
            if not conn:
                return False
            c = conn.cursor()
            c.execute("UPDATE file_index SET ci_provider = ? WHERE path = ?",
                      (provider, path))
            conn.commit()
            return c.rowcount > 0
    except Exception as e:
        app_logger.error(f"Failed to set ci_provider for {path}: {e}")
        return False


def _folder_scope_sql(folder, recursive):
    """WHERE fragment + params selecting comics under ``folder``.

    Uses substr, not LIKE: LIKE is case-insensitive and treats % and _ as
    wildcards, and library paths are stored byte-exact.
    """
    prefix = folder.rstrip("/\\") + "/"
    sql = "type = 'file' AND substr(path, 1, ?) = ?"
    params = [len(prefix), prefix]
    if not recursive:
        sql += " AND instr(substr(path, ?), '/') = 0"
        params.append(len(prefix) + 1)
    sql += " AND (LOWER(path) LIKE '%.cbz' OR LOWER(path) LIKE '%.zip')"
    return sql, params


def get_provider_mix(folder, recursive=True):
    """Count the comics under ``folder`` by the provider that tagged them.

    Returns ``{"providers": {id: n}, "untagged": n, "no_xml": n,
    "unscanned": n, "total": n}`` or None when the database cannot be read
    (an empty dict would read as "nothing here").

    * ``untagged`` -- has ComicInfo.xml, no recognisable provider
    * ``no_xml``   -- no ComicInfo.xml at all
    * ``unscanned``-- ci_provider not read yet (the backfill has not got to it)
    """
    try:
        where, params = _folder_scope_sql(folder, recursive)
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            c.execute(
                f"""
                SELECT has_comicinfo, ci_provider, COUNT(*) AS n
                FROM file_index WHERE {where}
                GROUP BY has_comicinfo, ci_provider
                """,
                params,
            )
            mix = {"providers": {}, "untagged": 0, "no_xml": 0, "unscanned": 0, "total": 0}
            for r in c.fetchall():
                n = r["n"]
                mix["total"] += n
                if not r["has_comicinfo"]:
                    mix["no_xml"] += n
                elif r["ci_provider"] is None:
                    mix["unscanned"] += n
                elif r["ci_provider"] == "":
                    mix["untagged"] += n
                else:
                    mix["providers"][r["ci_provider"]] = (
                        mix["providers"].get(r["ci_provider"], 0) + n
                    )
            return mix
    except Exception as e:
        app_logger.error(f"Failed to read provider mix for {folder}: {e}")
        return None


def get_files_by_provider(folder, recursive=True, providers=None,
                          include_untagged=False, exclude_providers=None):
    """Paths under ``folder`` whose ci_provider is in ``providers``.

    ``include_untagged`` also takes files with ComicInfo.xml but no provider.
    ``exclude_providers`` removes some (e.g. the target of a re-tag, so files
    already tagged by it are skipped). Returns None on a read failure.
    """
    try:
        where, params = _folder_scope_sql(folder, recursive)
        where += " AND has_comicinfo = 1"
        clauses = []
        if providers:
            clauses.append(f"ci_provider IN ({','.join('?' * len(providers))})")
            params += list(providers)
        if include_untagged:
            clauses.append("ci_provider = ''")
        if clauses:
            where += " AND (" + " OR ".join(clauses) + ")"
        if exclude_providers:
            where += f" AND COALESCE(ci_provider, '') NOT IN ({','.join('?' * len(exclude_providers))})"
            params += list(exclude_providers)
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            c.execute(f"SELECT path FROM file_index WHERE {where} ORDER BY path", params)
            return [r["path"] for r in c.fetchall()]
    except Exception as e:
        app_logger.error(f"Failed to list files by provider under {folder}: {e}")
        return None


def _normalize_ci_metadata(metadata_dict):
    """Return a copy of a ci_* dict with credit columns provider-ID-stripped.

    Deliberately leaves ci_title / ci_series / ci_number / ci_count /
    ci_volume / ci_year alone: brackets there are part of the real value
    (variant descriptors, bracketed subtitles), and ci_series in particular is
    exact-matched by series_representative_path() and grouped-by in
    metadata_browse(), so rewriting it would silently re-key series.
    """
    out = dict(metadata_dict)
    for col in _NORMALIZED_CI_COLUMNS:
        if col in out:
            out[col] = _normalize_ci_value(col, out[col])
    return out


def _split_tag_values(raw):
    """Split a comma-separated ci_* column into a set of clean tokens.

    Provider IDs ("Ron Lim [3258]") are stripped here as well as at the write
    sites, so the tag table is correct even for rows whose ci_* columns have
    not yet been through the one-time backfill.
    """
    return split_credit_list(raw)


def _sync_tags_for_file(conn, file_path, ci_values):
    """
    Replace the file_metadata_tags rows for `file_path` with tokens derived
    from ci_values (a dict of {ci_column: raw_text}).
    """
    c = conn.cursor()
    c.execute("DELETE FROM file_metadata_tags WHERE file_path = ?", (file_path,))
    rows = []
    for kind, column in _TAG_KINDS:
        raw = ci_values.get(column)
        for v in _split_tag_values(raw):
            rows.append((file_path, kind, v))
    if rows:
        c.executemany(
            "INSERT OR IGNORE INTO file_metadata_tags(file_path, kind, value) VALUES (?, ?, ?)",
            rows,
        )


_backfill_thread = None


def _backfill_file_metadata_tags(conn, chunk_size=500, progress_cb=None):
    """
    Populate file_metadata_tags from the current ci_* columns in file_index.

    Skips files that already have tag rows (so it's safe to re-run and safe
    alongside the metadata scanner, which may be writing concurrently).
    Processes files in chunks and commits between chunks to keep the write
    lock short — other readers stay responsive.
    """
    c = conn.cursor()
    columns = [col for _, col in _TAG_KINDS]
    c.execute(
        "SELECT COUNT(*) FROM file_index WHERE type = 'file'"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM file_metadata_tags WHERE file_path = file_index.path"
        " ) AND ("
        + " OR ".join(col + " IS NOT NULL AND " + col + " != ''" for col in columns)
        + ")"
    )
    remaining = c.fetchone()[0]
    total = 0
    if progress_cb:
        progress_cb(done=0, remaining=remaining)

    while True:
        c.execute(
            "SELECT path, " + ", ".join(columns) +
            " FROM file_index WHERE type = 'file'"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM file_metadata_tags WHERE file_path = file_index.path"
            " ) LIMIT ?",
            (chunk_size,),
        )
        rows = c.fetchall()
        if not rows:
            break

        batch = []
        for row in rows:
            path = row[0]
            for (kind, _), raw in zip(_TAG_KINDS, row[1:]):
                for v in _split_tag_values(raw):
                    batch.append((path, kind, v))
        if batch:
            c.executemany(
                "INSERT OR IGNORE INTO file_metadata_tags(file_path, kind, value) VALUES (?, ?, ?)",
                batch,
            )
        else:
            # No ci_* data on these rows — still need to mark them processed.
            # Insert a sentinel (kind='__none__') so NOT EXISTS short-circuits
            # on the next iteration.
            c.executemany(
                "INSERT OR IGNORE INTO file_metadata_tags(file_path, kind, value) VALUES (?, '__none__', '')",
                [(r[0],) for r in rows],
            )
        conn.commit()
        total += len(batch)
        invalidate_metadata_browser_cache()  # let the UI see progress
        if progress_cb:
            progress_cb(done=total, remaining=max(0, remaining - len(rows)))

    # Clean up any sentinel rows we may have written.
    c.execute("DELETE FROM file_metadata_tags WHERE kind = '__none__'")
    conn.commit()
    app_logger.info(f"file_metadata_tags backfill inserted {total} rows")


def _backfill_normalize_credits(conn, chunk_size=500, progress_cb=None):
    """
    One-shot: strip numeric provider IDs from the credit columns of every
    file_index row, rebuild that row's file_metadata_tags entries, then do the
    same for issues_read. Sets PRAGMA user_version on success.

    Chunked with a monotonic id cursor rather than "re-select rows that still
    match a bracket predicate": rows holding only non-numeric brackets
    ("[uncredited]") keep matching such a predicate after we process them, so
    a predicate-driven loop would never terminate. The id cursor always
    advances, so the pass is finite and resumable.
    """
    c = conn.cursor()
    columns = list(_NORMALIZED_CI_COLUMNS)
    col_sql = ", ".join(columns)

    # Cheap short-circuit: skip the whole file_index walk when no credit
    # column contains a bracket at all. LIKE treats '[' and ']' as ordinary
    # characters (unlike GLOB, which would need the error-prone '*[[]*[]]*'),
    # so '%[%]%' means literally "…[…]…". This still matches "[uncredited]",
    # which is harmless — it just means we walk the table and change nothing.
    bracket_clause = " OR ".join(f"{col} LIKE '%[%]%'" for col in columns)
    c.execute(f"SELECT 1 FROM file_index WHERE {bracket_clause} LIMIT 1")
    has_brackets = c.fetchone() is not None

    changed = emptied = 0
    last_id = 0
    while has_brackets:
        c.execute(
            f"SELECT id, path, {col_sql} FROM file_index"
            " WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, chunk_size),
        )
        rows = c.fetchall()
        if not rows:
            break
        last_id = rows[-1][0]

        for row in rows:
            path = row[1]
            current = dict(zip(columns, row[2:]))
            cleaned = {
                col: _normalize_ci_value(col, current[col]) for col in columns
            }
            # Compare against "" for NULLs so an all-NULL row is not rewritten.
            if all(cleaned[col] == (current[col] or "") for col in columns):
                continue

            c.execute(
                "UPDATE file_index SET "
                + ", ".join(f"{col} = ?" for col in columns)
                + " WHERE id = ?",
                tuple(cleaned[col] for col in columns) + (row[0],),
            )
            changed += 1
            emptied += sum(
                1 for col in columns if current[col] and not cleaned[col]
            )

            # Delete-then-insert is required: file_metadata_tags is
            # WITHOUT ROWID keyed on (file_path, kind, value), so an in-place
            # UPDATE of `value` can collide with an existing row when two
            # dirty spellings normalize to the same name.
            if path:
                _sync_tags_for_file(conn, path, cleaned)

        conn.commit()
        invalidate_metadata_browser_cache()  # let the UI see progress
        if progress_cb:
            progress_cb(done=changed, last_id=last_id)

    # issues_read carries its own copy of the credits (Insights trend counts).
    ir_columns = ["writer", "penciller", "characters", "publisher"]
    ir_changed = 0
    last_id = 0
    while True:
        c.execute(
            "SELECT id, " + ", ".join(ir_columns) + " FROM issues_read"
            " WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, chunk_size),
        )
        rows = c.fetchall()
        if not rows:
            break
        last_id = rows[-1][0]

        for row in rows:
            current = dict(zip(ir_columns, row[1:]))
            cleaned = {
                "writer": normalize_credit_list(current["writer"]),
                "penciller": normalize_credit_list(current["penciller"]),
                "characters": normalize_credit_list(current["characters"]),
                "publisher": strip_provider_ids(current["publisher"]),
            }
            if all(cleaned[col] == (current[col] or "") for col in ir_columns):
                continue
            c.execute(
                "UPDATE issues_read SET "
                + ", ".join(f"{col} = ?" for col in ir_columns)
                + " WHERE id = ?",
                tuple(cleaned[col] for col in ir_columns) + (row[0],),
            )
            ir_changed += 1

        conn.commit()

    # Only now is the migration complete — a crash before this point re-runs it.
    c.execute(f"PRAGMA user_version = {CURRENT_DATA_MIGRATION_VERSION}")
    conn.commit()
    app_logger.info(
        f"Credit normalization backfill: {changed} file_index rows, "
        f"{ir_changed} issues_read rows updated "
        f"({emptied} credit values emptied — they held only a provider ID)"
    )
    return changed, ir_changed


def _start_backfill_tags_async(normalize_credits=False):
    """
    Kick off the background metadata backfills in a daemon thread so app
    startup isn't blocked. Safe to call multiple times — only one thread runs
    at a time and both passes are idempotent.

    The two passes are deliberately serialized in a single thread: they both
    write file_metadata_tags, so running them concurrently would race.
    """
    global _backfill_thread
    if _backfill_thread is not None and _backfill_thread.is_alive():
        return

    def _runner():
        conn = None
        try:
            conn = get_db_connection()
            if not conn:
                app_logger.warning("Backfill: could not open db connection")
                return

            app_logger.info("file_metadata_tags backfill started (background)")
            _backfill_file_metadata_tags(conn)
            app_logger.info("file_metadata_tags backfill finished")

            if normalize_credits:
                app_logger.info("Credit normalization backfill started (background)")
                _backfill_normalize_credits(conn)
                app_logger.info("Credit normalization backfill finished")
        except Exception as e:
            app_logger.error(f"Background metadata backfill failed: {e}")
        finally:
            if conn:
                conn.close()

    _backfill_thread = threading.Thread(
        target=_runner, name="metadata-tags-backfill", daemon=True
    )
    _backfill_thread.start()


# ---- In-memory TTL cache for the metadata browser -------------------------

_MB_CACHE_TTL = 45.0   # seconds
_MB_CACHE_MAX = 256
_mb_cache = {}
_mb_cache_lock = threading.Lock()
_mb_cache_version = 0   # bumped on any file_index mutation


def _mb_cache_key(prefix, *args):
    def norm(v):
        if isinstance(v, dict):
            return tuple(sorted((k, norm(x)) for k, x in v.items()))
        if isinstance(v, (list, tuple, set)):
            return tuple(sorted(norm(x) for x in v))
        return v
    return (prefix, _mb_cache_version) + tuple(norm(a) for a in args)


def _mb_cache_get(key):
    with _mb_cache_lock:
        hit = _mb_cache.get(key)
        if not hit:
            return None
        expires, value = hit
        if expires < time.monotonic():
            _mb_cache.pop(key, None)
            return None
        return value


def _mb_cache_put(key, value):
    with _mb_cache_lock:
        if len(_mb_cache) >= _MB_CACHE_MAX:
            # Evict the closest-to-expiry entry. Cheap and approximate.
            oldest = min(_mb_cache.items(), key=lambda kv: kv[1][0])[0]
            _mb_cache.pop(oldest, None)
        _mb_cache[key] = (time.monotonic() + _MB_CACHE_TTL, value)


def invalidate_metadata_browser_cache():
    """Bump the cache version — call whenever file_index rows change."""
    global _mb_cache_version
    with _mb_cache_lock:
        _mb_cache_version += 1
        _mb_cache.clear()


def _metadata_prefix_clause(allowed_prefixes):
    """Build a (clause, params) restricting file_index.path to the given absolute
    folder prefixes (per-user folder scope). Matches the folder itself and any
    descendant, in both '/' and '\\' separator styles since file_index may hold
    either. Returns (None, []) when unrestricted; ("1=0", []) to match nothing.
    """
    if allowed_prefixes is None:
        return None, []
    if not allowed_prefixes:
        return "1=0", []
    ors, params = [], []
    for p in allowed_prefixes:
        fwd = str(p).replace("\\", "/").rstrip("/")
        back = fwd.replace("/", "\\")
        ors.append("(path = ? OR path LIKE ? OR path = ? OR path LIKE ?)")
        params.extend([fwd, fwd + "/%", back, back + "\\%"])
    return "(" + " OR ".join(ors) + ")", params


# A series entry is (ci_series, ci_publisher, volume). The volume is trimmed
# and NULL is folded into '', so "no volume" is one group and one filter value.
_MB_VOLUME = "TRIM(COALESCE(ci_volume, ''))"


def _mb_volume_order(volume):
    """Sort key putting the volumes of one title in order: 1940, 2011, 2016."""
    volume = str(volume or "")
    return (int(volume) if volume.isdigit() else 0, volume.lower())


def _build_metadata_where(filters, allowed_prefixes=None):
    """
    Build a SQL WHERE clause + params list from a filter dict.

    filters keys:
        publisher, series -> list[str] (scalar IN)
        volume -> str, the ComicInfo <Volume> of one series entry. An absent
            key means no restriction; a present one, '' included, is an exact
            match on the trimmed column, so '' lists only the files that have
            no volume (the untagged entry of a series, not every volume)
        year_from, year_to -> int/str (inclusive range on ci_year)
        search -> str (case-insensitive LIKE on name/ci_series/ci_title)

    allowed_prefixes: per-user folder scope. None => unrestricted;
        [] => match nothing; else restrict path to those subtrees.

    Returns (where_sql, params) where where_sql includes the leading "WHERE".
    Always restricts to comic files (cbz/cbr) in the file_index.
    """
    clauses = [
        "type = 'file'",
        "(LOWER(name) LIKE '%.cbz' OR LOWER(name) LIKE '%.cbr')",
    ]
    params = []

    prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
    if prefix_clause is not None:
        clauses.append(prefix_clause)
        params.extend(prefix_params)

    for facet, column in (("publisher", "ci_publisher"), ("series", "ci_series")):
        values = filters.get(facet) if filters else None
        if not values:
            continue
        if isinstance(values, str):
            values = [values]
        cleaned = [v for v in values if v not in (None, "")]
        if not cleaned:
            continue
        placeholders = ",".join("?" * len(cleaned))
        clauses.append(column + " IN (" + placeholders + ")")
        params.extend(cleaned)

    if filters and filters.get("volume") is not None:
        clauses.append(_MB_VOLUME + " = ?")
        params.append(str(filters["volume"]).strip())

    if filters:
        yf = filters.get("year_from")
        yt = filters.get("year_to")
        if yf not in (None, ""):
            clauses.append("CAST(ci_year AS INTEGER) >= ?")
            params.append(int(yf))
        if yt not in (None, ""):
            clauses.append("CAST(ci_year AS INTEGER) <= ?")
            params.append(int(yt))

        search = filters.get("search")
        if search:
            clauses.append(
                "(LOWER(name) LIKE ? OR LOWER(COALESCE(ci_series,'')) LIKE ?"
                " OR LOWER(COALESCE(ci_title,'')) LIKE ?)"
            )
            pat = f"%{search.lower()}%"
            params.extend([pat, pat, pat])

    return "WHERE " + " AND ".join(clauses), params


# The A-Z bar on /library filters on the grouped column, so a letter is applied
# here, before LIMIT/OFFSET: filtering the loaded page in the browser showed
# only the matches that happened to be on that page. '#' is everything that
# does not start with an ASCII letter, as on /collection and /pull-list.
_MB_FIRST_CHAR = "UPPER(SUBSTR(TRIM({col}), 1, 1))"


def _mb_letter_clause(column, letter):
    """(sql, params) restricting `column` to one A-Z bar letter, or ("", [])."""
    if not letter:
        return "", []
    first = _MB_FIRST_CHAR.format(col=column)
    if letter == "#":
        return " AND NOT (" + first + " BETWEEN 'A' AND 'Z')", []
    if len(letter) == 1 and "A" <= letter.upper() <= "Z":
        return " AND " + first + " = ?", [letter.upper()]
    return "", []


def _mb_letters(c, column, where_sql, params, filters, allowed_prefixes):
    """Every first letter present across all pages, '#' first (as every letter bar orders them).

    Cached apart from the page: the letters do not depend on offset, limit,
    sort or the letter itself, and the browse cache key holds all four, so
    every page turn would otherwise rescan the filtered file_index for the
    same list. where_sql/params are built from (filters, allowed_prefixes),
    so those two and the column are the whole key.
    """
    cache_key = _mb_cache_key("letters", column, filters, allowed_prefixes)
    cached = _mb_cache_get(cache_key)
    if cached is not None:
        return list(cached)
    first = _MB_FIRST_CHAR.format(col=column)
    c.execute(
        "SELECT DISTINCT CASE WHEN " + first + " BETWEEN 'A' AND 'Z'"
        " THEN " + first + " ELSE '#' END AS l"
        " FROM file_index " + where_sql +
        " AND " + column + " IS NOT NULL AND TRIM(" + column + ") != ''",
        params,
    )
    # '#' sorts before 'A', so a plain sort puts it first.
    letters = sorted(r["l"] for r in c.fetchall())
    _mb_cache_put(cache_key, tuple(letters))
    return letters


def metadata_browse(axis, filters, sort="alpha", offset=0, limit=50,
                    allowed_prefixes=None):
    """
    Return the grid payload for the metadata browser. Cached in-memory with
    a short TTL; invalidated whenever file_index rows change.

    allowed_prefixes applies per-user folder scope (None = unrestricted, [] =
    nothing); it is part of the cache key so scoped users don't share aggregates.

    axis='publisher' -> grouped by ci_publisher (publisher tiles)
    axis='series'    -> grouped by ci_series, ci_publisher and the ComicInfo
                        volume (series cards): "Batman" 1940, 2011 and 2016
                        are three entries, and the files of a series with no
                        volume are one more, with volume ''. Each item carries
                        `volume`; pass it back as filters['volume'] with
                        `series` to list that entry's issues alone
    axis='year'      -> grouped by decade, or by year when year_from/year_to
                        already span a single decade; a `series` filter
                        forces issue rows.
    axis='issue'     -> flat list of issue files

    sort: 'alpha' | 'count' | 'year' | 'recent'

    filters['letter'] ('A'-'Z' or '#') narrows the publisher, series and issue
    levels by first character, before paging. `letters` in the result lists
    every first letter present across all pages (ignoring the letter itself),
    so the A-Z bar does not depend on which page is loaded; the year levels
    have no letters.
    `all_total` is the total with neither the search nor the letter applied,
    so the page can say "Showing 3 of 76 publishers". It comes from the server
    on every load rather than being remembered by the page, so files indexed
    since the page opened are counted; it is cached like any browse result.
    Returns {items, total, all_total, level, letters}
    """
    out = _metadata_browse_page(axis, filters, sort, offset, limit, allowed_prefixes)
    filters = filters or {}
    if not (filters.get("search") or filters.get("letter")):
        return dict(out, all_total=out.get("total", 0))
    base = {k: v for k, v in filters.items() if k not in ("search", "letter")}
    # One row is enough for a total; the sort does not change it.
    whole = _metadata_browse_page(axis, base, "alpha", 0, 1, allowed_prefixes)
    return dict(out, all_total=whole.get("total", 0))


def _metadata_browse_page(axis, filters, sort, offset, limit, allowed_prefixes):
    """One page of metadata_browse, without `all_total` (see there)."""
    filters = dict(filters or {})
    letter = filters.pop("letter", None) or ""
    cache_key = _mb_cache_key(
        "browse", axis, filters, letter, sort, offset, limit, allowed_prefixes)
    cached = _mb_cache_get(cache_key)
    if cached is not None:
        return cached
    try:
        conn = get_db_connection()
        if not conn:
            return {"items": [], "total": 0, "level": "issue"}
        c = conn.cursor()

        # When a single series is selected we always drop to issue rows.
        series_selected = filters.get("series")
        if series_selected and axis != "issue":
            axis = "issue"

        if axis == "issue":
            where_sql, params = _build_metadata_where(filters, allowed_prefixes)
            letters = _mb_letters(c, "name", where_sql, params,
                                  filters, allowed_prefixes)
            l_sql, l_params = _mb_letter_clause("name", letter)
            where_sql, params = where_sql + l_sql, params + l_params
            c.execute(
                "SELECT COUNT(*) AS n FROM file_index " + where_sql, params
            )
            total = c.fetchone()["n"]

            order = "ci_series COLLATE NOCASE, CAST(ci_number AS INTEGER), ci_number, name COLLATE NOCASE"
            if sort == "recent":
                order = "first_indexed_at DESC, name COLLATE NOCASE"
            elif sort == "year":
                order = "CAST(ci_year AS INTEGER) DESC, ci_series COLLATE NOCASE, CAST(ci_number AS INTEGER)"
            c.execute(
                "SELECT name, path, size, ci_title, ci_series, ci_number,"
                " " + _MB_VOLUME + " AS volume,"
                " ci_year, ci_publisher, has_comicinfo, ci_writer, ci_summary"
                " FROM file_index " + where_sql +
                " ORDER BY " + order + " LIMIT ? OFFSET ?",
                params + [limit, offset],
            )
            items = []
            for r in c.fetchall():
                items.append({
                    "name": r["name"],
                    "path": r["path"],
                    "size": r["size"] or 0,
                    "title": r["ci_title"] or "",
                    "series": r["ci_series"] or "",
                    "number": r["ci_number"] or "",
                    "volume": r["volume"] or "",
                    "year": r["ci_year"] or "",
                    "publisher": r["ci_publisher"] or "",
                    "has_comicinfo": r["has_comicinfo"],
                    "writer": r["ci_writer"] or "",
                    "summary": r["ci_summary"] or "",
                })
            conn.close()
            out = {"items": items, "total": total, "level": "issue",
                   "letters": letters}
            _mb_cache_put(cache_key, out)
            return out

        if axis == "publisher":
            column = "ci_publisher"
            where_sql, params = _build_metadata_where(filters, allowed_prefixes)
            letters = _mb_letters(c, column, where_sql, params,
                                  filters, allowed_prefixes)
            l_sql, l_params = _mb_letter_clause(column, letter)
            where_sql, params = where_sql + l_sql, params + l_params
            c.execute(
                "SELECT " + column + " AS v, COUNT(*) AS n,"
                " MIN(path) AS cover_path"
                " FROM file_index " + where_sql +
                " AND " + column + " IS NOT NULL AND TRIM(" + column + ") != ''"
                " GROUP BY " + column,
                params,
            )
            rows = c.fetchall()
            total = len(rows)
            order_key = {
                "alpha": lambda r: (r["v"] or "").lower(),
                "count": lambda r: -r["n"],
                "year":  lambda r: (r["v"] or "").lower(),
                "recent": lambda r: (r["v"] or "").lower(),
            }.get(sort, lambda r: (r["v"] or "").lower())
            rows = sorted(rows, key=order_key)
            sliced = rows[offset: offset + limit]
            items = [
                {
                    "value": r["v"],
                    "name": r["v"],
                    "count": r["n"],
                    "cover_path": r["cover_path"],
                }
                for r in sliced
            ]
            conn.close()
            out = {"items": items, "total": total, "level": "publisher",
                   "letters": letters}
            _mb_cache_put(cache_key, out)
            return out

        if axis == "series":
            where_sql, params = _build_metadata_where(filters, allowed_prefixes)
            letters = _mb_letters(c, "ci_series", where_sql, params,
                                  filters, allowed_prefixes)
            l_sql, l_params = _mb_letter_clause("ci_series", letter)
            where_sql, params = where_sql + l_sql, params + l_params
            c.execute(
                "SELECT ci_series AS v, ci_publisher AS publisher,"
                " " + _MB_VOLUME + " AS volume,"
                " COUNT(*) AS n, MIN(CAST(ci_year AS INTEGER)) AS year,"
                " MIN(path) AS cover_path"
                " FROM file_index " + where_sql +
                " AND ci_series IS NOT NULL AND TRIM(ci_series) != ''"
                " GROUP BY ci_series, ci_publisher, " + _MB_VOLUME,
                params,
            )
            rows = c.fetchall()
            total = len(rows)
            def by_name(r):
                return ((r["v"] or "").lower(), _mb_volume_order(r["volume"]),
                        r["year"] or 0)

            order_key = {
                "alpha": by_name,
                "count": lambda r: -r["n"],
                "year":  lambda r: -(r["year"] or 0),
                "recent": lambda r: -(r["year"] or 0),
            }.get(sort, by_name)
            rows = sorted(rows, key=order_key)
            sliced = rows[offset: offset + limit]
            items = [
                {
                    "value": r["v"],
                    "name": r["v"],
                    "publisher": r["publisher"] or "",
                    "volume": r["volume"] or "",
                    "count": r["n"],
                    "year": r["year"] or "",
                    "cover_path": r["cover_path"],
                }
                for r in sliced
            ]
            conn.close()
            out = {"items": items, "total": total, "level": "series",
                   "letters": letters}
            _mb_cache_put(cache_key, out)
            return out

        if axis == "year":
            where_sql, params = _build_metadata_where(filters, allowed_prefixes)
            yf = filters.get("year_from")
            yt = filters.get("year_to")
            single_decade = (
                yf not in (None, "") and yt not in (None, "")
                and (int(yt) // 10) == (int(yf) // 10)
            )
            if single_decade:
                bucket_sql = "CAST(ci_year AS INTEGER)"
                level = "year"
            else:
                bucket_sql = "(CAST(ci_year AS INTEGER) / 10) * 10"
                level = "decade"
            c.execute(
                "SELECT " + bucket_sql + " AS v, COUNT(*) AS n,"
                " MIN(path) AS cover_path"
                " FROM file_index " + where_sql +
                " AND ci_year IS NOT NULL AND ci_year != ''"
                " GROUP BY v ORDER BY v DESC",
                params,
            )
            rows = c.fetchall()
            total = len(rows)
            if sort == "count":
                rows = sorted(rows, key=lambda r: -r["n"])
            elif sort == "alpha":
                rows = sorted(rows, key=lambda r: r["v"] or 0)
            sliced = rows[offset: offset + limit]
            items = []
            for r in sliced:
                val = r["v"]
                label = f"{val}s" if level == "decade" else str(val)
                items.append({
                    "value": val,
                    "name": label,
                    "count": r["n"],
                    "cover_path": r["cover_path"],
                })
            conn.close()
            out = {"items": items, "total": total, "level": level,
                   "letters": []}
            _mb_cache_put(cache_key, out)
            return out

        conn.close()
        return {"items": [], "total": 0, "level": "issue"}
    except Exception as e:
        app_logger.error(f"metadata_browse failed (axis={axis}): {e}")
        return {"items": [], "total": 0, "level": axis}


# =============================================================================
# Filesystem-axis browsing for /api/v1/library/* (mirrors /api/browse layout)
# =============================================================================


def _prefix_range_bounds(path_prefix):
    """
    Return ((lo, hi), (lo_alt, hi_alt)) tuples for path-prefix range scans.

    SQLite's `LIKE 'prefix%'` does NOT use a regular index unless
    `case_sensitive_like = ON`, which the project does not set globally.
    A literal range scan (`path >= lo AND path < hi`) on a non-collated index
    DOES work and is orders of magnitude faster on large libraries.

    file_index may store paths with either '/' or '\\' separators depending
    on the platform that populated it, so we return both variants.

    For separator '/' (0x2F) the next codepoint is '0' (0x30).
    For separator '\\' (0x5C) the next codepoint is ']' (0x5D).
    """
    base = path_prefix.rstrip("/").rstrip("\\")
    fwd_lo = base + "/"
    fwd_hi = base + "0"
    bck_lo = base + "\\"
    bck_hi = base + "]"
    return (fwd_lo, fwd_hi), (bck_lo, bck_hi)


def _batch_count_comics_under(conn, paths):
    """
    Return {path: comic_count} for each subtree path.

    One range-scan query per path — the path predicate sits in the WHERE
    clause so SQLite can use idx_file_index_path. On a 1M-row file_index a
    typical series subtree reads ~200 rows instead of the whole table.
    """
    if not paths:
        return {}

    counts = {}
    c = conn.cursor()
    for p in paths:
        (fwd_lo, fwd_hi), (bck_lo, bck_hi) = _prefix_range_bounds(p)
        c.execute(
            """
            SELECT COUNT(*) FROM file_index
            WHERE ((path >= ? AND path < ?) OR (path >= ? AND path < ?))
              AND type = 'file'
              AND (LOWER(name) LIKE '%.cbz' OR LOWER(name) LIKE '%.cbr')
            """,
            (fwd_lo, fwd_hi, bck_lo, bck_hi),
        )
        row = c.fetchone()
        counts[p] = (row[0] if row else 0) or 0
    return counts


def _batch_has_top_level_comics(conn, paths):
    """
    Return {path: bool} indicating whether each path has at least one direct
    CBZ/CBR child (parent = path, type='file'). Distinct from
    _batch_count_comics_under, which is recursive.

    Used by filesystem_browse_series to detect nested-only series — series
    folders whose comics live entirely in volume subfolders.
    """
    if not paths:
        return {}
    out = {}
    chunk_size = 100
    c = conn.cursor()
    for i in range(0, len(paths), chunk_size):
        chunk = paths[i: i + chunk_size]
        placeholders = ",".join(["?"] * len(chunk))
        c.execute(
            f"SELECT parent FROM file_index "
            f"WHERE type = 'file' AND parent IN ({placeholders}) "
            f"AND (LOWER(name) LIKE '%.cbz' OR LOWER(name) LIKE '%.cbr') "
            f"GROUP BY parent",
            chunk,
        )
        present = {row["parent"] for row in c.fetchall()}
        for p in chunk:
            out[p] = p in present
    return out


def _batch_subdirectories(conn, paths):
    """
    Return {path: [subdir_name, ...]} for each parent path.

    Single-roundtrip lookup of direct child directories. Used for volume
    detection on nested series.
    """
    if not paths:
        return {}
    out = {p: [] for p in paths}
    chunk_size = 100
    c = conn.cursor()
    for i in range(0, len(paths), chunk_size):
        chunk = paths[i: i + chunk_size]
        placeholders = ",".join(["?"] * len(chunk))
        c.execute(
            f"SELECT parent, name FROM file_index "
            f"WHERE type = 'directory' AND parent IN ({placeholders})",
            chunk,
        )
        for row in c.fetchall():
            out.setdefault(row["parent"], []).append(row["name"])
    return out


def filesystem_browse_publishers(data_dir, offset=0, limit=50):
    """
    Direct child directories of `data_dir` from file_index, with a recursive
    comic-file count for each. Returns the same envelope as metadata_browse:
        {"items": [{name, path, has_thumbnail, count}], "total": N}

    Cached via the metadata-browser TTL cache, which is invalidated whenever
    file_index mutates (see invalidate_metadata_browser_cache callers).
    """
    if not data_dir:
        return {"items": [], "total": 0, "level": "publisher"}
    cache_key = _mb_cache_key("fs_publishers", data_dir)
    cached = _mb_cache_get(cache_key)
    if cached is not None:
        items = cached
    else:
        try:
            directories, _files = get_directory_children(data_dir)
            conn = get_db_connection()
            counts = {}
            if conn:
                try:
                    counts = _batch_count_comics_under(
                        conn, [d["path"] for d in directories]
                    )
                finally:
                    conn.close()
            items = [
                {
                    # `value` matches metadata-axis semantics so the same
                    # client model deserialises both modes. The folder name
                    # round-trips back as the next-level `?publisher=` /
                    # `?series=` parameter; `path` is also exposed for
                    # clients that want unambiguous identification.
                    "value": d["name"],
                    "name": d["name"],
                    "path": d["path"],
                    "has_thumbnail": d.get("has_thumbnail", False),
                    "count": counts.get(d["path"], 0),
                }
                for d in directories
            ]
            items.sort(key=lambda r: (r["name"] or "").lower())
            _mb_cache_put(cache_key, items)
        except Exception as e:
            app_logger.error(f"filesystem_browse_publishers failed: {e}")
            return {"items": [], "total": 0, "level": "publisher"}
    total = len(items)
    return {
        "items": items[offset: offset + limit],
        "total": total,
        "level": "publisher",
    }


def compute_volumes_for_paths(folder_paths):
    """
    For each folder path, return its volume subfolder names if and only if:
      - the folder has no top-level CBZ/CBR files of its own, AND
      - every comic-bearing direct subdirectory itself has top-level CBZ/CBR
        files (i.e. all comic-bearing children are leaves).

    A publisher folder whose series include a mix of multi-volume and flat
    layouts will fail the second condition (its multi-volume series children
    are non-leaf), so publishers are not mis-labelled as multi-volume series.

    Returns: {folder_path: [volume_name, ...]} (sorted case-insensitively).
    Paths with no volumes are omitted from the dict.

    Per-path results are cached for `_MB_CACHE_TTL` seconds via the shared
    metadata-browser cache; mutations to file_index call
    invalidate_metadata_browser_cache() which clears these entries.

    Used by filesystem_browse_series and the /library/to-read endpoint to
    surface the same volume metadata in both places.
    """
    out = {}
    if not folder_paths:
        return out
    uncached = []
    seen = set()
    for p in folder_paths:
        if not p or p in seen:
            continue
        seen.add(p)
        cached = _mb_cache_get(_mb_cache_key("vols_for_path", p))
        if cached is None:
            uncached.append(p)
        elif cached:
            out[p] = cached
    if not uncached:
        return out
    conn = get_db_connection()
    if not conn:
        return out
    fresh = {}
    try:
        counts = _batch_count_comics_under(conn, uncached)
        nested_candidates = [p for p in uncached if counts.get(p, 0) > 0]
        top_counts = _batch_has_top_level_comics(conn, nested_candidates)
        nested_only = [
            p for p in nested_candidates
            if not top_counts.get(p)
        ]
        subdir_map = _batch_subdirectories(conn, nested_only)
        candidate_volume_paths = []
        candidate_index = {}
        for parent_path, names in subdir_map.items():
            for name in names:
                vol_path = os.path.join(parent_path, name)
                candidate_volume_paths.append(vol_path)
                candidate_index[vol_path] = (parent_path, name)
        volume_counts = _batch_count_comics_under(
            conn, candidate_volume_paths
        )
        volume_top_counts = _batch_has_top_level_comics(
            conn, candidate_volume_paths
        )
        per_parent = {}
        for vol_path, (parent_path, name) in candidate_index.items():
            if volume_counts.get(vol_path, 0) > 0:
                per_parent.setdefault(parent_path, []).append(
                    (name, bool(volume_top_counts.get(vol_path)))
                )
        for parent_path, entries in per_parent.items():
            if entries and all(is_leaf for _name, is_leaf in entries):
                names = sorted(
                    (name for name, _ in entries),
                    key=lambda n: (n or "").lower(),
                )
                fresh[parent_path] = names
    finally:
        conn.close()
    for p in uncached:
        # Cache empty list as the "computed: no volumes" sentinel so repeat
        # calls skip the work; truthy entries propagate to the response.
        _mb_cache_put(_mb_cache_key("vols_for_path", p), fresh.get(p, []))
    out.update(fresh)
    return out


def filesystem_browse_series(publisher_path, offset=0, limit=50):
    """Direct child directories of a publisher folder. Cached, batched counts.

    Each item carries a `volumes` field when the series folder has no
    top-level CBZ/CBR files but contains subfolders that recursively hold
    comics. The field is omitted for flat single-volume series.
    """
    if not publisher_path:
        return {"items": [], "total": 0, "level": "series"}
    cache_key = _mb_cache_key("fs_series", publisher_path)
    cached = _mb_cache_get(cache_key)
    if cached is not None:
        items = cached
    else:
        try:
            directories, _files = get_directory_children(publisher_path)
            series_paths = [d["path"] for d in directories]
            counts = {}
            conn = get_db_connection()
            if conn:
                try:
                    counts = _batch_count_comics_under(conn, series_paths)
                finally:
                    conn.close()
            volumes_by_series = compute_volumes_for_paths(series_paths)
            items = []
            for d in directories:
                # `value` matches metadata-axis semantics so the same
                # client model deserialises both modes. The folder name
                # round-trips back as the next-level `?publisher=` /
                # `?series=` parameter; `path` is also exposed for
                # clients that want unambiguous identification.
                item = {
                    "value": d["name"],
                    "name": d["name"],
                    "path": d["path"],
                    "has_thumbnail": d.get("has_thumbnail", False),
                    "count": counts.get(d["path"], 0),
                }
                vols = volumes_by_series.get(d["path"])
                if vols:
                    item["volumes"] = vols
                items.append(item)
            items.sort(key=lambda r: (r["name"] or "").lower())
            _mb_cache_put(cache_key, items)
        except Exception as e:
            app_logger.error(f"filesystem_browse_series failed: {e}")
            return {"items": [], "total": 0, "level": "series"}
    total = len(items)
    return {
        "items": items[offset: offset + limit],
        "total": total,
        "level": "series",
    }


def filesystem_browse_issues(series_path, offset=0, limit=50):
    """
    Direct CBZ/CBR/PDF children of a series folder, joined to file_index for
    the canonical id. Returns shape compatible with /issue/<id>/* endpoints.
    """
    if not series_path:
        return {"items": [], "total": 0, "level": "issue"}
    try:
        _dirs, files = get_directory_children(series_path)
        comic_files = [
            f for f in files
            if (f.get("name") or "").lower().endswith((".cbz", ".cbr", ".pdf"))
        ]
        comic_files.sort(key=lambda r: (r.get("name") or "").lower())

        # Map paths → file_index.id in a single query.
        id_map = {}
        if comic_files:
            conn = get_db_connection()
            if conn:
                try:
                    placeholders = ",".join(["?"] * len(comic_files))
                    paths = [f["path"] for f in comic_files]
                    c = conn.cursor()
                    c.execute(
                        f"SELECT id, path FROM file_index WHERE path IN ({placeholders})",
                        paths,
                    )
                    for row in c.fetchall():
                        id_map[row["path"]] = row["id"]
                finally:
                    conn.close()

        items = [
            {
                "id": id_map.get(f["path"]),
                "name": f["name"],
                "path": f["path"],
                "size": f.get("size", 0),
                "has_comicinfo": f.get("has_comicinfo"),
            }
            for f in comic_files
        ]
        total = len(items)
        return {
            "items": items[offset: offset + limit],
            "total": total,
            "level": "issue",
        }
    except Exception as e:
        app_logger.error(f"filesystem_browse_issues failed: {e}")
        return {"items": [], "total": 0, "level": "issue"}


def series_representative_path(series, publisher=None, allowed_prefixes=None):
    """Find a representative file path for a series (earliest issue).

    allowed_prefixes applies per-user folder scope so the cover doesn't leak a
    path from a folder the user can't see (None = unrestricted, [] = nothing).
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        where = ["type = 'file'", "ci_series = ?"]
        params = [series]
        if publisher:
            where.append("ci_publisher = ?")
            params.append(publisher)
        prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
        if prefix_clause is not None:
            where.append(prefix_clause)
            params.extend(prefix_params)
        c.execute(
            "SELECT path FROM file_index WHERE " + " AND ".join(where) +
            " ORDER BY CAST(ci_number AS INTEGER), ci_number, name COLLATE NOCASE"
            " LIMIT 1",
            params,
        )
        row = c.fetchone()
        conn.close()
        return row["path"] if row else None
    except Exception as e:
        app_logger.error(f"series_representative_path failed: {e}")
        return None


def is_issue_read(issue_path, user_id=None):
    """
    Check if an issue has been read by the current (or given) user.

    Args:
        issue_path: Full path to the issue file

    Returns:
        True if read, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM issues_read WHERE issue_path = ? AND user_id = ?",
            (issue_path, uid),
        )
        result = c.fetchone()
        conn.close()

        return result is not None

    except Exception as e:
        app_logger.error(f"Failed to check if issue is read '{issue_path}': {e}")
        return False


def get_issue_read_date(issue_path, user_id=None):
    """
    Get the date an issue was read by the current (or given) user.

    Args:
        issue_path: Full path to the issue file

    Returns:
        Read date as string, or None if not read or on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT read_at FROM issues_read WHERE issue_path = ? AND user_id = ?",
            (issue_path, uid),
        )
        result = c.fetchone()
        conn.close()

        return result["read_at"] if result else None

    except Exception as e:
        app_logger.error(f"Failed to get read date for issue '{issue_path}': {e}")
        return None


# =============================================================================
# To Read Functions
# =============================================================================


def add_to_read(path, item_type="file", user_id=None):
    """
    Add an item to the current (or given) user's 'to read' list.

    Args:
        path: Full path to the file or folder
        item_type: 'file' or 'folder'

    Returns:
        True on success, False on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            INSERT OR IGNORE INTO to_read (user_id, path, type)
            VALUES (?, ?, ?)
        """,
            (uid, path, item_type),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Added to 'to read': {path} ({item_type})")
        return True

    except Exception as e:
        app_logger.error(f"Failed to add to 'to read' '{path}': {e}")
        return False


def remove_to_read(path, user_id=None):
    """
    Remove an item from the current (or given) user's 'to read' list.

    Args:
        path: Full path to the file or folder

    Returns:
        True on success, False on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "DELETE FROM to_read WHERE path = ? AND user_id = ?", (path, uid)
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Removed from 'to read': {path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to remove from 'to read' '{path}': {e}")
        return False


def compute_display_name(path):
    """
    Compute a display name from a path.
    If the folder name is a version pattern (v2024, v2023, etc.),
    prepend the parent folder name.

    Example: /data/Image/Geiger/v2024 -> "Geiger v2024"
    """
    # Get the folder/file name from path
    name = os.path.basename(path.rstrip("/"))

    # Check if name matches version pattern (v followed by 4 digits)
    if re.match(r"^v\d{4}$", name, re.IGNORECASE):
        # Get parent folder name
        parent_path = os.path.dirname(path.rstrip("/"))
        parent_name = os.path.basename(parent_path)
        if parent_name and parent_name != "data":
            return f"{parent_name} {name}"

    return name


def get_to_read_items(limit=None, user_id=None):
    """
    Get all 'to read' items for the current (or given) user.

    Args:
        limit: Optional limit on number of items returned

    Returns:
        List of dicts with path, type, name, created_at keys, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        if limit:
            c.execute(
                "SELECT path, type, created_at FROM to_read WHERE user_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (uid, limit),
            )
        else:
            c.execute(
                "SELECT path, type, created_at FROM to_read WHERE user_id = ? "
                "ORDER BY created_at DESC",
                (uid,),
            )

        results = []
        for row in c.fetchall():
            item = dict(row)
            # Compute display name from path
            item["name"] = compute_display_name(item["path"])
            results.append(item)

        conn.close()

        return results

    except Exception as e:
        app_logger.error(f"Failed to get 'to read' items: {e}")
        return []


def get_to_read_items_paginated(offset=0, limit=50, user_id=None):
    """
    Paginated sibling of get_to_read_items — returns (rows, total).
    """
    try:
        conn = get_db_connection()
        if not conn:
            return [], 0

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM to_read WHERE user_id = ?", (uid,))
        total = c.fetchone()[0] or 0

        c.execute(
            """
            SELECT path, type, created_at FROM to_read
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (uid, limit, offset),
        )
        rows = []
        for row in c.fetchall():
            item = dict(row)
            item["name"] = compute_display_name(item["path"])
            rows.append(item)

        conn.close()
        return rows, total

    except Exception as e:
        app_logger.error(f"Failed to get paginated 'to read' items: {e}")
        return [], 0


def is_to_read(path, user_id=None):
    """
    Check if an item is in the current (or given) user's 'to read' list.

    Args:
        path: Full path to the file or folder

    Returns:
        True if in list, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM to_read WHERE path = ? AND user_id = ?", (path, uid)
        )
        result = c.fetchone()
        conn.close()

        return result is not None

    except Exception as e:
        app_logger.error(f"Failed to check 'to read' status for '{path}': {e}")
        return False


# =============================================================================
# To Read — Reading Lists
# =============================================================================


def reading_list_exists(list_id):
    """Cheap existence check for a reading list id."""
    conn = get_db_connection()
    if not conn:
        return False

    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM reading_lists WHERE id = ?", (list_id,))
        return c.fetchone() is not None

    except Exception as e:
        app_logger.error(f"Failed to check reading list {list_id} exists: {e}")
        return False
    finally:
        conn.close()


def add_reading_list_to_read(list_id, user_id=None):
    """
    Bookmark a reading list into the current (or given) user's 'want to read'.

    Also the opt-in that surfaces the list's next unread issue in On the Stack
    (see get_reading_list_stack_items).

    Returns:
        True on success, False on error
    """
    conn = get_db_connection()
    if not conn:
        return False

    # try/finally: an unknown list_id trips the foreign key (OR IGNORE does not
    # swallow FK violations), and a connection left open by the error path holds
    # the database file on Windows.
    try:
        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            INSERT OR IGNORE INTO reading_list_to_read (user_id, reading_list_id)
            VALUES (?, ?)
        """,
            (uid, list_id),
        )

        conn.commit()

        app_logger.info(f"Added reading list {list_id} to 'want to read'")
        return True

    except Exception as e:
        app_logger.error(f"Failed to add reading list {list_id} to 'want to read': {e}")
        return False
    finally:
        conn.close()


def remove_reading_list_to_read(list_id, user_id=None):
    """
    Remove a reading list from the current (or given) user's 'want to read'.

    Returns:
        True on success, False on error
    """
    conn = get_db_connection()
    if not conn:
        return False

    try:
        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "DELETE FROM reading_list_to_read WHERE reading_list_id = ? AND user_id = ?",
            (list_id, uid),
        )

        conn.commit()

        app_logger.info(f"Removed reading list {list_id} from 'want to read'")
        return True

    except Exception as e:
        app_logger.error(
            f"Failed to remove reading list {list_id} from 'want to read': {e}"
        )
        return False
    finally:
        conn.close()


def get_to_read_reading_lists(user_id=None):
    """
    Get the reading lists the current (or given) user has bookmarked, shaped for
    the Want to Read dashboard cards.

    Same aggregate as get_reading_lists_page() so the card matches the Reading
    Lists page: entry_count/read_count (read_count scoped to this user) plus a
    cover stack.

    Returns:
        List of dicts with id, name, covers, entry_count, read_count, added_at
    """
    conn = get_db_connection()
    if not conn:
        return []

    try:
        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            SELECT rl.id, rl.name, rl.thumbnail_path, rl.tags,
                   COUNT(DISTINCT rle.id) as entry_count,
                   COUNT(DISTINCT ir.id) as read_count,
                   t.created_at as added_at
            FROM reading_list_to_read t
            JOIN reading_lists rl ON rl.id = t.reading_list_id
            LEFT JOIN reading_list_entries rle ON rl.id = rle.reading_list_id
            LEFT JOIN issues_read ir
                   ON COALESCE(rle.manual_override_path, rle.matched_file_path) = ir.issue_path
                  AND ir.user_id = ?
            WHERE t.user_id = ?
            GROUP BY rl.id
            ORDER BY t.created_at DESC
        """,
            (uid, uid),
        )

        lists = [dict(row) for row in c.fetchall()]

        import json

        for lst in lists:
            lst["covers"] = _reading_list_covers(c, lst["id"], lst["thumbnail_path"])
            try:
                lst["tags"] = json.loads(lst.get("tags") or "[]")
            except (json.JSONDecodeError, TypeError):
                lst["tags"] = []

        return lists

    except Exception as e:
        app_logger.error(f"Failed to get 'want to read' reading lists: {e}")
        return []
    finally:
        conn.close()


def is_reading_list_to_read(list_id, user_id=None):
    """Check whether a reading list is in the user's 'want to read'."""
    conn = get_db_connection()
    if not conn:
        return False

    try:
        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM reading_list_to_read WHERE reading_list_id = ? AND user_id = ?",
            (list_id, uid),
        )
        return c.fetchone() is not None

    except Exception as e:
        app_logger.error(
            f"Failed to check 'want to read' status for reading list {list_id}: {e}"
        )
        return False
    finally:
        conn.close()


# =============================================================================
# Stats Cache Functions
# =============================================================================


def get_cached_stats(key):
    """
    Get cached stats by key.

    Args:
        key: Cache key (e.g., 'library_stats', 'file_type_distribution')

    Returns:
        Cached value (parsed from JSON) or None if not found
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute("SELECT value FROM stats_cache WHERE key = ?", (key,))
        row = c.fetchone()
        conn.close()

        if row:
            return json.loads(row["value"])
        return None

    except Exception as e:
        app_logger.error(f"Failed to get cached stats for '{key}': {e}")
        return None


def save_cached_stats(key, value):
    """
    Save stats to cache.

    Args:
        key: Cache key
        value: Value to cache (will be JSON-encoded)

    Returns:
        True if successful, False otherwise
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT OR REPLACE INTO stats_cache (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """,
            (key, json.dumps(value)),
        )

        conn.commit()
        conn.close()

        app_logger.debug(f"Saved stats cache for: {key}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save stats cache for '{key}': {e}")
        return False


def clear_stats_cache():
    """
    Clear all cached stats.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM stats_cache")

        conn.commit()
        count = c.rowcount
        conn.close()

        app_logger.info(f"Cleared stats cache ({count} entries)")
        return True

    except Exception as e:
        app_logger.error(f"Failed to clear stats cache: {e}")
        return False


def clear_stats_cache_keys(keys):
    """
    Clear specific cache keys while preserving others.

    Args:
        keys: List of cache keys to invalidate (e.g., ['library_stats', 'reading_history'])

    Returns:
        True if successful, False otherwise
    """
    if not keys:
        return True

    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        placeholders = ",".join("?" * len(keys))
        c.execute("DELETE FROM stats_cache WHERE key IN (" + placeholders + ")", keys)

        conn.commit()
        count = c.rowcount
        conn.close()

        app_logger.info(f"Cleared stats cache keys {keys} ({count} entries)")
        return True

    except Exception as e:
        app_logger.error(f"Failed to clear stats cache keys {keys}: {e}")
        return False


def clear_stats_cache_prefix(prefix):
    """Delete all stats_cache rows whose key starts with ``prefix``.

    Used to invalidate a single user's namespaced reading caches (keys shaped
    ``u{uid}:...``) after they mark/unmark/hide an issue.
    """
    if not prefix:
        return False
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute("DELETE FROM stats_cache WHERE key LIKE ? ESCAPE '\\'",
                  (prefix.replace("%", "\\%").replace("_", "\\_") + "%",))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to clear stats cache prefix '{prefix}': {e}")
        return False


# =============================================================================
# Folder Thumbnail Pins (per-folder cover override)
# =============================================================================
#
# A pin names one comic as a folder's *primary* cover. Every thumbnail style
# honours it: it is the whole image in Single, the front card in Fanned and
# Cascade, and the top-left tile in the 2x2 Mosaic. Without a pin the folder
# falls back to the alphabetical pick in
# core.folder_thumbnails.select_cover_files.
#
# Both paths are stored exactly as the caller supplied them -- see the table
# definition above.


def get_folder_pin(folder_path):
    """Return the comic pinned as this folder's cover, or None."""
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            "SELECT comic_path FROM folder_thumbnail_pins WHERE folder_path = ?",
            (folder_path,),
        )
        row = c.fetchone()
        conn.close()

        return row["comic_path"] if row else None

    except Exception as e:
        app_logger.error(f"Failed to get folder thumbnail pin for '{folder_path}': {e}")
        return None


def set_folder_pin(folder_path, comic_path):
    """Pin ``comic_path`` as ``folder_path``'s cover. Returns True on success."""
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT OR REPLACE INTO folder_thumbnail_pins
                (folder_path, comic_path, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """,
            (folder_path, comic_path),
        )

        conn.commit()
        conn.close()
        return True

    except Exception as e:
        app_logger.error(f"Failed to set folder thumbnail pin for '{folder_path}': {e}")
        return False


def delete_folder_pin(folder_path):
    """Drop a folder's pin so it falls back to automatic cover selection."""
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            "DELETE FROM folder_thumbnail_pins WHERE folder_path = ?", (folder_path,)
        )

        conn.commit()
        conn.close()
        return True

    except Exception as e:
        app_logger.error(
            f"Failed to delete folder thumbnail pin for '{folder_path}': {e}"
        )
        return False


# =============================================================================
# User Preferences (key-value store for user settings)
# =============================================================================


def get_user_preference(key, default=None):
    """
    Get a user preference by key.

    Args:
        key: Preference key (e.g., 'dashboard_order', 'dashboard_hidden')
        default: Default value if key not found

    Returns:
        Stored value (parsed from JSON) or default if not found
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return default

        c = conn.cursor()
        c.execute("SELECT value FROM user_preferences WHERE key = ?", (key,))
        row = c.fetchone()
        conn.close()

        if row:
            return json.loads(row["value"])
        return default

    except Exception as e:
        app_logger.error(f"Failed to get user preference '{key}': {e}")
        return default


def set_user_preference(key, value, category="general"):
    """
    Save a user preference.

    Args:
        key: Preference key
        value: Value to store (will be JSON-encoded)
        category: Category for grouping preferences (e.g., 'dashboard', 'ui')

    Returns:
        True if successful, False otherwise
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT OR REPLACE INTO user_preferences (key, value, category, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """,
            (key, json.dumps(value), category),
        )

        conn.commit()
        conn.close()

        app_logger.debug(f"Saved user preference: {key}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save user preference '{key}': {e}")
        return False


# =============================================================================
# Per-user settings (personal overrides of the global user_preferences values)
# =============================================================================
#
# user_preferences is a single global key/value store. user_settings layers a
# per-user override on top of it, so the same key resolves as:
#
#     user_settings[user_id][key]  ->  user_preferences[key]  ->  default
#          personal override            owner's site default
#
# Deleting the personal row is how "use the site default" is expressed; there is
# no sentinel value. Values are JSON-encoded exactly as in user_preferences so a
# value is byte-compatible between the two tables — the same caller reads either.


_UNSET = object()


def get_user_setting_override(key, user_id=None, default=None):
    """Return this user's personal override for ``key``, without falling back.

    Use this (not get_user_setting) when you need to distinguish "the user chose
    this" from "the user is following the site default" — the settings UI shows
    that distinction, and the theme context processor uses it to skip a second
    lookup on the hot path.
    """
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return default

        c = conn.cursor()
        c.execute(
            "SELECT value FROM user_settings WHERE user_id = ? AND key = ?",
            (_resolve_user_id(user_id), key),
        )
        row = c.fetchone()
        conn.close()

        if row:
            return json.loads(row["value"])
        return default

    except Exception as e:
        app_logger.error(f"Failed to get user setting override '{key}': {e}")
        return default


def get_user_setting(key, default=None, user_id=None):
    """Resolve ``key`` for a user: personal override, else site default, else
    ``default``.

    ``user_id`` defaults to the request's user (see _resolve_user_id), which in
    implicit-owner mode is the owner — single-user installs keep one coherent
    identity.

    A corrupt/undecodable personal row falls through to the global value rather
    than to ``default``. This is deliberately unlike get_user_preference (which
    returns its default on any error): a broken override must not mask the
    owner's site default.
    """
    override = get_user_setting_override(key, user_id=user_id, default=_UNSET)
    if override is not _UNSET:
        return override
    return get_user_preference(key, default=default)


def set_user_setting(key, value, user_id=None):
    """Store a personal override for ``key``. Returns True on success."""
    try:
        import json

        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT OR REPLACE INTO user_settings (user_id, key, value, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """,
            (_resolve_user_id(user_id), key, json.dumps(value)),
        )

        conn.commit()
        conn.close()
        return True

    except Exception as e:
        app_logger.error(f"Failed to save user setting '{key}': {e}")
        return False


def delete_user_setting(key, user_id=None):
    """Drop a personal override so the user follows the site default again."""
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            "DELETE FROM user_settings WHERE user_id = ? AND key = ?",
            (_resolve_user_id(user_id), key),
        )

        conn.commit()
        conn.close()
        return True

    except Exception as e:
        app_logger.error(f"Failed to delete user setting '{key}': {e}")
        return False


# =============================================================================
# API Token (long-lived bearer token for the /api/v1/* mobile/desktop client)
# =============================================================================


# The legacy global token is stored as ``sha256:<hex digest>``, never as the
# token itself, exactly like the per-user api_tokens rows. The prefix is what
# makes the one-time migration idempotent: a stored value without it is a
# plaintext token from an older release (or written straight to the
# preference), and is hashed on read as well, so it keeps working before the
# migration has run.
LEGACY_TOKEN_DIGEST_PREFIX = "sha256:"


def _legacy_digest_of(stored):
    """The sha256 hex digest for a stored ``api_token`` value, or None."""
    if not stored or not isinstance(stored, str):
        return None
    if stored.startswith(LEGACY_TOKEN_DIGEST_PREFIX):
        return stored[len(LEGACY_TOKEN_DIGEST_PREFIX):] or None
    return _hash_token(stored)


def get_api_token_digest():
    """The sha256 digest of the legacy global API token, or None when unset.

    The token itself is not stored and cannot be read back: compare a
    presented token by hashing it (``_hash_token``).
    """
    return _legacy_digest_of(get_user_preference("api_token", default=None))


def rotate_api_token():
    """
    Generate a fresh API token, persist only its digest, and return the token.
    Overwrites any existing token (used to revoke old clients). The return
    value is the one and only time the token is available in plain text.
    """
    import secrets

    token = secrets.token_urlsafe(32)
    if not set_user_preference(
        "api_token", LEGACY_TOKEN_DIGEST_PREFIX + _hash_token(token),
        category="security",
    ):
        raise RuntimeError("could not save the API token")
    return token


def migrate_legacy_api_token_to_digest():
    """Replace a plaintext legacy ``api_token`` with its digest, once.

    Idempotent: a value already carrying ``LEGACY_TOKEN_DIGEST_PREFIX`` is
    left alone, so it can never be hashed twice. Clients holding the token
    keep working, because the bearer check hashes what they present. Returns
    True when a value was converted.
    """
    stored = get_user_preference("api_token", default=None)
    if not stored or not isinstance(stored, str):
        return False
    if stored.startswith(LEGACY_TOKEN_DIGEST_PREFIX):
        return False
    if set_user_preference(
        "api_token", LEGACY_TOKEN_DIGEST_PREFIX + _hash_token(stored),
        category="security",
    ):
        app_logger.info("Stored the legacy API token as a hash")
        return True
    return False


_API_BROWSE_MODES = ("metadata", "filesystem")


def get_api_browse_mode():
    """
    Return the saved /api/v1/library/* browse mode. One of {'metadata',
    'filesystem'}. Defaults to 'metadata' (the original behaviour) when
    nothing is persisted.
    """
    raw = get_user_preference("api_browse_mode", default="metadata")
    if isinstance(raw, str):
        raw = raw.lower()
    return raw if raw in _API_BROWSE_MODES else "metadata"


def set_api_browse_mode(mode):
    """Persist the API browse mode. Returns True on success, False on invalid input."""
    if not isinstance(mode, str) or mode.lower() not in _API_BROWSE_MODES:
        return False
    return set_user_preference("api_browse_mode", mode.lower(), category="security")


# =============================================================================
# Users, roles & per-user API tokens (multi-user support)
# =============================================================================


def _hash_token(token):
    """Return the sha256 hex digest used to store/look up an API token.

    We never persist the plaintext token; only this digest lands in the
    api_tokens table, so a DB leak can't be replayed against the API.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_user(username, password=None, role="reader", display_name=None,
                email=None, needs_setup=0, auth_source="local"):
    """Insert a user and return the new user's id (or None on failure).

    ``password`` is hashed with werkzeug when provided; pass None to create a
    passwordless placeholder (e.g. the first-run owner awaiting setup).
    """
    from werkzeug.security import generate_password_hash

    conn = get_db_connection()
    if not conn:
        return None
    try:
        pw_hash = generate_password_hash(password) if password else None
        c = conn.cursor()
        c.execute(
            """
            INSERT INTO users (username, password_hash, role, display_name,
                               email, needs_setup, auth_source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (username, pw_hash, role, display_name, email,
             1 if needs_setup else 0, auth_source or "local"),
        )
        conn.commit()
        return c.lastrowid
    except sqlite3.IntegrityError as e:
        app_logger.warning(f"create_user('{username}') failed: {e}")
        return None
    except Exception as e:
        app_logger.error(f"create_user('{username}') error: {e}")
        return None
    finally:
        conn.close()


def get_user_by_id(user_id):
    """Return a user row as a dict, or None if not found."""
    if user_id is None:
        return None
    conn = get_db_connection()
    if not conn:
        return None
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = c.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_user_by_username(username):
    """Return a user row as a dict (case-insensitive), or None."""
    if not username:
        return None
    conn = get_db_connection()
    if not conn:
        return None
    try:
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,))
        row = c.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count_users():
    """Return the total number of user accounts.

    Always returns a non-negative int — 0 when the users table doesn't exist
    yet, the DB is unavailable/corrupt, or the count can't be determined. This
    runs on every request (via the auth gate), so it must never raise.
    """
    conn = get_db_connection()
    if not conn:
        return 0
    try:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM users")
        row = c.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0  # table missing, DB corrupt, or unexpected shape
    finally:
        try:
            conn.close()
        except Exception:
            pass


# The last answer accounts_require_login() actually read from the database.
# Process-local on purpose: it is only a fallback for a read that failed, never
# a cache, so nothing has to invalidate it -- every successful read replaces it.
_accounts_require_login_last = False


def accounts_require_login():
    """Whether the ``users`` table alone turns login on.

    True when any account holds a password (``password_hash`` neither NULL nor
    empty -- the first-run placeholder owner is stored with NULL), or when more
    than one account exists. A password means login: an owner who set one is
    asked for it even while theirs is the only account.

    This runs on every request (core.auth.is_login_required), so it is one
    aggregate over a table of a handful of rows -- the same single query the
    old ``count_users() > 1`` made. It is deliberately not cached: a stale
    "open" answer after a password is set is exactly the hole being closed,
    and the users table is also replaced wholesale by a database restore.

    Never raises. A missing ``users`` table means no accounts (open, as
    before). Any other failure -- the database unavailable, locked or corrupt
    -- answers with the last value this process read, so an install with a
    password does not fall open for the length of a corruption episode.
    """
    global _accounts_require_login_last
    try:
        with db_conn() as conn:
            if not conn:
                return _accounts_require_login_last
            c = conn.cursor()
            c.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN password_hash IS NOT "
                "NULL AND password_hash != '' THEN 1 ELSE 0 END), 0) FROM users"
            )
            row = c.fetchone()
        total, with_password = (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return False
        return _accounts_require_login_last
    except Exception:
        return _accounts_require_login_last
    answer = total > 1 or with_password > 0
    _accounts_require_login_last = answer
    return answer


def accounts_have_password():
    """True when at least one active account could use the login form.

    Asked only by the login page while single sign-on is on, to choose between
    the form and a "sign in through your proxy" notice. A failed read answers
    True: the form is the harmless one of the two to show by mistake.
    """
    try:
        with db_conn() as conn:
            if not conn:
                return True
            row = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_active = 1 AND "
                "password_hash IS NOT NULL AND password_hash != ''"
            ).fetchone()
        return bool(row and row[0])
    except Exception:
        return True


def count_owners_who_can_sign_in():
    """Return how many Store Owners could actually satisfy a login prompt.

    An account can sign in only if it is active and holds a password hash, so
    a first-run placeholder owner (needs_setup, password_hash NULL) counts for
    nothing. Owners specifically, not any account: a reader who can log in
    leaves /config, user management and first-run setup all unreachable, which
    is the lock-out worth reporting.

    Used by the startup lock-out diagnostic; like count_users() this must never
    raise, and it returns 0 when the table or DB is unavailable.
    """
    conn = get_db_connection()
    if not conn:
        return 0
    try:
        c = conn.cursor()
        c.execute(
            "SELECT COUNT(*) FROM users "
            "WHERE role = 'owner' AND is_active = 1 "
            "AND password_hash IS NOT NULL AND password_hash != ''"
        )
        row = c.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0  # table missing, DB corrupt, or unexpected shape
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_owner_user():
    """Return the Store Owner account (lowest-id 'owner' role), or None.

    Used as the implicit identity when login is not required — the app runs
    as the owner so single-user installs behave exactly as before.
    """
    conn = get_db_connection()
    if not conn:
        return None
    try:
        c = conn.cursor()
        c.execute(
            "SELECT * FROM users WHERE role = 'owner' ORDER BY id LIMIT 1"
        )
        row = c.fetchone()
        return dict(row) if row else None
    except Exception:
        return None  # table missing or DB unavailable/corrupt
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _resolve_user_id(user_id):
    """Return the user id that owns this request's personal data.

    - An explicit ``user_id`` always wins.
    - Otherwise, inside a request, use ``g.current_user`` (set by the auth gate,
      or by the /api/v1 token hook).
    - Outside a request (background jobs, CLI) or before any user exists, fall
      back to the Store Owner, then to 1. This keeps single-user installs and
      pre-multi-user callers writing/reading the owner's data transparently.
    """
    if user_id is not None:
        return user_id
    try:
        from flask import g, has_request_context

        if has_request_context():
            user = getattr(g, "current_user", None)
            if user:
                return user["id"]
    except Exception:
        pass
    owner = get_owner_user()
    return owner["id"] if owner else 1


def current_user_id():
    """Public: the user id owning this request's personal data (see
    _resolve_user_id). Safe to call from models/ and background code."""
    return _resolve_user_id(None)


_DUMMY_PASSWORD_HASH = None
_DUMMY_PASSWORD_HASH_LOCK = threading.Lock()


def _dummy_password_hash():
    """A hash of a random secret, made once with the same method and cost
    ``create_user`` / ``set_user_password`` use (werkzeug's default), so
    checking a password against it costs what checking a real one does.

    Made lazily rather than at import: hashing is deliberately slow, and import
    time is inside gunicorn's worker boot budget.
    """
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        import secrets
        from werkzeug.security import generate_password_hash

        with _DUMMY_PASSWORD_HASH_LOCK:
            if _DUMMY_PASSWORD_HASH is None:
                _DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))
    return _DUMMY_PASSWORD_HASH


def verify_password(username, password):
    """Return the user dict if the credentials are valid and the account is
    active, else None.

    Every path does one password-hash check, so the response time does not
    say whether the username exists: an unknown user, or an account with no
    password yet (the first-run placeholder), is checked against a dummy hash.
    A disabled account is checked against its real hash and then refused, so
    it looks exactly like a wrong password.
    """
    from werkzeug.security import check_password_hash

    password = password or ""
    user = get_user_by_username(username)
    stored = user.get("password_hash") if user else None
    if not stored:
        check_password_hash(_dummy_password_hash(), password)
        return None
    if not check_password_hash(stored, password):
        return None
    if not user.get("is_active"):
        return None
    return user


def set_user_password(user_id, password):
    """Hash and store a new password, clearing the needs_setup flag."""
    from werkzeug.security import generate_password_hash

    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE users SET password_hash = ?, needs_setup = 0 WHERE id = ?",
            (generate_password_hash(password), user_id),
        )
        conn.commit()
        return c.rowcount > 0
    finally:
        conn.close()


def update_last_login(user_id):
    """Stamp last_login_at = now for the given user."""
    conn = get_db_connection()
    if not conn:
        return
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE users SET last_login_at = CURRENT_TIMESTAMP WHERE id = ?",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()


def create_api_token(user_id, name=None):
    """Generate a per-user bearer token, store only its hash, and return the
    plaintext token (shown to the user exactly once)."""
    import secrets

    token = secrets.token_urlsafe(32)
    conn = get_db_connection()
    if not conn:
        return None
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO api_tokens (user_id, token_hash, name) VALUES (?, ?, ?)",
            (user_id, _hash_token(token), name),
        )
        conn.commit()
        return token
    finally:
        conn.close()


def get_user_by_token_hash(token_hash):
    """Resolve an API token hash to its owning (active) user dict, or None.

    Also stamps last_used_at on the token for audit/last-seen.
    """
    conn = get_db_connection()
    if not conn:
        return None
    try:
        c = conn.cursor()
        c.execute(
            """
            SELECT u.*
            FROM api_tokens t
            JOIN users u ON u.id = t.user_id
            WHERE t.token_hash = ? AND u.is_active = 1
            """,
            (token_hash,),
        )
        row = c.fetchone()
        if not row:
            return None
        c.execute(
            "UPDATE api_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE token_hash = ?",
            (token_hash,),
        )
        conn.commit()
        return dict(row)
    finally:
        conn.close()


def has_api_tokens():
    """True if any per-user API token exists (used to decide API-enabled)."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM api_tokens LIMIT 1")
        return c.fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def list_api_tokens(user_id):
    """Return a user's tokens (metadata only — never the plaintext or hash)."""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        c = conn.cursor()
        c.execute(
            "SELECT id, name, created_at, last_used_at FROM api_tokens "
            "WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        )
        return [dict(r) for r in c.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def delete_api_token(token_id, user_id=None):
    """Delete a token by id, optionally constrained to a user. Returns True if
    a row was removed."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        if user_id is None:
            c.execute("DELETE FROM api_tokens WHERE id = ?", (token_id,))
        else:
            c.execute(
                "DELETE FROM api_tokens WHERE id = ? AND user_id = ?",
                (token_id, user_id),
            )
        conn.commit()
        return c.rowcount > 0
    finally:
        conn.close()


def get_user_library_ids(user_id):
    """Return the set of library ids a user has been granted access to."""
    conn = get_db_connection()
    if not conn:
        return set()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT library_id FROM library_permissions WHERE user_id = ?",
            (user_id,),
        )
        return {r[0] for r in c.fetchall()}
    finally:
        conn.close()


def user_has_library(user_id, library_id):
    """True if the user has an explicit grant for this library."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute(
            "SELECT 1 FROM library_permissions WHERE user_id = ? AND library_id = ?",
            (user_id, library_id),
        )
        return c.fetchone() is not None
    finally:
        conn.close()


def set_user_libraries(user_id, library_ids):
    """Replace a user's library grants with the given iterable of library ids."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute("DELETE FROM library_permissions WHERE user_id = ?", (user_id,))
        c.executemany(
            "INSERT OR IGNORE INTO library_permissions (user_id, library_id) VALUES (?, ?)",
            [(user_id, int(lib_id)) for lib_id in library_ids],
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_user_folder_paths(user_id):
    """Return the sorted list of folder paths a user has been granted.

    A grant covers the folder and every descendant. See
    core/auth.py.folder_access_level for how these are enforced.
    """
    conn = get_db_connection()
    if not conn:
        return []
    try:
        c = conn.cursor()
        c.execute(
            "SELECT folder_path FROM user_folder_permissions"
            " WHERE user_id = ? ORDER BY folder_path",
            (user_id,),
        )
        return [r[0] for r in c.fetchall()]
    finally:
        conn.close()


def set_user_folders(user_id, paths):
    """Replace a user's folder grants with the given iterable of absolute paths.

    Paths are normalised and de-duplicated before storage. Mirrors
    set_user_libraries (delete-then-insert replace).
    """
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute("DELETE FROM user_folder_permissions WHERE user_id = ?", (user_id,))
        rows, seen = [], set()
        for p in paths or []:
            if not p:
                continue
            norm = os.path.normpath(str(p))
            if norm in seen:
                continue
            seen.add(norm)
            rows.append((user_id, norm))
        c.executemany(
            "INSERT OR IGNORE INTO user_folder_permissions (user_id, folder_path)"
            " VALUES (?, ?)",
            rows,
        )
        conn.commit()
        return True
    finally:
        conn.close()


_USER_PUBLIC_COLUMNS = (
    "id, username, role, display_name, email, is_active, needs_setup, "
    "created_at, last_login_at, auth_source"
)


def list_users():
    """Return all users as dicts (never includes password_hash)."""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        c = conn.cursor()
        c.execute(f"SELECT {_USER_PUBLIC_COLUMNS} FROM users ORDER BY id")
        return [dict(r) for r in c.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def count_owners():
    """Number of active Store Owner accounts (guards last-owner removal)."""
    conn = get_db_connection()
    if not conn:
        return 0
    try:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM users WHERE role = 'owner' AND is_active = 1")
        return c.fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def update_user(user_id, role=None, display_name=None, email=None,
                is_active=None, username=None, needs_setup=None):
    """Patch a user's fields. Only non-None args are applied. Returns True if a
    row was updated (False on no-op or a username-uniqueness collision)."""
    fields, values = [], []
    if username is not None:
        fields.append("username = ?")
        values.append(username)
    if role is not None:
        fields.append("role = ?")
        values.append(role)
    if display_name is not None:
        fields.append("display_name = ?")
        values.append(display_name)
    if email is not None:
        fields.append("email = ?")
        values.append(email)
    if is_active is not None:
        fields.append("is_active = ?")
        values.append(1 if is_active else 0)
    if needs_setup is not None:
        fields.append("needs_setup = ?")
        values.append(1 if needs_setup else 0)
    if not fields:
        return False

    conn = get_db_connection()
    if not conn:
        return False
    try:
        values.append(user_id)
        c = conn.cursor()
        c.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
        conn.commit()
        return c.rowcount > 0
    except sqlite3.IntegrityError as e:
        app_logger.warning(f"update_user({user_id}) failed: {e}")
        return False
    finally:
        conn.close()


def delete_user(user_id):
    """Delete a user (cascades to library_permissions / api_tokens). Returns
    True if a row was removed."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        c = conn.cursor()
        c.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        return c.rowcount > 0
    finally:
        conn.close()


def adopt_env_credentials_for_placeholder_owner():
    """Give a passwordless placeholder owner the CLU_USERNAME/CLU_PASSWORD
    credentials, when they are set (idempotent; runs at startup).

    seed_owner_if_needed() reads those env vars only on a database with no
    users at all, so an install whose owner is still the first-run placeholder
    cannot use them to get back in. That install can be locked out with no way
    to authenticate: login is required — because the env gate is set, or
    because a second account exists — while the only account that could satisfy
    it has no password, and /setup-owner is behind the same gate.

    Adopting the credentials here is the way back in, and it opens no door that
    was not already open: setting them takes control of the container
    environment, which already implies full access to this database.
    """
    owner = get_owner_user()
    if not owner or not owner.get("needs_setup"):
        return  # a configured owner keeps the credentials they already have

    username = os.environ.get("CLU_USERNAME", "").strip()
    password = os.environ.get("CLU_PASSWORD", "")
    if not username or not password:
        # Report the actual lock-out, not a proxy for it. "Login is on" is
        # is_login_required(): the users table alone misses the env gate, which can
        # be on with a single user, and which reads the raw env values rather
        # than the stripped ones above. "No owner can get in" is a count of
        # *owners* holding a usable password — get_owner_user() returns the
        # lowest-id owner, so a second, configured owner keeps the install
        # administrable and there is nothing to report, while a reader who can
        # log in does not (it leaves /config and user management unreachable).
        from core.auth import is_login_required  # local: core.auth imports us

        from core import sso  # local: keeps this module free of it at import

        # With single sign-on the owner signs in through the proxy and needs
        # no password, so there is nothing to report.
        if (is_login_required() and not sso.is_enabled()
                and count_owners_who_can_sign_in() == 0):
            # Say so at startup rather than leaving the operator to guess from
            # a login screen that rejects every password.
            app_logger.error(
                "The Store Owner account has no password and this install "
                "requires login: nobody can sign in as Store Owner. Set "
                "CLU_USERNAME and CLU_PASSWORD and restart to give the owner "
                "credentials."
            )
        return

    clash = get_user_by_username(username)
    if clash and clash["id"] != owner["id"]:
        app_logger.warning(
            f"CLU_USERNAME '{username}' belongs to another account; applying "
            f"CLU_PASSWORD to the Store Owner under its own username "
            f"'{owner['username']}'"
        )
    else:
        if update_user(owner["id"], username=username):
            owner = get_owner_user()
        else:
            # update_user swallows its own write failures, so without this the
            # rename is lost silently and the operator is told to log in under
            # a username the account never got.
            app_logger.warning(
                f"Could not apply CLU_USERNAME '{username}' to the Store "
                f"Owner; keeping its existing username '{owner['username']}'"
            )

    # Report the outcome, not the attempt. Both writers return False on a
    # failure they have already swallowed, and an operator recovering a
    # locked-out install reads the success line as confirmation: they restart,
    # are rejected at the login form again, and have nothing to go on.
    if not set_user_password(owner["id"], password):  # also clears needs_setup
        app_logger.error(
            f"Failed to apply CLU_PASSWORD to the Store Owner "
            f"'{owner['username']}'; the account still has no password and "
            "nobody can sign in. Check the logs above for a database error."
        )
        return

    app_logger.info(
        f"Store Owner '{owner['username']}' adopted the credentials from "
        "CLU_USERNAME/CLU_PASSWORD (the account had none)"
    )


def seed_owner_if_needed():
    """Ensure a Store Owner account exists (idempotent; runs at startup).

    - If any users already exist, only adopt CLU_USERNAME/CLU_PASSWORD onto a
      placeholder owner that still has no password (see
      adopt_env_credentials_for_placeholder_owner).
    - Else if CLU_USERNAME/CLU_PASSWORD are set, migrate them into a hashed
      owner account.
    - Else create a passwordless placeholder owner (needs_setup=1) so
      user_id=1 exists for data backfill; the first-run setup screen will set
      real credentials.

    Finally, migrate any existing global api_token into the owner's api_tokens
    row so the current mobile client keeps working.
    """
    if count_users() > 0:
        adopt_env_credentials_for_placeholder_owner()
        return

    username = os.environ.get("CLU_USERNAME", "").strip()
    password = os.environ.get("CLU_PASSWORD", "")

    if username and password:
        owner_id = create_user(username, password=password, role="owner")
        app_logger.info(
            f"Seeded Store Owner '{username}' from CLU_USERNAME/CLU_PASSWORD env vars"
        )
    else:
        owner_id = create_user(
            "owner", password=None, role="owner",
            display_name="Store Owner", needs_setup=1,
        )
        app_logger.info(
            "Seeded placeholder Store Owner (needs_setup); first-run setup will "
            "set credentials"
        )

    if not owner_id:
        app_logger.error("seed_owner_if_needed: failed to create owner account")
        return

    # Migrate the legacy global API token so the existing client keeps working.
    legacy_digest = get_api_token_digest()
    if legacy_digest:
        conn = get_db_connection()
        if conn:
            try:
                c = conn.cursor()
                c.execute(
                    "INSERT OR IGNORE INTO api_tokens (user_id, token_hash, name) "
                    "VALUES (?, ?, ?)",
                    (owner_id, legacy_digest, "Migrated global token"),
                )
                conn.commit()
                app_logger.info("Migrated global API token to the Store Owner account")
            finally:
                conn.close()


# =============================================================================
# Reading Positions (bookmark reading progress in comics)
# =============================================================================


# NOTE ON PATH IDENTITY
# ``reading_positions.comic_path`` is matched with a byte-exact SQL '=' and is
# joined against ``file_index.path`` (see get_continue_reading_items, and
# _progress_map_for_paths in routes/api_v1.py). ``file_index.path`` stores the
# OS-native path verbatim, so do NOT normalise separators or case here: doing it
# on one side of those comparisons silently breaks every join. Keep the two
# tables spelling paths identically instead. The two real sources of divergence
# are handled elsewhere:
#   - clients must send the indexed path (routes/collection.py emits it, and
#     static/js/collection.js consumes it, rather than re-joining dir + name);
#   - renames/moves/conversions are followed by move_path_references().


def save_reading_position(comic_path, page_number, total_pages=None, time_spent=0,
                          user_id=None):
    """
    Save or update reading position for a comic (per user).

    Args:
        comic_path: Full path to the comic file
        page_number: Current page number (1-indexed, matching what the reader
            displays; page 1 is the first page)
        total_pages: Total pages in the comic (optional)
        time_spent: Total time spent reading in seconds (optional)

    Returns:
        True if successful, False otherwise
    """
    # db_conn(), not close() inside the try: an exception after the first
    # write would abandon the connection with its implicit transaction open,
    # holding the WAL write lock until the cyclic GC runs (#723).
    try:
        with db_conn() as conn:
            if not conn:
                return False

            uid = _resolve_user_id(user_id)
            c = conn.cursor()
            c.execute(
                """
                INSERT OR REPLACE INTO reading_positions (user_id, comic_path, page_number, total_pages, updated_at, time_spent)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, ?)
            """,
                (uid, comic_path, page_number, total_pages, time_spent),
            )

            conn.commit()

        app_logger.debug(f"Saved reading position: {comic_path} at page {page_number}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save reading position for '{comic_path}': {e}")
        return False


# Every table below stores an absolute path as a bare string, with no foreign
# key to file_index, so a rename orphans each of them independently. The tuple
# is (table, column, needs_or_replace).
#
# OR REPLACE is only for the three tables with a uniqueness constraint on the
# path -- reading_positions UNIQUE(user_id, comic_path), issues_read.issue_path
# UNIQUE, file_metadata_tags PRIMARY KEY(file_path, kind, value). Renaming onto
# a path that already has rows there raises IntegrityError, which aborts the
# caller's whole transaction -- including the file_index rename it was there to
# perform. reading_list_entries and reading_lists have no such constraint, and
# writing OR REPLACE on them would read as though they did.
_PATH_REFERENCE_COLUMNS = (
    ("file_metadata_tags", "file_path", True),
    ("reading_positions", "comic_path", True),
    ("issues_read", "issue_path", True),
    # No uniqueness on the path: a comic has one row per sitting.
    ("reading_sessions", "comic_path", False),
    ("reading_list_entries", "matched_file_path", False),
    ("reading_list_entries", "manual_override_path", False),
    ("reading_lists", "thumbnail_path", False),
)


def move_path_references(old_path, new_path, is_dir=False, conn=None):
    """Follow a rename/move/conversion everywhere a path is stored as a string.

    This is the one body for "the file moved, follow it". It covers per-user
    reading data (``reading_positions``, ``issues_read``), the metadata
    browser's tag table, and the reading-list mappings -- ``matched_file_path``,
    ``manual_override_path`` and the list's own ``thumbnail_path``.

    Reading lists are why the manual column is here as well as the auto one.
    ``core.reading_list_match.rematch_entries`` deliberately skips an entry with
    a ``manual_override_path`` -- a hand-picked mapping is the user's answer,
    not the matcher's -- so a manual mapping broken by a rename can never heal
    itself. Following the path is the only thing that fixes it.

    Args:
        old_path: Path before the move.
        new_path: Path after the move.
        is_dir: Rewrite every descendant path under ``old_path`` instead of a
            single file (used for folder renames).
        conn: An open connection to run inside. When given, this function
            neither commits nor closes -- the caller owns both. Passing the
            caller's own connection is mandatory from inside an open write
            transaction: a second connection would block on the WAL writer lock
            for the full busy_timeout and then fail, on every rename.

    Returns:
        True on success, False if the update could not be applied. Never raises
        -- a rename must not fail because of bookkeeping.
    """
    if not old_path or not new_path or old_path == new_path:
        return False

    owns_conn = conn is None
    try:
        if owns_conn:
            conn = get_db_connection()
            if not conn:
                return False

        c = conn.cursor()

        if is_dir:
            # The trailing slash matters: "{old}%" would also rewrite a sibling
            # like /data/Batman Beyond when moving /data/Batman.
            params = (new_path, len(old_path) + 1, f"{old_path}/%")
        else:
            params = (new_path, old_path)

        moved = 0
        for table, column, or_replace in _PATH_REFERENCE_COLUMNS:
            verb = "UPDATE OR REPLACE" if or_replace else "UPDATE"
            if is_dir:
                sql = (
                    f"{verb} {table} SET {column} = ? || SUBSTR({column}, ?) "
                    f"WHERE {column} LIKE ?"
                )
            else:
                sql = f"{verb} {table} SET {column} = ? WHERE {column} = ?"
            c.execute(sql, params)
            moved += c.rowcount

        if is_dir:
            # Folder art is keyed on the folder itself as well as everything
            # under it, so this one takes the exact path too (the generic loop
            # above only rewrites descendants). Escaped, unlike the loop, so
            # "/data/X_Men" does not take "/data/X-Men" with it. OR REPLACE:
            # a destination that already had art keeps the moved art, and the
            # displaced file is left for folder_art.prune_orphans.
            c.execute(
                "UPDATE OR REPLACE folder_art SET folder_path = "
                "CASE WHEN folder_path = ? THEN ? ELSE ? || SUBSTR(folder_path, ?) END "
                "WHERE folder_path = ? OR folder_path LIKE ? ESCAPE '\\'",
                (old_path, new_path, new_path, len(old_path) + 1,
                 old_path, _like_prefix(old_path)),
            )
            moved += c.rowcount

        if owns_conn:
            conn.commit()
            conn.close()

        if moved:
            app_logger.debug(
                f"Moved {moved} path reference(s): {old_path} -> {new_path}"
            )
        return True

    except Exception as e:
        if owns_conn and conn:
            try:
                conn.close()
            except Exception:
                pass
        app_logger.error(
            f"Failed to move path references '{old_path}' -> '{new_path}': {e}"
        )
        return False


def clear_path_references(path, conn=None):
    """Drop the reading-list mappings that pointed at a comic that is now gone.

    A deleted comic must stop being a reading list's answer: the entry goes back
    to unmatched, which is how it reappears on the page as "Click to map" and --
    for a list with ``track_wanted`` on -- comes back onto the Wanted list. That
    needs nothing stored, because ``core.wanted_reading_lists`` already derives
    "unmatched" from exactly these two columns being NULL.

    ``reading_positions`` and ``issues_read`` are deliberately NOT cleared. "I
    read this" is a fact about the user, not about the file, and a trashed comic
    can be restored.

    There is no ``is_dir`` flag. At delete time the path is already gone, so an
    ``os.path.isdir`` test would be permanently False; the exact match and the
    prefix sweep both run unconditionally, and the LIKE arm is a free no-op for
    a file (no file path is a prefix of something followed by "/").
    ``delete_file_index_entry`` uses the same shape for the same reason.

    Returns:
        True on success, False if the update could not be applied. Never raises.
    """
    if not path:
        return False

    owns_conn = conn is None
    try:
        if owns_conn:
            conn = get_db_connection()
            if not conn:
                return False

        c = conn.cursor()
        # Escaped, or "_" in "/data/X_Men" also clears "/data/X-Men/...".
        params = (path, _like_prefix(path))
        cleared = 0
        for table, column in (
            ("reading_list_entries", "matched_file_path"),
            ("reading_list_entries", "manual_override_path"),
            ("reading_lists", "thumbnail_path"),
        ):
            c.execute(
                f"UPDATE {table} SET {column} = NULL "
                f"WHERE {column} = ? OR {column} LIKE ? ESCAPE '\\'",
                params,
            )
            cleared += c.rowcount

        if owns_conn:
            conn.commit()
            conn.close()

        if cleared:
            app_logger.debug(
                f"Cleared {cleared} reading-list reference(s) to: {path}"
            )
        return True

    except Exception as e:
        if owns_conn and conn:
            try:
                conn.close()
            except Exception:
                pass
        app_logger.error(f"Failed to clear path references for '{path}': {e}")
        return False


def forget_deleted_path(path):
    """Drop a deleted file or folder from the index AND from reading lists.

    The pairing lives here, and NOT inside ``delete_file_index_entry``, because
    three of that function's callers are not deletions at all and must keep the
    reading-list mappings intact:

    - ``cbz_ops/single_file.py`` -- CBR->CBZ is a rename wearing a delete's
      clothes: delete the old row, add the new one, then follow the paths.
    - ``app.py``'s post-download tidy-up -- dropping a stale row after a
      ComicVine rename.
    - ``routes/collection.py`` -- a folder *re-scan*, which deletes the subtree
      and immediately re-adds it. Clearing here would wipe every reading-list
      match under that folder on every rescan.

    So the deliberate deletion sites call this, and the rest still call
    ``delete_file_index_entry`` directly.
    """
    delete_file_index_entry(path)
    clear_path_references(path)


def forget_deleted_paths(paths, dir_paths=None):
    """Batch form of :func:`forget_deleted_path`, for multi-select deletes."""
    delete_file_index_entries(paths, dir_paths)
    for path in list(paths or []) + list(dir_paths or []):
        clear_path_references(path)


def get_reading_position(comic_path, user_id=None):
    """
    Get saved reading position for a comic (per user).

    Args:
        comic_path: Full path to the comic file

    Returns:
        Dict with page_number and total_pages, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            SELECT page_number, total_pages, updated_at, time_spent
            FROM reading_positions
            WHERE comic_path = ? AND user_id = ?
        """,
            (comic_path, uid),
        )

        row = c.fetchone()
        conn.close()

        if row:
            return {
                "page_number": row["page_number"],
                "total_pages": row["total_pages"],
                "updated_at": row["updated_at"],
                "time_spent": row["time_spent"] if "time_spent" in row.keys() else 0,
            }
        return None

    except Exception as e:
        app_logger.error(f"Failed to get reading position for '{comic_path}': {e}")
        return None


def delete_reading_position(comic_path, user_id=None):
    """
    Remove saved reading position for a comic (per user).

    Args:
        comic_path: Full path to the comic file

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            "DELETE FROM reading_positions WHERE comic_path = ? AND user_id = ?",
            (comic_path, uid),
        )

        conn.commit()
        conn.close()

        app_logger.debug(f"Deleted reading position for: {comic_path}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to delete reading position for '{comic_path}': {e}")
        return False


def get_all_reading_positions(user_id=None):
    """
    Get all saved reading positions for the current (or given) user.

    Returns:
        List of dicts with comic_path, page_number, total_pages, updated_at
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute("""
            SELECT comic_path, page_number, total_pages, updated_at
            FROM reading_positions
            WHERE user_id = ?
            ORDER BY updated_at DESC
        """, (uid,))

        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get all reading positions: {e}")
        return []


def get_reading_positions_since(unix_ts, user_id=None):
    """
    Get reading positions whose updated_at is at or after a given unix timestamp,
    for the current (or given) user.

    Args:
        unix_ts: Unix epoch seconds (int). Pass 0 to get all rows.

    Returns:
        List of dicts with comic_path, page_number, total_pages, time_spent,
        updated_at (ISO TIMESTAMP), and updated_at_unix (int seconds).
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            SELECT comic_path, page_number, total_pages, time_spent, updated_at,
                   CAST(strftime('%s', updated_at) AS INTEGER) AS updated_at_unix
            FROM reading_positions
            WHERE user_id = ?
              AND CAST(strftime('%s', updated_at) AS INTEGER) >= ?
            ORDER BY updated_at ASC
            """,
            (uid, int(unix_ts)),
        )

        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get reading positions since {unix_ts}: {e}")
        return []


def get_reading_positions_since_paginated(unix_ts, offset=0, limit=50, user_id=None):
    """
    Paginated variant of get_reading_positions_since: returns
    (rows, total_count_across_all_pages) for the same WHERE clause, scoped to
    the current (or given) user.

    Used by /api/v1/progress/since so a long-offline client can sync without
    pulling every row in one response.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return [], 0
        try:
            uid = _resolve_user_id(user_id)
            c = conn.cursor()
            ts_int = int(unix_ts)
            c.execute(
                """
                SELECT COUNT(*) AS n FROM reading_positions
                WHERE user_id = ?
                  AND CAST(strftime('%s', updated_at) AS INTEGER) >= ?
                """,
                (uid, ts_int),
            )
            total = c.fetchone()["n"]

            c.execute(
                """
                SELECT comic_path, page_number, total_pages, time_spent, updated_at,
                       CAST(strftime('%s', updated_at) AS INTEGER) AS updated_at_unix
                FROM reading_positions
                WHERE user_id = ?
                  AND CAST(strftime('%s', updated_at) AS INTEGER) >= ?
                ORDER BY updated_at ASC
                LIMIT ? OFFSET ?
                """,
                (uid, ts_int, int(limit), int(offset)),
            )
            rows = [dict(r) for r in c.fetchall()]
            return rows, total
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(
            f"Failed to get paginated reading positions since {unix_ts}: {e}"
        )
        return [], 0


def get_continue_reading_items(limit=10, user_id=None):
    """
    Get comics with saved reading positions that are in-progress (not completed),
    for the current (or given) user.

    Args:
        limit: Maximum number of items to return (default 10)

    Returns:
        List of dicts with comic_path, file_name, page_number, total_pages,
        updated_at, and progress_percent
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        c.execute(
            """
            SELECT rp.comic_path,
                   COALESCE(fi.name, rp.comic_path) as file_name,
                   rp.page_number,
                   rp.total_pages,
                   rp.updated_at
            FROM reading_positions rp
            LEFT JOIN file_index fi ON rp.comic_path = fi.path
            WHERE rp.user_id = ?
              AND rp.page_number > 0
              AND rp.total_pages IS NOT NULL
              AND rp.total_pages > 0
              AND rp.page_number < rp.total_pages - 1
            ORDER BY rp.updated_at DESC
            LIMIT ?
        """,
            (uid, limit),
        )

        rows = c.fetchall()
        conn.close()

        items = []
        for row in rows:
            item = dict(row)
            # Calculate progress percentage
            if item["total_pages"] and item["total_pages"] > 0:
                item["progress_percent"] = round(
                    (item["page_number"] / item["total_pages"]) * 100
                )
            else:
                item["progress_percent"] = 0
            # Extract just filename if full path
            if "/" in item["file_name"]:
                item["file_name"] = item["file_name"].split("/")[-1]
            elif "\\" in item["file_name"]:
                item["file_name"] = item["file_name"].split("\\")[-1]
            items.append(item)

        return items

    except Exception as e:
        app_logger.error(f"Failed to get continue reading items: {e}")
        return []


def get_on_the_stack_items(limit=10, user_id=None):
    """
    Get the next unread issue for each subscribed series, for the current
    (or given) user's read history.

    For each Metron-mapped series where:
    - series_subscription is enabled (or NULL + status='Ongoing')
    - At least one issue has been read
    - The next issue (by number) exists in the library but hasn't been read

    Returns list of dicts sorted by most recent read date in that series.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        # user_id lives in the LEFT JOIN condition so unread issues still appear.
        c.execute("""
            SELECT
                s.id as series_id,
                s.name as series_name,
                s.cover_image,
                s.status as series_status,
                s.series_subscription,
                cs.issue_number,
                cs.file_path,
                i.image as issue_image,
                CASE WHEN ir.issue_path IS NOT NULL THEN 1 ELSE 0 END as is_read,
                ir.read_at
            FROM series s
            JOIN collection_status cs ON s.id = cs.series_id
            JOIN issues i ON cs.issue_id = i.id
            LEFT JOIN issues_read ir ON cs.file_path = ir.issue_path AND ir.user_id = ?
            WHERE s.mapped_path IS NOT NULL
              AND cs.found = 1
              AND (
                s.series_subscription = 1
                OR (s.series_subscription IS NULL AND s.status = 'Ongoing')
              )
            ORDER BY s.id, CAST(cs.issue_number AS REAL)
        """, (uid,))

        rows = c.fetchall()
        conn.close()

        # Group by series_id
        from collections import OrderedDict
        series_groups = OrderedDict()
        for row in rows:
            row_dict = dict(row)
            sid = row_dict["series_id"]
            if sid not in series_groups:
                series_groups[sid] = []
            series_groups[sid].append(row_dict)

        results = []
        for sid, issues in series_groups.items():
            # Find if any issue has been read
            has_read = any(iss["is_read"] for iss in issues)
            if not has_read:
                continue

            # Find the first unread issue where at least one prior issue is read
            last_read_at = None
            found_read = False
            next_unread = None
            for iss in issues:
                if iss["is_read"]:
                    found_read = True
                    if iss["read_at"]:
                        if last_read_at is None or iss["read_at"] > last_read_at:
                            last_read_at = iss["read_at"]
                elif found_read and next_unread is None:
                    next_unread = iss

            if next_unread is None:
                continue

            file_name = next_unread["file_path"]
            if "/" in file_name:
                file_name = file_name.split("/")[-1]
            elif "\\" in file_name:
                file_name = file_name.split("\\")[-1]

            results.append({
                "series_id": next_unread["series_id"],
                "series_name": next_unread["series_name"],
                "issue_number": next_unread["issue_number"],
                "file_path": next_unread["file_path"],
                "file_name": file_name,
                "cover_image": next_unread["issue_image"] or next_unread["cover_image"],
                "last_read_at": last_read_at,
                "series_status": next_unread["series_status"],
            })

        # Sort by last_read_at descending (most recently read series first)
        results.sort(key=lambda x: x["last_read_at"] or "", reverse=True)

        return results[:limit]

    except Exception as e:
        app_logger.error(f"Failed to get on the stack items: {e}")
        return []


NEW_RELEASE_SORTS = ("newest", "oldest")

# Owned issues of mapped series that carry a store date. collection_status is a
# derived cache whose file_path does not follow moves, so the join to
# file_index is what keeps a stale path out.
_NEW_RELEASES_FROM = """
    FROM issues i
    JOIN collection_status cs
      ON cs.issue_id = i.id AND cs.series_id = i.series_id
    JOIN series s ON s.id = i.series_id
    JOIN file_index fi ON fi.path = cs.file_path AND fi.type = 'file'
    LEFT JOIN publishers p ON p.id = s.publisher_id
    WHERE cs.found = 1
      AND s.mapped_path IS NOT NULL
      AND i.store_date IS NOT NULL AND i.store_date != ''
"""


def _new_releases_where(allowed_prefixes=None, search=None, publisher_id=None,
                        year=None):
    """(extra AND-clauses, params) for the New Releases queries.

    ``_metadata_prefix_clause`` names a bare ``path``, which is ambiguous here
    (``publishers`` has one too), so it is qualified as file_index's.
    """
    clauses, params = [], []
    prefix_clause, prefix_params = _metadata_prefix_clause(allowed_prefixes)
    if prefix_clause:
        clauses.append(prefix_clause.replace("path ", "fi.path "))
        params.extend(prefix_params)
    search = (search or "").strip()
    if search:
        escaped = (search.replace("\\", "\\\\").replace("%", "\\%")
                   .replace("_", "\\_"))
        like = f"%{escaped}%"
        clauses.append(
            "(s.name LIKE ? ESCAPE '\\' OR i.name LIKE ? ESCAPE '\\'"
            " OR fi.name LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like])
    if publisher_id is not None:
        clauses.append("s.publisher_id = ?")
        params.append(publisher_id)
    if year:
        clauses.append("substr(i.store_date, 1, 4) = ?")
        params.append(str(year))
    sql = "".join(f" AND {c}" for c in clauses)
    return sql, params


def get_new_releases_page(offset=0, limit=60, allowed_prefixes=None, search=None,
                          publisher_id=None, year=None, sort="newest"):
    """
    One page of owned issues of mapped series, ordered by store date.

    A store date exists only on ``issues`` (series synced from a provider), so
    a file outside a mapped series cannot appear here.

    allowed_prefixes: per-user folder scope. None => unrestricted;
        [] => match nothing; else restrict to those subtrees. Applied in SQL
        so the page and the total count what the user may see.
    search: matches the series name, the issue title or the file name.
    sort: 'newest' (default) or 'oldest'.

    Returns ``(items, total)``; ``([], 0)`` on error.
    """
    try:
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        direction = "ASC" if sort == "oldest" else "DESC"
        where_sql, params = _new_releases_where(
            allowed_prefixes, search, publisher_id, year)

        with db_conn() as conn:
            if not conn:
                return [], 0
            total = conn.execute(
                f"SELECT COUNT(DISTINCT fi.path) {_NEW_RELEASES_FROM} {where_sql}",
                params,
            ).fetchone()[0]
            # One file can be matched under two series: GROUP BY shows it once,
            # and SQLite takes the other columns from the MAX(store_date) row.
            rows = conn.execute(
                f"""
                SELECT s.id AS series_id, s.name AS series_name,
                       p.name AS publisher_name,
                       cs.issue_number, i.name AS issue_name,
                       MAX(i.store_date) AS store_date,
                       fi.path AS file_path, fi.name AS file_name,
                       fi.size AS file_size
                {_NEW_RELEASES_FROM} {where_sql}
                GROUP BY fi.path
                ORDER BY store_date {direction}, s.name,
                         CAST(cs.issue_number AS REAL) {direction}, fi.path
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
        return [dict(row) for row in rows], total

    except Exception as e:
        app_logger.error(f"Failed to get new releases: {e}")
        return [], 0


def get_new_release_items(limit=10, allowed_prefixes=None):
    """The newest ``limit`` new releases (the Home carousel)."""
    return get_new_releases_page(
        offset=0, limit=limit, allowed_prefixes=allowed_prefixes)[0]


def get_new_release_facets(allowed_prefixes=None):
    """What the New Releases page can be narrowed by, within the user's folder
    scope: ``{"publishers": [{"id", "name", "count"}], "years": ["2026", ...]}``
    (publishers A-Z, years newest first). Empty lists on error."""
    empty = {"publishers": [], "years": []}
    try:
        where_sql, params = _new_releases_where(allowed_prefixes)
        with db_conn() as conn:
            if not conn:
                return empty
            publishers = conn.execute(
                f"""
                SELECT p.id AS id, p.name AS name,
                       COUNT(DISTINCT fi.path) AS count
                {_NEW_RELEASES_FROM} {where_sql}
                  AND p.id IS NOT NULL
                GROUP BY p.id
                ORDER BY p.name COLLATE NOCASE
                """,
                params,
            ).fetchall()
            years = conn.execute(
                f"""
                SELECT DISTINCT substr(i.store_date, 1, 4) AS year
                {_NEW_RELEASES_FROM} {where_sql}
                ORDER BY year DESC
                """,
                params,
            ).fetchall()
        return {
            "publishers": [dict(row) for row in publishers],
            "years": [row["year"] for row in years if row["year"]],
        }

    except Exception as e:
        app_logger.error(f"Failed to get new release facets: {e}")
        return empty


def get_reading_list_stack_items(limit=10, user_id=None):
    """
    Get the next unread issue for each reading list the user has bookmarked into
    'want to read', for the current (or given) user's read history.

    Unlike the series-based get_on_the_stack_items(), a list does NOT have to be
    started: the next issue is simply the first entry in the list's own
    sort_order that is unread and has a matched file. Entries with no matched
    file are skipped rather than treated as unread, so a list whose next entry
    isn't in the library advances to the next one that is.

    Returns list of dicts shaped like get_on_the_stack_items() so both the
    dashboard swiper and the full-page view render them unchanged, plus
    source/reading_list_id/reading_list_name and added_at (the bookmark time)
    for the caller's sort, since a never-started list has no last_read_at.
    """
    conn = get_db_connection()
    if not conn:
        return []

    try:
        uid = _resolve_user_id(user_id)
        c = conn.cursor()
        # user_id lives in the LEFT JOIN condition so unread entries still appear.
        c.execute("""
            SELECT
                rl.id as reading_list_id,
                rl.name as reading_list_name,
                t.created_at as added_at,
                rle.id as entry_id,
                rle.series,
                rle.issue_number,
                COALESCE(rle.manual_override_path, rle.matched_file_path) as file_path,
                CASE WHEN ir.issue_path IS NOT NULL THEN 1 ELSE 0 END as is_read,
                ir.read_at
            FROM reading_list_to_read t
            JOIN reading_lists rl ON rl.id = t.reading_list_id
            JOIN reading_list_entries rle ON rle.reading_list_id = rl.id
            LEFT JOIN issues_read ir
                   ON COALESCE(rle.manual_override_path, rle.matched_file_path) = ir.issue_path
                  AND ir.user_id = ?
            WHERE t.user_id = ?
              AND COALESCE(rle.manual_override_path, rle.matched_file_path) IS NOT NULL
            ORDER BY rl.id, rle.sort_order ASC, rle.id ASC
        """, (uid, uid))

        rows = c.fetchall()

        from collections import OrderedDict
        list_groups = OrderedDict()
        for row in rows:
            row_dict = dict(row)
            list_groups.setdefault(row_dict["reading_list_id"], []).append(row_dict)

        results = []
        for lid, entries in list_groups.items():
            last_read_at = None
            next_unread = None
            for entry in entries:
                if entry["is_read"]:
                    if entry["read_at"] and (
                        last_read_at is None or entry["read_at"] > last_read_at
                    ):
                        last_read_at = entry["read_at"]
                elif next_unread is None:
                    next_unread = entry

            # Nothing left to read in this list.
            if next_unread is None:
                continue

            file_path = next_unread["file_path"]
            file_name = file_path.replace("\\", "/").split("/")[-1]

            results.append({
                "series_id": None,
                # The card's subtitle line. Entries imported without a series
                # name fall back to the list name so the card is never blank.
                "series_name": next_unread["series"] or next_unread["reading_list_name"],
                "issue_number": next_unread["issue_number"],
                "file_path": file_path,
                "file_name": file_name,
                # Thumbnails come from /api/thumbnail?path=, not a remote cover.
                "cover_image": None,
                "last_read_at": last_read_at,
                "series_status": None,
                "source": "reading_list",
                "reading_list_id": lid,
                "reading_list_name": next_unread["reading_list_name"],
                "added_at": next_unread["added_at"],
            })

        # Most recently read list first; a list with no reads yet falls back to
        # when it was bookmarked so it can't sink below everything and get cut
        # off by the limit.
        results.sort(
            key=lambda x: x["last_read_at"] or x["added_at"] or "",
            reverse=True,
        )

        return results[:limit]

    except Exception as e:
        app_logger.error(f"Failed to get reading list stack items: {e}")
        return []
    finally:
        conn.close()


def get_stack_items(limit=10):
    """On the Stack: the next unread issue of each subscribed series and of
    each bookmarked reading list, as one list.

    Two sources, one section. Each is already limited and sorted; they are
    merged here so every surface (the dashboard, the full-page view, the OPDS
    feed) shows the same stack. A bookmarked list and a subscribed series can
    point at the same next issue: it is shown once, keeping whichever source
    sorts higher. For the current user; the caller applies their folder grants.
    """
    items = get_on_the_stack_items(limit=limit)
    items += get_reading_list_stack_items(limit=limit)
    items.sort(
        key=lambda x: x.get("last_read_at") or x.get("added_at") or "",
        reverse=True,
    )
    deduped, seen = [], set()
    for item in items:
        if item["file_path"] in seen:
            continue
        seen.add(item["file_path"])
        deduped.append(item)
    return deduped[:limit]


def set_series_subscription(series_id, enabled):
    """Set the On the Stack subscription status for a series."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE series SET series_subscription = ? WHERE id = ?",
            (1 if enabled else 0, series_id)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to set series subscription: {e}")
        return False


def get_series_subscription(series_id):
    """Get subscription status. Returns True/False, using status fallback for NULL."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "SELECT series_subscription, status FROM series WHERE id = ?",
            (series_id,)
        )
        row = c.fetchone()
        conn.close()
        if not row:
            return False
        if row["series_subscription"] is not None:
            return bool(row["series_subscription"])
        return row["status"] == "Ongoing"
    except Exception as e:
        app_logger.error(f"Failed to get series subscription: {e}")
        return False


def set_series_monitored(series_id, enabled):
    """Set whether a series is monitored (searched for new/missing issues)."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE series SET monitored = ? WHERE id = ?",
            (1 if enabled else 0, series_id)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to set series monitored: {e}")
        return False


def set_series_monitored_bulk(series_ids, enabled):
    """Set monitored for many series at once. Returns the number of rows updated."""
    ids = [int(sid) for sid in series_ids]
    if not ids:
        return 0
    try:
        conn = get_db_connection()
        if not conn:
            return 0
        c = conn.cursor()
        placeholders = ",".join("?" for _ in ids)
        c.execute(
            f"UPDATE series SET monitored = ? WHERE id IN ({placeholders})",
            [1 if enabled else 0, *ids],
        )
        updated = c.rowcount
        conn.commit()
        conn.close()
        return updated
    except Exception as e:
        app_logger.error(f"Failed to bulk-set series monitored: {e}")
        return 0


def get_series_monitored(series_id):
    """Get monitored status. Returns True/False, treating NULL as monitored."""
    try:
        conn = get_db_connection()
        if not conn:
            return True
        c = conn.cursor()
        c.execute("SELECT monitored FROM series WHERE id = ?", (series_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            return True
        # NULL (legacy rows created before the column existed) => monitored.
        return row["monitored"] is None or bool(row["monitored"])
    except Exception as e:
        app_logger.error(f"Failed to get series monitored: {e}")
        return True


# Per-series owned/missing aggregate behind the Pull List. "Missing" = an issue
# not found in the collection cache and without a manual owned/skipped mark
# (owned and skipped both count as present, mirroring the per-row logic in
# templates/series.html), split on store_date into past/unknown and future.
# ISO date strings compare lexically. {where} narrows it to some series.
# Never format or bind this directly: _pull_list_counts_sql() owns the
# placeholder order.
_PULL_LIST_COUNTS_SQL = """
    SELECT i.series_id AS series_id,
           COUNT(i.id) AS total,
           SUM(CASE WHEN cs.id IS NOT NULL THEN 1 ELSE 0 END) AS scanned,
           SUM(CASE WHEN cs.found = 1 THEN 1 ELSE 0 END) AS found,
           SUM(CASE WHEN (cs.found IS NULL OR cs.found = 0)
                     AND ims.status IS NULL
                     AND (i.store_date IS NULL OR i.store_date = ''
                          OR i.store_date <= ?)
                    THEN 1 ELSE 0 END) AS missing_past,
           SUM(CASE WHEN (cs.found IS NULL OR cs.found = 0)
                     AND ims.status IS NULL
                     AND i.store_date > ?
                    THEN 1 ELSE 0 END) AS missing_future
    FROM series s
    JOIN issues i ON i.series_id = s.id
    LEFT JOIN collection_status cs
           ON cs.series_id = s.id AND cs.issue_id = i.id
    LEFT JOIN issue_manual_status ims
           ON ims.series_id = s.id AND ims.issue_number = i.number
    WHERE s.mapped_path IS NOT NULL AND s.mapped_path != '' {where}
    GROUP BY i.series_id
"""

# The Pull List row colour, over series `s` LEFT JOINed to the counts `c`.
# Grey overrides everything: a series the user isn't monitoring is not searched
# for new/missing issues (monitored NULL on legacy rows => on). "unknown" = no
# issue data, or never matched against the collection yet. The one definition:
# the status filter and the row colour both select it.
_PULL_LIST_ROW_STATUS_SQL = """
    CASE
        WHEN s.monitored IS NOT NULL AND s.monitored = 0 THEN 'unmonitored'
        WHEN COALESCE(c.total, 0) = 0
             OR (COALESCE(c.scanned, 0) = 0 AND COALESCE(c.found, 0) = 0)
            THEN 'unknown'
        WHEN COALESCE(c.missing_past, 0) + COALESCE(c.missing_future, 0) = 0
            THEN 'complete'
        WHEN c.missing_past > 0 THEN 'missing'
        ELSE 'upcoming'
    END
"""

PULL_LIST_STATUSES = ("complete", "missing", "upcoming", "unmonitored")

# Sort keys the page offers -> ORDER BY expression. Every order ends on name,
# start year and id, so a page boundary never splits ties differently between
# requests, and same-named volumes (Avengers 1998 / 2018) list oldest first.
_PULL_LIST_SORTS = {
    "name": "s.name COLLATE NOCASE",
    "status": "LOWER(COALESCE(s.status, ''))",
    "publisher": "LOWER(COALESCE(p.name, ''))",
    # A series with no known start year sorts as 0: first ascending, last descending.
    "year": "COALESCE(s.volume_year, 0)",
    "issues": "COALESCE(s.issue_count, 0)",
    "collection": "COALESCE(c.missing_past, 0) + COALESCE(c.missing_future, 0)",
    "synced": "COALESCE(s.last_synced_at, '')",
}

# sqlite3 binds 64-bit integers only, so ?page=99999999999999999999 would
# raise OverflowError. Anything past the end is clamped to the last page in
# SQL anyway; this only keeps the number bindable.
_MAX_PAGE = 2 ** 31


def _in_placeholders(ids):
    return ",".join("?" * len(ids))


def _pull_list_counts_sql(today, series_ids=None):
    """The counts aggregate as (sql, params), ready to run or to join.

    The only place that knows the aggregate's placeholders, so adding or
    reordering one cannot silently bind the wrong value at some caller.
    series_ids narrows it to those series (an empty list matches none).
    """
    where, ids = "", []
    if series_ids is not None:
        ids = [int(i) for i in series_ids]
        where = f"AND s.id IN ({_in_placeholders(ids)})"
    sql = _PULL_LIST_COUNTS_SQL.format(where=where)
    params = [today, today] + ids
    assert sql.count("?") == len(params), "_PULL_LIST_COUNTS_SQL placeholders changed"
    return sql, params


def get_pull_list_collection_counts(today, series_ids=None):
    """
    Aggregate owned/missing issue counts per mapped series for the Pull List.

    Args:
        today: "YYYY-MM-DD" string used as the past/future boundary.
        series_ids: optional iterable; only these series are aggregated.

    Returns:
        Dict mapping series_id -> {total, scanned, found, missing_past, missing_future}
    """
    if series_ids is not None:
        series_ids = list(series_ids)
        if not series_ids:
            return {}
    sql, params = _pull_list_counts_sql(today, series_ids)
    try:
        with db_conn() as conn:
            if not conn:
                return {}
            c = conn.cursor()
            c.execute(sql, params)
            rows = c.fetchall()

        return {
            row["series_id"]: {
                "total": row["total"] or 0,
                "scanned": row["scanned"] or 0,
                "found": row["found"] or 0,
                "missing_past": row["missing_past"] or 0,
                "missing_future": row["missing_future"] or 0,
            }
            for row in rows
        }

    except Exception as e:
        app_logger.error(f"Failed to get pull list collection counts: {e}")
        return {}


def _casefold(value):
    return value.casefold() if isinstance(value, str) else value


def _register_casefold(conn):
    """clu_casefold(x): Python's Unicode case folding, for the name search.

    SQLite's LIKE and LOWER() fold ASCII only, so "élite" would not find
    "Élite"; the page this replaced searched with JS toLowerCase().
    """
    conn.create_function("clu_casefold", 1, _casefold, deterministic=True)


def _pull_list_where(q="", publisher_id=None, letter="", status=""):
    """WHERE clause + params for the Pull List filters, over `s`/`p`/`c`.

    Returns (sql, params, needs_counts): needs_counts says the clause reads
    `c`, i.e. the caller must join the whole-library aggregate. A search
    calls clu_casefold, so the connection needs _register_casefold.
    """
    clauses = ["s.mapped_path IS NOT NULL", "s.mapped_path != ''"]
    params = []
    needs_counts = False

    q = (q or "").strip()
    if q:
        # instr, not LIKE: no wildcards to escape, and no ASCII-only folding.
        # The start year is searched too, so "avengers 2018" (or just "2018")
        # picks one volume out of several that share a name.
        clauses.append(
            "instr(clu_casefold(s.name || COALESCE(' ' || s.volume_year, '')), ?) > 0")
        params.append(q.casefold())

    if publisher_id is not None:
        clauses.append("s.publisher_id = ?")
        params.append(publisher_id)

    letter = (letter or "").strip().upper()
    # Anything outside A-Z is the "#" bucket, as get_pull_list_facets shows it.
    if len(letter) == 1 and not "A" <= letter <= "Z":
        letter = "#"
    if letter == "#":
        clauses.append("NOT (UPPER(SUBSTR(s.name, 1, 1)) BETWEEN 'A' AND 'Z')")
    elif len(letter) == 1:
        clauses.append("UPPER(SUBSTR(s.name, 1, 1)) = ?")
        params.append(letter)

    if status in PULL_LIST_STATUSES:
        clauses.append(f"({_PULL_LIST_ROW_STATUS_SQL}) = ?")
        params.append(status)
        needs_counts = True

    return " AND ".join(clauses), params, needs_counts


def get_pull_list_page(today, q="", publisher_id=None, letter="", status="",
                       sort="", descending=False, page=1, per_page=50):
    """One page of the Pull List, filtered and sorted in SQL.

    The page used to load every mapped series, aggregate every issue of every
    one of them and render them all, then hide all but 50 in the browser.
    Here the filters, sort and paging run in SQL; the whole-library counts
    aggregate is joined only when the status filter or the Collection sort
    needs it, and then exactly once per request: one statement numbers the
    matches and takes the requested page, clamped to the last one, so a stale
    ?page= costs no second pass. The rows' own counts and colour are then
    aggregated for the page's series alone.

    Returns:
        {"rows": [...], "total": matching, "page": n (clamped), "per_page",
         "total_pages", "error": None or a message}. Each row carries the
        series columns the table shows, publisher_name, missing_count,
        missing_future and row_status. On a database error rows is empty and
        error is set, so the page can say so rather than "No series match".
    """
    per_page = max(1, int(per_page or 50))
    page = min(max(1, int(page or 1)), _MAX_PAGE)
    where, params, needs_counts = _pull_list_where(q, publisher_id, letter, status)
    sort_sql = _PULL_LIST_SORTS.get(sort)
    if sort == "collection":
        needs_counts = True
    direction = "DESC" if descending else "ASC"
    order = ((f"{sort_sql} {direction}, " if sort_sql else "")
             + "s.name COLLATE NOCASE, COALESCE(s.volume_year, 0), s.id")

    counts_join, counts_params = "", []
    if needs_counts:
        counts_sql, counts_params = _pull_list_counts_sql(today)
        counts_join = f"LEFT JOIN ({counts_sql}) c ON c.series_id = s.id"

    try:
        with db_conn() as conn:
            if not conn:
                raise RuntimeError("database unavailable")
            _register_casefold(conn)
            cur = conn.cursor()
            cur.execute(
                f"""
                WITH m AS (
                    SELECT s.id AS id,
                           ROW_NUMBER() OVER (ORDER BY {order}) AS rn,
                           COUNT(*) OVER () AS total
                    FROM series s
                    LEFT JOIN publishers p ON p.id = s.publisher_id
                    {counts_join}
                    WHERE {where}
                )
                SELECT id, rn, total FROM m
                WHERE rn > (MIN(?, (total + ? - 1) / ?) - 1) * ?
                ORDER BY rn
                LIMIT ?
                """,
                counts_params + params + [page, per_page, per_page, per_page, per_page],
            )
            found = cur.fetchall()
            ids = [row["id"] for row in found]
            total = found[0]["total"] if found else 0
            page = (found[0]["rn"] - 1) // per_page + 1 if found else 1

            rows = []
            if ids:
                page_counts_sql, page_counts_params = _pull_list_counts_sql(today, ids)
                cur.execute(
                    f"""
                    SELECT s.id, s.name, s.volume, s.volume_year, s.status, s.issue_count,
                           s.last_synced_at, s.monitored, s.publisher_id,
                           p.name AS publisher_name,
                           COALESCE(c.missing_past, 0) AS missing_past,
                           COALESCE(c.missing_future, 0) AS missing_future,
                           ({_PULL_LIST_ROW_STATUS_SQL}) AS row_status
                    FROM series s
                    LEFT JOIN publishers p ON p.id = s.publisher_id
                    LEFT JOIN ({page_counts_sql}) c ON c.series_id = s.id
                    WHERE s.id IN ({_in_placeholders(ids)})
                    """,
                    page_counts_params + ids,
                )
                by_id = {row["id"]: dict(row) for row in cur.fetchall()}
                rows = [by_id[i] for i in ids if i in by_id]
    except Exception as e:
        app_logger.error(f"Failed to get pull list page: {e}")
        return {"rows": [], "total": 0, "page": 1, "per_page": per_page,
                "total_pages": 1, "error": "Could not read the pull list from the database"}

    for row in rows:
        row["missing_count"] = row["missing_past"] + row["missing_future"]

    return {"rows": rows, "total": total, "page": page, "per_page": per_page,
            "total_pages": max(1, -(-total // per_page)), "error": None}


def get_pull_list_matching_ids(today, q="", publisher_id=None, letter="", status=""):
    """Every series id matching the Pull List filters, on every page.

    Backs "Select all N matching": a page holds only its own rows, so the
    selection across pages has to come from the server. Returns None on a
    database error, so the caller cannot mistake it for "nothing matches".
    """
    where, params, needs_counts = _pull_list_where(q, publisher_id, letter, status)
    counts_join, counts_params = "", []
    if needs_counts:
        counts_sql, counts_params = _pull_list_counts_sql(today)
        counts_join = f"LEFT JOIN ({counts_sql}) c ON c.series_id = s.id"
    try:
        with db_conn() as conn:
            if not conn:
                raise RuntimeError("database unavailable")
            _register_casefold(conn)
            cur = conn.cursor()
            cur.execute(
                f"SELECT s.id FROM series s {counts_join} WHERE {where} ORDER BY s.id",
                counts_params + params,
            )
            return [row[0] for row in cur.fetchall()]
    except Exception as e:
        app_logger.error(f"Failed to get pull list ids: {e}")
        return None


def get_pull_list_facets():
    """What the Pull List's filter bar offers, without loading any rows.

    Returns {"total": mapped series, "letters": first letters present (with
    "#" for anything outside A-Z), "publishers": [{id, name}] that have at
    least one mapped series}.
    """
    out = {"total": 0, "letters": [], "publishers": []}
    try:
        with db_conn() as conn:
            if not conn:
                return out
            cur = conn.cursor()
            mapped = "s.mapped_path IS NOT NULL AND s.mapped_path != ''"
            cur.execute(f"SELECT COUNT(*) FROM series s WHERE {mapped}")
            out["total"] = cur.fetchone()[0]
            cur.execute(
                f"SELECT DISTINCT UPPER(SUBSTR(s.name, 1, 1)) FROM series s WHERE {mapped}"
            )
            letters = set()
            for (first,) in cur.fetchall():
                if not first:
                    continue
                letters.add(first if "A" <= first <= "Z" and len(first) == 1 else "#")
            out["letters"] = sorted(letters, key=lambda x: (x != "#", x))
            cur.execute(
                f"""
                SELECT DISTINCT p.id, p.name
                FROM series s JOIN publishers p ON p.id = s.publisher_id
                WHERE {mapped}
                ORDER BY p.name COLLATE NOCASE
                """
            )
            out["publishers"] = [{"id": r[0], "name": r[1]} for r in cur.fetchall()]
    except Exception as e:
        app_logger.error(f"Failed to get pull list facets: {e}")
    return out


#########################
#   Reading Lists       #
#########################


def create_reading_list(name, source=None, source_hash=None, user_id=None):
    """
    Create a new reading list owned by the current (or given) user.

    Args:
        name: Name of the reading list
        source: Source of the list (e.g., filename or URL)
        source_hash: SHA-256 hash of source content for sync detection

    Returns:
        ID of the new reading list, or None on error
    """
    try:
        uid = _resolve_user_id(user_id)
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            c.execute(
                "INSERT INTO reading_lists (name, source, source_hash, last_synced, user_id) VALUES (?, ?, ?, ?, ?)",
                (name, source, source_hash, datetime.now() if source_hash else None, uid),
            )
            list_id = c.lastrowid
            conn.commit()
        return list_id
    except Exception as e:
        app_logger.error(f"Error creating reading list: {str(e)}")
        return None


_READING_LIST_ENTRY_INSERT = """
    INSERT INTO reading_list_entries
    (reading_list_id, series, issue_number, volume, year, issue_year,
     metron_id, cv_issue_id, cv_volume_id, matched_file_path, sort_order)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _reading_list_entry_row(list_id, data, sort_order):
    return (
        list_id,
        data.get("series"),
        data.get("issue_number"),
        data.get("volume"),
        data.get("year"),
        data.get("issue_year"),
        data.get("metron_id"),
        data.get("cv_issue_id"),
        data.get("cv_volume_id"),
        data.get("matched_file_path"),
        sort_order,
    )


def _next_reading_list_sort_order(c, list_id):
    c.execute(
        "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM reading_list_entries WHERE reading_list_id = ?",
        (list_id,),
    )
    return c.fetchone()[0]


def add_reading_list_entry(list_id, data):
    """
    Add an entry to a reading list.

    Importers use ``add_reading_list_entries``: one transaction per list, not
    one connection per issue.

    Args:
        list_id: ID of the reading list
        data: Dictionary containing entry data (series, issue_number, etc.)

    Returns:
        The new entry's id, or None on error
    """
    try:
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            next_sort = _next_reading_list_sort_order(c, list_id)
            c.execute(
                _READING_LIST_ENTRY_INSERT,
                _reading_list_entry_row(list_id, data, next_sort),
            )
            entry_id = c.lastrowid
            conn.commit()
        return entry_id
    except Exception as e:
        app_logger.error(f"Error adding reading list entry: {str(e)}")
        return None


def add_reading_list_entries(list_id, entries):
    """
    Append many entries to a reading list in one transaction, in order.

    An import used to open a connection per issue. Five imports running at
    once against a held write lock then each burned a 30s busy timeout per
    issue (#722). One write per list also means a failure leaves no entries
    rather than some.

    Args:
        list_id: ID of the reading list
        entries: Iterable of entry dicts, as for ``add_reading_list_entry``

    Returns:
        Number of entries written, or None on error
    """
    entries = list(entries)
    if not entries:
        return 0
    try:
        with db_conn() as conn:
            if not conn:
                return None
            c = conn.cursor()
            first = _next_reading_list_sort_order(c, list_id)
            c.executemany(
                _READING_LIST_ENTRY_INSERT,
                [
                    _reading_list_entry_row(list_id, data, first + i)
                    for i, data in enumerate(entries)
                ],
            )
            conn.commit()
        return len(entries)
    except Exception as e:
        app_logger.error(f"Error adding reading list entries to list {list_id}: {str(e)}")
        return None


def get_reading_lists(user_id=None):
    """
    Get the current (or given) user's reading lists.

    Returns:
        List of dictionaries containing reading list info
    """
    try:
        uid = _resolve_user_id(user_id)
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Get lists with entry counts and read counts. read_count is scoped to
        # the same user so one user's progress doesn't inflate another's list.
        c.execute("""
            SELECT rl.*,
                   COUNT(DISTINCT rle.id) as entry_count,
                   COUNT(DISTINCT ir.id) as read_count
            FROM reading_lists rl
            LEFT JOIN reading_list_entries rle ON rl.id = rle.reading_list_id
            LEFT JOIN issues_read ir ON COALESCE(rle.manual_override_path, rle.matched_file_path) = ir.issue_path
                                    AND ir.user_id = ?
            WHERE rl.user_id = ?
            GROUP BY rl.id
            ORDER BY rl.created_at DESC
        """, (uid, uid))

        lists = [dict(row) for row in c.fetchall()]

        import json

        # Get covers for each list
        for lst in lists:
            lst["covers"] = _reading_list_covers(c, lst["id"], lst["thumbnail_path"])

            # Parse tags JSON
            try:
                lst["tags"] = json.loads(lst.get("tags") or "[]")
            except (json.JSONDecodeError, TypeError):
                lst["tags"] = []

        conn.close()
        return lists
    except Exception as e:
        app_logger.error(f"Error getting reading lists: {str(e)}")
        return []


def _reading_list_covers(cursor, list_id, thumbnail_path):
    """Cover paths for a reading list's card stack, at most 5.

    Uses the caller's open cursor. An explicitly-set thumbnail is forced to the
    front so the card's top cover is the one the user picked.
    """
    cursor.execute(
        """
        SELECT COALESCE(manual_override_path, matched_file_path) as path
        FROM reading_list_entries
        WHERE reading_list_id = ?
        AND COALESCE(manual_override_path, matched_file_path) IS NOT NULL
        LIMIT 5
    """,
        (list_id,),
    )

    covers = [row["path"] for row in cursor.fetchall() if row["path"]]

    if thumbnail_path:
        if thumbnail_path in covers:
            covers.remove(thumbnail_path)
        covers.insert(0, thumbnail_path)

    return covers[:5]


# Sort keys the Reading Lists page offers -> ORDER BY. Ties end on id so a
# page boundary is stable between requests.
_READING_LIST_SORTS = {
    "date-desc": "rl.created_at DESC, rl.id DESC",
    "date-asc": "rl.created_at ASC, rl.id ASC",
    "name-asc": "rl.name COLLATE NOCASE ASC, rl.id ASC",
    "name-desc": "rl.name COLLATE NOCASE DESC, rl.id DESC",
}
READING_LIST_DEFAULT_SORT = "date-desc"


def _reading_list_tags(raw):
    """The string tags in a reading_lists.tags value.

    Only a JSON array's string elements count. A non-array (an object, a bare
    string) or a non-string element (2024) is ignored rather than iterated or
    shown: _reading_list_tag_where reads the column the same way, so every
    tag the bar offers filters to the lists that carry it.
    """
    import json

    try:
        tags = json.loads(raw) if raw else []
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(tags, list):
        return []
    return [t for t in tags if isinstance(t, str)]


def _reading_list_tag_where(tags):
    """WHERE + params: the list carries every one of ``tags`` (AND, as the
    tag chips always have). A tags column that is not a JSON array counts as
    no tags rather than failing the whole query (json_each raises on bad
    JSON, and would walk an object's values), and only text elements count,
    as in _reading_list_tags."""
    clauses, params = [], []
    for tag in tags or []:
        clauses.append(
            "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(rl.tags) "
            "AND json_type(rl.tags) = 'array' THEN rl.tags ELSE '[]' END) "
            "WHERE type = 'text' AND value = ?)"
        )
        params.append(tag)
    return (" AND ".join(clauses) or "1"), params


def _reading_list_where(tags, query=None):
    """The tag filter plus the search box: the list's name contains ``query``
    (SQLite LIKE: case-insensitive for ASCII; % and _ are matched literally)."""
    where, params = _reading_list_tag_where(tags)
    q = (query or "").strip()
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where = f"({where}) AND rl.name LIKE ? ESCAPE '\\'"
        params = params + [f"%{escaped}%"]
    return where, params


def get_reading_lists_page(viewer_id=None, tags=None, sort=READING_LIST_DEFAULT_SORT,
                           page=1, per_page=40, query=None):
    """One page of the Reading Lists grid, filtered and sorted in SQL.

    Every list is visible to every user (so a reader can browse lists an
    admin/clerk imported; list mutations stay clerk-gated at the route
    layer, and get_reading_lists() keeps the per-owner view), while
    read_count is the viewer's own. The entry/read counts and the cover
    lookups run only for the lists on this page. The old page did both for
    every list, then hid all but 40 in the browser.

    Returns {"lists", "total" (matching), "page" (clamped), "per_page",
    "total_pages"}.
    """
    per_page = max(1, int(per_page or 40))
    page = max(1, int(page or 1))
    order = _READING_LIST_SORTS.get(sort) or _READING_LIST_SORTS[READING_LIST_DEFAULT_SORT]
    where, params = _reading_list_where(tags, query)
    empty = {"lists": [], "total": 0, "page": 1, "per_page": per_page, "total_pages": 1}
    try:
        uid = _resolve_user_id(viewer_id)
        with db_conn() as conn:
            if not conn:
                return empty
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute(f"SELECT COUNT(*) FROM reading_lists rl WHERE {where}", params)
            total = c.fetchone()[0]
            total_pages = max(1, -(-total // per_page))
            page = min(page, total_pages)

            c.execute(
                f"SELECT rl.id FROM reading_lists rl WHERE {where} "
                f"ORDER BY {order} LIMIT ? OFFSET ?",
                params + [per_page, (page - 1) * per_page],
            )
            ids = [row[0] for row in c.fetchall()]
            if not ids:
                return {**empty, "total": total, "page": page, "total_pages": total_pages}

            c.execute(
                f"""
                SELECT rl.*,
                       COUNT(DISTINCT rle.id) as entry_count,
                       COUNT(DISTINCT ir.id) as read_count
                FROM reading_lists rl
                LEFT JOIN reading_list_entries rle ON rl.id = rle.reading_list_id
                LEFT JOIN issues_read ir
                       ON COALESCE(rle.manual_override_path, rle.matched_file_path) = ir.issue_path
                      AND ir.user_id = ?
                WHERE rl.id IN ({_in_placeholders(ids)})
                GROUP BY rl.id
                """,
                [uid] + ids,
            )
            by_id = {row["id"]: dict(row) for row in c.fetchall()}
            lists = [by_id[i] for i in ids if i in by_id]
            for lst in lists:
                lst["covers"] = _reading_list_covers(c, lst["id"], lst["thumbnail_path"])
                lst["tags"] = _reading_list_tags(lst.get("tags"))
        return {"lists": lists, "total": total, "page": page, "per_page": per_page,
                "total_pages": total_pages}
    except Exception as e:
        app_logger.error(f"Error getting reading lists page: {e}")
        return empty


def get_reading_list_matched_counts(list_ids):
    """``{list_id: entries that have a file}`` for the given lists, in one
    query. A list with none is absent."""
    ids = [int(i) for i in list_ids or []]
    if not ids:
        return {}
    try:
        with db_conn() as conn:
            if not conn:
                return {}
            rows = conn.execute(
                f"""
                SELECT reading_list_id, COUNT(*)
                FROM reading_list_entries
                WHERE reading_list_id IN ({_in_placeholders(ids)})
                  AND COALESCE(manual_override_path, matched_file_path) IS NOT NULL
                GROUP BY reading_list_id
                """,
                ids,
            ).fetchall()
        return {row[0]: row[1] for row in rows}
    except Exception as e:
        app_logger.error(f"Error counting matched reading list entries: {e}")
        return {}


def get_reading_list_matching_ids(tags=None, query=None):
    """Every reading-list id carrying all of ``tags`` (and matching the search
    ``query``), on every page.

    Backs the grid's "Select All": a page holds only its own cards.
    """
    where, params = _reading_list_where(tags, query)
    try:
        with db_conn() as conn:
            if not conn:
                return []
            c = conn.cursor()
            c.execute(f"SELECT rl.id FROM reading_lists rl WHERE {where} ORDER BY rl.id", params)
            return [row[0] for row in c.fetchall()]
    except Exception as e:
        app_logger.error(f"Error getting reading list ids: {e}")
        return []


def count_reading_lists():
    """How many reading lists exist (every user's): the grid's empty state
    and its "Delete All" prompt, without loading any cards."""
    try:
        with db_conn() as conn:
            if not conn:
                return 0
            c = conn.cursor()
            c.execute("SELECT COUNT(*) FROM reading_lists")
            return c.fetchone()[0]
    except Exception as e:
        app_logger.error(f"Error counting reading lists: {e}")
        return 0


def get_reading_list(list_id):
    """
    Get a specific reading list and its entries.

    Args:
        list_id: ID of the reading list

    Returns:
        Dictionary containing list info and entries, or None on error
    """
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Get list info
        c.execute("SELECT * FROM reading_lists WHERE id = ?", (list_id,))
        list_row = c.fetchone()

        if not list_row:
            conn.close()
            return None

        result = dict(list_row)

        # Get entries
        c.execute(
            """
            SELECT * FROM reading_list_entries
            WHERE reading_list_id = ?
            ORDER BY sort_order ASC, id ASC
        """,
            (list_id,),
        )

        result["entries"] = [dict(row) for row in c.fetchall()]
        conn.close()
        return result
    except Exception as e:
        app_logger.error(f"Error getting reading list {list_id}: {str(e)}")
        return None


def update_reading_list_entry_match(entry_id, file_path):
    """
    Update the matched file for a reading list entry.

    Args:
        entry_id: ID of the entry
        file_path: Path to the matched file (or None to clear both paths)

    Returns:
        True if successful, False otherwise
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False
            c = conn.cursor()
            if file_path is None:
                # Clear both manual override and auto-matched path
                c.execute(
                    "UPDATE reading_list_entries SET manual_override_path = NULL, matched_file_path = NULL WHERE id = ?",
                    (entry_id,),
                )
            else:
                # Set manual override
                c.execute(
                    "UPDATE reading_list_entries SET manual_override_path = ? WHERE id = ?",
                    (file_path, entry_id),
                )
            conn.commit()
        return True
    except Exception as e:
        app_logger.error(f"Error updating reading list entry {entry_id}: {str(e)}")
        return False


def set_reading_list_entry_auto_match(entry_id, file_path):
    """Write the AUTO-matched path for an entry, leaving any manual override alone.

    Distinct from ``update_reading_list_entry_match``, which sets the *manual*
    override a user picked by hand. This is what a re-match writes, and it must
    be able to store None: when a stricter matcher rejects everything it had
    previously accepted, the entry has to go back to showing as unmatched
    rather than keeping a mapping we no longer believe.
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "UPDATE reading_list_entries SET matched_file_path = ? WHERE id = ?",
            (file_path, entry_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error setting auto-match for entry {entry_id}: {str(e)}")
        return False


def clear_thumbnail_if_matches_entry(list_id, entry_id):
    """
    Clear the list's thumbnail if it matches the entry's file path.

    Args:
        list_id: ID of the reading list
        entry_id: ID of the entry being cleared

    Returns:
        True if thumbnail was cleared, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        # Get entry's current file paths
        c.execute(
            "SELECT manual_override_path, matched_file_path FROM reading_list_entries WHERE id = ?",
            (entry_id,),
        )
        entry = c.fetchone()
        if not entry:
            conn.close()
            return False

        entry_path = entry[0] or entry[1]  # manual_override_path or matched_file_path
        if not entry_path:
            conn.close()
            return False

        # Get list's thumbnail
        c.execute("SELECT thumbnail_path FROM reading_lists WHERE id = ?", (list_id,))
        result = c.fetchone()
        if result and result[0] == entry_path:
            # Thumbnail matches entry being cleared, so clear it
            c.execute(
                "UPDATE reading_lists SET thumbnail_path = NULL WHERE id = ?",
                (list_id,),
            )
            conn.commit()
            conn.close()
            return True

        conn.close()
        return False
    except Exception as e:
        app_logger.error(
            f"Error checking/clearing thumbnail for list {list_id}: {str(e)}"
        )
        return False


def delete_reading_list(list_id):
    """
    Delete a reading list and all its entries.

    Args:
        list_id: ID of the reading list

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        # Delete entries first, then the list
        c.execute(
            "DELETE FROM reading_list_entries WHERE reading_list_id = ?", (list_id,)
        )
        c.execute("DELETE FROM reading_lists WHERE id = ?", (list_id,))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error deleting reading list {list_id}: {str(e)}")
        return False


def cleanup_orphaned_reading_list_entries():
    """
    Delete reading_list_entries that reference non-existent reading lists.

    Returns:
        Number of orphaned entries deleted
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            DELETE FROM reading_list_entries
            WHERE reading_list_id NOT IN (SELECT id FROM reading_lists)
        """)
        deleted_count = c.rowcount
        conn.commit()
        conn.close()
        if deleted_count > 0:
            app_logger.info(f"Cleaned up {deleted_count} orphaned reading list entries")
        return deleted_count
    except Exception as e:
        app_logger.error(f"Error cleaning up orphaned entries: {str(e)}")
        return 0


def delete_reading_list_entry(entry_id):
    """
    Delete a single entry from a reading list.

    Args:
        entry_id: ID of the entry to delete

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("DELETE FROM reading_list_entries WHERE id = ?", (entry_id,))
        deleted = c.rowcount > 0
        conn.commit()
        conn.close()
        return deleted
    except Exception as e:
        app_logger.error(f"Error deleting reading list entry {entry_id}: {str(e)}")
        return False


def reorder_reading_list_entries(list_id, entry_ids):
    """
    Reorder reading list entries by updating sort_order.

    Args:
        list_id: ID of the reading list
        entry_ids: Ordered list of entry IDs representing the new order

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        for i, eid in enumerate(entry_ids):
            c.execute(
                "UPDATE reading_list_entries SET sort_order = ? WHERE id = ? AND reading_list_id = ?",
                (i, eid, list_id),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error reordering reading list entries: {str(e)}")
        return False


def get_user_reading_lists_summary():
    """
    Get a lightweight summary of all reading lists for picker UIs.

    Returns:
        List of dicts with id and name keys
    """
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT id, name FROM reading_lists ORDER BY name ASC")
        result = [{"id": row["id"], "name": row["name"]} for row in c.fetchall()]
        conn.close()
        return result
    except Exception as e:
        app_logger.error(f"Error getting reading lists summary: {str(e)}")
        return []


def get_file_metadata_for_reading_list(file_path):
    """
    Get metadata from file_index for a given file path.

    Args:
        file_path: Path to the file

    Returns:
        Dict with ci_series, ci_number, ci_volume, ci_year or None
    """
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT ci_series, ci_number, ci_volume, ci_year FROM file_index WHERE path = ?",
            (file_path,),
        )
        row = c.fetchone()
        conn.close()
        if row:
            return dict(row)
        return None
    except Exception as e:
        app_logger.error(f"Error getting file metadata for {file_path}: {str(e)}")
        return None


def update_reading_list_thumbnail(list_id, thumbnail_path):
    """
    Update the thumbnail for a reading list.

    Args:
        list_id: ID of the reading list
        thumbnail_path: Path to the comic file to use as thumbnail

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "UPDATE reading_lists SET thumbnail_path = ? WHERE id = ?",
            (thumbnail_path, list_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error updating reading list thumbnail {list_id}: {str(e)}")
        return False


def update_reading_list_description(list_id, description):
    """
    Update the description of a reading list.

    Args:
        list_id: ID of the reading list
        description: New description text (or None to clear)

    Returns:
        True if successful, False otherwise
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.cursor().execute(
                "UPDATE reading_lists SET description = ? WHERE id = ?", (description, list_id)
            )
            conn.commit()
        return True
    except Exception as e:
        app_logger.error(f"Error updating reading list description {list_id}: {str(e)}")
        return False


def set_reading_list_track_wanted(list_id, enabled):
    """Opt a reading list into (or out of) the wanted list.

    When set, the list's unmatched entries appear on the Wanted page and are
    searched by the nightly GetComics sweep. Off by default -- see the
    ``track_wanted`` migration.

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE reading_lists SET track_wanted = ? WHERE id = ?",
            (1 if enabled else 0, list_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to set reading list {list_id} track_wanted: {e}")
        return False


def set_reading_list_exclude_auto_sync(list_id, excluded):
    """Exclude a reading list from (or return it to) the scheduled sync.

    ``core.reading_list_sync.sync_all`` skips an excluded list, so hand edits
    survive the nightly sweep. The manual Sync button is unaffected.

    Returns:
        True if successful, False otherwise
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.execute(
                "UPDATE reading_lists SET exclude_auto_sync = ? WHERE id = ?",
                (1 if excluded else 0, list_id),
            )
            conn.commit()
            return True
    except Exception as e:
        app_logger.error(f"Failed to set reading list {list_id} exclude_auto_sync: {e}")
        return False


def mark_reading_list_entries_queued(entry_ids):
    """Stamp ``last_queued_at`` on entries the sweep just queued a download for.

    Feeds the cooldown in ``core.wanted_reading_lists``: without it the sweep
    re-queues the same issue every night, because nothing files a reading-list
    download back onto its entry.

    Returns:
        Number of rows stamped.
    """
    ids = [int(i) for i in (entry_ids or []) if i is not None]
    if not ids:
        return 0
    try:
        conn = get_db_connection()
        if not conn:
            return 0
        c = conn.cursor()
        placeholders = ",".join("?" * len(ids))
        c.execute(
            f"UPDATE reading_list_entries SET last_queued_at = CURRENT_TIMESTAMP "
            f"WHERE id IN ({placeholders})",
            ids,
        )
        stamped = c.rowcount
        conn.commit()
        conn.close()
        return stamped
    except Exception as e:
        app_logger.error(f"Failed to stamp last_queued_at: {e}")
        return 0


def record_metron_issue_check(issue_id, seen_modified):
    """Remember that the refresh sweep looked at this Metron record.

    ``seen_modified`` is the record's ``modified`` as it was looked at; None (a
    304, which carries none) keeps the stored one and only moves the time.

    Never raises: a check we fail to record costs one repeated request.
    """
    parsed = _as_metron_id(issue_id)
    if parsed is None:
        return False
    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.execute(
                "INSERT INTO metron_issue_checks (issue_id, seen_modified, checked_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(issue_id) DO UPDATE SET "
                "seen_modified = COALESCE(excluded.seen_modified, seen_modified), "
                "checked_at = excluded.checked_at",
                (parsed, None if seen_modified is None else str(seen_modified), time.time()),
            )
            conn.commit()
            return True
    except Exception as e:
        app_logger.error(f"Failed to record Metron issue check: {e}")
        return False


def get_metron_issue_checks(issue_ids):
    """``{issue_id: (seen_modified, checked_at)}`` for the ids given.

    Returns ``{}`` on failure: a check we cannot read must never hold a file
    back, because the cost of that is a record nobody looks at again.
    """
    wanted = [i for i in (_as_metron_id(raw) for raw in issue_ids or []) if i is not None]
    if not wanted:
        return {}
    found = {}
    try:
        with db_conn() as conn:
            if not conn:
                return {}
            chunk = 500
            for start in range(0, len(wanted), chunk):
                batch = wanted[start:start + chunk]
                placeholders = ",".join("?" * len(batch))
                rows = conn.execute(
                    "SELECT issue_id, seen_modified, checked_at FROM metron_issue_checks "
                    f"WHERE issue_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    found[int(row[0])] = (row[1] or "", float(row[2] or 0))
        return found
    except Exception as e:
        app_logger.error(f"Failed to read Metron issue checks: {e}")
        return {}


def mark_wanted_issue_queued(series_id, issue_number):
    """Stamp that the sweep has just queued a download for this issue.

    The mapped-series counterpart of :func:`mark_reading_list_entries_queued`.
    Never raises: failing to record a stamp must not abort a queued download.
    """
    if series_id is None or issue_number in (None, ""):
        return False
    try:
        conn = get_db_connection()
        if not conn:
            return False
        try:
            conn.execute(
                "INSERT INTO wanted_queue_log (series_id, issue_number, last_queued_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(series_id, issue_number) "
                "DO UPDATE SET last_queued_at = CURRENT_TIMESTAMP",
                (int(series_id), str(issue_number)),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(f"Failed to stamp wanted_queue_log: {e}")
        return False


def get_wanted_queue_stamps(series_id):
    """``{issue_number: last_queued_at}`` for one series.

    Read once per series by the sweep rather than once per issue. Returns ``{}``
    on failure — a stamp we cannot read must never hold an issue back, because
    the cost of that is an issue nobody ever searches for again.
    """
    if series_id is None:
        return {}
    try:
        conn = get_db_connection()
        if not conn:
            return {}
        try:
            rows = conn.execute(
                "SELECT issue_number, last_queued_at FROM wanted_queue_log "
                "WHERE series_id = ?",
                (int(series_id),),
            ).fetchall()
            return {str(r[0]): r[1] for r in rows}
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(f"Failed to read wanted_queue_log: {e}")
        return {}


def mark_pack_queued(pack_key):
    """Remember that the sweep has just queued this pack.

    Never raises: failing to record it must not abort a queued download.
    """
    if not pack_key:
        return False
    try:
        conn = get_db_connection()
        if not conn:
            return False
        try:
            conn.execute(
                "INSERT INTO pack_queue_log (pack_key, last_queued_at) "
                "VALUES (?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(pack_key) DO UPDATE SET last_queued_at = CURRENT_TIMESTAMP",
                (str(pack_key),),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(f"Failed to stamp pack_queue_log: {e}")
        return False


def get_recently_queued_packs(days):
    """The keys of the packs queued in the last ``days`` days.

    Returns an empty set on failure: a hold we cannot read must not keep a
    pack back.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return set()
        try:
            rows = conn.execute(
                "SELECT pack_key FROM pack_queue_log "
                "WHERE last_queued_at > datetime('now', ?)",
                (f"-{int(days)} days",),
            ).fetchall()
            return {r[0] for r in rows}
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(f"Failed to read pack_queue_log: {e}")
        return set()


def clear_wanted_queue_stamp(series_id, issue_number):
    """Drop the stamp once the issue has actually been filed into the library."""
    if series_id is None or issue_number in (None, ""):
        return False
    try:
        conn = get_db_connection()
        if not conn:
            return False
        try:
            conn.execute(
                "DELETE FROM wanted_queue_log WHERE series_id = ? AND issue_number = ?",
                (int(series_id), str(issue_number)),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as e:
        app_logger.error(f"Failed to clear wanted_queue_log: {e}")
        return False


def update_reading_list_name(list_id, name):
    """
    Update the name of a reading list.

    Args:
        list_id: ID of the reading list
        name: New name for the reading list

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("UPDATE reading_lists SET name = ? WHERE id = ?", (name, list_id))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error updating reading list name {list_id}: {str(e)}")
        return False


def update_reading_list_tags(list_id, tags):
    """
    Update the tags for a reading list.

    Args:
        list_id: ID of the reading list
        tags: List of tag strings

    Returns:
        True if successful, False otherwise
    """
    import json

    try:
        conn = get_db_connection()
        c = conn.cursor()
        tags_json = json.dumps(tags) if tags else "[]"
        c.execute(
            "UPDATE reading_lists SET tags = ? WHERE id = ?", (tags_json, list_id)
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error updating reading list tags {list_id}: {str(e)}")
        return False


def get_all_reading_list_tags():
    """
    Get all unique tags across all reading lists for autocomplete.

    Returns:
        List of unique tag strings
    """
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            'SELECT tags FROM reading_lists WHERE tags IS NOT NULL AND tags != "[]"'
        )
        rows = c.fetchall()
        conn.close()

        all_tags = set()
        for row in rows:
            all_tags.update(_reading_list_tags(row[0]))

        return sorted(list(all_tags))
    except Exception as e:
        app_logger.error(f"Error getting all reading list tags: {str(e)}")
        return []


def get_recent_read_issues(limit=None, user_id=None):
    """
    Get the most recently read issues for recommendation context, for the
    current (or given) user.

    Args:
        limit: Maximum number of issues to return (None = no limit)

    Returns:
        List of dictionaries with 'issue_path', 'series_name' (inferred), 'read_at'
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(user_id)
        c = conn.cursor()

        # We need to extract series info. For now, we'll return the path and let the consumer process it,
        # or we can try to be smart about it.
        if limit:
            c.execute(
                """
                SELECT issue_path, read_at
                FROM issues_read
                WHERE user_id = ?
                ORDER BY read_at DESC
                LIMIT ?
            """,
                (uid, limit),
            )
        else:
            c.execute("""
                SELECT issue_path, read_at
                FROM issues_read
                WHERE user_id = ?
                ORDER BY read_at DESC
            """, (uid,))

        rows = c.fetchall()
        conn.close()

        results = []
        for row in rows:
            # Simple inference: get the parent folder name as series name
            path = row["issue_path"]
            series_name = os.path.basename(os.path.dirname(path))

            results.append(
                {
                    "title": os.path.basename(path),  # Filename as title
                    "series": series_name,
                    "path": path,
                    "read_at": row["read_at"],
                }
            )

        return results
    except Exception as e:
        app_logger.error(f"Error fetching recent read issues: {e}")
        return []


# =============================================================================
# Metron Publishers CRUD Operations
# =============================================================================


def save_publisher(publisher_id, name, path=None, logo=None, brand_keywords=None):
    """
    Save or update a publisher in the database.

    Args:
        publisher_id: Metron publisher ID
        name: Publisher name
        path: Optional local filesystem path
        logo: Optional path to logo image
        brand_keywords: Optional comma-separated brand keywords (Rebirth, New 52, etc.)

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT INTO publishers (id, name, path, logo, brand_keywords, created_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                path = COALESCE(excluded.path, publishers.path),
                logo = COALESCE(excluded.logo, publishers.logo),
                brand_keywords = COALESCE(excluded.brand_keywords, publishers.brand_keywords)
        """,
            (publisher_id, name, path, logo, brand_keywords),
        )

        conn.commit()
        app_logger.info(f"Saved publisher: {name} (ID: {publisher_id})")
        return True

    except Exception as e:
        app_logger.error(f"Failed to save publisher {publisher_id}: {e}")
        return False

    finally:
        if conn:
            conn.close()


def update_publisher_brand_keywords(publisher_id, brand_keywords):
    """
    Update brand keywords for a publisher.

    Args:
        publisher_id: Metron publisher ID
        brand_keywords: Comma-separated brand keywords (e.g., "Rebirth,New 52")

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            "UPDATE publishers SET brand_keywords = ? WHERE id = ?",
            (brand_keywords, publisher_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update brand keywords for publisher {publisher_id}: {e}")
        return False


def get_publisher_brand_keywords(publisher_name):
    """
    Get brand keywords for a publisher by name (case-insensitive).

    Args:
        publisher_name: Publisher name (e.g., "DC", "Marvel", "Image")

    Returns:
        List of brand keywords, or empty list if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            "SELECT brand_keywords FROM publishers WHERE LOWER(name) = LOWER(?)",
            (publisher_name,),
        )
        row = c.fetchone()
        conn.close()
        if row and row['brand_keywords']:
            return [kw.strip() for kw in row['brand_keywords'].split(',') if kw.strip()]
        return []
    except Exception as e:
        app_logger.error(f"Failed to get brand keywords for publisher {publisher_name}: {e}")
        return []


# Default brand keywords by publisher
DEFAULT_BRAND_KEYWORDS = {
    "DC": "Rebirth,New 52,All-Star",
    "Marvel": "Marvel NOW,Legacy,Ultimate,All-New,Fresh Start",
    "Image": "Black Flag,Top Shelf",
    "Dark Horse": "Maverick,Legion of Super-Heroes",
    "IDW": "Revolution,Artist's Edition",
    "Boom": "Discovering Wonderland",
    "Dynamite": "The Dark Tower",
    "Valiant": "Bloodshot,Harbinger",
}


def get_publisher_brand_keywords_with_defaults(publisher_name):
    """
    Get brand keywords for a publisher, falling back to defaults if none set.

    Args:
        publisher_name: Publisher name

    Returns:
        List of brand keywords
    """
    keywords = get_publisher_brand_keywords(publisher_name)
    if not keywords:
        # Check if there's a default for this publisher
        for pub_key, default_brands in DEFAULT_BRAND_KEYWORDS.items():
            if pub_key.lower() == publisher_name.lower():
                return [kw.strip() for kw in default_brands.split(',') if kw.strip()]
    return keywords


def get_publisher(publisher_id):
    """
    Get a publisher by ID.

    Args:
        publisher_id: Metron publisher ID

    Returns:
        Dict with publisher info, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        uid = _resolve_user_id(None)
        c = conn.cursor()
        c.execute(
            """
            SELECT p.id, p.name, p.path,
                   CASE WHEN ufp.publisher_id IS NOT NULL THEN 1 ELSE 0 END AS favorite,
                   p.logo, p.brand_keywords, p.created_at
            FROM publishers p
            LEFT JOIN user_favorite_publishers ufp
                   ON ufp.publisher_id = p.id AND ufp.user_id = ?
            WHERE p.id = ?
            """,
            (uid, publisher_id),
        )
        row = c.fetchone()
        conn.close()

        return dict(row) if row else None

    except Exception as e:
        app_logger.error(f"Failed to get publisher {publisher_id}: {e}")
        return None


def get_all_publishers():
    """
    Get all publishers from the database.

    Returns:
        List of dicts with publisher info, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        uid = _resolve_user_id(None)
        c = conn.cursor()
        c.execute("""
            SELECT p.id, p.name, p.path,
                   CASE WHEN ufp.publisher_id IS NOT NULL THEN 1 ELSE 0 END AS favorite,
                   p.logo, p.brand_keywords, p.created_at
            FROM publishers p
            LEFT JOIN user_favorite_publishers ufp
                   ON ufp.publisher_id = p.id AND ufp.user_id = ?
            ORDER BY p.name
        """, (uid,))
        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get all publishers: {e}")
        return []


def get_series_publishers(series_ids=None):
    """
    Get the cached Metron series_id -> publisher name map.

    Backs the Weekly Releases publisher filter: Metron's issue-list endpoint
    returns the series but not the publisher, so releases are grouped through
    this cache instead.

    Args:
        series_ids: Optional iterable of Metron series IDs to restrict to.
                    None returns the whole cache.

    Returns:
        Dict of {series_id: publisher_name}, empty on error
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return {}

        c = conn.cursor()
        if series_ids is None:
            c.execute("SELECT series_id, publisher_name FROM metron_series_publishers")
            rows = c.fetchall()
        else:
            ids = [int(sid) for sid in series_ids if sid is not None]
            if not ids:
                return {}
            rows = []
            # Chunked to stay under SQLite's variable limit on a big week.
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ",".join("?" * len(chunk))
                c.execute(
                    "SELECT series_id, publisher_name FROM metron_series_publishers"
                    f" WHERE series_id IN ({placeholders})",
                    chunk,
                )
                rows.extend(c.fetchall())

        return {row["series_id"]: row["publisher_name"] for row in rows}

    except Exception as e:
        app_logger.error(f"Failed to get series publishers: {e}")
        return {}

    finally:
        if conn:
            conn.close()


def save_series_publishers(mapping):
    """
    Upsert Metron series_id -> publisher name pairs into the cache.

    Args:
        mapping: Dict of {series_id: publisher_name} (falsy names are skipped)

    Returns:
        Number of rows written, 0 on error
    """
    if not mapping:
        return 0

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return 0

        rows = [
            (int(sid), str(name))
            for sid, name in mapping.items()
            if sid is not None and name
        ]
        if not rows:
            return 0

        c = conn.cursor()
        c.executemany(
            """
            INSERT INTO metron_series_publishers (series_id, publisher_name, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(series_id) DO UPDATE SET
                publisher_name = excluded.publisher_name,
                updated_at = CURRENT_TIMESTAMP
            """,
            rows,
        )
        conn.commit()
        return len(rows)

    except Exception as e:
        app_logger.error(f"Failed to save series publishers: {e}")
        return 0

    finally:
        if conn:
            conn.close()


def get_known_publisher_names(limit=40):
    """
    Get publisher names already seen in the series->publisher cache, most-used
    first.

    These are the cheap bulk-resolution candidates for the releases warm pass:
    one filtered issue-list call per known publisher resolves every one of that
    publisher's series in the window at once.

    Args:
        limit: Maximum number of names to return

    Returns:
        List of publisher names, empty on error
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT publisher_name, COUNT(*) AS series_count
            FROM metron_series_publishers
            GROUP BY publisher_name
            ORDER BY series_count DESC, publisher_name
            LIMIT ?
            """,
            (limit,),
        )
        return [row["publisher_name"] for row in c.fetchall()]

    except Exception as e:
        app_logger.error(f"Failed to get known publisher names: {e}")
        return []

    finally:
        if conn:
            conn.close()


def delete_publisher(publisher_id):
    """
    Delete a publisher from the database.

    Args:
        publisher_id: Publisher ID to delete

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM publishers WHERE id = ?", (publisher_id,))
        conn.commit()

        if c.rowcount > 0:
            app_logger.info(f"Deleted publisher ID: {publisher_id}")
            return True
        else:
            app_logger.warning(f"Publisher ID {publisher_id} not found")
            return False

    except Exception as e:
        app_logger.error(f"Failed to delete publisher {publisher_id}: {e}")
        return False

    finally:
        if conn:
            conn.close()


def update_publisher_logo(publisher_id, logo_path):
    """
    Update the logo path for a publisher.

    Args:
        publisher_id: Publisher ID to update
        logo_path: Path to the logo image

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            "UPDATE publishers SET logo = ? WHERE id = ?", (logo_path, publisher_id)
        )
        conn.commit()

        if c.rowcount > 0:
            app_logger.info(f"Updated logo for publisher ID: {publisher_id}")
            return True
        else:
            app_logger.warning(f"Publisher ID {publisher_id} not found")
            return False

    except Exception as e:
        app_logger.error(f"Failed to update publisher logo {publisher_id}: {e}")
        return False

    finally:
        if conn:
            conn.close()


# =============================================================================
# Metron Series CRUD Operations
# =============================================================================


class SeriesFolderInUse(Exception):
    """A manual mapping would assign another series' destination."""


def _folder_key(path):
    return os.path.normcase(os.path.normpath(path))


def _series_mapped_to_folder(conn, path, exclude_id):
    """The first series row other than ``exclude_id`` mapped to ``path``.

    ``id IS NOT ?`` and not ``id != ?``: with no id to exclude, ``!= NULL``
    matches nothing and every mapped folder would read as free.
    """
    conn.create_function("folder_key", 1, _folder_key)
    return conn.execute(
        """
        SELECT id, name FROM series
        WHERE id IS NOT ? AND mapped_path IS NOT NULL AND mapped_path != ''
          AND folder_key(mapped_path) = ?
        ORDER BY id LIMIT 1
        """,
        (exclude_id, _folder_key(path)),
    ).fetchone()


def find_series_mapped_to_folder(path, exclude_id=None):
    """``{id, name}`` of a series row other than ``exclude_id`` that is mapped
    to ``path``, or ``None`` (also on error).

    A read for wording a refusal before anything is written.
    ``save_series_mapping(protect_destination=True)`` asks again inside its
    write transaction, and that answer is the one that counts.
    """
    if not path:
        return None
    try:
        with db_conn() as conn:
            if not conn:
                return None
            row = _series_mapped_to_folder(conn, path, exclude_id)
            return {"id": row[0], "name": row[1]} if row else None
    except Exception as e:
        app_logger.error(f"Failed to look up the series mapped to {path}: {e}")
        return None


def save_series_mapping(series_data, mapped_path, cover_image=None, *, protect_destination=False):
    """
    Save a Metron series with its local directory mapping.

    Args:
        series_data: Dictionary with series data from Metron API
        mapped_path: Local directory path to map to
        cover_image: Optional cover image URL from first issue
        protect_destination: Reject a folder already mapped to another series
            (manual subscribe/map). Raise SeriesFolderInUse on conflict.

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()

        if protect_destination:
            # One write transaction for the check and upsert: two simultaneous
            # subscriptions to the same empty destination cannot both claim it.
            conn.execute("BEGIN IMMEDIATE")

            if _series_mapped_to_folder(conn, mapped_path, series_data.get("id")):
                raise SeriesFolderInUse("This folder is mapped to another series")

        # Extract publisher_id — handle both nested {"publisher": {"id": ...}} (API
        # model dump) and flat "publisher_id" (DB row from get_series_by_id)
        publisher = series_data.get("publisher")
        if isinstance(publisher, dict) and publisher.get("id"):
            publisher_id = publisher.get("id")
        else:
            publisher_id = series_data.get("publisher_id")

        # Handle status - can be string or object
        status = series_data.get("status")
        if isinstance(status, dict):
            status = status.get("name", str(status))

        # Handle imprint - can be string or object
        imprint = series_data.get("imprint")
        if isinstance(imprint, dict):
            imprint = imprint.get("name", str(imprint))

        # Convert URL fields to strings (mokkari returns Pydantic HttpUrl types)
        resource_url = series_data.get("resource_url")
        if resource_url:
            resource_url = str(resource_url)
        if cover_image:
            cover_image = str(cover_image)

        c.execute(
            """
            INSERT INTO series
            (id, name, sort_name, volume, status, publisher_id, imprint,
             volume_year, year_end, desc, cv_id, gcd_id, resource_url, mapped_path,
             cover_image, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                sort_name = excluded.sort_name,
                volume = excluded.volume,
                status = excluded.status,
                publisher_id = excluded.publisher_id,
                imprint = excluded.imprint,
                volume_year = excluded.volume_year,
                year_end = excluded.year_end,
                desc = excluded.desc,
                cv_id = excluded.cv_id,
                gcd_id = excluded.gcd_id,
                resource_url = excluded.resource_url,
                mapped_path = excluded.mapped_path,
                cover_image = COALESCE(excluded.cover_image, series.cover_image),
                updated_at = CURRENT_TIMESTAMP
        """,
            (
                series_data.get("id"),
                series_data.get("name"),
                series_data.get("sort_name"),
                series_data.get("volume"),
                status,
                publisher_id,
                imprint,
                series_data.get("year_began"),  # stored as volume_year
                series_data.get("year_end"),
                series_data.get("desc"),
                series_data.get("cv_id"),
                series_data.get("gcd_id"),
                resource_url,
                mapped_path,
                cover_image,
            ),
        )

        conn.commit()

        app_logger.info(
            f"Saved series mapping: {series_data.get('name')} -> {mapped_path}"
        )
        return True

    except SeriesFolderInUse:
        raise
    except Exception as e:
        app_logger.error(f"Failed to save series mapping: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def upsert_publisher_by_name(name, publisher_id=None):
    """
    Look up a publisher by name (case-insensitive); insert if missing.

    Used by pull-list import to re-link series rows to a publisher on a fresh
    DB, where the publisher_id from the export may not exist locally.

    Args:
        name: Publisher name to look up or create.
        publisher_id: Optional Metron publisher id; used when inserting if
            the name isn't found and the id is also unused.

    Returns:
        The publisher id (existing or new), or None if name is falsy.
    """
    if not name:
        return None
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute(
            "SELECT id FROM publishers WHERE name = ? COLLATE NOCASE LIMIT 1",
            (name,),
        )
        row = c.fetchone()
        if row:
            return row["id"] if hasattr(row, "keys") else row[0]

        if publisher_id is not None:
            c.execute("SELECT 1 FROM publishers WHERE id = ?", (publisher_id,))
            if not c.fetchone():
                c.execute(
                    "INSERT INTO publishers (id, name, created_at) "
                    "VALUES (?, ?, CURRENT_TIMESTAMP)",
                    (publisher_id, name),
                )
                conn.commit()
                return publisher_id

        c.execute(
            "INSERT INTO publishers (name, created_at) VALUES (?, CURRENT_TIMESTAMP)",
            (name,),
        )
        conn.commit()
        return c.lastrowid
    except Exception as e:
        app_logger.error(f"upsert_publisher_by_name failed for {name!r}: {e}")
        return None
    finally:
        if conn:
            conn.close()


def import_series_row(entry):
    """
    Insert or update a single series row from a pull-list import payload.

    On conflict only mapped_path and series_subscription are updated;
    synced metadata (name, status, desc, cover_image, etc.) is preserved.
    Does not call any external API.

    Args:
        entry: Dict shaped like the export schema (must contain "id").

    Returns:
        "inserted" if a new row was created, "updated" if an existing row
        was modified.

    Raises:
        ValueError: if entry is missing a usable series id.
        RuntimeError: if the database is unavailable.
    """
    if not isinstance(entry, dict):
        raise ValueError("Series entry must be an object")
    series_id = entry.get("id")
    if not isinstance(series_id, int):
        raise ValueError("Missing or invalid series id")

    conn = get_db_connection()
    if not conn:
        raise RuntimeError("Database unavailable")
    try:
        c = conn.cursor()

        # Resolve publisher_id: prefer an exact id match if it exists,
        # otherwise upsert by name.
        publisher_id = entry.get("publisher_id")
        if publisher_id is not None:
            c.execute("SELECT 1 FROM publishers WHERE id = ?", (publisher_id,))
            if not c.fetchone():
                publisher_id = None
        if publisher_id is None:
            publisher_id = upsert_publisher_by_name(
                entry.get("publisher_name"), entry.get("publisher_id")
            )

        c.execute("SELECT 1 FROM series WHERE id = ?", (series_id,))
        existed = c.fetchone() is not None

        c.execute(
            """
            INSERT INTO series (
                id, name, sort_name, volume, status, publisher_id,
                imprint, volume_year, year_end, cv_id, gcd_id,
                resource_url, mapped_path, series_subscription,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                mapped_path = excluded.mapped_path,
                series_subscription = excluded.series_subscription,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                series_id,
                entry.get("name"),
                entry.get("sort_name"),
                entry.get("volume"),
                entry.get("status"),
                publisher_id,
                entry.get("imprint"),
                entry.get("volume_year"),
                entry.get("year_end"),
                entry.get("cv_id"),
                entry.get("gcd_id"),
                entry.get("resource_url"),
                entry.get("mapped_path"),
                entry.get("series_subscription"),
            ),
        )
        conn.commit()
        return "updated" if existed else "inserted"
    finally:
        conn.close()


def update_series_desc(series_id, desc):
    """
    Update the description for a series.

    Args:
        series_id: Metron series ID
        desc: Description text to set

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            UPDATE series
            SET desc = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (desc, series_id),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Updated description for series {series_id}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to update series description: {e}")
        return False


def get_series_mapping(series_id):
    """
    Get the mapped path for a series.

    Args:
        series_id: Metron series ID

    Returns:
        Mapped path string, or None if not mapped
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute("SELECT mapped_path FROM series WHERE id = ?", (series_id,))
        row = c.fetchone()
        conn.close()

        return row["mapped_path"] if row else None

    except Exception as e:
        app_logger.error(f"Failed to get series mapping for {series_id}: {e}")
        return None


def find_mapped_series_by_cv_id(cv_id, exclude_id=None):
    """The mapped series rows that name ComicVine volume ``cv_id``, other than
    ``exclude_id``: ``[{id, name, mapped_path}]``. Empty on no match or error."""
    if not cv_id:
        return []
    try:
        with db_conn() as conn:
            if not conn:
                return []
            rows = conn.execute(
                """
                SELECT id, name, mapped_path FROM series
                WHERE cv_id = ? AND id != ?
                  AND mapped_path IS NOT NULL AND mapped_path != ''
                ORDER BY id
                """,
                (cv_id, exclude_id if exclude_id is not None else -1),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        app_logger.error(f"Failed to look up series by ComicVine id {cv_id}: {e}")
        return []


def list_series_mapped_to_folder(folder_path):
    """The series rows whose ``mapped_path`` is ``folder_path``:
    ``[{id, name, cv_id, volume_year}]``. Empty on no match or error.

    Not ``find_series_mapped_to_folder``, which answers a different question
    (is the folder taken by *another* series?) with one ``{id, name}``. The
    two once shared that name; this one, defined later, replaced the other
    and every Map and Subscribe request failed.

    Both compare ``_folder_key`` of the stored path and of the one asked
    about, so they cannot disagree about whether a folder is mapped. This one
    used to match the stored string against a few spellings of the argument
    and never normalised the stored side: a mapping saved as ``/data/DC//X``
    was "taken" for Map and "unmapped" for bulk metadata, which then resolved
    the folder by its covers.
    """
    if not folder_path:
        return []
    try:
        with db_conn() as conn:
            if not conn:
                return []
            conn.create_function("folder_key", 1, _folder_key)
            rows = conn.execute(
                """
                SELECT id, name, cv_id, volume_year FROM series
                WHERE mapped_path IS NOT NULL AND mapped_path != ''
                  AND folder_key(mapped_path) = ?
                ORDER BY id
                """,
                (_folder_key(folder_path),),
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        app_logger.error(f"Failed to look up the series mapped to {folder_path}: {e}")
        return []


def get_series_by_id(series_id):
    """
    Get full series info by ID.

    Args:
        series_id: Metron series ID

    Returns:
        Dict with series info, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            """
            SELECT ms.*, p.name as publisher_name, ms.volume_year as year_began
            FROM series ms
            LEFT JOIN publishers p ON ms.publisher_id = p.id
            WHERE ms.id = ?
        """,
            (series_id,),
        )
        row = c.fetchone()
        conn.close()

        return dict(row) if row else None

    except Exception as e:
        app_logger.error(f"Failed to get series {series_id}: {e}")
        return None


def get_all_mapped_series():
    """
    Get all series that have been mapped to local directories.

    Returns:
        List of dicts with series info
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute("""
            SELECT ms.*, p.name as publisher_name, ms.volume_year as year_began
            FROM series ms
            LEFT JOIN publishers p ON ms.publisher_id = p.id
            WHERE ms.mapped_path IS NOT NULL AND ms.mapped_path != ''
            ORDER BY ms.name
        """)
        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get mapped series: {e}")
        return []


def get_mapped_series_ids():
    """Return a set of Metron series ids that have a mapped local folder (subscribed)."""
    try:
        conn = get_db_connection()
        if not conn:
            return set()

        c = conn.cursor()
        c.execute(
            "SELECT id FROM series WHERE mapped_path IS NOT NULL AND mapped_path != ''"
        )
        rows = c.fetchall()
        conn.close()

        return {row["id"] for row in rows}

    except Exception as e:
        app_logger.error(f"Failed to get mapped series ids: {e}")
        return set()


def normalize_series_name(name):
    """
    Normalize a series name for matching purposes.
    Handles variations like "Spider-Man" vs "Spiderman", "The Avengers" vs "Avengers".
    """
    import re

    if not name:
        return ""
    # Lowercase
    name = name.lower()
    # Remove leading articles
    name = re.sub(r"^(the|a|an)\s+", "", name)
    # Remove punctuation and special characters (keep alphanumerics and spaces)
    name = re.sub(r"[^a-z0-9\s]", "", name)
    # Collapse whitespace
    name = re.sub(r"\s+", " ", name).strip()
    return name


def get_tracked_series_lookup():
    """
    Get a lookup set of tracked series by (normalized_name, volume).
    Used for matching releases to tracked series without needing series ID.

    Returns:
        Set of (normalized_name, volume) tuples
    """
    try:
        conn = get_db_connection()
        if not conn:
            return set()

        c = conn.cursor()
        c.execute("""
            SELECT name, volume
            FROM series
            WHERE mapped_path IS NOT NULL
        """)
        rows = c.fetchall()
        conn.close()

        lookup = set()
        for row in rows:
            normalized = normalize_series_name(row["name"])
            volume = row["volume"] or 0
            lookup.add((normalized, volume))

        return lookup

    except Exception as e:
        app_logger.error(f"Failed to get tracked series lookup: {e}")
        return set()


def remove_series_mapping(series_id):
    """
    Remove the mapping for a series (keeps series data, clears mapped_path).

    Args:
        series_id: Metron series ID

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            UPDATE series
            SET mapped_path = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (series_id,),
        )

        conn.commit()
        conn.close()

        app_logger.info(f"Removed series mapping for ID: {series_id}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to remove series mapping for {series_id}: {e}")
        return False


# =============================================================================
# Issues CRUD Operations (Metron Issue Caching)
# =============================================================================


# An upsert, never ``INSERT OR REPLACE``: on a primary-key conflict REPLACE
# *deletes* the existing row and inserts a new one, and
# ``collection_status.issue_id`` is ``ON DELETE CASCADE`` with foreign keys on.
# So every re-save of an issue the library already knew (scheduled series sync,
# ``?refresh=true``, automap, Mylar import) silently deleted its
# collection_status row, and owned issues read as missing until the next
# collection scan (#781). ``created_at`` is kept by leaving it out of the SET.
_ISSUE_UPSERT_SQL = """
    INSERT INTO issues
    (id, series_id, number, name, cover_date, store_date, image, resource_url, cv_id,
     created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
    ON CONFLICT(id) DO UPDATE SET
        series_id = excluded.series_id,
        number = excluded.number,
        name = excluded.name,
        cover_date = excluded.cover_date,
        store_date = excluded.store_date,
        image = excluded.image,
        resource_url = excluded.resource_url,
        cv_id = excluded.cv_id,
        updated_at = CURRENT_TIMESTAMP
"""


def _issue_upsert_params(issue_dict, series_id):
    """The parameter tuple for ``_ISSUE_UPSERT_SQL`` from one issue dict."""
    return (
        issue_dict.get("id"),
        series_id,
        str(issue_dict.get("number", "")),
        issue_dict.get("issue_name") or issue_dict.get("name"),
        issue_dict.get("cover_date"),
        issue_dict.get("store_date"),
        str(issue_dict.get("image")) if issue_dict.get("image") else None,
        str(issue_dict.get("resource_url")) if issue_dict.get("resource_url") else None,
        issue_dict.get("cv_id"),
    )


def save_issue(issue_data, series_id):
    """
    Save or update a single issue in the database.

    Updates in place, so rows that reference the issue (collection_status)
    survive a re-save.

    Args:
        issue_data: Dict with issue data from Metron API
        series_id: Metron series ID

    Returns:
        True if successful, False otherwise
    """
    try:
        if not issue_data.get("id"):
            app_logger.error("Issue data missing 'id' field")
            return False

        with db_conn() as conn:
            if not conn:
                return False
            conn.execute(_ISSUE_UPSERT_SQL, _issue_upsert_params(issue_data, series_id))
            conn.commit()
        return True

    except Exception as e:
        app_logger.error(f"Failed to save issue {issue_data.get('id')}: {e}")
        return False


def save_issues_bulk(issues_list, series_id):
    """
    Save multiple issues in a single transaction.

    Args:
        issues_list: List of issue dicts from Metron API
        series_id: Metron series ID

    Returns:
        Number of issues saved, or -1 on error
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return -1

        c = conn.cursor()
        saved_count = 0

        for issue_data in issues_list:
            # Handle Pydantic models or dicts - convert first
            if hasattr(issue_data, "model_dump"):
                issue_dict = issue_data.model_dump(mode="json")
            elif hasattr(issue_data, "dict"):
                issue_dict = issue_data.dict()
            elif hasattr(issue_data, "id"):
                # Object with attributes - convert to dict
                issue_dict = {
                    "id": getattr(issue_data, "id", None),
                    "number": getattr(issue_data, "number", ""),
                    "name": getattr(issue_data, "issue_name", None)
                    or getattr(issue_data, "name", None),
                    "cover_date": getattr(issue_data, "cover_date", None),
                    "store_date": getattr(issue_data, "store_date", None),
                    "image": getattr(issue_data, "image", None),
                    "resource_url": getattr(issue_data, "resource_url", None),
                    "cv_id": getattr(issue_data, "cv_id", None),
                }
            else:
                issue_dict = issue_data

            issue_id = issue_dict.get("id")
            if not issue_id:
                continue

            c.execute(_ISSUE_UPSERT_SQL, _issue_upsert_params(issue_dict, series_id))
            saved_count += 1

        conn.commit()
        app_logger.info(f"Saved {saved_count} issues for series {series_id}")
        return saved_count

    except Exception as e:
        app_logger.error(f"Failed to save issues bulk for series {series_id}: {e}")
        return -1

    finally:
        if conn:
            conn.close()


def get_issues_for_series(series_id):
    """
    Get all cached issues for a series.

    Args:
        series_id: Metron series ID

    Returns:
        List of issue dicts, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT id, series_id, number, name, cover_date, store_date, image, resource_url, cv_id,
                   created_at, updated_at
            FROM issues
            WHERE series_id = ?
            ORDER BY
                CASE WHEN number GLOB '[0-9]*' THEN CAST(number AS INTEGER) ELSE 999999 END,
                number
        """,
            (series_id,),
        )

        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get issues for series {series_id}: {e}")
        return []


def get_issue_by_id(issue_id):
    """
    Get a single issue by ID.

    Args:
        issue_id: Metron issue ID

    Returns:
        Issue dict, or None if not found
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute("SELECT * FROM issues WHERE id = ?", (issue_id,))
        row = c.fetchone()
        conn.close()

        return dict(row) if row else None

    except Exception as e:
        app_logger.error(f"Failed to get issue {issue_id}: {e}")
        return None


def get_wanted_issues():
    """
    Get all released issues from mapped series that may be missing.
    Returns issues with store_date <= today (released) or NULL (unknown).

    Returns:
        List of issue dicts with series info, or empty list on error
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute("""
            SELECT i.*, s.name as series_name, s.volume as series_volume,
                   s.mapped_path, s.publisher_id
            FROM issues i
            JOIN series s ON i.series_id = s.id
            WHERE s.mapped_path IS NOT NULL
              AND (s.monitored = 1 OR s.monitored IS NULL)
              AND (i.store_date <= date('now') OR i.store_date IS NULL)
            ORDER BY s.name, i.number
        """)

        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get wanted issues: {e}")
        return []


def update_series_sync_time(series_id, issue_count=None, status=None):
    """
    Update the last_synced_at timestamp for a series.

    Args:
        series_id: Metron series ID
        issue_count: Optional issue count to update
        status: Optional status string to update (e.g. "Ended", "Cancelled")

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        if issue_count is not None:
            c.execute(
                """
                UPDATE series
                SET last_synced_at = CURRENT_TIMESTAMP,
                    issue_count = ?,
                    status = COALESCE(?, status),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """,
                (issue_count, status, series_id),
            )
        else:
            c.execute(
                """
                UPDATE series
                SET last_synced_at = CURRENT_TIMESTAMP,
                    status = COALESCE(?, status),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """,
                (status, series_id),
            )

        conn.commit()
        app_logger.info(f"Updated sync time for series {series_id}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to update sync time for series {series_id}: {e}")
        return False

    finally:
        if conn:
            conn.close()


def get_series_needing_sync(hours=24):
    """
    Get mapped series that haven't been synced recently.

    Args:
        hours: Number of hours since last sync to consider stale

    Returns:
        List of series dicts needing sync
    """
    from helpers.comicvine_ids import COMICVINE_SERIES_ID_OFFSET

    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute(
            """
            SELECT *, volume_year as year_began
            FROM series
            WHERE mapped_path IS NOT NULL
              AND id < ?
              AND (last_synced_at IS NULL
                   OR last_synced_at < datetime('now', ? || ' hours'))
            ORDER BY last_synced_at ASC NULLS FIRST
        """,
            (COMICVINE_SERIES_ID_OFFSET, f"-{hours}"),
        )

        rows = c.fetchall()
        conn.close()

        return [dict(row) for row in rows]

    except Exception as e:
        app_logger.error(f"Failed to get series needing sync: {e}")
        return []


def delete_issues_for_series(series_id):
    """
    Delete all cached issues for a series.

    Args:
        series_id: Metron series ID

    Returns:
        True if successful, False otherwise
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("DELETE FROM issues WHERE series_id = ?", (series_id,))

        deleted = c.rowcount
        conn.commit()
        conn.close()

        app_logger.info(f"Deleted {deleted} issues for series {series_id}")
        return True

    except Exception as e:
        app_logger.error(f"Failed to delete issues for series {series_id}: {e}")
        return False


def cleanup_stale_issues(series_id, valid_issue_ids):
    """
    Remove issues that no longer exist in API response.
    Used to clean up deleted issues without removing all and re-inserting.

    Args:
        series_id: Metron series ID
        valid_issue_ids: Set of issue IDs that should be kept
    """
    if not valid_issue_ids:
        return

    try:
        conn = get_db_connection()
        if not conn:
            return

        c = conn.cursor()
        placeholders = ",".join("?" * len(valid_issue_ids))
        c.execute(
            "DELETE FROM issues WHERE series_id = ? AND id NOT IN ("
            + placeholders
            + ")",
            (series_id, *valid_issue_ids),
        )

        deleted = c.rowcount
        conn.commit()
        conn.close()

        if deleted > 0:
            app_logger.info(
                f"Cleaned up {deleted} stale issue(s) for series {series_id}"
            )

    except Exception as e:
        app_logger.error(f"Failed to cleanup stale issues for series {series_id}: {e}")


# =============================================================================
# Collection Status Cache Functions
# =============================================================================


def get_collection_status_for_series(series_id):
    """
    Get cached collection status for a series.

    Args:
        series_id: Metron series ID

    Returns:
        List of dicts with issue_id, issue_number, found, file_path, file_mtime, matched_via
        or None if no cache exists
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute(
            """
            SELECT issue_id, issue_number, found, file_path, file_mtime, matched_via
            FROM collection_status
            WHERE series_id = ?
        """,
            (series_id,),
        )

        rows = c.fetchall()
        return [dict(row) for row in rows] if rows else None
    except Exception as e:
        app_logger.error(f"Failed to get collection status for series {series_id}: {e}")
        return None
    finally:
        if conn:
            conn.close()


def count_collection_status_rows():
    """Return the number of cached issue->file matches across all series.

    Used at startup to detect a cache the one-time boundary purge emptied:
    nothing else rebuilds it until each series page is opened, so "On the Stack"
    (which reads this table directly), the Pull List counts and the series pages
    would all stay blank until then.
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return 0
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM collection_status")
        row = c.fetchone()
        return row[0] if row else 0
    except Exception as e:
        app_logger.error(f"Failed to count collection status rows: {e}")
        return 0
    finally:
        if conn:
            conn.close()


def save_collection_status_bulk(entries):
    """
    Save multiple collection status entries in a transaction.

    Args:
        entries: List of dicts with series_id, issue_id, issue_number, found, file_path, file_mtime, matched_via

    Returns:
        True if successful, False otherwise
    """
    if not entries:
        return True

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.executemany(
            """
            INSERT OR REPLACE INTO collection_status
            (series_id, issue_id, issue_number, found, file_path, file_mtime, matched_via, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
            [
                (
                    e["series_id"],
                    e["issue_id"],
                    e["issue_number"],
                    e["found"],
                    e["file_path"],
                    e["file_mtime"],
                    e["matched_via"],
                )
                for e in entries
            ],
        )
        conn.commit()
        app_logger.debug(f"Saved {len(entries)} collection status entries")
        return True
    except Exception as e:
        app_logger.error(f"Failed to save collection status bulk: {e}")
        return False
    finally:
        if conn:
            conn.close()


def invalidate_collection_status_for_series(series_id):
    """
    Remove cached collection status for a series (triggers re-scan on next view).

    Args:
        series_id: Metron series ID
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return

        c = conn.cursor()
        c.execute("DELETE FROM collection_status WHERE series_id = ?", (series_id,))
        deleted = c.rowcount
        conn.commit()
        if deleted > 0:
            app_logger.debug(
                f"Invalidated {deleted} collection status entries for series {series_id}"
            )
    except Exception as e:
        app_logger.error(
            f"Failed to invalidate collection status for series {series_id}: {e}"
        )
    finally:
        if conn:
            conn.close()


def invalidate_collection_status_for_path(file_path):
    """
    Invalidate cache entries that reference a specific file path or directory.
    Called when files are added, removed, or modified.

    Args:
        file_path: Path to the file or directory that changed
    """
    import os

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return

        c = conn.cursor()

        # Get the directory (if file_path is a file, get its parent)
        if os.path.isfile(file_path):
            directory = os.path.dirname(file_path)
        else:
            directory = file_path

        # Find series with this mapped_path
        c.execute("SELECT id FROM series WHERE mapped_path = ?", (directory,))
        rows = c.fetchall()

        if rows:
            series_ids = [row[0] for row in rows]
            placeholders = ",".join("?" * len(series_ids))
            c.execute(
                "DELETE FROM collection_status WHERE series_id IN ("
                + placeholders
                + ")",
                series_ids,
            )
            deleted = c.rowcount
            conn.commit()
            if deleted > 0:
                app_logger.debug(
                    f"Invalidated {deleted} collection status entries for path {directory}"
                )
    except Exception as e:
        app_logger.error(
            f"Failed to invalidate collection status for path {file_path}: {e}"
        )
    finally:
        if conn:
            conn.close()


# =====================================================
# WANTED ISSUES CACHE FUNCTIONS
# =====================================================


def get_cached_wanted_issues():
    """
    Get all cached wanted issues from the database.

    Returns:
        List of dicts with issue and series info, sorted by store_date
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        c.execute("""
            SELECT id, series_id, issue_id, issue_number, issue_name,
                   store_date, cover_date, image, series_name, series_volume, cached_at
            FROM wanted_issues
            ORDER BY store_date ASC, series_name ASC, issue_number ASC
        """)
        rows = c.fetchall()

        return [
            {
                "id": row[0],
                "series_id": row[1],
                "issue_id": row[2],
                "issue_number": row[3],
                "issue_name": row[4],
                "store_date": row[5],
                "cover_date": row[6],
                "image": row[7],
                "series_name": row[8],
                "series_volume": row[9],
                "cached_at": row[10],
            }
            for row in rows
        ]
    except Exception as e:
        app_logger.error(f"Failed to get cached wanted issues: {e}")
        return []
    finally:
        if conn:
            conn.close()


def save_wanted_issues_for_series(series_id, series_name, series_volume, wanted_list):
    """
    Save wanted issues for a series to the cache.
    Replaces any existing entries for this series.

    Args:
        series_id: Metron series ID
        series_name: Series name
        series_volume: Series volume number
        wanted_list: List of issue dicts with id, number, name, store_date, cover_date, image
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        # Clear existing entries for this series
        c.execute("DELETE FROM wanted_issues WHERE series_id = ?", (series_id,))

        # Insert new entries
        if wanted_list:
            c.executemany(
                """
                INSERT INTO wanted_issues
                (series_id, issue_id, issue_number, issue_name, store_date, cover_date, image, series_name, series_volume, cached_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
                [
                    (
                        series_id,
                        i.get("id"),
                        i.get("number"),
                        i.get("name"),
                        i.get("store_date"),
                        i.get("cover_date"),
                        i.get("image"),
                        series_name,
                        series_volume,
                    )
                    for i in wanted_list
                ],
            )

        conn.commit()
        app_logger.debug(
            f"Saved {len(wanted_list)} wanted issues for series {series_id}"
        )
        return True
    except Exception as e:
        app_logger.error(f"Failed to save wanted issues for series {series_id}: {e}")
        return False
    finally:
        if conn:
            conn.close()


def clear_wanted_cache_for_series(series_id):
    """
    Clear wanted cache for a specific series.
    Called when downloads complete or series is synced.

    Args:
        series_id: Metron series ID
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return

        c = conn.cursor()
        c.execute("DELETE FROM wanted_issues WHERE series_id = ?", (series_id,))
        deleted = c.rowcount
        conn.commit()
        if deleted > 0:
            app_logger.debug(
                f"Cleared {deleted} wanted issues cache entries for series {series_id}"
            )
    except Exception as e:
        app_logger.error(f"Failed to clear wanted cache for series {series_id}: {e}")
    finally:
        if conn:
            conn.close()


def remove_wanted_issues(series_id, issue_numbers):
    """
    Delete specific issue rows from the wanted cache for a series.

    Unlike clear_wanted_cache_for_series (which removes every wanted row for the
    series and leaves the page under-reporting until the next full rebuild), this
    surgically prunes only the issues that are now satisfied by a file on disk.

    Args:
        series_id: Metron series ID
        issue_numbers: Iterable of issue number strings to remove

    Returns:
        Number of rows deleted.
    """
    numbers = [str(n) for n in issue_numbers if n is not None and str(n) != ""]
    if not numbers:
        return 0

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return 0

        c = conn.cursor()
        placeholders = ",".join("?" * len(numbers))
        c.execute(
            "DELETE FROM wanted_issues WHERE series_id = ? AND issue_number IN ("
            + placeholders
            + ")",
            [series_id, *numbers],
        )
        deleted = c.rowcount
        conn.commit()
        if deleted > 0:
            app_logger.debug(
                f"Removed {deleted} wanted issue(s) for series {series_id}: {numbers}"
            )
        return deleted
    except Exception as e:
        app_logger.error(f"Failed to remove wanted issues for series {series_id}: {e}")
        return 0
    finally:
        if conn:
            conn.close()


def clear_wanted_cache_all():
    """Clear all wanted issues cache."""
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return

        c = conn.cursor()
        c.execute("DELETE FROM wanted_issues")
        deleted = c.rowcount
        conn.commit()
        if deleted > 0:
            app_logger.debug(f"Cleared all {deleted} wanted issues cache entries")
    except Exception as e:
        app_logger.error(f"Failed to clear wanted cache: {e}")
    finally:
        if conn:
            conn.close()


def get_wanted_cache_age():
    """
    Get the age of the oldest cache entry.

    Returns:
        String like "5 minutes ago" or None if cache is empty
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return None

        c = conn.cursor()
        c.execute("SELECT MIN(cached_at) FROM wanted_issues")
        row = c.fetchone()

        if not row or not row[0]:
            return None

        from datetime import datetime

        cached_at = (
            datetime.fromisoformat(row[0].replace("Z", "+00:00"))
            if "T" in row[0]
            else datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        )
        now = datetime.now()
        diff = now - cached_at

        seconds = diff.total_seconds()
        if seconds < 60:
            return "just now"
        elif seconds < 3600:
            minutes = int(seconds / 60)
            return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
        elif seconds < 86400:
            hours = int(seconds / 3600)
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        else:
            days = int(seconds / 86400)
            return f"{days} day{'s' if days != 1 else ''} ago"
    except Exception as e:
        app_logger.error(f"Failed to get wanted cache age: {e}")
        return None
    finally:
        if conn:
            conn.close()


# ============================================================
# Issue Manual Status Functions (owned/skipped)
# ============================================================


def ensure_manual_status_table():
    """Ensure the issue_manual_status table exists (for existing databases)."""
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS issue_manual_status (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                issue_number TEXT NOT NULL,
                status TEXT NOT NULL,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(series_id, issue_number),
                FOREIGN KEY (series_id) REFERENCES series(id) ON DELETE CASCADE
            )
        """)
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_issue_manual_status_series ON issue_manual_status(series_id)"
        )
        conn.commit()
        return True
    except Exception as e:
        app_logger.error(f"Failed to ensure manual status table: {e}")
        return False
    finally:
        if conn:
            conn.close()


def get_manual_status_for_series(series_id):
    """
    Get all manually-marked issue statuses for a series.

    Args:
        series_id: Metron series ID

    Returns:
        Dict mapping issue_number to {status, notes} or empty dict
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return {}

        c = conn.cursor()
        c.execute(
            """
            SELECT issue_number, status, notes
            FROM issue_manual_status
            WHERE series_id = ?
        """,
            (series_id,),
        )

        rows = c.fetchall()
        result = {
            row["issue_number"]: {"status": row["status"], "notes": row["notes"]}
            for row in rows
        }
        if result:
            app_logger.debug(f"Manual status for series {series_id}: {result}")
        return result
    except Exception as e:
        app_logger.error(f"Failed to get manual status for series {series_id}: {e}")
        return {}
    finally:
        if conn:
            conn.close()


def set_manual_status(series_id, issue_number, status, notes=None):
    """
    Set or update manual status for an issue.

    Args:
        series_id: Metron series ID
        issue_number: Issue number (as string)
        status: 'owned' or 'skipped'
        notes: Optional notes text

    Returns:
        True if successful, False otherwise
    """
    if status not in ("owned", "skipped"):
        app_logger.error(f"Invalid manual status: {status}")
        return False

    # Ensure table exists (for existing databases)
    ensure_manual_status_table()

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            INSERT INTO issue_manual_status (series_id, issue_number, status, notes)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(series_id, issue_number) DO UPDATE SET
                status = excluded.status,
                notes = excluded.notes,
                created_at = CURRENT_TIMESTAMP
        """,
            (series_id, str(issue_number), status, notes),
        )
        conn.commit()
        app_logger.info(
            f"Set manual status for series {series_id} issue {issue_number}: {status}"
        )
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to set manual status for series {series_id} issue {issue_number}: {e}"
        )
        return False
    finally:
        if conn:
            conn.close()


def clear_manual_status(series_id, issue_number):
    """
    Clear manual status for an issue (revert to normal detection).

    Args:
        series_id: Metron series ID
        issue_number: Issue number (as string)

    Returns:
        True if successful, False otherwise
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            """
            DELETE FROM issue_manual_status
            WHERE series_id = ? AND issue_number = ?
        """,
            (series_id, str(issue_number)),
        )
        deleted = c.rowcount
        conn.commit()
        if deleted > 0:
            app_logger.info(
                f"Cleared manual status for series {series_id} issue {issue_number}"
            )
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to clear manual status for series {series_id} issue {issue_number}: {e}"
        )
        return False
    finally:
        if conn:
            conn.close()


def bulk_set_manual_status(series_id, issue_numbers, status, notes=None):
    """
    Set manual status for multiple issues at once.

    Args:
        series_id: Metron series ID
        issue_numbers: List of issue numbers (as strings)
        status: 'owned' or 'skipped'
        notes: Optional notes text (applies to all)

    Returns:
        Number of issues updated, or -1 on error
    """
    if status not in ("owned", "skipped"):
        app_logger.error(f"Invalid manual status: {status}")
        return -1

    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return -1

        c = conn.cursor()
        count = 0
        for issue_number in issue_numbers:
            c.execute(
                """
                INSERT INTO issue_manual_status (series_id, issue_number, status, notes)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(series_id, issue_number) DO UPDATE SET
                    status = excluded.status,
                    notes = excluded.notes,
                    created_at = CURRENT_TIMESTAMP
            """,
                (series_id, str(issue_number), status, notes),
            )
            count += 1
        conn.commit()
        app_logger.info(
            f"Bulk set manual status for series {series_id}: {count} issues marked as {status}"
        )
        return count
    except Exception as e:
        app_logger.error(
            f"Failed to bulk set manual status for series {series_id}: {e}"
        )
        return -1
    finally:
        if conn:
            conn.close()


def bulk_clear_manual_status(series_id, issue_numbers):
    """
    Clear manual status for multiple issues at once.

    Args:
        series_id: Metron series ID
        issue_numbers: List of issue numbers (as strings)

    Returns:
        Number of issues cleared, or -1 on error
    """
    conn = None
    try:
        conn = get_db_connection()
        if not conn:
            return -1

        c = conn.cursor()
        count = 0
        for issue_number in issue_numbers:
            c.execute(
                """
                DELETE FROM issue_manual_status
                WHERE series_id = ? AND issue_number = ?
            """,
                (series_id, str(issue_number)),
            )
            count += c.rowcount
        conn.commit()
        app_logger.info(
            f"Bulk cleared manual status for series {series_id}: {count} issues cleared"
        )
        return count
    except Exception as e:
        app_logger.error(
            f"Failed to bulk clear manual status for series {series_id}: {e}"
        )
        return -1
    finally:
        if conn:
            conn.close()


# =============================================================================
# Provider Credential Functions
# =============================================================================


def save_provider_credentials(provider_type: str, credentials: dict) -> bool:
    """
    Save encrypted provider credentials to the database.

    Args:
        provider_type: Provider identifier (e.g., 'metron', 'comicvine')
        credentials: Dictionary of credential data

    Returns:
        True if saved successfully, False otherwise
    """
    try:
        from models.providers.crypto import encrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error(
                "Cannot save credentials: cryptography library not available"
            )
            return False

        ciphertext, nonce = encrypt_credentials(credentials)
        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO provider_credentials (provider_type, credentials_encrypted, credentials_nonce, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(provider_type) DO UPDATE SET
                credentials_encrypted = excluded.credentials_encrypted,
                credentials_nonce = excluded.credentials_nonce,
                updated_at = CURRENT_TIMESTAMP
        """,
            (provider_type, ciphertext, nonce),
        )
        conn.commit()
        conn.close()
        invalidate_provider_client_caches()
        app_logger.info(f"Saved credentials for provider: {provider_type}")
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to save provider credentials for {provider_type}: {e}"
        )
        return False


def invalidate_provider_client_caches() -> None:
    """Drop cached provider instances and API clients after a credential change.

    Provider instances and the Simyan/mokkari clients they hold are cached per
    credential set for the life of the process, so without this a saved key
    keeps being ignored in favour of the old one. Best-effort and never fatal:
    a failure here costs a stale client, not a failed save.
    """
    try:
        from models.providers import invalidate_provider_cache

        invalidate_provider_cache()
    except Exception as e:
        app_logger.warning(f"Could not clear provider instance cache: {e}")
    try:
        from models.comicvine import invalidate_cv_client_cache

        invalidate_cv_client_cache()
    except Exception as e:
        app_logger.warning(f"Could not clear ComicVine client cache: {e}")
    try:
        from models.metron import invalidate_session_cache

        invalidate_session_cache()
    except Exception as e:
        app_logger.warning(f"Could not clear Metron session cache: {e}")
    try:
        from models.inducks import invalidate_inducks_table_cache

        invalidate_inducks_table_cache()
    except Exception as e:
        app_logger.warning(f"Could not clear INDUCKS table cache: {e}")


def get_provider_credentials(provider_type: str) -> Optional[dict]:
    """
    Get decrypted provider credentials from the database.

    Args:
        provider_type: Provider identifier (e.g., 'metron', 'comicvine')

    Returns:
        Decrypted credentials dictionary, or None if not found
    """
    try:
        from models.providers.crypto import decrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error(
                "Cannot get credentials: cryptography library not available"
            )
            return None

        conn = get_db_connection()
        row = conn.execute(
            """
            SELECT credentials_encrypted, credentials_nonce
            FROM provider_credentials WHERE provider_type = ?
        """,
            (provider_type,),
        ).fetchone()
        conn.close()

        if not row:
            return None

        return decrypt_credentials(
            row["credentials_encrypted"], row["credentials_nonce"]
        )
    except Exception as e:
        app_logger.error(f"Failed to get provider credentials for {provider_type}: {e}")
        return None


def get_provider_credentials_masked(provider_type: str) -> Optional[dict]:
    """
    Get masked provider credentials (safe for frontend display).

    Args:
        provider_type: Provider identifier

    Returns:
        Dictionary with masked credential values
    """
    try:
        from models.providers.crypto import mask_credentials_dict

        creds = get_provider_credentials(provider_type)
        if not creds:
            return None
        return mask_credentials_dict(creds)
    except Exception as e:
        app_logger.error(f"Failed to get masked credentials for {provider_type}: {e}")
        return None


def get_all_provider_credentials_status() -> list:
    """
    Get status of all configured providers (without decrypting credentials).

    Returns:
        List of dicts with provider_type, is_valid, last_tested
    """
    try:
        conn = get_db_connection()
        rows = conn.execute("""
            SELECT provider_type, is_valid, last_tested, updated_at
            FROM provider_credentials
            ORDER BY provider_type
        """).fetchall()
        conn.close()

        return [dict(row) for row in rows]
    except Exception as e:
        app_logger.error(f"Failed to get provider credentials status: {e}")
        return []


def update_provider_validity(provider_type: str, is_valid: bool) -> bool:
    """
    Update provider connection test result.

    Args:
        provider_type: Provider identifier
        is_valid: Whether the last connection test was successful

    Returns:
        True if updated successfully
    """
    try:
        conn = get_db_connection()
        conn.execute(
            """
            UPDATE provider_credentials
            SET is_valid = ?, last_tested = CURRENT_TIMESTAMP
            WHERE provider_type = ?
        """,
            (1 if is_valid else 0, provider_type),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update provider validity for {provider_type}: {e}")
        return False


def delete_provider_credentials(provider_type: str) -> bool:
    """
    Delete provider credentials from the database.

    Args:
        provider_type: Provider identifier

    Returns:
        True if deleted successfully
    """
    try:
        conn = get_db_connection()
        conn.execute(
            "DELETE FROM provider_credentials WHERE provider_type = ?", (provider_type,)
        )
        conn.commit()
        conn.close()
        invalidate_provider_client_caches()
        app_logger.info(f"Deleted credentials for provider: {provider_type}")
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to delete provider credentials for {provider_type}: {e}"
        )
        return False


def register_provider_configured(provider_type: str, is_valid: bool = True) -> bool:
    """
    Register a provider as configured (for providers that don't require auth).

    Creates a record in provider_credentials with empty placeholder credentials,
    marking the provider as available for use.

    Args:
        provider_type: Provider identifier (e.g., 'anilist', 'bedetheque')
        is_valid: Whether the provider is valid/working

    Returns:
        True if registered successfully, False otherwise
    """
    try:
        from models.providers.crypto import encrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error(
                "Cannot register provider: cryptography library not available"
            )
            return False

        # Encrypt empty credentials as placeholder
        ciphertext, nonce = encrypt_credentials({"_configured": True})

        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO provider_credentials (provider_type, credentials_encrypted, credentials_nonce, is_valid, last_tested, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(provider_type) DO UPDATE SET
                is_valid = excluded.is_valid,
                last_tested = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
        """,
            (provider_type, ciphertext, nonce, 1 if is_valid else 0),
        )
        conn.commit()
        conn.close()
        app_logger.info(f"Registered provider as configured: {provider_type}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to register provider {provider_type}: {e}")
        return False


# =============================================================================
# Download Client Functions (encrypted Usenet client config)
# =============================================================================


def save_download_client_config(
    client_type: str, config: dict, client_group: str = "usenet"
) -> bool:
    """Save encrypted download-client config (INSERT or UPDATE by client_type).

    ``client_group`` ('usenet' / 'dcpp') scopes which clients compete for the
    single active slot; it defaults to 'usenet' so existing callers are
    unaffected.
    """
    try:
        from models.providers.crypto import encrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error(
                "Cannot save download client: cryptography library not available"
            )
            return False

        ciphertext, nonce = encrypt_credentials(config)
        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO download_clients
                (client_type, client_group, config_encrypted, config_nonce, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(client_type) DO UPDATE SET
                client_group = excluded.client_group,
                config_encrypted = excluded.config_encrypted,
                config_nonce = excluded.config_nonce,
                updated_at = CURRENT_TIMESTAMP
        """,
            (client_type, client_group, ciphertext, nonce),
        )
        conn.commit()
        conn.close()
        app_logger.info(f"Saved config for download client: {client_type}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to save download client config for {client_type}: {e}")
        return False


def get_download_client_config(client_type: str) -> Optional[dict]:
    """Get decrypted download-client config, or None if not found."""
    try:
        from models.providers.crypto import decrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error(
                "Cannot get download client: cryptography library not available"
            )
            return None

        conn = get_db_connection()
        row = conn.execute(
            """
            SELECT config_encrypted, config_nonce
            FROM download_clients WHERE client_type = ?
        """,
            (client_type,),
        ).fetchone()
        conn.close()

        if not row:
            return None
        return decrypt_credentials(row["config_encrypted"], row["config_nonce"])
    except Exception as e:
        app_logger.error(f"Failed to get download client config for {client_type}: {e}")
        return None


def get_download_client_config_masked(client_type: str) -> Optional[dict]:
    """Get masked download-client config (safe for frontend display)."""
    try:
        from models.providers.crypto import mask_credentials_dict

        config = get_download_client_config(client_type)
        if not config:
            return None
        return mask_credentials_dict(config)
    except Exception as e:
        app_logger.error(f"Failed to get masked download client config for {client_type}: {e}")
        return None


def get_all_download_clients_status() -> list:
    """Get status of all configured download clients (without decrypting)."""
    try:
        conn = get_db_connection()
        rows = conn.execute("""
            SELECT client_type, client_group, is_active, is_valid, last_tested, updated_at
            FROM download_clients
            ORDER BY client_type
        """).fetchall()
        conn.close()
        return [dict(row) for row in rows]
    except Exception as e:
        app_logger.error(f"Failed to get download clients status: {e}")
        return []


def update_download_client_validity(client_type: str, is_valid: bool) -> bool:
    """Update a download client's connection-test result."""
    try:
        conn = get_db_connection()
        conn.execute(
            """
            UPDATE download_clients
            SET is_valid = ?, last_tested = CURRENT_TIMESTAMP
            WHERE client_type = ?
        """,
            (1 if is_valid else 0, client_type),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update download client validity for {client_type}: {e}")
        return False


def set_active_download_client(client_type: str) -> bool:
    """Mark one client active, clearing is_active on its group-mates only.

    Single-active is scoped to the client's own ``client_group``: activating
    AirDC++ must not deactivate SABnzbd, because DC++ and Usenet are separate
    download sources that can both be live.
    """
    try:
        conn = get_db_connection()
        row = conn.execute(
            "SELECT client_group FROM download_clients WHERE client_type = ?",
            (client_type,),
        ).fetchone()
        if not row:
            conn.close()
            app_logger.error(
                f"Cannot activate unconfigured download client: {client_type}"
            )
            return False
        group = row["client_group"] or "usenet"
        conn.execute(
            "UPDATE download_clients SET is_active = 0 WHERE client_group = ?",
            (group,),
        )
        conn.execute(
            "UPDATE download_clients SET is_active = 1 WHERE client_type = ?",
            (client_type,),
        )
        conn.commit()
        conn.close()
        app_logger.info(f"Set active {group} download client: {client_type}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to set active download client {client_type}: {e}")
        return False


def get_active_download_client(client_group: str = "usenet") -> Optional[dict]:
    """Return {client_type, config} for the active client in a client group."""
    try:
        conn = get_db_connection()
        row = conn.execute(
            """
            SELECT client_type FROM download_clients
            WHERE is_active = 1 AND client_group = ? LIMIT 1
        """,
            (client_group,),
        ).fetchone()
        conn.close()
        if not row:
            return None
        client_type = row["client_type"]
        config = get_download_client_config(client_type)
        if config is None:
            return None
        return {"client_type": client_type, "config": config}
    except Exception as e:
        app_logger.error(f"Failed to get active download client: {e}")
        return None


def delete_download_client_config(client_type: str) -> bool:
    """Delete a download client's config."""
    try:
        conn = get_db_connection()
        conn.execute(
            "DELETE FROM download_clients WHERE client_type = ?", (client_type,)
        )
        conn.commit()
        conn.close()
        app_logger.info(f"Deleted config for download client: {client_type}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to delete download client config for {client_type}: {e}")
        return False


# =============================================================================
# DC++ Job Functions (crash-recovery ledger for in-flight AirDC++ bundles)
# =============================================================================

# The columns a caller may write. Anything else in a job dict (``download_id``
# itself, the ``untracked`` display flag) is ignored rather than raising, so
# models.dcpp can hand its in-memory job dict straight over.
_DCPP_JOB_FIELDS = (
    "client_type", "client_id", "filename", "series", "issue", "status",
    "error", "percent", "stage", "bytes_total", "bytes_downloaded", "target",
)


def save_dcpp_job(download_id: str, job: dict) -> bool:
    """Insert or replace the ledger row for a tracked DC++ bundle.

    Upserts on ``download_id`` so a re-save during recovery is idempotent.
    """
    try:
        values = [job.get(f) for f in _DCPP_JOB_FIELDS]
        assignments = ", ".join(f"{f} = excluded.{f}" for f in _DCPP_JOB_FIELDS)
        placeholders = ", ".join("?" for _ in _DCPP_JOB_FIELDS)
        conn = get_db_connection()
        conn.execute(
            f"""
            INSERT INTO dcpp_jobs (download_id, {', '.join(_DCPP_JOB_FIELDS)})
            VALUES (?, {placeholders})
            ON CONFLICT(download_id) DO UPDATE SET
                {assignments},
                updated_at = CURRENT_TIMESTAMP
            """,
            [download_id] + values,
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to save DC++ job {download_id}: {e}")
        return False


def update_dcpp_job(download_id: str, **fields) -> bool:
    """Update selected columns of one ledger row. Unknown fields are ignored."""
    updates = {k: v for k, v in fields.items() if k in _DCPP_JOB_FIELDS}
    if not updates:
        return False
    try:
        assignments = ", ".join(f"{k} = ?" for k in updates)
        conn = get_db_connection()
        conn.execute(
            f"UPDATE dcpp_jobs SET {assignments}, updated_at = CURRENT_TIMESTAMP "
            "WHERE download_id = ?",
            list(updates.values()) + [download_id],
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update DC++ job {download_id}: {e}")
        return False


def get_active_dcpp_jobs() -> list:
    """Return every DC++ ledger row, oldest first.

    No status filter: the table only ever holds unresolved work, because a
    job that completes and imports cleanly deletes its own row.
    """
    try:
        conn = get_db_connection()
        # rowid breaks the tie: CURRENT_TIMESTAMP only has second granularity,
        # so two jobs queued in the same second would otherwise come back in an
        # arbitrary order.
        rows = conn.execute(
            "SELECT * FROM dcpp_jobs ORDER BY created_at ASC, rowid ASC"
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        app_logger.error(f"Failed to load DC++ jobs: {e}")
        return []


def delete_dcpp_job(download_id: str) -> bool:
    """Delete one ledger row. Returns True if a row was actually removed."""
    try:
        conn = get_db_connection()
        cur = conn.execute(
            "DELETE FROM dcpp_jobs WHERE download_id = ?", (download_id,)
        )
        conn.commit()
        deleted = cur.rowcount > 0
        conn.close()
        return deleted
    except Exception as e:
        app_logger.error(f"Failed to delete DC++ job {download_id}: {e}")
        return False


# =============================================================================
# Indexer Functions (id-keyed, priority-ordered, encrypted api_key/config)
# =============================================================================


def add_indexer(
    name: str,
    url: str,
    config: dict,
    priority: int = 0,
    enabled: bool = True,
    indexer_type: str = "newznab",
) -> Optional[int]:
    """Add an indexer; returns the new id, or None on failure.

    ``config`` holds the encrypted fields (e.g. api_key, categories).
    """
    try:
        from models.providers.crypto import encrypt_credentials, is_crypto_available

        if not is_crypto_available():
            app_logger.error("Cannot add indexer: cryptography library not available")
            return None

        ciphertext, nonce = encrypt_credentials(config or {})
        conn = get_db_connection()
        cur = conn.execute(
            """
            INSERT INTO indexers
                (name, indexer_type, url, config_encrypted, config_nonce, priority, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
            (name, indexer_type, url, ciphertext, nonce, priority, 1 if enabled else 0),
        )
        new_id = cur.lastrowid
        conn.commit()
        conn.close()
        app_logger.info(f"Added indexer '{name}' (id={new_id})")
        return new_id
    except Exception as e:
        app_logger.error(f"Failed to add indexer '{name}': {e}")
        return None


def update_indexer(
    indexer_id: int,
    name: Optional[str] = None,
    url: Optional[str] = None,
    config: Optional[dict] = None,
    priority: Optional[int] = None,
    enabled: Optional[bool] = None,
) -> bool:
    """Partial update of an indexer; re-encrypts only if ``config`` is given."""
    try:
        fields = []
        params = []
        if name is not None:
            fields.append("name = ?")
            params.append(name)
        if url is not None:
            fields.append("url = ?")
            params.append(url)
        if priority is not None:
            fields.append("priority = ?")
            params.append(priority)
        if enabled is not None:
            fields.append("enabled = ?")
            params.append(1 if enabled else 0)
        if config is not None:
            from models.providers.crypto import encrypt_credentials, is_crypto_available

            if not is_crypto_available():
                app_logger.error("Cannot update indexer: cryptography library not available")
                return False
            ciphertext, nonce = encrypt_credentials(config)
            fields.append("config_encrypted = ?")
            params.append(ciphertext)
            fields.append("config_nonce = ?")
            params.append(nonce)

        if not fields:
            return True  # nothing to update

        fields.append("updated_at = CURRENT_TIMESTAMP")
        params.append(indexer_id)
        conn = get_db_connection()
        conn.execute(
            f"UPDATE indexers SET {', '.join(fields)} WHERE id = ?", params
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update indexer {indexer_id}: {e}")
        return False


def _indexer_row_to_dict(row, config: Optional[dict]) -> dict:
    """Merge an indexers row with its (decrypted or masked) config dict."""
    data = {
        "id": row["id"],
        "name": row["name"],
        "indexer_type": row["indexer_type"],
        "url": row["url"],
        "priority": row["priority"],
        "enabled": row["enabled"] == 1,
        "is_valid": row["is_valid"] == 1,
        "last_tested": row["last_tested"],
    }
    if config:
        data.update(config)
    return data


def get_indexer(indexer_id: int) -> Optional[dict]:
    """Get a single indexer with its decrypted config, or None if not found."""
    try:
        from models.providers.crypto import decrypt_credentials, is_crypto_available

        conn = get_db_connection()
        row = conn.execute(
            "SELECT * FROM indexers WHERE id = ?", (indexer_id,)
        ).fetchone()
        conn.close()
        if not row:
            return None
        config = None
        if is_crypto_available():
            config = decrypt_credentials(row["config_encrypted"], row["config_nonce"])
        return _indexer_row_to_dict(row, config)
    except Exception as e:
        app_logger.error(f"Failed to get indexer {indexer_id}: {e}")
        return None


def get_indexer_masked(indexer_id: int) -> Optional[dict]:
    """Get a single indexer with masked secrets (safe for display)."""
    try:
        from models.providers.crypto import mask_credentials_dict

        data = get_indexer(indexer_id)
        if not data:
            return None
        secret_keys = {"api_key", "categories"}
        secrets = {k: data[k] for k in secret_keys if k in data}
        masked = mask_credentials_dict(secrets)
        data.update(masked)
        return data
    except Exception as e:
        app_logger.error(f"Failed to get masked indexer {indexer_id}: {e}")
        return None


def get_all_indexers() -> list:
    """Get all indexers (masked), ordered by priority."""
    try:
        conn = get_db_connection()
        rows = conn.execute(
            "SELECT id FROM indexers ORDER BY priority ASC, id ASC"
        ).fetchall()
        conn.close()
        return [m for m in (get_indexer_masked(r["id"]) for r in rows) if m]
    except Exception as e:
        app_logger.error(f"Failed to get all indexers: {e}")
        return []


def get_enabled_indexers() -> list:
    """Get enabled indexers with decrypted config, ordered by priority (PR 2)."""
    try:
        conn = get_db_connection()
        rows = conn.execute(
            "SELECT id FROM indexers WHERE enabled = 1 ORDER BY priority ASC, id ASC"
        ).fetchall()
        conn.close()
        return [d for d in (get_indexer(r["id"]) for r in rows) if d]
    except Exception as e:
        app_logger.error(f"Failed to get enabled indexers: {e}")
        return []


def update_indexer_validity(indexer_id: int, is_valid: bool) -> bool:
    """Update an indexer's connection-test result."""
    try:
        conn = get_db_connection()
        conn.execute(
            """
            UPDATE indexers
            SET is_valid = ?, last_tested = CURRENT_TIMESTAMP
            WHERE id = ?
        """,
            (1 if is_valid else 0, indexer_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update indexer validity for {indexer_id}: {e}")
        return False


def set_indexer_order(ordered_ids: list) -> bool:
    """Reassign priority by position in ``ordered_ids`` (index 0 = highest)."""
    try:
        conn = get_db_connection()
        for position, indexer_id in enumerate(ordered_ids):
            conn.execute(
                "UPDATE indexers SET priority = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (position, indexer_id),
            )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to set indexer order: {e}")
        return False


def delete_indexer(indexer_id: int) -> bool:
    """Delete an indexer by id."""
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM indexers WHERE id = ?", (indexer_id,))
        conn.commit()
        conn.close()
        app_logger.info(f"Deleted indexer {indexer_id}")
        return True
    except Exception as e:
        app_logger.error(f"Failed to delete indexer {indexer_id}: {e}")
        return False


# =============================================================================
# Library Provider Configuration Functions
# =============================================================================


def get_library_providers(library_id: int) -> list:
    """
    Get enabled providers for a library, ordered by priority.

    Args:
        library_id: Library ID

    Returns:
        List of provider configurations
    """
    try:
        conn = get_db_connection()
        rows = conn.execute(
            """
            SELECT provider_type, priority, enabled
            FROM library_providers
            WHERE library_id = ?
            ORDER BY priority ASC
        """,
            (library_id,),
        ).fetchall()
        conn.close()

        return [dict(row) for row in rows]
    except Exception as e:
        app_logger.error(
            f"Failed to get library providers for library {library_id}: {e}"
        )
        return []


def set_library_providers(library_id: int, providers: list) -> bool:
    """
    Set the provider configuration for a library.

    Args:
        library_id: Library ID
        providers: List of dicts with provider_type, priority, enabled

    Returns:
        True if saved successfully
    """
    try:
        conn = get_db_connection()

        # Clear existing providers for this library
        conn.execute(
            "DELETE FROM library_providers WHERE library_id = ?", (library_id,)
        )

        # Insert new providers
        for p in providers:
            conn.execute(
                """
                INSERT INTO library_providers (library_id, provider_type, priority, enabled)
                VALUES (?, ?, ?, ?)
            """,
                (
                    library_id,
                    p["provider_type"],
                    p.get("priority", 0),
                    p.get("enabled", 1),
                ),
            )

        conn.commit()
        conn.close()
        app_logger.info(f"Set {len(providers)} providers for library {library_id}")
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to set library providers for library {library_id}: {e}"
        )
        return False


def add_library_provider(
    library_id: int, provider_type: str, priority: int = 0, enabled: bool = True
) -> bool:
    """
    Add a provider to a library.

    Args:
        library_id: Library ID
        provider_type: Provider identifier
        priority: Priority order (lower = higher priority)
        enabled: Whether the provider is enabled

    Returns:
        True if added successfully
    """
    try:
        conn = get_db_connection()
        conn.execute(
            """
            INSERT INTO library_providers (library_id, provider_type, priority, enabled)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(library_id, provider_type) DO UPDATE SET
                priority = excluded.priority,
                enabled = excluded.enabled
        """,
            (library_id, provider_type, priority, 1 if enabled else 0),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to add provider {provider_type} to library {library_id}: {e}"
        )
        return False


def remove_library_provider(library_id: int, provider_type: str) -> bool:
    """
    Remove a provider from a library.

    Args:
        library_id: Library ID
        provider_type: Provider identifier

    Returns:
        True if removed successfully
    """
    try:
        conn = get_db_connection()
        conn.execute(
            """
            DELETE FROM library_providers
            WHERE library_id = ? AND provider_type = ?
        """,
            (library_id, provider_type),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(
            f"Failed to remove provider {provider_type} from library {library_id}: {e}"
        )
        return False


#########################
#   Komga Sync Functions #
#########################


def get_komga_config():
    """
    Get Komga sync configuration from the database.
    Reads credentials/paths from komga_sync_config, schedule fields from schedules table.
    """
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute("SELECT * FROM komga_sync_config WHERE id = 1")
        row = c.fetchone()
        conn.close()

        if not row:
            return None

        # Get schedule fields from unified table
        sched = get_schedule("komga")

        result = {
            "server_url": row["server_url"] or "",
            "username": "",
            "password": "",
            "enabled": bool(row["enabled"]),
            "connection_valid": bool(row["connection_valid"]) if "connection_valid" in row.keys() else False,
            "last_sync": sched["last_run"] if sched else row["last_sync"],
            "last_sync_read_count": row["last_sync_read_count"] or 0,
            "last_sync_progress_count": row["last_sync_progress_count"] or 0,
            "frequency": sched["frequency"] if sched else "disabled",
            "time": sched["time"] if sched else "05:00",
            "weekday": sched["weekday"] if sched else 0,
            "library_mappings": get_komga_library_mappings(),
        }

        # Decrypt credentials if present
        if row["credentials_encrypted"] and row["credentials_nonce"]:
            try:
                from models.providers.crypto import (
                    decrypt_credentials,
                    is_crypto_available,
                )

                if is_crypto_available():
                    creds = decrypt_credentials(
                        row["credentials_encrypted"], row["credentials_nonce"]
                    )
                    result["username"] = creds.get("username", "")
                    result["password"] = creds.get("password", "")
            except Exception as e:
                app_logger.error(f"Failed to decrypt Komga credentials: {e}")

        return result
    except Exception as e:
        app_logger.error(f"Failed to get Komga config: {e}")
        return None


def save_komga_config(
    server_url,
    username="",
    password="",
    enabled=False,
    frequency="disabled",
    time="05:00",
    weekday=0,
    library_mappings=None,
):
    """
    Save Komga sync configuration to the database.
    Credentials/paths go to komga_sync_config, schedule fields go to schedules table.
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False

            # If password is empty, keep existing encrypted credentials
            credentials_encrypted = None
            credentials_nonce = None

            if username or password:
                # If password is provided (not masked), encrypt new credentials
                if password and password != "***":
                    try:
                        from models.providers.crypto import (
                            encrypt_credentials,
                            is_crypto_available,
                        )

                        if is_crypto_available():
                            creds = {"username": username, "password": password}
                            credentials_encrypted, credentials_nonce = encrypt_credentials(
                                creds
                            )
                    except Exception as e:
                        app_logger.error(f"Failed to encrypt Komga credentials: {e}")
                        return False
                else:
                    # Password is masked ('***'), keep existing credentials but update username
                    c = conn.cursor()
                    c.execute(
                        "SELECT credentials_encrypted, credentials_nonce FROM komga_sync_config WHERE id = 1"
                    )
                    row = c.fetchone()
                    if row and row["credentials_encrypted"]:
                        # Decrypt, update username, re-encrypt
                        try:
                            from models.providers.crypto import (
                                decrypt_credentials,
                                encrypt_credentials,
                                is_crypto_available,
                            )

                            if is_crypto_available():
                                existing_creds = decrypt_credentials(
                                    row["credentials_encrypted"], row["credentials_nonce"]
                                )
                                existing_creds["username"] = username
                                credentials_encrypted, credentials_nonce = (
                                    encrypt_credentials(existing_creds)
                                )
                        except Exception as e:
                            app_logger.error(f"Failed to update Komga credentials: {e}")
                            # Keep existing credentials
                            credentials_encrypted = row["credentials_encrypted"]
                            credentials_nonce = row["credentials_nonce"]
                    else:
                        # No existing credentials and password is masked - skip
                        pass

            if credentials_encrypted is not None:
                conn.execute(
                    """
                    UPDATE komga_sync_config SET
                        server_url = ?,
                        credentials_encrypted = ?,
                        credentials_nonce = ?,
                        enabled = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (
                        server_url,
                        credentials_encrypted,
                        credentials_nonce,
                        1 if enabled else 0,
                    ),
                )
            else:
                # Update everything except credentials
                conn.execute(
                    """
                    UPDATE komga_sync_config SET
                        server_url = ?,
                        enabled = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (server_url, 1 if enabled else 0),
                )

            conn.commit()

        # Per-library Komga path mappings, on their own connection and only
        # after this one is closed. A payload they reject (a row with no
        # library_id) used to raise with its DELETE uncommitted and leak that
        # connection holding the write lock, so the schedule save below waited
        # out the 30s busy_timeout and failed -- and this still returned True.
        mappings_saved = True
        if library_mappings is not None:
            mappings_saved = save_komga_library_mappings(library_mappings)

        # Save schedule fields to unified table
        save_schedule("komga", frequency, time, weekday)

        if not mappings_saved:
            app_logger.error("Komga config saved, but the library mappings were not")
            return False
        app_logger.info("Komga config saved successfully")
        return True
    except Exception as e:
        app_logger.error(f"Failed to save Komga config: {e}")
        return False


def update_komga_connection_valid(is_valid):
    """Update the Komga connection_valid flag after a test."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        conn.execute(
            "UPDATE komga_sync_config SET connection_valid = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
            (1 if is_valid else 0,),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to update Komga connection_valid: {e}")
        return False


def update_komga_last_sync(read_count=0, progress_count=0):
    """
    Update the last sync timestamp and counts.
    Timestamp goes to schedules table, counts go to komga_sync_config.
    """
    try:
        update_schedule_last_run("komga")

        conn = get_db_connection()
        if not conn:
            return
        conn.execute(
            """
            UPDATE komga_sync_config SET
                last_sync_read_count = ?,
                last_sync_progress_count = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
        """,
            (read_count, progress_count),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        app_logger.error(f"Failed to update Komga last sync: {e}")


def get_komga_library_mappings():
    """
    Get per-library Komga path prefix mappings.
    LEFT JOINs libraries with komga_library_mappings so all enabled libraries appear.

    Returns:
        List of dicts: {library_id, library_name, library_path, komga_path_prefix}
    """
    try:
        conn = get_db_connection()
        if not conn:
            return []
        c = conn.cursor()
        c.execute("""
            SELECT l.id AS library_id, l.name AS library_name, l.path AS library_path,
                   COALESCE(m.komga_path_prefix, '') AS komga_path_prefix
            FROM libraries l
            LEFT JOIN komga_library_mappings m ON l.id = m.library_id
            WHERE l.enabled = 1
            ORDER BY l.name
        """)
        rows = c.fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        app_logger.error(f"Failed to get Komga library mappings: {e}")
        return []


def save_komga_library_mappings(mappings):
    """
    Save per-library Komga path prefix mappings.
    Deletes all existing mappings and re-inserts those with non-empty komga_path_prefix.

    Args:
        mappings: List of dicts with 'library_id' and 'komga_path_prefix'
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.execute("DELETE FROM komga_library_mappings")
            for m in mappings:
                prefix = (m.get("komga_path_prefix") or "").strip()
                if prefix:
                    conn.execute(
                        """
                        INSERT INTO komga_library_mappings (library_id, komga_path_prefix, updated_at)
                        VALUES (?, ?, CURRENT_TIMESTAMP)
                    """,
                        (m["library_id"], prefix),
                    )
            conn.commit()
        return True
    except Exception as e:
        app_logger.error(f"Failed to save Komga library mappings: {e}")
        return False


def is_komga_book_synced(komga_book_id, sync_type="read"):
    """
    Check if a Komga book has already been synced.

    Args:
        komga_book_id: Komga book ID
        sync_type: 'read' or 'progress'

    Returns:
        True if already synced
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            """
            SELECT 1 FROM komga_sync_log
            WHERE komga_book_id = ? AND sync_type = ?
        """,
            (komga_book_id, sync_type),
        )
        result = c.fetchone() is not None
        conn.close()
        return result
    except Exception as e:
        app_logger.error(f"Failed to check Komga sync status: {e}")
        return False


def mark_komga_book_synced(komga_book_id, komga_path, clu_path, sync_type="read"):
    """
    Record that a Komga book has been synced to CLU.

    Args:
        komga_book_id: Komga book ID
        komga_path: File path as seen by Komga
        clu_path: Matched file path in CLU
        sync_type: 'read' or 'progress'

    Returns:
        True on success
    """
    try:
        conn = get_db_connection()
        if not conn:
            return False
        conn.execute(
            """
            INSERT OR REPLACE INTO komga_sync_log
                (komga_book_id, komga_path, clu_path, sync_type, synced_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
            (komga_book_id, komga_path, clu_path, sync_type),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Failed to mark Komga book synced: {e}")
        return False


# =============================================================================
# Source Wall (Metadata Table Editor)
# =============================================================================

ALLOWED_CI_FIELDS = {
    'ci_title', 'ci_series', 'ci_number', 'ci_count', 'ci_volume', 'ci_year',
    'ci_writer', 'ci_penciller', 'ci_inker', 'ci_colorist', 'ci_letterer',
    'ci_coverartist', 'ci_publisher', 'ci_genre', 'ci_characters',
}


def get_source_wall_files(parent_path, max_retries=3):
    """
    Get all direct children of a directory with full ci_ metadata columns.

    Args:
        parent_path: The parent directory path to query
        max_retries: Number of times to retry on database lock

    Returns:
        Tuple of (directories, files) where each is a list of dictionaries
    """
    import time

    for attempt in range(max_retries):
        conn = None
        try:
            conn = get_db_connection()
            if not conn:
                app_logger.error(
                    "Could not get database connection for source wall files"
                )
                return [], []

            c = conn.cursor()
            c.execute(
                """
                SELECT id, name, path, type, size, has_thumbnail, has_comicinfo,
                       ci_title, ci_series, ci_number, ci_count, ci_volume, ci_year,
                       ci_writer, ci_penciller, ci_inker, ci_colorist, ci_letterer,
                       ci_coverartist, ci_publisher, ci_genre, ci_characters,
                       ci_provider
                FROM file_index
                WHERE parent = ?
                ORDER BY type DESC, name COLLATE NOCASE ASC
            """,
                (parent_path,),
            )

            rows = c.fetchall()
            conn.close()

            directories = []
            files = []
            for row in rows:
                entry = dict(row)
                if row["type"] == "directory":
                    directories.append(entry)
                else:
                    files.append(entry)

            return directories, files

        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                app_logger.warning(
                    f"Database locked, retrying ({attempt + 1}/{max_retries})..."
                )
                if conn:
                    conn.close()
                time.sleep(0.5 * (attempt + 1))
                continue
            app_logger.error(f"Failed to get source wall files for {parent_path}: {e}")
            return [], []
        except Exception as e:
            app_logger.error(f"Failed to get source wall files for {parent_path}: {e}")
            if conn:
                conn.close()
            return [], []


SOURCE_WALL_PROVIDER_UNTAGGED = "untagged"


def get_source_wall_files_by_provider(scopes, provider, limit=500, offset=0):
    """Comics under any of ``scopes`` tagged by ``provider``, with ci_ columns.

    ``provider`` is a ProviderType value, ``manual``, or
    :data:`SOURCE_WALL_PROVIDER_UNTAGGED` for files that have ComicInfo.xml but
    no recognisable provider. Returns ``(files, total)`` or ``(None, 0)`` when
    the database cannot be read -- ``[]`` must keep meaning "none tagged".
    """
    if not scopes:
        return [], 0
    try:
        scope_sql, params = [], []
        for scope in scopes:
            frag, p = _folder_scope_sql(scope, True)
            scope_sql.append(f"({frag})")
            params += p
        where = "(" + " OR ".join(scope_sql) + ") AND has_comicinfo = 1"
        if provider == SOURCE_WALL_PROVIDER_UNTAGGED:
            where += " AND ci_provider = ''"
        else:
            where += " AND ci_provider = ?"
            params.append(provider)
        with db_conn() as conn:
            if not conn:
                return None, 0
            c = conn.cursor()
            c.execute(f"SELECT COUNT(*) FROM file_index WHERE {where}", params)
            total = c.fetchone()[0]
            c.execute(
                f"""
                SELECT id, name, path, parent, type, size, has_thumbnail, has_comicinfo,
                       ci_title, ci_series, ci_number, ci_count, ci_volume, ci_year,
                       ci_writer, ci_penciller, ci_inker, ci_colorist, ci_letterer,
                       ci_coverartist, ci_publisher, ci_genre, ci_characters,
                       ci_provider
                FROM file_index WHERE {where}
                ORDER BY parent COLLATE NOCASE, name COLLATE NOCASE
                LIMIT ? OFFSET ?
                """,
                params + [int(limit), int(offset)],
            )
            return [dict(r) for r in c.fetchall()], total
    except Exception as e:
        app_logger.error(f"Failed to list source wall files by provider: {e}")
        return None, 0


def update_file_index_ci_field(path, field, value):
    """
    Update a single ci_ field for a specific file in file_index.

    Args:
        path: File path in file_index
        field: Column name (must be in ALLOWED_CI_FIELDS)
        value: New value for the field

    Returns:
        True if successful, False otherwise
    """
    if field not in ALLOWED_CI_FIELDS:
        app_logger.error(f"Invalid ci field: {field}")
        return False

    value = _normalize_ci_value(field, value)

    try:
        conn = get_db_connection()
        if not conn:
            return False

        c = conn.cursor()
        c.execute(
            f"UPDATE file_index SET {field} = ? WHERE path = ?",
            (value, path),
        )
        affected = c.rowcount

        # Keep file_metadata_tags in step — browse reads that table, so a
        # Source Wall edit that skipped this would silently stop being
        # browsable. Re-read the row so every tag kind is rebuilt, not just
        # the edited one.
        if affected > 0 and field in _NORMALIZED_LIST_COLUMNS:
            c.execute(
                "SELECT " + ", ".join(_NORMALIZED_LIST_COLUMNS) +
                " FROM file_index WHERE path = ?",
                (path,),
            )
            row = c.fetchone()
            if row:
                _sync_tags_for_file(
                    conn, path, dict(zip(_NORMALIZED_LIST_COLUMNS, row))
                )

        conn.commit()
        conn.close()
        if affected > 0:
            invalidate_metadata_browser_cache()
        return affected > 0
    except Exception as e:
        app_logger.error(f"Failed to update ci field {field} for {path}: {e}")
        return False


def get_file_index_ci_for_paths(paths):
    """
    Read all ci_ metadata columns for a list of file paths.

    Used by the Source Wall reconcile flow to write XML from DB state — it
    pulls the current ci_ values for each selected file so the background
    worker can rewrite ComicInfo.xml to match.

    Args:
        paths: List of file paths to look up

    Returns:
        Dict of {path: {ci_field: value, ...}} containing only paths that
        exist in file_index. Missing paths are silently omitted.
    """
    if not paths:
        return {}

    result = {}
    try:
        conn = get_db_connection()
        if not conn:
            return {}

        c = conn.cursor()
        ci_cols = sorted(ALLOWED_CI_FIELDS)
        cols_sql = ", ".join(ci_cols)

        # SQLite default SQLITE_MAX_VARIABLE_NUMBER is 999 in older builds;
        # chunk at 500 to stay well under that on any platform.
        for i in range(0, len(paths), 500):
            chunk = paths[i:i + 500]
            placeholders = ",".join("?" * len(chunk))
            c.execute(
                f"SELECT path, {cols_sql} FROM file_index WHERE path IN ({placeholders})",
                chunk,
            )
            for row in c.fetchall():
                d = dict(row)
                path = d.pop("path")
                result[path] = {k: (v or "") for k, v in d.items()}

        conn.close()
        return result
    except Exception as e:
        app_logger.error(f"Failed to read ci fields for paths: {e}")
        return result


def bulk_update_file_index_ci_field(paths, field, value):
    """
    Batch update a single ci_ field for multiple files.

    Args:
        paths: List of file paths
        field: Column name (must be in ALLOWED_CI_FIELDS)
        value: New value for the field

    Returns:
        Number of affected rows, or -1 on error
    """
    if field not in ALLOWED_CI_FIELDS:
        app_logger.error(f"Invalid ci field: {field}")
        return -1

    if not paths:
        return 0

    try:
        conn = get_db_connection()
        if not conn:
            return -1

        c = conn.cursor()
        placeholders = ",".join("?" for _ in paths)
        c.execute(
            f"UPDATE file_index SET {field} = ? WHERE path IN ({placeholders})",
            [value] + list(paths),
        )
        conn.commit()
        affected = c.rowcount
        conn.close()
        return affected
    except Exception as e:
        app_logger.error(f"Failed to bulk update ci field {field}: {e}")
        return -1


def get_distinct_ci_values(field, query, parent_path=None, limit=20):
    """
    Get distinct values for a ci_ field matching a query string.

    Uses SQL-level filtering for performance. Optionally scopes results
    to a directory tree via parent_path prefix matching.

    For comma-separated fields, splits values into individual suggestions.
    Results that start with the query are sorted first, then alphabetically.

    Args:
        field: Column name (must be in ALLOWED_CI_FIELDS)
        query: Search text (case-insensitive substring match)
        parent_path: Optional directory path to scope results to (prefix match)
        limit: Maximum number of results to return

    Returns:
        List of matching value strings
    """
    if field not in ALLOWED_CI_FIELDS:
        return []

    try:
        conn = get_db_connection()
        if not conn:
            return []

        c = conn.cursor()
        sql = (
            f"SELECT DISTINCT {field} FROM file_index "
            f"WHERE {field} IS NOT NULL AND {field} != '' "
            f"AND {field} LIKE '%' || ? || '%' COLLATE NOCASE"
        )
        params = [query]

        if parent_path:
            sql += " AND path LIKE ? || '%'"
            params.append(parent_path)

        sql += " LIMIT 200"

        c.execute(sql, params)
        rows = c.fetchall()
        conn.close()

        # Collect unique individual values (split comma-separated). Provider
        # IDs are stripped so the suggestion offered is the canonical name,
        # even for rows the backfill hasn't reached — the SQL prefilter above
        # still finds them because it matches the raw column.
        query_lower = strip_provider_ids(query).lower() or query.lower()
        seen = set()
        for row in rows:
            raw = row[0]
            if not raw:
                continue
            for part in split_credit_list(raw):
                if query_lower in part.lower():
                    seen.add(part)

        # Sort: starts-with first, then alphabetical
        matches = list(seen)
        matches.sort(key=lambda v: (0 if v.lower().startswith(query_lower) else 1, v.lower()))

        return matches[:limit]
    except Exception as e:
        app_logger.error(f"Failed to get distinct ci values for {field}: {e}")
        return []


def get_komga_sync_stats():
    """
    Get Komga sync statistics.

    Returns:
        Dict with total_synced_read, total_synced_progress, last_sync
    """
    try:
        conn = get_db_connection()
        if not conn:
            return {
                "total_synced_read": 0,
                "total_synced_progress": 0,
                "last_sync": None,
            }

        c = conn.cursor()

        c.execute("SELECT COUNT(*) FROM komga_sync_log WHERE sync_type = 'read'")
        total_read = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM komga_sync_log WHERE sync_type = 'progress'")
        total_progress = c.fetchone()[0]

        # Read last_sync from the schedules table (where update_komga_last_sync writes)
        sched = get_schedule("komga")
        last_sync = sched["last_run"] if sched else None

        conn.close()
        return {
            "total_synced_read": total_read,
            "total_synced_progress": total_progress,
            "last_sync": last_sync,
        }
    except Exception as e:
        app_logger.error(f"Failed to get Komga sync stats: {e}")
        return {"total_synced_read": 0, "total_synced_progress": 0, "last_sync": None}


def update_reading_list_source_hash(list_id, source_hash):
    """Update the source_hash and last_synced timestamp for a reading list."""
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "UPDATE reading_lists SET source_hash = ?, last_synced = ? WHERE id = ?",
            (source_hash, datetime.now(), list_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"Error updating source hash for list {list_id}: {e}")
        return False


def update_reading_list_source_version(list_id, source_version):
    """Record the provider change token for a list, and stamp last_synced.

    The token is opaque here -- see ``core.reading_list_sync`` for what each
    provider puts in it.
    """
    try:
        with db_conn() as conn:
            if not conn:
                return False
            conn.cursor().execute(
                "UPDATE reading_lists SET source_version = ?, last_synced = ? WHERE id = ?",
                (source_version, datetime.now(), list_id),
            )
            conn.commit()
        return True
    except Exception as e:
        app_logger.error(f"Error updating source version for list {list_id}: {e}")
        return False


def get_syncable_reading_lists():
    """Get every reading list that records where it came from.

    Unlike ``get_reading_lists_with_source`` this does not filter by host: a
    Metron or ComicVine list is addressed by a ``metron://`` / ``comicvine://``
    pseudo-URL, whose hostname is "reading-list" or "arc". Deciding what is
    actually syncable belongs to ``core.reading_list_sync.parse_source``, which
    knows all four schemes; this only skips rows with nothing recorded at all.
    """
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT * FROM reading_lists WHERE source IS NOT NULL AND source != ''"
        )
        results = [dict(row) for row in c.fetchall()]
        conn.close()
        return results
    except Exception as e:
        app_logger.error(f"Error getting syncable reading lists: {e}")
        return []


def get_reading_lists_with_source():
    """Get all reading lists that have a GitHub source URL."""
    try:
        from urllib.parse import urlparse

        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT * FROM reading_lists WHERE source IS NOT NULL AND source != ''"
        )
        github_hosts = {"github.com", "raw.githubusercontent.com"}
        results = []
        for row in c.fetchall():
            row_dict = dict(row)
            try:
                parsed = urlparse(row_dict.get("source", ""))
                if parsed.hostname in github_hosts:
                    results.append(row_dict)
            except Exception:
                pass
        conn.close()
        return results
    except Exception as e:
        app_logger.error(f"Error getting reading lists with source: {e}")
        return []


def get_reading_list_sources(user_id=None):
    """``[{id, name, source, source_hash, source_version}]`` for every list of
    the current (or given) user that has a source, oldest first.

    For the import de-duplication in ``core.reading_list_sync``. Returns None
    (not ``[]``) when the read fails, so a caller cannot mistake an error for
    "no list has this source" and import a duplicate.
    """
    try:
        uid = _resolve_user_id(user_id)
        with db_conn() as conn:
            if not conn:
                return None
            # On the cursor, not the connection: a connection can be shared.
            cur = conn.cursor()
            cur.row_factory = sqlite3.Row
            rows = cur.execute(
                "SELECT id, name, source, source_hash, source_version FROM reading_lists "
                "WHERE user_id = ? AND source IS NOT NULL AND source != '' ORDER BY id",
                (uid,),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        app_logger.error(f"Error reading reading-list sources: {e}")
        return None


def sync_reading_list_entries(list_id, new_entries, preserve_manual=True):
    """
    Sync reading list entries by diffing existing entries against new ones.

    Args:
        list_id: ID of the reading list
        new_entries: List of entry dicts from CBL parser
        preserve_manual: If True, keep entries with manual_override_path

    Returns:
        Dict with added, removed counts or None on error
    """
    conn = None
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()

        # Get existing entries
        c.execute(
            "SELECT * FROM reading_list_entries WHERE reading_list_id = ? ORDER BY sort_order ASC",
            (list_id,),
        )
        existing = [dict(row) for row in c.fetchall()]

        # Build key sets
        def entry_key(e):
            return (
                (e.get("series") or "").strip().lower(),
                (str(e.get("issue_number") or "")).strip().lower(),
                str(e.get("volume") or ""),
                str(e.get("year") or ""),
            )

        existing_by_key = {}
        for e in existing:
            key = entry_key(e)
            existing_by_key[key] = e

        new_keys = []
        new_by_key = {}
        for e in new_entries:
            key = entry_key(e)
            new_keys.append(key)
            new_by_key[key] = e

        new_key_set = set(new_keys)
        existing_key_set = set(existing_by_key.keys())

        # Determine adds and removes
        to_add = new_key_set - existing_key_set
        to_remove = existing_key_set - new_key_set
        to_keep = existing_key_set & new_key_set

        added_count = 0
        removed_count = 0

        # Remove entries not in new set (unless manual override)
        for key in to_remove:
            entry = existing_by_key[key]
            if preserve_manual and entry.get("manual_override_path"):
                continue
            c.execute("DELETE FROM reading_list_entries WHERE id = ?", (entry["id"],))
            removed_count += 1

        # Add new entries, remembering each row id for the reorder below
        added_ids = {}
        for key in to_add:
            entry = new_by_key[key]
            c.execute(
                """INSERT INTO reading_list_entries
                (reading_list_id, series, issue_number, volume, year, issue_year,
                 metron_id, cv_issue_id, cv_volume_id, matched_file_path, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    list_id,
                    entry.get("series"),
                    entry.get("issue_number"),
                    entry.get("volume"),
                    entry.get("year"),
                    entry.get("issue_year"),
                    entry.get("metron_id"),
                    entry.get("cv_issue_id"),
                    entry.get("cv_volume_id"),
                    entry.get("matched_file_path"),
                ),
            )
            added_ids[key] = c.lastrowid
            added_count += 1

        # A kept entry may predate the id columns: fill what the source now
        # names, never overwrite what is there. This is how a list imported
        # before cv_issue_id existed picks the ids up on its next sync.
        for key in to_keep:
            new = new_by_key[key]
            c.execute(
                """UPDATE reading_list_entries
                SET metron_id = COALESCE(metron_id, ?),
                    cv_issue_id = COALESCE(cv_issue_id, ?),
                    cv_volume_id = COALESCE(cv_volume_id, ?)
                WHERE id = ?""",
                (
                    new.get("metron_id"),
                    new.get("cv_issue_id"),
                    new.get("cv_volume_id"),
                    existing_by_key[key]["id"],
                ),
            )

        # Reorder all remaining entries to match new CBL sort order
        for sort_idx, key in enumerate(new_keys):
            if key in existing_by_key and key not in to_remove:
                c.execute(
                    "UPDATE reading_list_entries SET sort_order = ? WHERE id = ?",
                    (sort_idx, existing_by_key[key]["id"]),
                )
            elif key in added_ids:
                # By the id the insert returned: UPDATE ... ORDER BY ... LIMIT
                # only parses on SQLite built with SQLITE_ENABLE_UPDATE_DELETE_LIMIT,
                # and elsewhere it failed every sync that added an entry.
                c.execute(
                    "UPDATE reading_list_entries SET sort_order = ? WHERE id = ?",
                    (sort_idx, added_ids[key]),
                )

        # Handle entries with manual_override that were kept despite being removed from new CBL
        # Put them at the end
        max_sort = len(new_keys)
        for key in to_remove:
            entry = existing_by_key[key]
            if preserve_manual and entry.get("manual_override_path"):
                c.execute(
                    "UPDATE reading_list_entries SET sort_order = ? WHERE id = ?",
                    (max_sort, entry["id"]),
                )
                max_sort += 1

        conn.commit()
        return {"added": added_count, "removed": removed_count}
    except Exception as e:
        app_logger.error(f"Error syncing reading list entries for {list_id}: {e}")
        return None
    finally:
        # A failed statement mid-diff leaves the implicit transaction open;
        # an abandoned connection would hold the WAL write lock (#722/#723).
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# =============================================================================
# Bulk metadata job helpers (used by core/bulk_metadata.py + routes/bulk_metadata.py)
# =============================================================================


def create_bulk_job(job_id, scope_type, scope_payload, library_id=None, overwrite_existing=False):
    """Insert a new bulk_metadata_job row in 'running' state."""
    import json as _json
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            """INSERT INTO bulk_metadata_job
                 (id, started_at, status, scope_type, scope_payload, library_id, overwrite_existing)
               VALUES (?, ?, 'running', ?, ?, ?, ?)""",
            (
                job_id,
                int(time.time()),
                scope_type,
                _json.dumps(scope_payload),
                library_id,
                1 if overwrite_existing else 0,
            ),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"create_bulk_job failed: {e}")
        return False


def update_bulk_job_counts(job_id, **counters):
    """Increment any of total_folders/total_files/auto_accepted/needs_review/errors/skipped."""
    allowed = {"total_folders", "total_files", "auto_accepted", "needs_review", "errors", "skipped"}
    sets = []
    params = []
    for k, v in counters.items():
        if k in allowed and v:
            sets.append(f"{k} = {k} + ?")
            params.append(int(v))
    if not sets:
        return True
    params.append(job_id)
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(f"UPDATE bulk_metadata_job SET {', '.join(sets)} WHERE id = ?", params)
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"update_bulk_job_counts failed: {e}")
        return False


def complete_bulk_job(job_id, status="completed"):
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE bulk_metadata_job SET status = ?, finished_at = ? WHERE id = ?",
            (status, int(time.time()), job_id),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"complete_bulk_job failed: {e}")
        return False


def get_bulk_job(job_id):
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute("SELECT * FROM bulk_metadata_job WHERE id = ?", (job_id,))
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        app_logger.error(f"get_bulk_job failed: {e}")
        return None


def list_bulk_jobs(limit=50, offset=0):
    try:
        conn = get_db_connection()
        if not conn:
            return []
        c = conn.cursor()
        c.execute(
            "SELECT * FROM bulk_metadata_job ORDER BY started_at DESC LIMIT ? OFFSET ?",
            (int(limit), int(offset)),
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        app_logger.error(f"list_bulk_jobs failed: {e}")
        return []


def log_bulk_audit(
    job_id,
    file_path,
    folder_path,
    provider,
    series_id,
    issue_id,
    series_name,
    issue_number,
    year,
    matched_via,
    prior_xml,
    new_xml,
):
    """Append an audit row recording one ComicInfo.xml write."""
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute(
            """INSERT INTO bulk_metadata_audit
                 (job_id, file_path, folder_path, provider, series_id, issue_id,
                  series_name, issue_number, year, matched_via,
                  prior_xml, new_xml, written_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id,
                file_path,
                folder_path,
                provider,
                str(series_id) if series_id is not None else None,
                str(issue_id) if issue_id is not None else None,
                series_name,
                issue_number,
                int(year) if year else None,
                matched_via,
                sqlite3.Binary(prior_xml) if prior_xml else None,
                sqlite3.Binary(new_xml) if new_xml else None,
                int(time.time()),
            ),
        )
        new_id = c.lastrowid
        conn.commit()
        conn.close()
        return new_id
    except Exception as e:
        app_logger.error(f"log_bulk_audit failed: {e}")
        return None


def get_bulk_audit(audit_id):
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute("SELECT * FROM bulk_metadata_audit WHERE id = ?", (int(audit_id),))
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        app_logger.error(f"get_bulk_audit failed: {e}")
        return None


def mark_audit_reverted(audit_id):
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE bulk_metadata_audit SET reverted_at = ? WHERE id = ?",
            (int(time.time()), int(audit_id)),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"mark_audit_reverted failed: {e}")
        return False


def get_audit_history(limit=100, offset=0, provider=None, status=None, search=None):
    """Paged audit history.

    status: 'written' (reverted_at IS NULL) | 'reverted' (reverted_at NOT NULL) | None for both.
    """
    clauses = []
    params = []
    if provider:
        clauses.append("provider = ?")
        params.append(provider)
    if status == "written":
        clauses.append("reverted_at IS NULL")
    elif status == "reverted":
        clauses.append("reverted_at IS NOT NULL")
    if search:
        s = search.strip()
        if s:
            clauses.append("(file_path LIKE ? OR series_name LIKE ?)")
            params.extend([f"%{s}%", f"%{s}%"])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    try:
        conn = get_db_connection()
        if not conn:
            return [], 0
        c = conn.cursor()
        c.execute(f"SELECT COUNT(*) FROM bulk_metadata_audit {where_sql}", params)
        total = c.fetchone()[0]

        # Don't ship the BLOBs in the listing — only select metadata columns.
        c.execute(
            f"""SELECT id, job_id, file_path, folder_path, provider,
                       series_id, issue_id, series_name, issue_number, year,
                       matched_via, written_at, reverted_at
                FROM bulk_metadata_audit {where_sql}
                ORDER BY written_at DESC
                LIMIT ? OFFSET ?""",
            params + [int(limit), int(offset)],
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows, total
    except Exception as e:
        app_logger.error(f"get_audit_history failed: {e}")
        return [], 0


def add_review_item(
    job_id,
    folder_path,
    file_path,
    parsed_series,
    parsed_issue,
    parsed_year,
    reason,
    candidates,
):
    import json as _json
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute(
            """INSERT INTO bulk_metadata_review
                 (job_id, folder_path, file_path, parsed_series, parsed_issue,
                  parsed_year, reason, candidates, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (
                job_id,
                folder_path,
                file_path,
                parsed_series,
                parsed_issue,
                int(parsed_year) if parsed_year else None,
                reason,
                _json.dumps(candidates) if candidates is not None else None,
            ),
        )
        new_id = c.lastrowid
        conn.commit()
        conn.close()
        return new_id
    except Exception as e:
        app_logger.error(f"add_review_item failed: {e}")
        return None


def get_review_queue(job_id=None, status="pending", limit=500):
    clauses = []
    params = []
    if job_id:
        clauses.append("job_id = ?")
        params.append(job_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    try:
        conn = get_db_connection()
        if not conn:
            return []
        c = conn.cursor()
        c.execute(
            f"SELECT * FROM bulk_metadata_review {where_sql} ORDER BY id ASC LIMIT ?",
            params + [int(limit)],
        )
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        app_logger.error(f"get_review_queue failed: {e}")
        return []


def get_review_item(review_id):
    try:
        conn = get_db_connection()
        if not conn:
            return None
        c = conn.cursor()
        c.execute("SELECT * FROM bulk_metadata_review WHERE id = ?", (int(review_id),))
        row = c.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        app_logger.error(f"get_review_item failed: {e}")
        return None


def update_review_status(review_id, status):
    """Set a review row's status to 'resolved' or 'dismissed'."""
    try:
        conn = get_db_connection()
        if not conn:
            return False
        c = conn.cursor()
        c.execute(
            "UPDATE bulk_metadata_review SET status = ?, resolved_at = ? WHERE id = ?",
            (status, int(time.time()), int(review_id)),
        )
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        app_logger.error(f"update_review_status failed: {e}")
        return False
