"""Importing a list that is already there updates it instead of duplicating it."""

import uuid
from unittest.mock import patch

import pytest

from core.reading_list_sync import find_existing_list, source_identity

BASE = "https://raw.githubusercontent.com/DieselTech/CBL-ReadingLists"

# The three spellings that produced real duplicates of one file.
SPELLINGS = [
    f"{BASE}/main/DC/Master%20Reading%20Order/CBRO/%5BDC%20Comics%5D%20DC%20You%20(WEB-CBRO).cbl",
    f"{BASE}/main/DC/Master Reading Order/CBRO/[DC Comics] DC You (WEB-CBRO).cbl",
    f"{BASE}/HEAD/DC/Master%20Reading%20Order/CBRO/%5BDC%20Comics%5D%20DC%20You%20%28WEB-CBRO%29.cbl",
    f"{BASE}/refs/heads/main/DC/Master%20Reading%20Order/CBRO/%5BDC%20Comics%5D%20DC%20You%20(WEB-CBRO).cbl",
    "https://github.com/dieseltech/cbl-readinglists/blob/main/DC/Master%20Reading%20Order/"
    "CBRO/%5BDC%20Comics%5D%20DC%20You%20(WEB-CBRO).cbl",
]

CBL = """<?xml version="1.0"?>
<ReadingList><Name>DC You</Name><Books>
  <Book Series="Batman" Number="1" Volume="2016" Year="2016"/>
  <Book Series="Batman" Number="2" Volume="2016" Year="2016"/>
</Books></ReadingList>"""


class TestSourceIdentity:

    def test_every_spelling_of_one_file_is_one_identity(self):
        keys = {source_identity(s) for s in SPELLINGS}
        assert keys == {"github:dieseltech/cbl-readinglists:"
                        "DC/Master Reading Order/CBRO/[DC Comics] DC You (WEB-CBRO).cbl"}

    def test_unquoted_hash_is_part_of_the_name(self):
        quoted = source_identity(f"{BASE}/main/DC/Part%20%2301.cbl")
        bare = source_identity(f"{BASE}/main/DC/Part%20#01.cbl")
        assert quoted == bare == "github:dieseltech/cbl-readinglists:DC/Part #01.cbl"

    def test_different_files_differ(self):
        assert source_identity(f"{BASE}/main/a.cbl") != source_identity(f"{BASE}/main/b.cbl")
        assert source_identity(f"{BASE}/main/a.cbl") != \
            source_identity("https://raw.githubusercontent.com/other/repo/main/a.cbl")

    def test_another_branch_is_another_list(self):
        default = source_identity(f"{BASE}/main/a.cbl")
        assert source_identity(f"{BASE}/dev/a.cbl") == \
            source_identity(f"{BASE}/refs/heads/dev/a.cbl") == \
            "github:dieseltech/cbl-readinglists@dev:a.cbl"
        assert source_identity(f"{BASE}/dev/a.cbl") != default

    @pytest.mark.parametrize("ref", ["HEAD", "main", "master", "refs/heads/main"])
    def test_every_spelling_of_the_default_branch_is_one(self, ref):
        assert source_identity(f"{BASE}/{ref}/a.cbl") == "github:dieseltech/cbl-readinglists:a.cbl"

    def test_slash_branch_does_not_collide_with_a_default_branch_folder(self):
        # o/r@feature/x + a.cbl and the default branch's x/a.cbl share a tail.
        assert source_identity(f"{BASE}/feature/x/a.cbl") != source_identity(f"{BASE}/main/x/a.cbl")

    def test_providers_key_on_their_id(self):
        assert source_identity("metron://reading-list/12") == "metron-list:12"
        assert source_identity("metron://arc/12") == "metron-arc:12"
        assert source_identity("comicvine://arc/12") == "comicvine-arc:12"
        assert source_identity("metron://arc/12") != source_identity("metron://reading-list/12")

    @pytest.mark.parametrize("source", [None, "", "my list.cbl"])
    def test_uploads_have_no_identity(self, source):
        assert source_identity(source) is None


class TestFindExistingList:

    def test_finds_the_oldest_list_under_any_spelling(self, db_connection):
        from core.database import create_reading_list
        first = create_reading_list("DC You", source=SPELLINGS[0])
        create_reading_list("DC You", source=SPELLINGS[1])
        create_reading_list("Other", source=f"{BASE}/main/other.cbl")
        assert find_existing_list(SPELLINGS[2])["id"] == first

    def test_no_match(self, db_connection):
        from core.database import create_reading_list
        create_reading_list("Other", source=f"{BASE}/main/other.cbl")
        assert find_existing_list(SPELLINGS[0]) is None

    def test_upload_matches_only_the_same_content(self, db_connection):
        from core.database import create_reading_list
        list_id = create_reading_list("Mine", source="mine.cbl", source_hash="abc")
        assert find_existing_list("mine.cbl", content_hash="abc")["id"] == list_id
        assert find_existing_list("mine.cbl", content_hash="def") is None
        assert find_existing_list("other.cbl", content_hash="abc") is None

    def test_other_users_lists_do_not_count(self, db_connection):
        from core.database import create_reading_list
        create_reading_list("DC You", source=SPELLINGS[0], user_id=99)
        assert find_existing_list(SPELLINGS[0], user_id=1) is None


