"""Tests for file_index CRUD -- add, search, sync, directory children, path counts."""
import pytest
import time
from tests.factories.db_factories import create_file_index_entry, create_directory_entry


class TestAddFileIndexEntry:

    def test_add_and_retrieve(self, db_connection):
        from core.database import add_file_index_entry, get_file_index_entry_by_path

        ok = add_file_index_entry(
            name="Batman 001.cbz",
            path="/data/DC/Batman/Batman 001.cbz",
            entry_type="file",
            size=50_000_000,
            parent="/data/DC/Batman",
        )
        assert ok is True

        entry = get_file_index_entry_by_path("/data/DC/Batman/Batman 001.cbz")
        assert entry is not None
        assert entry["path"] == "/data/DC/Batman/Batman 001.cbz"

    def test_upsert_preserves_first_indexed(self, db_connection):
        """Second add on same path should preserve first_indexed_at."""
        from core.database import add_file_index_entry

        add_file_index_entry(
            name="Comic.cbz", path="/data/X/Comic.cbz",
            entry_type="file", size=100, parent="/data/X",
        )

        cur = db_connection.execute(
            "SELECT first_indexed_at FROM file_index WHERE path=?",
            ("/data/X/Comic.cbz",),
        )
        first_time = cur.fetchone()[0]

        time.sleep(0.05)

        add_file_index_entry(
            name="Comic.cbz", path="/data/X/Comic.cbz",
            entry_type="file", size=200, parent="/data/X",
        )

        cur = db_connection.execute(
            "SELECT first_indexed_at, size FROM file_index WHERE path=?",
            ("/data/X/Comic.cbz",),
        )
        row = cur.fetchone()
        assert row[0] == first_time  # first_indexed_at unchanged
        assert row[1] == 200  # size updated

    def test_add_directory(self, db_connection):
        from core.database import add_file_index_entry

        ok = add_file_index_entry(
            name="Batman", path="/data/DC/Batman",
            entry_type="directory", parent="/data/DC",
        )
        assert ok is True

    def test_factory_creates_entry(self, db_connection):
        path = create_file_index_entry(name="Test.cbz")
        cur = db_connection.execute(
            "SELECT name FROM file_index WHERE path=?", (path,)
        )
        assert cur.fetchone()[0] == "Test.cbz"


class TestDeleteFileIndexEntry:

    def test_delete_single(self, db_connection):
        from core.database import add_file_index_entry, delete_file_index_entry

        add_file_index_entry("X.cbz", "/data/X.cbz", "file", parent="/data")
        delete_file_index_entry("/data/X.cbz")

        cur = db_connection.execute(
            "SELECT COUNT(*) FROM file_index WHERE path='/data/X.cbz'"
        )
        assert cur.fetchone()[0] == 0

    def test_delete_directory_cascades_children(self, db_connection):
        from core.database import add_file_index_entry, delete_file_index_entry

        add_file_index_entry("Series", "/data/Series", "directory", parent="/data")
        add_file_index_entry("A.cbz", "/data/Series/A.cbz", "file", parent="/data/Series")
        add_file_index_entry("B.cbz", "/data/Series/B.cbz", "file", parent="/data/Series")

        delete_file_index_entry("/data/Series")

        cur = db_connection.execute("SELECT COUNT(*) FROM file_index WHERE parent='/data/Series'")
        assert cur.fetchone()[0] == 0

    def test_delete_nonexistent_returns_false(self, db_connection):
        from core.database import delete_file_index_entry

        ok = delete_file_index_entry("/data/no/such/path.cbz")
        assert ok is False


class TestBatchDelete:

    def test_delete_multiple(self, db_connection):
        from core.database import add_file_index_entry, delete_file_index_entries

        for i in range(5):
            add_file_index_entry(f"f{i}.cbz", f"/data/f{i}.cbz", "file", parent="/data")

        count = delete_file_index_entries([f"/data/f{i}.cbz" for i in range(3)])
        assert count == 3

        cur = db_connection.execute("SELECT COUNT(*) FROM file_index WHERE parent='/data'")
        assert cur.fetchone()[0] == 2

    def test_empty_list(self, db_connection):
        from core.database import delete_file_index_entries

        assert delete_file_index_entries([]) == 0


class TestSearchFileIndexAllWords:
    """Fallback for the reading-list modals: every word, any order."""

    NAME = "Armageddon X-Men CGD 2026 - 001 (July, 2026).cbz"

    def test_finds_file_when_separator_differs(self, db_connection):
        from core.database import search_file_index, search_file_index_all_words

        create_file_index_entry(name=self.NAME)
        assert search_file_index("Armageddon X-Men CGD 2026 001") == []
        results = search_file_index_all_words("Armageddon X-Men CGD 2026 001")
        assert [r["name"] for r in results] == [self.NAME]

    def test_every_word_required(self, db_connection):
        from core.database import search_file_index_all_words

        create_file_index_entry(name=self.NAME)
        assert search_file_index_all_words("Armageddon X-Men 002") == []

    def test_word_order_and_case_ignored(self, db_connection):
        from core.database import search_file_index_all_words

        create_file_index_entry(name=self.NAME)
        assert len(search_file_index_all_words("001 armageddon")) == 1

    @pytest.mark.parametrize("query", ["", "   ", "- ,"])
    def test_no_words_returns_nothing(self, db_connection, query):
        from core.database import search_file_index_all_words

        create_file_index_entry(name=self.NAME)
        assert search_file_index_all_words(query) == []


