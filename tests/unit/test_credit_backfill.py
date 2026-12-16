"""Unit tests for the Metron metadata refresh sweep (core/credit_backfill.py).

Metron records are routinely completed after a comic ships, so a file tagged on
release morning holds whatever was entered by then -- and once ComicInfo has
Notes, every automatic tagging path skips the file forever. These cover the
sweep that brings those files up to date, and the rules that keep it from
churning: it asks Metron only when the record can have moved, it rewrites only
when a tag would change, and it never touches a file Metron did not tag.
"""
import os
import sqlite3
import time
import zipfile
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from core.comicinfo import read_comicinfo_from_zip
from core.credit_backfill import backfill_file, run_credit_backfill


CREDIT_LESS_XML = b"""<?xml version='1.0' encoding='utf-8'?>
<ComicInfo>
  <Series>Absolute Catwoman</Series>
  <Number>3</Number>
  <Genre>Super-Hero</Genre>
  <Characters>Catwoman (Earth Alpha)</Characters>
  <MetronId>172615</MetronId>
  <Notes>Metadata from Metron. Resource URL: https://metron.cloud/issue/absolute-catwoman-2026-3/ - modified 2026-08-26T06:20:00.</Notes>
</ComicInfo>
"""

# The reported case: tagged with two creators and no characters.
PARTIAL_XML = b"""<?xml version='1.0' encoding='utf-8'?>
<ComicInfo>
  <Series>Absolute Catwoman</Series>
  <Number>3</Number>
  <Writer>Che Grayson</Writer>
  <Penciller>Bengal</Penciller>
  <Genre>Super-Hero</Genre>
  <MetronId>172615</MetronId>
  <Notes>Metadata from Metron. Resource URL: https://metron.cloud/issue/absolute-catwoman-2026-3/ \xe2\x80\x94 modified 2026-08-26 06:20:00.013696-04:00.</Notes>
</ComicInfo>
"""

NEW_NOTES = (
    "Metadata from Metron. Resource URL: https://metron.cloud/issue/"
    "absolute-catwoman-2026-3/ — modified 2026-08-28 08:35:11.500000-04:00."
)

CREDITED_METADATA = {
    "Series": "Absolute Catwoman",
    "Number": "3",
    "Writer": "Che Grayson, Scott Snyder",
    "Penciller": "Bengal",
    "Colorist": "Giovanna Niro",
    "Letterer": "Lucas Gattoni",
    "Characters": "Catwoman (Earth Alpha), Batman",
    "MetronId": 172615,
    "Notes": NEW_NOTES,
}

FEED_NEWER = "2026-08-28 08:35:11.500000-04:00"


def _make_cbz(tmp_path, name="Absolute Catwoman 003 (2026).cbz", xml=CREDIT_LESS_XML):
    path = os.path.join(str(tmp_path), name)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.jpg", b"not-really-an-image")
        if xml is not None:
            z.writestr("ComicInfo.xml", xml)
    return path


@pytest.fixture
def no_index_write():
    """The sweep updates file_index after a rewrite; unit tests have no DB."""
    with patch("core.database.update_file_index_from_comicinfo", return_value=True):
        yield


@pytest.fixture
def checks():
    """The metron_issue_checks table, as a dict the test can seed and read."""
    seen = {}

    def record(issue_id, seen_modified):
        old = seen.get(int(issue_id), ("", 0.0))[0]
        seen[int(issue_id)] = (old if seen_modified is None else seen_modified, time.time())
        return True

    with patch("core.database.get_metron_issue_checks",
               side_effect=lambda ids: {i: seen[i] for i in ids if i in seen}), \
         patch("core.database.record_metron_issue_check", side_effect=record):
        yield seen