def _import_unpatched(source, content=CBL, filename="DC You.cbl"):
    import routes.reading_lists as rl
    task_id = str(uuid.uuid4())
    rl.import_tasks[task_id] = {"status": "pending", "message": "", "processed": 0, "total": 0}
    rl.process_cbl_import(task_id, content, filename, source, "{series_name} {issue_number}")
    return rl.import_tasks[task_id]


def _run_import(source, content=CBL, filename="DC You.cbl"):
    with patch("models.cbl.CBLLoader.match_file", return_value=None):
        return _import_unpatched(source, content, filename)


def _lists(db_connection):
    rows = db_connection.execute("SELECT id, name FROM reading_lists ORDER BY id").fetchall()
    return [tuple(r) for r in rows]


def _entry_count(db_connection, list_id):
    return db_connection.execute(
        "SELECT COUNT(*) FROM reading_list_entries WHERE reading_list_id = ?", (list_id,)
    ).fetchone()[0]


class TestReimport:

    def test_reimport_under_another_spelling_updates_the_existing_list(self, db_connection):
        first = _run_import(SPELLINGS[0])
        assert first["status"] == "complete"
        assert not first.get("existing")
        list_id = first["list_id"]

        changed = CBL.replace("</Books>", '<Book Series="Batman" Number="3" Volume="2016" Year="2016"/></Books>')
        second = _run_import(SPELLINGS[2], content=changed)

        assert second["status"] == "complete", second["message"]
        assert second["existing"] is True
        assert second["list_id"] == list_id
        assert len(_lists(db_connection)) == 1
        assert _entry_count(db_connection, list_id) == 3

    def test_reimport_repairs_an_empty_list_left_by_an_interrupted_import(self, db_connection):
        from core.database import create_reading_list
        list_id = create_reading_list("DC You", source=SPELLINGS[2])  # entries never written

        result = _run_import(SPELLINGS[0])

        assert result["existing"] is True
        assert len(_lists(db_connection)) == 1
        assert _entry_count(db_connection, list_id) == 2

    def test_reimport_keeps_the_users_name(self, db_connection):
        list_id = _run_import(SPELLINGS[0])["list_id"]
        db_connection.execute("UPDATE reading_lists SET name = 'Renamed' WHERE id = ?", (list_id,))
        db_connection.commit()

        _run_import(SPELLINGS[1])

        assert _lists(db_connection) == [(list_id, "Renamed")]

    def test_same_upload_twice_is_one_list(self, db_connection):
        _run_import("DC You.cbl")
        second = _run_import("DC You.cbl")
        assert second["existing"] is True
        assert second["message"] == "Already imported, unchanged"
        assert len(_lists(db_connection)) == 1

    def test_reupload_fills_a_list_left_empty_by_an_interrupted_upload(self, db_connection):
        """source_hash is written with the row, before any entry: a restart
        mid-import leaves a matching hash on an empty list."""
        import hashlib
        from core.database import create_reading_list
        list_id = create_reading_list(
            "DC You", source="DC You.cbl",
            source_hash=hashlib.sha256(CBL.encode()).hexdigest())

        result = _run_import("DC You.cbl")

        assert result["status"] == "complete", result["message"]
        assert result["existing"] is True
        assert result["message"] != "Already imported, unchanged"
        assert len(_lists(db_connection)) == 1
        assert _entry_count(db_connection, list_id) == 2
        # ...and it is finished now, so a third upload has nothing to do.
        assert _run_import("DC You.cbl")["message"] == "Already imported, unchanged"

    def test_import_from_another_branch_is_a_second_list(self, db_connection):
        first = _run_import(f"{BASE}/main/DC/You.cbl")
        second = _run_import(f"{BASE}/dev/DC/You.cbl")
        assert not second.get("existing")
        assert second["list_id"] != first["list_id"]
        assert len(_lists(db_connection)) == 2

    def test_two_imports_of_one_source_at_once_make_one_list(self, db_connection):
        import threading
        results = []
        threads = [
            threading.Thread(target=lambda s=s: results.append(_import_unpatched(s)))
            for s in (SPELLINGS[0], SPELLINGS[2], SPELLINGS[3])
        ]
        # Patched once, here: mock.patch is not thread-safe, and entering it
        # from three threads left the mock on CBLLoader for every later test.
        with patch("models.cbl.CBLLoader.match_file", return_value=None):
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
        assert [r["status"] for r in results] == ["complete"] * 3
        assert len(_lists(db_connection)) == 1
        assert sum(1 for r in results if r.get("existing")) == 2

    def test_source_locks_do_not_accumulate(self):
        import routes.reading_lists as rl
        with rl._source_lock("k"):
            assert "k" in rl._source_locks
        assert "k" not in rl._source_locks

    def test_edited_upload_with_the_same_name_is_a_new_list(self, db_connection):
        _run_import("DC You.cbl")
        _run_import("DC You.cbl", content=CBL.replace('Number="2"', 'Number="5"'))
        assert len(_lists(db_connection)) == 2