class TestSearchFileIndex:

    def test_finds_by_partial_name(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="Batman 001 (2020).cbz")
        create_file_index_entry(name="Spider-Man 001 (2018).cbz")

        results = search_file_index("Batman")
        assert len(results) == 1
        assert results[0]["name"] == "Batman 001 (2020).cbz"

    def test_case_insensitive(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="BATMAN 001.cbz")
        results = search_file_index("batman")
        assert len(results) == 1

    def test_respects_limit(self, db_connection):
        from core.database import search_file_index

        for i in range(20):
            create_file_index_entry(name=f"Comic {i:03d}.cbz")

        results = search_file_index("Comic", limit=5)
        assert len(results) == 5

    def test_empty_query_returns_all(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="A.cbz")
        create_file_index_entry(name="B.cbz")

        results = search_file_index("")
        assert len(results) >= 2

    def test_no_match_returns_empty(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="Batman.cbz")
        results = search_file_index("xyznonexistent")
        assert results == []

    def test_result_has_expected_keys(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="Test.cbz", size=12345)
        results = search_file_index("Test")
        assert len(results) == 1
        r = results[0]
        assert "name" in r
        assert "path" in r
        assert "type" in r
        assert "parent" in r

    def test_prefix_match_ranks_first(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="All-New X-Men 013 (2013).cbz")
        create_file_index_entry(name="Astonishing X-Men 013 (2006).cbz")
        create_file_index_entry(name="Uncanny X-Men 013 (2024).cbz")
        create_file_index_entry(name="X-Men 013 (1992).cbz")

        results = search_file_index("X-Men 013")
        # The name that starts with the query ranks above mid-string matches.
        assert results[0]["name"] == "X-Men 013 (1992).cbz"

    def test_shorter_match_ranks_ahead_among_non_prefix(self, db_connection):
        from core.database import search_file_index

        create_file_index_entry(name="The Uncanny X-Men 013 (2024).cbz")
        create_file_index_entry(name="Uncanny X-Men 013 (2024).cbz")

        results = search_file_index("X-Men 013")
        names = [r["name"] for r in results]
        # Neither starts with the query; the earlier match position wins.
        assert names.index("Uncanny X-Men 013 (2024).cbz") < names.index(
            "The Uncanny X-Men 013 (2024).cbz"
        )


class TestGetDirectoryChildren:

    def test_returns_dirs_and_files(self, db_connection):
        from core.database import get_directory_children

        create_directory_entry(name="SubDir", path="/data/Parent/SubDir", parent="/data/Parent")
        create_file_index_entry(name="A.cbz", path="/data/Parent/A.cbz", parent="/data/Parent")
        create_file_index_entry(name="B.cbz", path="/data/Parent/B.cbz", parent="/data/Parent")

        dirs, files = get_directory_children("/data/Parent")
        assert len(dirs) == 1
        assert dirs[0]["name"] == "SubDir"
        assert len(files) == 2

    def test_empty_directory(self, db_connection):
        from core.database import get_directory_children

        dirs, files = get_directory_children("/data/empty")
        assert dirs == []
        assert files == []

    def test_directory_entries_have_has_thumbnail(self, db_connection):
        from core.database import get_directory_children

        create_directory_entry(name="WithThumb", path="/data/X/WithThumb", parent="/data/X")

        dirs, _ = get_directory_children("/data/X")
        assert "has_thumbnail" in dirs[0]

    def test_file_entries_have_size(self, db_connection):
        from core.database import get_directory_children

        create_file_index_entry(name="F.cbz", path="/data/Y/F.cbz", parent="/data/Y", size=999)

        _, files = get_directory_children("/data/Y")
        assert files[0]["size"] == 999

    def test_file_entries_carry_ci_number(self, db_connection):
        """The grid's issue badge reads ComicInfo <Number> from here.

        Without it the badge fell back to parsing the filename even for a tagged
        file, and the filename is exactly what it cannot be trusted to answer:
        "Captain America 008 - Book 1 (2005).cbz" read as issue 1.
        """
        from core.database import get_directory_children

        create_file_index_entry(
            name="Captain America 008 (2005).cbz",
            path="/data/Cap/Captain America 008 (2005).cbz",
            parent="/data/Cap",
        )
        db_connection.execute(
            "UPDATE file_index SET ci_number='8' WHERE path=?",
            ("/data/Cap/Captain America 008 (2005).cbz",),
        )
        db_connection.commit()

        _, files = get_directory_children("/data/Cap")
        assert files[0]["ci_number"] == "8"

    def test_ci_number_is_passed_through_as_stored(self, db_connection):
        """Raw, like has_comicinfo -- routes.collection._badge_issue_number is
        where blank becomes absent, so both browse routes agree."""
        from core.database import get_directory_children

        create_file_index_entry(
            name="Untagged.cbz", path="/data/Z/Untagged.cbz", parent="/data/Z",
        )

        _, files = get_directory_children("/data/Z")
        assert "ci_number" in files[0]
        assert not (files[0]["ci_number"] or "").strip()

    def test_directory_entries_do_not_carry_ci_number(self, db_connection):
        # A folder has no ComicInfo.xml, and the grid never badges one.
        from core.database import get_directory_children

        create_directory_entry(
            name="Sub", path="/data/W/Sub", parent="/data/W")

        dirs, _ = get_directory_children("/data/W")
        assert "ci_number" not in dirs[0]