class TestChangedRecordFile:
    """A file the changed-issues feed named: ``feed_modified`` is given."""

    def test_partly_credited_file_is_brought_up_to_date(self, tmp_path, no_index_write, checks):
        """The report: 2 creators and no characters at tag time, more on
        Metron later. Having *a* creator used to be a reason to skip."""
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)

        with patch("models.metron.fetch_issue_detail", return_value={"id": 172615}) as fetch, \
             patch("models.metron.map_to_comicinfo", return_value=CREDITED_METADATA):
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "updated"

        assert fetch.call_args[0][1] == 172615
        result = read_comicinfo_from_zip(path)
        # Metron wins on the tags it supplies...
        assert result["Writer"] == "Che Grayson, Scott Snyder"
        assert result["Characters"] == "Catwoman (Earth Alpha), Batman"
        assert result["Notes"] == NEW_NOTES
        # ...and a tag it does not supply is carried forward.
        assert result["Genre"] == "Super-Hero"
        with zipfile.ZipFile(path) as z:
            assert "001.jpg" in z.namelist()

    def test_updated_file_is_skipped_by_the_next_sweep(self, tmp_path, no_index_write, checks):
        """Its Notes now carries the feed's ``modified``: no request."""
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)
        with patch("models.metron.fetch_issue_detail", return_value={"id": 172615}), \
             patch("models.metron.map_to_comicinfo", return_value=CREDITED_METADATA):
            backfill_file(object(), path, issue_id=172615, feed_modified=FEED_NEWER)

        with patch("models.metron.fetch_issue_detail") as fetch:
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "skipped"
        fetch.assert_not_called()

    @pytest.mark.parametrize("feed", [
        "2026-08-26 06:20:00.013696-04:00",   # the state the file was written from
        "2026-08-26 10:20:00.013696+00:00",   # the same instant, another offset
        "2026-08-20 00:00:00+00:00",          # older
    ])
    def test_a_record_no_newer_than_the_file_sends_nothing(self, tmp_path, checks, feed):
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)

        with patch("models.metron.fetch_issue_detail") as fetch:
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=feed) == "skipped"
        fetch.assert_not_called()

    def test_an_edit_that_changes_no_tag_writes_nothing(self, tmp_path, no_index_write, checks):
        """A variant cover or a price bumps ``modified`` too. The file keeps
        its bytes and its mtime, and the state looked at is remembered."""
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)
        before = open(path, "rb").read()
        same = {"Series": "Absolute Catwoman", "Number": 3, "Writer": "Che Grayson",
                "Penciller": "Bengal", "Inker": "", "Summary": None,
                "MetronId": 172615, "Notes": NEW_NOTES}

        with patch("models.metron.fetch_issue_detail", return_value={"id": 172615}), \
             patch("models.metron.map_to_comicinfo", return_value=same):
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "unchanged"

        assert open(path, "rb").read() == before
        assert checks[172615][0] == FEED_NEWER

    def test_dry_run_writes_and_records_nothing(self, tmp_path, no_index_write, checks):
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)
        before = open(path, "rb").read()

        with patch("models.metron.fetch_issue_detail", return_value={"id": 172615}), \
             patch("models.metron.map_to_comicinfo", return_value=CREDITED_METADATA):
            assert backfill_file(object(), path, dry_run=True, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "updated"

        assert open(path, "rb").read() == before
        assert checks == {}

    def test_failed_fetch_is_an_error_and_is_not_remembered(self, tmp_path, no_index_write, checks):
        """"I could not ask" must not become "I looked and nothing changed"."""
        path = _make_cbz(tmp_path, xml=PARTIAL_XML)
        before = open(path, "rb").read()

        with patch("models.metron.fetch_issue_detail", return_value=None):
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "error"

        assert open(path, "rb").read() == before
        assert checks == {}

    def test_a_file_another_provider_retagged_is_left_alone(self, tmp_path, checks):
        """A re-tag merges by default and carries <MetronId> forward, so the
        id alone does not make the file Metron's to overwrite."""
        xml = PARTIAL_XML.replace(
            PARTIAL_XML[PARTIAL_XML.index(b"<Notes>"):PARTIAL_XML.index(b"</Notes>")],
            b"<Notes>Metadata from ComicVine CVDB. [Issue ID 4000-1189465]",
        )
        path = _make_cbz(tmp_path, xml=xml)

        with patch("models.metron.fetch_issue_detail") as fetch:
            assert backfill_file(object(), path, issue_id=172615,
                                 feed_modified=FEED_NEWER) == "skipped"
        fetch.assert_not_called()


class TestSparseFile:
    """A file from the sparse pass: no feed entry, so Metron is asked with a
    conditional request carrying the file's own stamp."""

    def test_asks_with_the_stamp_in_the_notes(self, tmp_path, no_index_write, checks):
        path = _make_cbz(tmp_path)

        with patch("models.metron.fetch_issue_if_modified", return_value={"id": 172615}) as fetch, \
             patch("models.metron.map_to_comicinfo", return_value=CREDITED_METADATA):
            assert backfill_file(object(), path) == "updated"

        assert fetch.call_args[0][1] == 172615
        assert fetch.call_args.kwargs["since"] == datetime(
            2026, 8, 26, 6, 20, tzinfo=timezone.utc
        )
        result = read_comicinfo_from_zip(path)
        assert result["Writer"] == "Che Grayson, Scott Snyder"
        assert result["Genre"] == "Super-Hero"

    def test_not_modified_leaves_the_file_untouched(self, tmp_path, checks):
        from models import metron

        path = _make_cbz(tmp_path)
        before = open(path, "rb").read()

        with patch("models.metron.fetch_issue_if_modified", return_value=metron.NOT_MODIFIED), \
             patch("models.metron.map_to_comicinfo") as mapper:
            assert backfill_file(object(), path) == "unchanged"

        mapper.assert_not_called()
        assert open(path, "rb").read() == before
        assert 172615 in checks

    def test_a_recent_check_is_not_repeated(self, tmp_path, checks):
        """A comic that simply has no characters stays sparse for the whole
        window; it must not cost a request every night."""
        checks[172615] = ("", time.time() - 3600)
        path = _make_cbz(tmp_path)

        with patch("models.metron.fetch_issue_if_modified") as fetch:
            assert backfill_file(object(), path) == "skipped"
        fetch.assert_not_called()

    def test_an_old_check_is_repeated(self, tmp_path, checks):
        from core.credit_backfill import SPARSE_RECHECK_DAYS
        from models import metron

        checks[172615] = ("", time.time() - (SPARSE_RECHECK_DAYS * 86400 + 60))
        path = _make_cbz(tmp_path)

        with patch("models.metron.fetch_issue_if_modified",
                   return_value=metron.NOT_MODIFIED) as fetch:
            assert backfill_file(object(), path) == "unchanged"
        fetch.assert_called_once()

    def test_failed_fetch_is_an_error_not_a_rewrite(self, tmp_path, checks):
        path = _make_cbz(tmp_path)
        before = open(path, "rb").read()

        with patch("models.metron.fetch_issue_if_modified", return_value=None):
            assert backfill_file(object(), path) == "error"

        assert open(path, "rb").read() == before
        assert checks == {}

    def test_non_metron_file_is_skipped(self, tmp_path, checks):
        xml = b"""<?xml version='1.0' encoding='utf-8'?>
<ComicInfo>
  <Series>Absolute Catwoman</Series>
  <Number>3</Number>
  <Notes>Metadata from ComicVine CVDB. [Issue ID 4000-1189465]</Notes>
</ComicInfo>
"""
        path = _make_cbz(tmp_path, xml=xml)

        with patch("models.metron.fetch_issue_if_modified") as fetch:
            assert backfill_file(object(), path) == "skipped"
        fetch.assert_not_called()

    def test_file_without_comicinfo_is_skipped(self, tmp_path, checks):
        path = _make_cbz(tmp_path, xml=None)

        with patch("models.metron.fetch_issue_if_modified") as fetch:
            assert backfill_file(object(), path) == "skipped"
        fetch.assert_not_called()

    def test_missing_file_is_skipped(self, tmp_path):
        assert backfill_file(object(), os.path.join(str(tmp_path), "gone.cbz")) == "skipped"

    def test_old_file_without_metron_id_resolves_via_cvinfo(self, tmp_path, no_index_write, checks):
        """Files tagged before <MetronId> existed only carry the Notes line."""
        xml = CREDIT_LESS_XML.replace(b"  <MetronId>172615</MetronId>\n", b"")
        path = _make_cbz(tmp_path, xml=xml)
        cvinfo = os.path.join(str(tmp_path), "cvinfo")
        with open(cvinfo, "w", encoding="utf-8") as f:
            f.write("https://comicvine.gamespot.com/absolute-catwoman/4050-165432/\nseries_id: 15845\n")

        with patch("models.metron.get_issue_metadata", return_value={"id": 172615}) as lookup, \
             patch("models.metron.fetch_issue_if_modified") as fetch, \
             patch("models.metron.map_to_comicinfo", return_value=CREDITED_METADATA):
            assert backfill_file(object(), path) == "updated"

        assert lookup.call_args[0][1] == 15845
        assert lookup.call_args[0][2] == "3"
        # That lookup already fetched the issue live (get_issue_metadata purges
        # the cached body itself), so re-fetching would only burn Metron quota.
        fetch.assert_not_called()


class TestIssueCheckStore:
    """core.database's two helpers, against a real table."""

    @pytest.fixture
    def db(self, tmp_path):
        path = os.path.join(str(tmp_path), "checks.db")
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE metron_issue_checks (issue_id INTEGER PRIMARY KEY, "
            "seen_modified TEXT, checked_at REAL NOT NULL)"
        )
        conn.commit()
        conn.close()
        with patch("core.database.get_db_connection", side_effect=lambda: sqlite3.connect(path)):
            yield

    def test_round_trip(self, db):
        from core.database import get_metron_issue_checks, record_metron_issue_check

        assert record_metron_issue_check(172615, FEED_NEWER) is True
        found = get_metron_issue_checks([172615, 9])
        assert set(found) == {172615}
        assert found[172615][0] == FEED_NEWER
        assert time.time() - found[172615][1] < 60

    def test_a_304_keeps_the_state_last_seen(self, db):
        from core.database import get_metron_issue_checks, record_metron_issue_check

        record_metron_issue_check(172615, FEED_NEWER)
        record_metron_issue_check(172615, None)
        assert get_metron_issue_checks([172615])[172615][0] == FEED_NEWER

    def test_unreadable_store_holds_nothing_back(self):
        from core.database import get_metron_issue_checks

        with patch("core.database.get_db_connection", return_value=None):
            assert get_metron_issue_checks([1]) == {}


class TestRunCreditBackfill:

    @pytest.fixture(autouse=True)
    def quiet_feed(self):
        """Default every run to "Metron changed nothing since last time".

        The changed-record pass has its own class below; these tests are about
        the sparse pass and the shared budget. The preference helpers are
        stubbed because a unit test has no database behind them.
        """
        with patch("models.metron.list_issues_modified_since", return_value={}),              patch("core.database.get_user_preference", return_value=None),              patch("core.database.set_user_preference", return_value=True):
            yield

    def test_no_metron_reports_and_stops(self):
        with patch("models.metron.get_flask_api", return_value=None):
            summary = run_credit_backfill()
        assert summary["skipped_reason"] == "metron-unavailable"
        assert summary["checked"] == 0

    def test_counts_each_outcome(self, tmp_path):
        paths = ["a.cbz", "b.cbz", "c.cbz", "d.cbz"]
        outcomes = iter(["updated", "unchanged", "skipped", "error"])

        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("core.credit_backfill.find_sparse_files", return_value=paths), \
             patch("core.credit_backfill.backfill_file", side_effect=lambda *a, **k: next(outcomes)):
            summary = run_credit_backfill()

        assert summary["checked"] == 4
        assert summary["updated"] == 1
        assert summary["unchanged"] == 1
        assert summary["skipped"] == 1
        assert summary["errors"] == 1
        assert summary["stopped_early"] is False

    def test_stops_when_the_daily_quota_is_spent(self):
        """Every remaining fetch would be a no-op; don't churn through them."""
        from models import metron

        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("core.credit_backfill.find_sparse_files", return_value=["a.cbz", "b.cbz"]), \
             patch.object(metron, "daily_limit_reached", return_value=True), \
             patch("core.credit_backfill.backfill_file") as work:
            summary = run_credit_backfill()

        work.assert_not_called()
        assert summary["stopped_early"] is True

    def test_stops_when_metron_has_rejected_the_credentials(self):
        """Worse than a no-op: these would be the requests that get the user
        blocked by Metron."""
        from models import metron

        with patch("models.metron.get_flask_api", return_value=object()),              patch("core.credit_backfill.find_sparse_files", return_value=["a.cbz", "b.cbz"]),              patch.object(metron, "daily_limit_reached", return_value=False),              patch("models.metron.auth_blocked", return_value=True),              patch("core.credit_backfill.backfill_file") as work:
            summary = run_credit_backfill()

        work.assert_not_called()
        assert summary["stopped_early"] is True

    def test_scans_wider_than_it_fetches(self):
        """``limit`` caps Metron fetches, not files examined. Skips are nearly
        free, and letting them fill the query's LIMIT would starve the files
        that actually need a fetch."""
        from core.credit_backfill import SCAN_MULTIPLIER

        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("core.credit_backfill.find_sparse_files", return_value=[]) as find:
            run_credit_backfill(days=7, limit=25)

        assert find.call_args.kwargs == {"days": 7, "limit": 25 * SCAN_MULTIPLIER}

    def test_skips_do_not_consume_the_fetch_budget(self):
        paths = [f"{i}.cbz" for i in range(10)]

        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("core.credit_backfill.find_sparse_files", return_value=paths), \
             patch("core.credit_backfill.backfill_file", return_value="skipped"):
            summary = run_credit_backfill(limit=2)

        assert summary["checked"] == 10
        assert summary["stopped_early"] is False

    def test_stops_once_the_fetch_budget_is_spent(self):
        paths = [f"{i}.cbz" for i in range(10)]

        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("core.credit_backfill.find_sparse_files", return_value=paths), \
             patch("core.credit_backfill.backfill_file", return_value="updated"):
            summary = run_credit_backfill(limit=2)

        assert summary["updated"] == 2
        assert summary["stopped_early"] is True


class TestFindSparseFiles:

    def test_query_window_and_limit(self):
        """Recency uses mtime -- the archive's last-write time, stamped on the
        index row by update_file_index_from_comicinfo when the file is tagged.
        metadata_scanned_at would be wrong: a full rescan or the has_comicinfo
        migration re-stamps it library-wide, dragging every old credit-less
        comic into the window with nothing to age it back out."""
        from core.credit_backfill import find_sparse_files

        captured = {}

        class _Conn:
            def execute(self, sql, params):
                captured["sql"] = sql
                captured["params"] = params
                return self

            def fetchall(self):
                return [("/data/DC/a.cbz",)]

            def close(self):
                pass

        with patch("core.database.get_db_connection", return_value=_Conn()):
            assert find_sparse_files(days=10, limit=5) == ["/data/DC/a.cbz"]

        assert "modified_at >= ?" in captured["sql"]
        assert "ci_writer" in captured["sql"] and "ci_coverartist" in captured["sql"]
        assert "ci_characters" in captured["sql"]
        assert captured["params"][1] == 5

    def test_picks_unfinished_metron_files_only(self, tmp_path):
        from core.credit_backfill import find_sparse_files

        db = os.path.join(str(tmp_path), "index.db")
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE file_index (path TEXT, type TEXT, has_comicinfo INTEGER, "
            "modified_at REAL, ci_provider TEXT, ci_writer TEXT, ci_penciller TEXT, "
            "ci_inker TEXT, ci_colorist TEXT, ci_coverartist TEXT, ci_characters TEXT)"
        )
        now = time.time()
        rows = [
            # writer and artist, no characters: the reported shape
            ("/data/no-characters.cbz", "metron", "W", "P", "", "", "", ""),
            ("/data/no-writer.cbz", "metron", "", "P", "", "", "", "Batman"),
            ("/data/no-artist.cbz", "metron", "W", "", "", "", "", "Batman"),
            ("/data/provider-unread.cbz", None, "", "", "", "", "", ""),
            ("/data/complete.cbz", "metron", "W", "", "", "C", "", "Batman"),
            ("/data/comicvine.cbz", "comicvine", "", "", "", "", "", ""),
            ("/data/untagged.cbz", "", "", "", "", "", "", ""),
        ]
        conn.executemany(
            "INSERT INTO file_index VALUES (?, 'file', 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(r[0], now) + r[1:] for r in rows],
        )
        conn.execute(
            "INSERT INTO file_index VALUES ('/data/old.cbz', 'file', 1, ?, 'metron', "
            "'', '', '', '', '', '')", (now - 90 * 86400,))
        conn.commit()
        conn.close()

        with patch("core.database.get_db_connection", side_effect=lambda: sqlite3.connect(db)):
            found = find_sparse_files(days=45, limit=50)

        assert set(found) == {
            "/data/no-characters.cbz", "/data/no-writer.cbz",
            "/data/no-artist.cbz", "/data/provider-unread.cbz",
        }

    def test_database_failure_returns_nothing(self):
        from core.credit_backfill import find_sparse_files

        with patch("core.database.get_db_connection", return_value=None):
            assert find_sparse_files() == []


class TestChangedRecordPass:
    """Metron's ``modified`` field is the signal a tagger actually wants: it
    says an editor finished the record. Asking Metron which issues changed and
    joining that against ci_metronid finds a file tagged a year ago whose record
    was completed last night -- which no local timestamp can reveal."""

    @pytest.fixture(autouse=True)
    def stub_prefs(self):
        with patch("core.database.get_user_preference", return_value=None), \
             patch("core.database.set_user_preference", return_value=True) as save:
            self.save = save
            yield

    def _run(self, changed, matches, credit_less=(), seen=None, **kwargs):
        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("models.metron.list_issues_modified_since", return_value=changed), \
             patch("core.database.find_files_by_metron_ids", return_value=matches), \
             patch("core.database.get_metron_issue_checks", return_value=seen or {}), \
             patch("core.credit_backfill.find_sparse_files",
                   return_value=list(credit_less)), \
             patch("core.credit_backfill.backfill_file",
                   return_value="updated") as work:
            summary = run_credit_backfill(**kwargs)
        return summary, work

    def test_changed_issue_is_repaired_with_its_id(self):
        """The join already knows the id, so the file is never re-derived."""
        summary, work = self._run({172615: "2026-08-26T08:35:11"},
                                  {172615: ["/data/DC/old.cbz"]})

        assert summary["changed_issues"] == 1
        assert summary["matched_files"] == 1
        assert summary["checked"] == 1
        assert work.call_args.kwargs["issue_id"] == 172615
        assert work.call_args.kwargs["feed_modified"] == "2026-08-26T08:35:11"

    def test_a_change_already_looked_at_is_not_offered_again(self):
        """An edit that changed no tag leaves the file's stamp alone, so the
        feed lists it every night of the window."""
        summary, work = self._run({172615: "2026-08-26T08:35:11"},
                                  {172615: ["/data/DC/old.cbz"]},
                                  seen={172615: ("2026-08-26T08:35:11", 1.0)})

        assert summary["matched_files"] == 0
        work.assert_not_called()

    def test_a_later_edit_to_a_seen_record_is_offered(self):
        summary, work = self._run({172615: "2026-08-27T09:00:00"},
                                  {172615: ["/data/DC/old.cbz"]},
                                  seen={172615: ("2026-08-26T08:35:11", 1.0)})

        assert summary["matched_files"] == 1
        assert work.call_count == 1

    def test_issues_the_library_does_not_own_cost_nothing(self):
        summary, work = self._run({1: "x", 2: "y", 3: "z"}, {})

        assert summary["changed_issues"] == 3
        assert summary["matched_files"] == 0
        assert summary["checked"] == 0
        work.assert_not_called()

    def test_a_file_in_both_passes_is_checked_once(self):
        path = "/data/DC/Absolute Catwoman 003.cbz"
        summary, work = self._run({172615: "x"}, {172615: [path]}, credit_less=[path])

        assert summary["checked"] == 1
        assert work.call_count == 1

    def test_the_sparse_pass_still_runs(self):
        """It is the safety net for the stale-cache case, where Metron's record
        never changed -- our copy of it was simply out of date."""
        summary, work = self._run({}, {}, credit_less=["/data/DC/a.cbz"])

        assert summary["checked"] == 1
        assert work.call_args.kwargs["issue_id"] is None
        assert work.call_args.kwargs["feed_modified"] is None


class TestChangedRecordCursor:

    def _run(self, **kwargs):
        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("models.metron.list_issues_modified_since", return_value={}), \
             patch("core.credit_backfill.find_sparse_files", return_value=[]), \
             patch("core.database.get_user_preference", return_value=None), \
             patch("core.database.set_user_preference", return_value=True) as save:
            summary = run_credit_backfill(**kwargs)
        return summary, save

    def test_a_completed_run_moves_the_cursor(self):
        from core.credit_backfill import LAST_RUN_KEY

        before = time.time()
        _, save = self._run()

        key, value = save.call_args[0][0], save.call_args[0][1]
        assert key == LAST_RUN_KEY
        # Deliberately a day behind the run: the filter is date-granular, and
        # the overlap covers a run whose list call failed silently.
        assert before - 86400 - 5 <= value <= before - 86400 + 5

    def test_a_dry_run_leaves_the_cursor_alone(self):
        """Otherwise the live run that follows would skip what it just found."""
        _, save = self._run(dry_run=True)
        save.assert_not_called()

    def test_a_run_that_hit_its_budget_leaves_the_cursor_alone(self):
        with patch("models.metron.get_flask_api", return_value=object()), \
             patch("models.metron.list_issues_modified_since", return_value={}), \
             patch("core.credit_backfill.find_sparse_files",
                   return_value=["a.cbz", "b.cbz"]), \
             patch("core.credit_backfill.backfill_file", return_value="updated"), \
             patch("core.database.get_user_preference", return_value=None), \
             patch("core.database.set_user_preference") as save:
            summary = run_credit_backfill(limit=1)

        assert summary["stopped_early"] is True
        save.assert_not_called()


class TestLookbackWindow:

    def test_first_run_uses_the_days_window(self):
        from core.credit_backfill import _lookback_start

        with patch("core.database.get_user_preference", return_value=None):
            assert _lookback_start(7) == time.strftime(
                "%Y-%m-%d", time.localtime(time.time() - 7 * 86400)
            )

    def test_an_old_cursor_is_clamped(self):
        """mokkari follows every `next` link inside one call and below the
        pacer, so a container that was off for a year must not ask Metron for a
        year of edits in one go."""
        from core.credit_backfill import MAX_LOOKBACK_DAYS, _lookback_start

        ancient = time.time() - 400 * 86400
        with patch("core.database.get_user_preference", return_value=ancient):
            assert _lookback_start(45) == time.strftime(
                "%Y-%m-%d", time.localtime(time.time() - MAX_LOOKBACK_DAYS * 86400)
            )

    def test_the_stored_cursor_is_used_when_recent(self):
        from core.credit_backfill import _lookback_start

        yesterday = time.time() - 86400
        with patch("core.database.get_user_preference", return_value=yesterday):
            assert _lookback_start(45) == time.strftime(
                "%Y-%m-%d", time.localtime(yesterday)
            )