class TestProviderImportersReuseTheExistingList:
    """Metron and ComicVine importers re-sync instead of creating, and the
    ComicVine one decides before resolving issues (one request per issue)."""

    def _task(self):
        import routes.reading_lists as rl
        task_id = str(uuid.uuid4())
        rl.import_tasks[task_id] = {"status": "pending", "message": "", "processed": 0, "total": 0}
        return task_id

    def test_comicvine_arc(self):
        import routes.reading_lists as rl
        existing = {"id": 7, "name": "Arc", "source": "comicvine://arc/55",
                    "source_hash": None, "source_version": "old"}
        with patch.object(rl, "fetch_cv_arc_detail", return_value={"name": "Arc"}), \
             patch.object(rl, "fetch_cv_arc_issues") as issues, \
             patch.object(rl, "create_reading_list") as create, \
             patch.object(rl.reading_list_sync, "find_existing_list", return_value=existing), \
             patch.object(rl, "_run_sync") as run_sync:
            rl.process_cv_arc_import(self._task(), "key", 55, "{series_name}")
        issues.assert_not_called()
        create.assert_not_called()
        row, result = run_sync.call_args.args[1], run_sync.call_args.args[2]
        assert row is existing
        assert result.kind == "comicvine-arc" and result.ident == 55 and result.changed
        assert run_sync.call_args.kwargs["reimport"] is True

    def test_metron_arc(self):
        import routes.reading_lists as rl
        existing = {"id": 8, "name": "Arc", "source": "metron://arc/9",
                    "source_hash": None, "source_version": None}
        calls = []
        with patch.object(rl, "fetch_arc_detail", return_value={"name": "Arc"}), \
             patch.object(rl, "purge_arc_issues_cache",
                          side_effect=lambda *a, **k: calls.append("purge")), \
             patch.object(rl, "fetch_arc_issues",
                          side_effect=lambda *a: calls.append("fetch") or [{"id": 1}]), \
             patch.object(rl, "create_reading_list") as create, \
             patch.object(rl.reading_list_sync, "find_existing_list", return_value=existing), \
             patch.object(rl, "_run_sync") as run_sync:
            rl.process_metron_arc_import(self._task(), object(), 9, "{series_name}")
        create.assert_not_called()
        assert run_sync.call_args.args[2].payload["issues"] == [{"id": 1}]
        # mokkari's 1-day cache must not answer a re-sync.
        assert calls == ["purge", "fetch"]

    def test_metron_list(self):
        import routes.reading_lists as rl
        existing = {"id": 9, "name": "List", "source": "metron://reading-list/3",
                    "source_hash": None, "source_version": None}
        calls = []
        with patch.object(rl, "purge_reading_list_cache",
                          side_effect=lambda *a, **k: calls.append("purge")), \
             patch.object(rl, "fetch_reading_list_detail",
                          side_effect=lambda *a: calls.append("fetch")
                          or {"name": "List", "modified": "x"}), \
             patch.object(rl, "fetch_reading_list_items") as items, \
             patch.object(rl, "create_reading_list") as create, \
             patch.object(rl.reading_list_sync, "find_existing_list", return_value=existing), \
             patch.object(rl, "_run_sync") as run_sync:
            rl.process_metron_import(self._task(), object(), 3, "{series_name}")
        items.assert_not_called()
        create.assert_not_called()
        assert run_sync.call_args.args[2].kind == "metron-list"
        assert calls == ["purge", "fetch"]

    def test_first_metron_import_leaves_the_cache_alone(self):
        import routes.reading_lists as rl
        with patch.object(rl, "purge_reading_list_cache") as purge, \
             patch.object(rl, "fetch_reading_list_detail", return_value=None), \
             patch.object(rl.reading_list_sync, "find_existing_list", return_value=None):
            rl.process_metron_import(self._task(), object(), 3, "{series_name}")
        purge.assert_not_called()