class TestSetDirectoryHasThumbnail:
    """Browse reads folder art off this cached flag rather than the filesystem,
    so art written after the last scan stays invisible until the flag moves."""

    def test_marks_a_directory_as_having_art(self, db_connection):
        from core.database import get_directory_children, set_directory_has_thumbnail

        create_directory_entry(name="Batman", path="/data/T/Batman", parent="/data/T",
                               has_thumbnail=0)

        assert set_directory_has_thumbnail("/data/T/Batman", True) is True

        dirs, _ = get_directory_children("/data/T")
        assert dirs[0]["has_thumbnail"] is True

    def test_clears_the_flag(self, db_connection):
        from core.database import get_directory_children, set_directory_has_thumbnail

        create_directory_entry(name="Batman", path="/data/U/Batman", parent="/data/U",
                               has_thumbnail=1)

        assert set_directory_has_thumbnail("/data/U/Batman", False) is True

        dirs, _ = get_directory_children("/data/U")
        assert dirs[0]["has_thumbnail"] is False

    def test_unindexed_directory_is_a_no_op(self, db_connection):
        from core.database import set_directory_has_thumbnail

        assert set_directory_has_thumbnail("/data/never/indexed", True) is False

    def test_does_not_touch_file_entries(self, db_connection):
        """The flag is directory-only; a file sharing the path must be left be."""
        from core.database import set_directory_has_thumbnail

        create_file_index_entry(name="Batman.cbz", path="/data/V/Batman.cbz",
                                parent="/data/V")

        assert set_directory_has_thumbnail("/data/V/Batman.cbz", True) is False


class TestSyncFileIndexIncremental:

    def test_adds_new_entries(self, db_connection):
        from core.database import sync_file_index_incremental

        entries = [
            {"name": "A.cbz", "path": "/data/A.cbz", "type": "file",
             "size": 100, "parent": "/data", "has_thumbnail": 0, "modified_at": time.time()},
            {"name": "B.cbz", "path": "/data/B.cbz", "type": "file",
             "size": 200, "parent": "/data", "has_thumbnail": 0, "modified_at": time.time()},
        ]

        result = sync_file_index_incremental(entries)
        assert result["added"] == 2
        assert result["removed"] == 0

    def test_removes_orphaned_entries(self, db_connection):
        from core.database import sync_file_index_incremental

        create_file_index_entry(name="Old.cbz", path="/data/Old.cbz", parent="/data")

        # Sync with empty list -> Old.cbz should be removed
        result = sync_file_index_incremental([])
        assert result["removed"] == 1
        assert result["added"] == 0

    def test_preserves_existing_entries(self, db_connection):
        from core.database import sync_file_index_incremental

        create_file_index_entry(name="Keep.cbz", path="/data/Keep.cbz", parent="/data")

        entries = [
            {"name": "Keep.cbz", "path": "/data/Keep.cbz", "type": "file",
             "size": 100, "parent": "/data", "has_thumbnail": 0, "modified_at": time.time()},
        ]

        result = sync_file_index_incremental(entries)
        assert result["unchanged"] == 1
        assert result["added"] == 0
        assert result["removed"] == 0

    def test_mixed_add_remove_keep(self, db_connection):
        from core.database import sync_file_index_incremental

        create_file_index_entry(name="Keep.cbz", path="/data/Keep.cbz", parent="/data")
        create_file_index_entry(name="Remove.cbz", path="/data/Remove.cbz", parent="/data")

        entries = [
            {"name": "Keep.cbz", "path": "/data/Keep.cbz", "type": "file",
             "size": 100, "parent": "/data", "has_thumbnail": 0, "modified_at": time.time()},
            {"name": "New.cbz", "path": "/data/New.cbz", "type": "file",
             "size": 300, "parent": "/data", "has_thumbnail": 0, "modified_at": time.time()},
        ]

        result = sync_file_index_incremental(entries)
        assert result["added"] == 1
        assert result["removed"] == 1
        assert result["unchanged"] == 1


class TestGetPathCounts:

    def test_counts_files_and_dirs(self, db_connection):
        from core.database import get_path_counts

        create_directory_entry(name="Series1", path="/data/Pub/Series1", parent="/data/Pub")
        create_file_index_entry(name="A.cbz", path="/data/Pub/Series1/A.cbz", parent="/data/Pub/Series1")
        create_file_index_entry(name="B.cbz", path="/data/Pub/Series1/B.cbz", parent="/data/Pub/Series1")

        folders, files = get_path_counts("/data/Pub")
        assert folders == 1
        assert files == 2

    def test_empty_path(self, db_connection):
        from core.database import get_path_counts

        folders, files = get_path_counts("/data/nonexistent")
        assert folders == 0
        assert files == 0

    def test_batch_counts(self, db_connection):
        from core.database import get_path_counts_batch

        create_directory_entry(name="S1", path="/data/A/S1", parent="/data/A")
        create_file_index_entry(name="f.cbz", path="/data/A/S1/f.cbz", parent="/data/A/S1")
        create_file_index_entry(name="g.cbz", path="/data/B/g.cbz", parent="/data/B")

        result = get_path_counts_batch(["/data/A", "/data/B"])
        assert result["/data/A"] == (1, 1)
        assert result["/data/B"] == (0, 1)


class TestClearFileIndex:

    def test_clears_all(self, db_connection):
        from core.database import clear_file_index_from_db

        create_file_index_entry(name="A.cbz")
        create_file_index_entry(name="B.cbz")

        ok = clear_file_index_from_db()
        assert ok is True

        cur = db_connection.execute("SELECT COUNT(*) FROM file_index")
        assert cur.fetchone()[0] == 0


class TestSaveFileIndexBulk:

    def test_bulk_save(self, db_connection):
        from core.database import save_file_index_to_db

        entries = [
            {"name": f"C{i}.cbz", "path": f"/data/C{i}.cbz", "type": "file",
             "size": i * 100, "parent": "/data", "has_thumbnail": 0}
            for i in range(10)
        ]

        ok = save_file_index_to_db(entries)
        assert ok is True

        cur = db_connection.execute("SELECT COUNT(*) FROM file_index")
        assert cur.fetchone()[0] == 10

    def test_bulk_save_replaces_existing(self, db_connection):
        from core.database import save_file_index_to_db

        create_file_index_entry(name="Old.cbz")

        entries = [
            {"name": "New.cbz", "path": "/data/New.cbz", "type": "file",
             "size": 100, "parent": "/data"},
        ]

        save_file_index_to_db(entries)

        cur = db_connection.execute("SELECT COUNT(*) FROM file_index")
        assert cur.fetchone()[0] == 1  # Old entry cleared

        cur = db_connection.execute("SELECT name FROM file_index")
        assert cur.fetchone()[0] == "New.cbz"


class TestFileMetadata:

    def test_update_file_metadata(self, db_connection):
        from core.database import add_file_index_entry, update_file_metadata

        add_file_index_entry("Test.cbz", "/data/Test.cbz", "file", parent="/data")

        cur = db_connection.execute("SELECT id FROM file_index WHERE path='/data/Test.cbz'")
        file_id = cur.fetchone()[0]

        ok = update_file_metadata(
            file_id,
            {"ci_title": "Batman", "ci_writer": "Tom King", "ci_publisher": "DC"},
            scanned_at=time.time(),
            has_comicinfo=1,
        )
        assert ok is True

        cur = db_connection.execute(
            "SELECT ci_title, ci_writer, ci_publisher, has_comicinfo FROM file_index WHERE id=?",
            (file_id,),
        )
        row = cur.fetchone()
        assert row[0] == "Batman"
        assert row[1] == "Tom King"
        assert row[2] == "DC"
        assert row[3] == 1


class TestUpdateMetadataScannedAt:
    """Verify the clear_has_comicinfo flag added to fix the Missing XML stale-data bug."""

    def _setup_file_with_xml(self, db_connection):
        from core.database import add_file_index_entry, set_has_comicinfo

        add_file_index_entry("Foo.cbz", "/data/Foo.cbz", "file", parent="/data")
        set_has_comicinfo("/data/Foo.cbz", 1)

        cur = db_connection.execute("SELECT id FROM file_index WHERE path='/data/Foo.cbz'")
        return cur.fetchone()[0]

    def test_default_preserves_has_comicinfo(self, db_connection):
        """Without clear_has_comicinfo=True, transient errors must NOT zero a correct 1."""
        from core.database import update_metadata_scanned_at

        file_id = self._setup_file_with_xml(db_connection)
        ts = time.time()

        ok = update_metadata_scanned_at(file_id, ts)
        assert ok is True

        cur = db_connection.execute(
            "SELECT has_comicinfo, metadata_scanned_at FROM file_index WHERE id=?",
            (file_id,),
        )
        row = cur.fetchone()
        assert row[0] == 1, "has_comicinfo must be preserved on transient errors"
        assert row[1] == ts

    def test_explicit_flag_clears_has_comicinfo(self, db_connection):
        """With clear_has_comicinfo=True (file missing / bad zip), has_comicinfo flips to 0."""
        from core.database import update_metadata_scanned_at

        file_id = self._setup_file_with_xml(db_connection)
        ts = time.time()

        ok = update_metadata_scanned_at(file_id, ts, clear_has_comicinfo=True)
        assert ok is True

        cur = db_connection.execute(
            "SELECT has_comicinfo FROM file_index WHERE id=?", (file_id,),
        )
        assert cur.fetchone()[0] == 0


class TestGetFilesWithMissingComicinfoForRescan:
    """Force-rescan helper for the user-initiated Missing XML rescan."""

    def test_returns_only_files_with_missing_xml(self, db_connection):
        from core.database import (
            add_file_index_entry,
            set_has_comicinfo,
            get_files_with_missing_comicinfo_for_rescan,
        )

        add_file_index_entry("HasXml.cbz", "/data/HasXml.cbz", "file", parent="/data")
        add_file_index_entry("NoXml.cbz", "/data/NoXml.cbz", "file", parent="/data")
        add_file_index_entry("Other.cbz", "/data/Other.cbz", "file", parent="/data")
        set_has_comicinfo("/data/HasXml.cbz", 1)
        set_has_comicinfo("/data/NoXml.cbz", 0)
        # Other.cbz left with default (NULL or 0)

        rows = get_files_with_missing_comicinfo_for_rescan(limit=100)
        paths = {r["path"] for r in rows}
        assert "/data/NoXml.cbz" in paths
        assert "/data/HasXml.cbz" not in paths

    def test_ignores_metadata_scanned_at(self, db_connection):
        """Unlike get_files_needing_metadata_scan, this helper returns files even when
        metadata_scanned_at >= modified_at (the whole point of force-rescan)."""
        from core.database import (
            add_file_index_entry,
            set_has_comicinfo,
            update_metadata_scanned_at,
            get_files_with_missing_comicinfo_for_rescan,
        )

        add_file_index_entry("Stale.cbz", "/data/Stale.cbz", "file", parent="/data")
        set_has_comicinfo("/data/Stale.cbz", 0)
        cur = db_connection.execute("SELECT id FROM file_index WHERE path='/data/Stale.cbz'")
        file_id = cur.fetchone()[0]
        # Mark recently scanned so the normal query would skip it
        update_metadata_scanned_at(file_id, time.time() + 3600, clear_has_comicinfo=True)

        rows = get_files_with_missing_comicinfo_for_rescan(limit=100)
        assert any(r["path"] == "/data/Stale.cbz" for r in rows)

    def test_respects_limit(self, db_connection):
        from core.database import (
            add_file_index_entry,
            set_has_comicinfo,
            get_files_with_missing_comicinfo_for_rescan,
        )

        for i in range(5):
            path = f"/data/missing_{i}.cbz"
            add_file_index_entry(f"missing_{i}.cbz", path, "file", parent="/data")
            set_has_comicinfo(path, 0)

        rows = get_files_with_missing_comicinfo_for_rescan(limit=2)
        assert len(rows) == 2

    def test_only_cbz_zip(self, db_connection):
        from core.database import (
            add_file_index_entry,
            set_has_comicinfo,
            get_files_with_missing_comicinfo_for_rescan,
        )

        add_file_index_entry("a.cbz", "/data/a.cbz", "file", parent="/data")
        add_file_index_entry("b.txt", "/data/b.txt", "file", parent="/data")
        set_has_comicinfo("/data/a.cbz", 0)
        set_has_comicinfo("/data/b.txt", 0)

        rows = get_files_with_missing_comicinfo_for_rescan(limit=100)
        paths = {r["path"] for r in rows}
        assert "/data/a.cbz" in paths
        assert "/data/b.txt" not in paths


class TestFindFileIndexPathsByName:

    def test_exact_match(self, db_connection):
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        add_file_index_entry(
            "Spider-Man 001.cbz", "/data/Marvel/Spider-Man 001.cbz",
            "file", parent="/data/Marvel",
        )

        assert find_file_index_paths_by_name("Spider-Man 001.cbz") == [
            "/data/Marvel/Spider-Man 001.cbz"
        ]

    def test_stem_without_extension_does_not_match(self, db_connection):
        """Pins the original bug at the DB layer.

        Komga's `name` field is the stem, and syncing used to look it up here
        directly -- against a column that always stores the extension. The
        lookup could never match, for any book.
        """
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        add_file_index_entry(
            "Spider-Man 001.cbz", "/data/Marvel/Spider-Man 001.cbz",
            "file", parent="/data/Marvel",
        )

        assert find_file_index_paths_by_name("Spider-Man 001") == []

    def test_case_insensitive_fallback(self, db_connection):
        """/data is case-insensitive, so a re-cased filename must still match."""
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        add_file_index_entry(
            "Spider-Man 001.cbz", "/data/Marvel/Spider-Man 001.cbz",
            "file", parent="/data/Marvel",
        )

        assert find_file_index_paths_by_name("spider-man 001.CBZ") == [
            "/data/Marvel/Spider-Man 001.cbz"
        ]

    def test_directories_excluded(self, db_connection):
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        add_file_index_entry("Marvel", "/data/Marvel", "directory", parent="/data")

        assert find_file_index_paths_by_name("Marvel") == []

    def test_no_match_returns_empty(self, db_connection):
        from core.database import find_file_index_paths_by_name

        assert find_file_index_paths_by_name("Nonexistent 001.cbz") == []

    def test_duplicate_names_return_all_ordered(self, db_connection):
        """The caller needs every candidate to detect ambiguity, and a stable
        order so a given sync never picks a different file than the last."""
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        add_file_index_entry(
            "Spider-Man 001.cbz", "/data/Marvel/Spider-Man 001.cbz",
            "file", parent="/data/Marvel",
        )
        add_file_index_entry(
            "Spider-Man 001.cbz", "/data/Backups/Spider-Man 001.cbz",
            "file", parent="/data/Backups",
        )

        assert find_file_index_paths_by_name("Spider-Man 001.cbz") == [
            "/data/Backups/Spider-Man 001.cbz",
            "/data/Marvel/Spider-Man 001.cbz",
        ]

    def test_limit_is_respected(self, db_connection):
        from core.database import add_file_index_entry, find_file_index_paths_by_name

        for i in range(4):
            add_file_index_entry(
                "Dup.cbz", f"/data/lib{i}/Dup.cbz", "file", parent=f"/data/lib{i}",
            )

        assert len(find_file_index_paths_by_name("Dup.cbz", limit=2)) == 2


class TestModifiedAtStampedOnTagging:
    """Writing ComicInfo rebuilds the archive, so the file's mtime jumps to the
    moment it was tagged. ``update_file_index_from_comicinfo`` is the funnel every
    tagging path calls right after that rewrite, and it is the only thing that
    records it -- the file_watcher misses events on the data mount. Without the
    stamp the row keeps its pre-tagging mtime, and anything keying on recency
    (the credit backfill's window, the scanner's rescan trigger) reads a file
    tagged today as months old.
    """

    OLD = 1_600_000_000.0

    def _modified_at(self, conn, path):
        return conn.execute(
            "SELECT modified_at FROM file_index WHERE path = ?", (path,)
        ).fetchone()[0]

    def test_stamps_the_files_current_mtime(self, db_connection, tmp_path):
        import os
        from core.database import (
            add_file_index_entry,
            update_file_index_from_comicinfo,
        )

        cbz = tmp_path / "Batman 001.cbz"
        cbz.write_bytes(b"not-really-an-archive")
        path = str(cbz)

        add_file_index_entry(
            "Batman 001.cbz", path, "file",
            size=21, parent=str(tmp_path), modified_at=self.OLD,
        )
        assert self._modified_at(db_connection, path) == self.OLD

        assert update_file_index_from_comicinfo(path, {"Series": "Batman"}) is True

        assert self._modified_at(db_connection, path) == pytest.approx(
            os.path.getmtime(path)
        )

    def test_unstattable_path_leaves_modified_at_alone(self, db_connection):
        """Callers pass the path as stored in file_index, which does not always
        resolve on the filesystem. Guessing a value would be worse than the
        stale one, so the column is left untouched."""
        from core.database import (
            add_file_index_entry,
            update_file_index_from_comicinfo,
        )

        path = "/data/DC/Nowhere 001.cbz"
        add_file_index_entry(
            "Nowhere 001.cbz", path, "file", parent="/data/DC", modified_at=self.OLD,
        )

        assert update_file_index_from_comicinfo(path, {"Series": "Nowhere"}) is True
        assert self._modified_at(db_connection, path) == self.OLD


class TestMetronIdIndex:
    """ci_metronid is the join between the library and Metron's "issues modified
    since X" feed. The id lives only inside the archive, so without an indexed
    copy a sweep would have to open every CBZ to find out which file a changed
    issue belongs to.

    NULL means "never read the XML", 0 means "read it, not a Metron file". The
    distinction is what makes the scanner's backfill terminate.
    """

    def test_tagging_records_the_metron_id(self, db_connection, tmp_path):
        from core.database import (
            add_file_index_entry,
            update_file_index_from_comicinfo,
        )

        cbz = tmp_path / "Absolute Catwoman 003.cbz"
        cbz.write_bytes(b"x")
        path = str(cbz)
        add_file_index_entry("Absolute Catwoman 003.cbz", path, "file",
                             parent=str(tmp_path))

        update_file_index_from_comicinfo(path, {"Series": "Absolute Catwoman",
                                                "MetronId": "172615"})

        assert db_connection.execute(
            "SELECT ci_metronid FROM file_index WHERE path = ?", (path,)
        ).fetchone()[0] == 172615

    def test_a_provider_without_an_id_does_not_clear_it(self, db_connection, tmp_path):
        """A ComicVine re-tag supplies no MetronId, but merge_comicinfo_bytes
        carries the existing <MetronId> forward into the archive -- so blanking
        the column here would contradict the file."""
        from core.database import (
            add_file_index_entry,
            update_file_index_from_comicinfo,
        )

        cbz = tmp_path / "Batman 001.cbz"
        cbz.write_bytes(b"x")
        path = str(cbz)
        add_file_index_entry("Batman 001.cbz", path, "file", parent=str(tmp_path))
        update_file_index_from_comicinfo(path, {"MetronId": 999})

        update_file_index_from_comicinfo(path, {"Series": "Batman"})

        assert db_connection.execute(
            "SELECT ci_metronid FROM file_index WHERE path = ?", (path,)
        ).fetchone()[0] == 999

    def test_the_scanner_records_zero_for_a_non_metron_file(self, db_connection):
        """The scanner has just read the XML, so it is the authority -- and the
        0 is what keeps the file out of the backfill queue next time."""
        from core.database import (
            add_file_index_entry,
            get_files_needing_metronid_backfill,
            update_file_metadata,
        )

        add_file_index_entry("cv.cbz", "/data/cv.cbz", "file", parent="/data")
        fid = db_connection.execute(
            "SELECT id FROM file_index WHERE path = ?", ("/data/cv.cbz",)
        ).fetchone()[0]

        update_file_metadata(fid, {"ci_series": "Batman"}, time.time(), 1)

        assert db_connection.execute(
            "SELECT ci_metronid FROM file_index WHERE id = ?", (fid,)
        ).fetchone()[0] == 0
        assert get_files_needing_metronid_backfill() == []

    def test_unscanned_files_are_queued_for_backfill(self, db_connection):
        from core.database import (
            add_file_index_entry,
            get_files_needing_metronid_backfill,
        )

        add_file_index_entry("old.cbz", "/data/old.cbz", "file", parent="/data")
        db_connection.execute(
            "UPDATE file_index SET has_comicinfo = 1 WHERE path = ?", ("/data/old.cbz",)
        )
        db_connection.commit()

        assert [f["path"] for f in get_files_needing_metronid_backfill()] == [
            "/data/old.cbz"
        ]

    def test_files_without_comicinfo_are_not_queued(self, db_connection):
        """There is no id to read out of them, so they would never leave the
        queue."""
        from core.database import (
            add_file_index_entry,
            get_files_needing_metronid_backfill,
        )

        add_file_index_entry("plain.cbz", "/data/plain.cbz", "file", parent="/data")

        assert get_files_needing_metronid_backfill() == []


class TestSummaryColumn:
    """ci_summary: NULL = not read yet, '' = read and there is none (#839)."""

    def _add(self, conn, path="/data/s.cbz"):
        from core.database import add_file_index_entry

        add_file_index_entry(path.rsplit("/", 1)[-1], path, "file", parent="/data")
        return conn.execute(
            "SELECT id FROM file_index WHERE path = ?", (path,)).fetchone()[0]

    def _summary(self, conn, fid):
        return conn.execute(
            "SELECT ci_summary FROM file_index WHERE id = ?", (fid,)).fetchone()[0]

    def test_a_new_row_has_not_been_read(self, db_connection):
        assert self._summary(db_connection, self._add(db_connection)) is None

    def test_the_scanner_stores_the_summary(self, db_connection):
        from core.database import update_file_metadata

        fid = self._add(db_connection)
        update_file_metadata(fid, {"ci_summary": "A long night."}, time.time(), 1)
        assert self._summary(db_connection, fid) == "A long night."

    def test_a_scan_that_finds_none_stores_blank_and_leaves_the_queue(self, db_connection):
        from core.database import get_files_needing_metronid_backfill, update_file_metadata

        fid = self._add(db_connection)
        update_file_metadata(fid, {"ci_series": "Batman"}, time.time(), 1)
        assert self._summary(db_connection, fid) == ""
        assert get_files_needing_metronid_backfill() == []

    def test_a_comic_scanned_before_the_column_existed_is_queued(self, db_connection):
        """Its ids were read long ago; only the summary is missing."""
        from core.database import get_files_needing_metronid_backfill

        fid = self._add(db_connection, "/data/old.cbz")
        db_connection.execute(
            "UPDATE file_index SET has_comicinfo = 1, ci_metronid = 0, ci_cvid = 0"
            " WHERE id = ?", (fid,))
        db_connection.commit()
        assert [f["path"] for f in get_files_needing_metronid_backfill()] == ["/data/old.cbz"]

    def test_tagging_stores_the_summary(self, db_connection):
        from core.database import update_file_index_from_comicinfo

        fid = self._add(db_connection)
        update_file_index_from_comicinfo("/data/s.cbz", {"Series": "Batman", "Summary": "New."})
        assert self._summary(db_connection, fid) == "New."

    def test_tagging_without_a_summary_keeps_what_is_stored(self, db_connection):
        """A merge carries the archive's own Summary forward; a dict that does
        not name one says nothing about it."""
        from core.database import update_file_index_from_comicinfo

        fid = self._add(db_connection)
        update_file_index_from_comicinfo("/data/s.cbz", {"Series": "Batman", "Summary": "Kept."})
        update_file_index_from_comicinfo("/data/s.cbz", {"Series": "Batman"})
        assert self._summary(db_connection, fid) == "Kept."

    def test_an_authoritative_write_without_a_summary_clears_it(self, db_connection):
        from core.database import update_file_index_from_comicinfo

        fid = self._add(db_connection)
        update_file_index_from_comicinfo("/data/s.cbz", {"Series": "Batman", "Summary": "Old."})
        update_file_index_from_comicinfo(
            "/data/s.cbz", {"Series": "Batman"}, authoritative=True)
        assert self._summary(db_connection, fid) == ""


class TestFindFilesByMetronIds:

    def _own(self, conn, path, metron_id):
        from core.database import add_file_index_entry

        add_file_index_entry(path.rsplit("/", 1)[-1], path, "file", parent="/data")
        conn.execute(
            "UPDATE file_index SET ci_metronid = ?, has_comicinfo = 1 WHERE path = ?",
            (metron_id, path),
        )
        conn.commit()

    def test_maps_ids_onto_paths(self, db_connection):
        from core.database import find_files_by_metron_ids

        self._own(db_connection, "/data/a.cbz", 172615)
        self._own(db_connection, "/data/b.cbz", 999)

        assert find_files_by_metron_ids([172615, 12345]) == {
            172615: ["/data/a.cbz"]
        }

    def test_the_same_issue_owned_twice_keeps_both(self, db_connection):
        from core.database import find_files_by_metron_ids

        self._own(db_connection, "/data/a.cbz", 172615)
        self._own(db_connection, "/data/dupe/a.cbz", 172615)

        assert sorted(find_files_by_metron_ids([172615])[172615]) == [
            "/data/a.cbz", "/data/dupe/a.cbz"
        ]

    def test_zero_and_junk_ids_match_nothing(self, db_connection):
        """0 is the "scanned, not a Metron file" marker -- it must never join."""
        from core.database import find_files_by_metron_ids

        self._own(db_connection, "/data/cv.cbz", 0)

        assert find_files_by_metron_ids([0, None, "", "abc"]) == {}

    def test_more_ids_than_sqlite_takes_as_parameters(self, db_connection):
        """A busy week on Metron is easily past the 999-host-parameter cap."""
        from core.database import find_files_by_metron_ids

        self._own(db_connection, "/data/deep.cbz", 2400)

        assert find_files_by_metron_ids(range(1, 2500))[2400] == ["/data/deep.cbz"]

    def test_no_ids_does_not_hit_the_database(self, db_connection):
        from core.database import find_files_by_metron_ids

        assert find_files_by_metron_ids([]) == {}


def _can_write_now(db_path):
    """True when a fresh connection can take the write lock without waiting.

    A writer that swallows an exception without closing its connection leaves
    the implicit transaction open, and the abandoned connection lives on in a
    reference cycle until the cyclic GC runs -- holding the WAL write lock the
    whole time. Every other writer then burns the 30s busy_timeout (#723).
    """
    import sqlite3

    probe = sqlite3.connect(db_path, timeout=0.5)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


class TestFileIndexWritersReleaseTheLock:
    """#723: a rename onto an indexed path must neither fail nor hold the lock."""

    def test_rename_onto_an_indexed_path_replaces_the_stale_row(
        self, db_connection, db_path
    ):
        import gc
        from core.database import (
            add_file_index_entry,
            get_file_index_entry_by_path,
            update_file_index_entry,
        )

        parent = "/data/DC/Supergirl/Volume 1996"
        src = f"{parent}/Supergirl 2 Issue 000 (2000) (1).cbz"
        dst = f"{parent}/Supergirl 2 Issue (2000) Issue 000 (2000).cbz"
        add_file_index_entry(name="a", path=src, entry_type="file", size=2, parent=parent)
        add_file_index_entry(name="b", path=dst, entry_type="file", size=1, parent=parent)

        gc.disable()  # the leak is only visible until a cyclic collection
        try:
            ok = update_file_index_entry(
                src, name=dst.rsplit("/", 1)[1], new_path=dst, parent=parent
            )
            assert _can_write_now(db_path)
        finally:
            gc.enable()

        assert ok is True
        assert get_file_index_entry_by_path(src) is None
        sizes = db_connection.execute(
            "SELECT size FROM file_index WHERE path = ?", (dst,)
        ).fetchall()
        assert [r[0] for r in sizes] == [2]  # the source row survives, once

    def test_rename_onto_an_indexed_path_with_no_source_row_keeps_the_destination(
        self, db_connection
    ):
        from core.database import add_file_index_entry, update_file_index_entry

        dst = "/data/X/Comic 002.cbz"
        add_file_index_entry(name="b", path=dst, entry_type="file", size=7, parent="/data/X")

        update_file_index_entry("/data/X/never-indexed.cbz", new_path=dst)

        sizes = db_connection.execute(
            "SELECT size FROM file_index WHERE path = ?", (dst,)
        ).fetchall()
        assert [r[0] for r in sizes] == [7]

    @pytest.mark.parametrize("call", ["add", "update", "delete", "thumb"])
    def test_a_failed_write_releases_the_lock(self, db_connection, db_path, call):
        import gc
        import sqlite3
        from unittest.mock import patch
        import core.database as database

        real_execute = database._GuardedCursor.execute

        def failing_execute(self, sql, *args, **kwargs):
            # Take the write lock first, the way a constraint failure does,
            # then fail.
            if "file_index" in sql and not sql.lstrip().upper().startswith("SELECT"):
                real_execute(self, "UPDATE file_index SET size = size WHERE 0")
                raise sqlite3.IntegrityError("UNIQUE constraint failed: file_index.path")
            return real_execute(self, sql, *args, **kwargs)

        calls = {
            "add": lambda: database.add_file_index_entry(
                name="a", path="/data/a.cbz", entry_type="file", parent="/data"
            ),
            "update": lambda: database.update_file_index_entry("/data/a.cbz", size=3),
            "delete": lambda: database.delete_file_index_entry("/data/a.cbz"),
            "thumb": lambda: database.set_directory_has_thumbnail("/data"),
        }
        gc.disable()
        try:
            with patch.object(database._GuardedCursor, "execute", failing_execute):
                assert calls[call]() is False
            assert _can_write_now(db_path)
        finally:
            gc.enable()


class TestFileIndexRebuildWritersReleaseTheLock:
    """#722: the full and incremental index writers, same failure shape as #723."""

    def test_full_save_survives_a_path_walked_twice(self, db_connection, db_path):
        """Nested or overlapping library roots yield a path twice. A plain
        INSERT raised UNIQUE after the DELETE had committed, wiping the index
        and leaking the write lock."""
        import gc
        from core.database import save_file_index_to_db

        def entry(path, size):
            return {"name": path.rsplit("/", 1)[1], "path": path, "type": "file",
                    "size": size, "parent": path.rsplit("/", 1)[0]}

        gc.disable()
        try:
            ok = save_file_index_to_db([
                entry("/data/A/One 001.cbz", 1),
                entry("/data/A/Two 001.cbz", 2),
                entry("/data/A/One 001.cbz", 9),
            ])
            assert _can_write_now(db_path)
        finally:
            gc.enable()

        assert ok is True
        rows = db_connection.execute(
            "SELECT path, size FROM file_index ORDER BY path"
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("/data/A/One 001.cbz", 1),  # first occurrence wins
            ("/data/A/Two 001.cbz", 2),
        ]

    @pytest.mark.parametrize("call", ["save", "sync"])
    def test_a_failed_write_releases_the_lock(self, db_connection, db_path, call):
        import gc
        import sqlite3
        from unittest.mock import patch
        import core.database as database

        real_execute = database._GuardedCursor.execute
        real_executemany = database._GuardedCursor.executemany

        def _fail_after_locking(self, sql):
            real_execute(self, "UPDATE file_index SET size = size WHERE 0")
            raise sqlite3.IntegrityError("UNIQUE constraint failed: file_index.path")

        def failing_execute(self, sql, *args, **kwargs):
            if sql.lstrip().upper().startswith("INSERT INTO FILE_INDEX"):
                _fail_after_locking(self, sql)
            return real_execute(self, sql, *args, **kwargs)

        def failing_executemany(self, sql, *args, **kwargs):
            if sql.lstrip().upper().startswith("INSERT INTO FILE_INDEX"):
                _fail_after_locking(self, sql)
            return real_executemany(self, sql, *args, **kwargs)

        entries = [{"name": "a.cbz", "path": "/data/a.cbz", "type": "file",
                    "size": 1, "parent": "/data"}]
        calls = {
            "save": lambda: database.save_file_index_to_db(entries),
            "sync": lambda: database.sync_file_index_incremental(entries),
        }
        failed = {"save": False, "sync": {"added": 0, "removed": 0,
                                          "unchanged": 0, "new_paths": []}}
        gc.disable()
        try:
            with patch.object(database._GuardedCursor, "execute", failing_execute), \
                 patch.object(database._GuardedCursor, "executemany", failing_executemany):
                assert calls[call]() == failed[call]
            assert _can_write_now(db_path)
        finally:
            gc.enable()
