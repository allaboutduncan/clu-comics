"""Tests for routes/series.py -- series management endpoints."""
import io
import json
import os
import re
import time
import pytest
from unittest.mock import patch, MagicMock


def _real_client(mock_metron, session):
    """Hand a patched ``routes.series.metron`` a real ``MetronClient``.

    The routes call ``api.using(...).series(...)``, so a bare MagicMock client
    would answer from a fresh mock and ``session`` would never be asked. A
    real client over the mock session also runs the real call policy.
    """
    from models.metron import MetronClient

    client = MetronClient(session)
    mock_metron.get_flask_api.return_value = client
    mock_metron.paused_reason.return_value = None
    return client


def _pause_metron():
    """Latch Metron's daily quota, so the real policy skips every call."""
    import models.metron

    models.metron._daily.latch_for(3600, "test")


class TestSeriesSearch:

    @patch("routes.series.metron")
    def test_search_while_metron_is_paused_is_a_503(self, mock_metron, client):
        """A skipped call (spent daily quota, rejected credentials) says why,
        rather than answering "no results"."""
        _real_client(mock_metron, MagicMock())
        _pause_metron()
        mock_metron.paused_reason.return_value = "Metron's daily request limit was reached"

        resp = client.get("/api/series/search?q=batman")

        assert resp.status_code == 503
        assert resp.get_json()["error"] == "Metron's daily request limit was reached"

    @patch("routes.series.metron")
    def test_search_raises_api_errors_and_keeps_its_unavailable_503(
        self, mock_metron, client
    ):
        """Without ``raise_api_errors`` the failure would come back as None and
        be answered as a rate limit, not "unavailable"."""
        import requests
        from mokkari.exceptions import ApiError

        error = ApiError("boom")
        error.__cause__ = requests.exceptions.ConnectionError("boom")
        mock_api = MagicMock()
        mock_api.series_list.side_effect = error
        _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = True

        resp = client.get("/api/series/search?q=batman")

        assert resp.status_code == 503
        assert "unavailable" in resp.get_json()["error"]
        mock_api.series_list.assert_called_once()

    def test_empty_query(self, client):
        resp = client.get("/api/series/search?q=")
        assert resp.status_code == 400

    def test_no_metron_creds(self, client, app):
        # Config already has empty METRON_USERNAME/PASSWORD from conftest
        resp = client.get("/api/series/search?q=batman")
        assert resp.status_code == 400

    @patch("routes.series.metron")
    def test_search_success(self, mock_metron, client, app):
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        mock_series = MagicMock()
        mock_series.id = 100
        mock_series.display_name = "Batman"
        mock_series.name = "Batman"
        mock_series.volume = 2020
        mock_series.year_began = 2020
        mock_series.issue_count = 50
        mock_series.status = "Ongoing"
        mock_series.publisher = MagicMock(name="DC Comics")
        mock_series.publisher.name = "DC Comics"

        mock_api = MagicMock()
        mock_api.series_list.return_value = [mock_series]
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False

        mock_app = MagicMock()
        mock_app.generate_series_slug.return_value = "batman-v2020-100"
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.get("/api/series/search?q=batman")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["count"] == 1
        # Not subscribed (no mapped folder) -> flagged False for row highlighting
        assert data["series"][0]["subscribed"] is False

    @patch("core.database.get_mapped_series_ids")
    @patch("routes.series.metron")
    def test_search_flags_subscribed_series(
        self, mock_metron, mock_mapped_ids, client, app
    ):
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        mock_series = MagicMock()
        mock_series.id = 100
        mock_series.display_name = "Batman"
        mock_series.name = "Batman"
        mock_series.volume = 2020
        mock_series.year_began = 2020
        mock_series.issue_count = 50
        mock_series.status = "Ongoing"
        mock_series.publisher = MagicMock()
        mock_series.publisher.name = "DC Comics"

        mock_api = MagicMock()
        mock_api.series_list.return_value = [mock_series]
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False

        # Series id 100 has a mapped folder -> subscribed
        mock_mapped_ids.return_value = {100}

        mock_app = MagicMock()
        mock_app.generate_series_slug.return_value = "batman-v2020-100"
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.get("/api/series/search?q=batman")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["series"][0]["subscribed"] is True

    @patch("routes.series.metron")
    def test_search_with_publisher_id(self, mock_metron, client, app):
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        mock_api = MagicMock()
        mock_api.series_list.return_value = []
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False

        mock_app = MagicMock()
        mock_app.generate_series_slug.return_value = "x"
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.get("/api/series/search?q=spider-man&publisher_id=20")

        assert resp.status_code == 200
        mock_api.series_list.assert_called_once_with(
            {"name": "spider-man", "publisher_id": 20}
        )

    @patch("routes.series.metron")
    def test_search_ignores_non_numeric_publisher_id(self, mock_metron, client, app):
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        mock_api = MagicMock()
        mock_api.series_list.return_value = []
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False

        mock_app = MagicMock()
        mock_app.generate_series_slug.return_value = "x"
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.get("/api/series/search?q=batman&publisher_id=abc")

        assert resp.status_code == 200
        mock_api.series_list.assert_called_once_with({"name": "batman"})


@pytest.fixture
def data_library_roots(tmp_path):
    """``/data`` and ``tmp_path`` as the library roots.

    A mapped folder must lie inside a library (routes.series
    ``_mapped_folder_refusal``); these tests use ``/data/...`` paths and
    ``tmp_path`` without configuring a library table.
    """
    with patch("helpers.library.get_library_roots",
               return_value=["/data", str(tmp_path)]):
        yield


@pytest.mark.usefixtures("data_library_roots")
class TestMapSeries:

    @patch("core.database.save_publisher")
    @patch("core.database.save_series_mapping", return_value=True)
    def test_map_success(self, mock_save, mock_pub, client):
        resp = client.post("/api/series/100/map", json={
            "mapped_path": "/data/DC/Batman",
            "series": {
                "id": 100, "name": "Batman",
                "publisher": {"id": 10, "name": "DC Comics"},
            },
        })
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_no_data(self, client):
        resp = client.post("/api/series/100/map",
                           content_type="application/json",
                           data="{}")
        assert resp.status_code == 400

    def test_missing_fields(self, client):
        resp = client.post("/api/series/100/map", json={"mapped_path": "/x"})
        assert resp.status_code == 400

    @patch("routes.series.metron")
    @patch("core.database.save_publisher")
    @patch("core.database.save_series_mapping", return_value=True)
    def test_map_creates_cvinfo_and_series_json(
        self, mock_save, mock_pub, mock_metron, client, tmp_path
    ):
        # Real metron.create_cvinfo_file so the file is actually written
        import models.metron as metron_mod
        mock_metron.create_cvinfo_file.side_effect = metron_mod.create_cvinfo_file
        mock_metron.get_flask_api.return_value = None

        resp = client.post("/api/series/100/map", json={
            "mapped_path": str(tmp_path),
            "series": {
                "id": 100, "name": "Batman", "cv_id": 167796,
                "year_began": 2016,
                "publisher": {"id": 10, "name": "DC Comics"},
            },
        })
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        cvinfo = tmp_path / "cvinfo"
        assert cvinfo.is_file()
        contents = cvinfo.read_text(encoding="utf-8")
        assert "4050-167796" in contents
        assert "series_id: 100" in contents
        assert "publisher_name: DC Comics" in contents
        assert "start_year: 2016" in contents

        assert (tmp_path / "series.json").is_file()


class TestGetSeriesMapping:

    @patch("core.database.get_series_mapping", return_value="/data/DC/Batman")
    def test_get_mapping(self, mock_get, client):
        resp = client.get("/api/series/100/mapping")
        assert resp.status_code == 200
        assert resp.get_json()["mapped_path"] == "/data/DC/Batman"

    @patch("core.database.get_series_mapping", return_value=None)
    def test_no_mapping(self, mock_get, client):
        resp = client.get("/api/series/100/mapping")
        assert resp.get_json()["mapped_path"] is None


@pytest.mark.usefixtures("data_library_roots")
class TestSubscribeSeries:
    """The subscribe route must sanitize the user-supplied path before
    os.makedirs so filesystem-hostile characters never reach disk."""

    @patch("models.series_json.write_series_json")
    @patch("models.getcomics.prepopulate_series_index")
    @patch("core.database.save_series_mapping", return_value=True)
    @patch("routes.series.metron")
    @patch("routes.series.get_series_by_id",
            return_value={"id": 100, "name": "Batman"})
    @patch("routes.series.os.makedirs")
    def test_subscribe_sanitizes_path(
        self, mock_makedirs, mock_get, mock_metron, mock_save,
        mock_prepop, mock_write, client,
    ):
        mock_metron.create_cvinfo_file.return_value = True
        mock_metron.get_flask_api.return_value = None

        resp = client.post("/api/series/100/subscribe", json={
            "path": '/data/DC Comics/Batman: Batman & Robin? <v2>/v2016',
        })
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True

        # Hostile chars removed by default (#421), separators preserved; ':'
        # becomes ' -' until a map is saved (DEFAULT_CHAR_MAP), exactly as a
        # file name does. '&' is not hostile and survives.
        expected = "/data/DC Comics/Batman - Batman & Robin v2/v2016"
        assert data["path"] == expected
        made = mock_makedirs.call_args[0][0]
        assert made == expected
        for ch in '\\*?"<>|$;:':
            assert ch not in made

    @patch("core.filename_chars.load_char_map",
           return_value={":": " -", "&": " and "})
    @patch("models.series_json.write_series_json")
    @patch("models.getcomics.prepopulate_series_index")
    @patch("core.database.save_series_mapping", return_value=True)
    @patch("routes.series.metron")
    @patch("routes.series.get_series_by_id",
            return_value={"id": 100, "name": "Batman"})
    @patch("routes.series.os.makedirs")
    def test_subscribe_path_follows_character_map(
        self, mock_makedirs, mock_get, mock_metron, mock_save,
        mock_prepop, mock_write, mock_map, client,
    ):
        """Folders use the same per-character map as filenames (#588)."""
        mock_metron.create_cvinfo_file.return_value = True
        mock_metron.get_flask_api.return_value = None

        resp = client.post("/api/series/100/subscribe", json={
            "path": '/data/DC Comics/Batman: Year One & Two?/v1987',
        })
        assert resp.status_code == 200
        assert resp.get_json()["path"] == "/data/DC Comics/Batman - Year One and Two/v1987"

    @patch("routes.series.os.makedirs")
    def test_subscribe_rejects_empty_after_sanitize(self, mock_makedirs, client):
        # A path made up entirely of illegal chars collapses to empty -> 400.
        resp = client.post("/api/series/100/subscribe", json={"path": '/<>|?*/'})
        assert resp.status_code == 400
        mock_makedirs.assert_not_called()


@pytest.fixture
def existing_series_folder(tmp_path):
    """A library folder whose cvinfo names ComicVine volume 91273 and Metron
    series 100, visible through the cvinfo folder maps."""
    folder = tmp_path / "X" / "X Volume 01 (2016)"
    folder.mkdir(parents=True)
    (folder / "cvinfo").write_text(
        "https://comicvine.gamespot.com/x/4050-91273/\nseries_id: 100\n")
    with patch("models.cbl.cv_volume_folders",
               return_value={91273: [str(folder)]}), \
         patch("models.cbl.metron_series_folders",
               return_value={100: [str(folder)]}):
        yield str(folder)


@pytest.mark.usefixtures("data_library_roots")
class TestSubscribeExistingHome:
    """#796: subscribing must not make a second folder for a series, or a
    ComicVine volume, that already has one."""

    SERIES = {"id": 100, "name": "X", "cv_id": 91273, "mapped_path": None}

    def _post(self, client, **body):
        body.setdefault("path", "/data/X (2016)")
        return client.post("/api/series/100/subscribe", json=body)

    @patch("core.database.save_series_mapping")
    @patch("routes.series.os.makedirs")
    def test_folder_with_matching_cvinfo_is_a_409(
        self, mock_makedirs, mock_save, client, existing_series_folder,
    ):
        with patch("routes.series.get_series_by_id", return_value=dict(self.SERIES)):
            resp = self._post(client)

        assert resp.status_code == 409
        data = resp.get_json()
        assert data["success"] is False and data["conflict"] is True
        assert data["reason"] == "cvinfo"
        assert data["existing_path"] == existing_series_folder
        assert data["can_reuse"] is True
        assert existing_series_folder in data["error"]
        mock_makedirs.assert_not_called()
        mock_save.assert_not_called()

    @patch("core.database.save_series_mapping")
    @patch("routes.series.os.makedirs")
    def test_metron_id_in_cvinfo_is_enough(
        self, mock_makedirs, mock_save, client, existing_series_folder,
    ):
        """A series Metron has no ComicVine id for is still found by the
        cvinfo's ``series_id:`` line."""
        series = dict(self.SERIES, cv_id=None)
        with patch("routes.series.get_series_by_id", return_value=series):
            resp = self._post(client)

        assert resp.status_code == 409
        assert resp.get_json()["existing_path"] == existing_series_folder
        mock_makedirs.assert_not_called()

    @patch("core.database.save_series_mapping")
    @patch("routes.series.os.makedirs")
    def test_series_already_mapped_elsewhere_is_a_409(
        self, mock_makedirs, mock_save, client,
    ):
        series = dict(self.SERIES, mapped_path="/data/X/X Volume 01 (2016)")
        with patch("routes.series.get_series_by_id", return_value=series):
            resp = self._post(client)

        assert resp.status_code == 409
        data = resp.get_json()
        assert data["reason"] == "mapped"
        assert data["existing_path"] == "/data/X/X Volume 01 (2016)"
        assert data["can_reuse"] is False
        mock_makedirs.assert_not_called()
        mock_save.assert_not_called()

    @patch("core.database.save_series_mapping")
    @patch("routes.series.os.makedirs")
    def test_same_comicvine_volume_mapped_by_another_row_is_a_409(
        self, mock_makedirs, mock_save, client,
    ):
        other = [{"id": 555, "name": "X (other id)",
                  "mapped_path": "/data/X/X Volume 01 (2016)"}]
        with patch("routes.series.get_series_by_id", return_value=dict(self.SERIES)), \
             patch("core.database.find_mapped_series_by_cv_id",
                   return_value=other) as find:
            resp = self._post(client)

        find.assert_called_once_with(91273, exclude_id=100)
        assert resp.status_code == 409
        data = resp.get_json()
        assert data["reason"] == "cv_mapped"
        assert "X (other id)" in data["error"]
        # Two rows filing into one folder is not offered.
        assert data["can_reuse"] is False
        mock_makedirs.assert_not_called()
        mock_save.assert_not_called()

    @patch("models.series_json.write_series_json")
    @patch("models.getcomics.prepopulate_series_index")
    @patch("core.database.save_series_mapping", return_value=True)
    @patch("routes.series.metron")
    def test_use_existing_folder_maps_it_as_named(
        self, mock_metron, mock_save, mock_prepop, mock_write,
        client, existing_series_folder,
    ):
        """The answer to the 409: the existing folder comes back verbatim and
        is mapped, not sanitized into a new name and not refused again."""
        mock_metron.create_cvinfo_file.return_value = True
        mock_metron.get_flask_api.return_value = None
        with patch("routes.series.get_series_by_id", return_value=dict(self.SERIES)):
            resp = self._post(client, path=existing_series_folder)

        assert resp.status_code == 200
        assert resp.get_json()["path"] == existing_series_folder
        assert mock_save.call_args[0][1] == existing_series_folder

    @patch("models.series_json.write_series_json")
    @patch("models.getcomics.prepopulate_series_index")
    @patch("core.database.save_series_mapping", return_value=True)
    @patch("routes.series.metron")
    @patch("routes.series.os.makedirs")
    def test_force_creates_the_second_folder(
        self, mock_makedirs, mock_metron, mock_save, mock_prepop, mock_write,
        client, existing_series_folder,
    ):
        mock_metron.create_cvinfo_file.return_value = True
        mock_metron.get_flask_api.return_value = None
        with patch("routes.series.get_series_by_id", return_value=dict(self.SERIES)):
            resp = self._post(client, force=True)

        assert resp.status_code == 200
        assert mock_makedirs.call_args[0][0] == "/data/X (2016)"

    @patch("core.database.save_series_mapping")
    @patch("routes.series.os.makedirs")
    def test_folder_is_not_named_to_a_user_without_a_grant_on_it(
        self, mock_makedirs, mock_save, client, existing_series_folder,
    ):
        with patch("routes.series.get_series_by_id", return_value=dict(self.SERIES)), \
             patch("core.path_access.grant_refusal",
                   side_effect=lambda *p, **k: None if p == ("/data/X (2016)",)
                   else ("Access denied", 403)):
            resp = self._post(client)

        assert resp.status_code == 409
        data = resp.get_json()
        assert data["existing_path"] is None
        assert data["can_reuse"] is False
        assert existing_series_folder not in data["error"]


class TestDeleteSeriesMapping:

    @patch("core.database.remove_series_mapping", return_value=True)
    def test_delete_success(self, mock_rm, client):
        resp = client.delete("/api/series/100/mapping")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    @patch("core.database.remove_series_mapping", return_value=False)
    def test_delete_failure(self, mock_rm, client):
        resp = client.delete("/api/series/100/mapping")
        assert resp.status_code == 500


class TestDeleteIssueFile:
    """POST /api/series/<id>/issue/<num>/delete-file — trash it, want it again."""

    @pytest.fixture
    def series_dir(self, tmp_path):
        d = tmp_path / "data" / "Batman"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_missing_path(self, client):
        resp = client.post("/api/series/100/issue/1/delete-file", json={})
        assert resp.status_code == 400

    @patch("core.database.get_series_mapping", return_value=None)
    def test_series_not_mapped(self, mock_map, client):
        resp = client.post("/api/series/100/issue/1/delete-file",
                             json={"path": "Batman 001.cbz"})
        assert resp.status_code == 404

    @patch("helpers.trash.move_to_trash")
    def test_rejects_path_outside_mapped_folder(self, mock_trash, client,
                                                series_dir, tmp_path):
        outside = tmp_path / "data" / "secret.cbz"
        outside.write_bytes(b"x")

        with patch("core.database.get_series_mapping", return_value=str(series_dir)):
            resp = client.post("/api/series/100/issue/1/delete-file",
                                 json={"path": str(outside)})

        assert resp.status_code == 403
        mock_trash.assert_not_called()
        assert outside.exists()

    def test_missing_file(self, client, series_dir):
        with patch("core.database.get_series_mapping", return_value=str(series_dir)):
            resp = client.post("/api/series/100/issue/1/delete-file",
                                 json={"path": "Batman 001.cbz"})
        assert resp.status_code == 404

    def test_rejects_directory(self, client, series_dir):
        (series_dir / "extras").mkdir()
        with patch("core.database.get_series_mapping", return_value=str(series_dir)):
            resp = client.post("/api/series/100/issue/1/delete-file",
                                 json={"path": "extras"})
        assert resp.status_code == 400

    @patch("helpers.collection.rebuild_wanted_for_series", return_value=3)
    @patch("core.database.clear_manual_status", return_value=True)
    def test_delete_marks_issue_wanted(self, mock_clear, mock_rebuild,
                                       client, series_dir):
        target = series_dir / "Batman 001 (2020).cbz"
        target.write_bytes(b"cbz")

        def _fake_trash(path):
            os.remove(path)
            return {"trashed": True, "path": path}

        with patch("core.database.get_series_mapping", return_value=str(series_dir)), \
                patch("helpers.trash.move_to_trash", side_effect=_fake_trash):
            resp = client.post("/api/series/100/issue/1/delete-file",
                                 json={"path": str(target).replace("\\", "/")})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["trashed"] is True
        assert data["wanted_count"] == 3
        assert not target.exists()

        # A stale "owned" mark would keep the issue off the wanted list.
        mock_clear.assert_called_once_with(100, "1")
        mock_rebuild.assert_called_once_with(100)


class TestManualStatus:

    @patch("core.database.get_manual_status_for_series", return_value={"1": {"status": "owned"}})
    def test_get_manual_status(self, mock_get, client):
        resp = client.get("/api/series/100/manual-status")
        data = resp.get_json()
        assert data["success"] is True
        assert "1" in data["manual_status"]

    @patch("core.database.set_manual_status", return_value=True)
    def test_set_status(self, mock_set, client):
        resp = client.post("/api/series/100/issue/1/manual-status",
                           json={"status": "owned", "notes": "hardcover"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_invalid_status(self, client):
        resp = client.post("/api/series/100/issue/1/manual-status",
                           json={"status": "invalid"})
        assert resp.status_code == 400

    @patch("core.database.clear_manual_status", return_value=True)
    def test_delete_status(self, mock_clear, client):
        resp = client.delete("/api/series/100/issue/1/manual-status")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True


class TestBulkManualStatus:

    @patch("core.database.bulk_set_manual_status", return_value=3)
    def test_bulk_set(self, mock_bulk, client):
        resp = client.post("/api/series/100/bulk-manual-status", json={
            "issue_numbers": ["1", "2", "3"],
            "status": "owned",
        })
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 3

    def test_empty_issues(self, client):
        resp = client.post("/api/series/100/bulk-manual-status", json={
            "issue_numbers": [],
            "status": "owned",
        })
        assert resp.status_code == 400

    @patch("core.database.bulk_clear_manual_status", return_value=2)
    def test_bulk_delete(self, mock_clear, client):
        resp = client.delete("/api/series/100/bulk-manual-status", json={
            "issue_numbers": ["1", "2"],
        })
        assert resp.status_code == 200
        assert resp.get_json()["count"] == 2


class TestWantedApi:

    @patch("routes.series.get_wanted_issues", return_value=[
        {"issue_id": 1, "series_name": "Batman"},
    ])
    def test_get_wanted(self, mock_wanted, client):
        resp = client.get("/api/wanted")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["count"] == 1


class TestScanDownloads:
    """/api/scan-downloads drives the single-flight wanted pass.

    Two callers share that pass -- this button and api.py's per-download daemon
    thread -- and before it was serialised, ~9 concurrent runs raced each other
    into an ENOENT storm. A click landing on top of one must say so rather than
    return "scan complete" for work it never did; the run in flight picks the
    request up (core.app_state.single_flight_target_sweep coalesces).
    """

    @patch("routes.series.app_state")
    def test_scan_runs_when_nothing_is_in_flight(self, mock_state, client):
        mock_state.target_sweep_running.return_value = False
        mock_app = MagicMock()
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.post("/api/scan-downloads")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        mock_app.process_incoming_wanted_issues.assert_called_once()

    @patch("routes.series.app_state")
    def test_a_scan_already_running_answers_409(self, mock_state, client):
        mock_state.target_sweep_running.return_value = True
        mock_app = MagicMock()
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.post("/api/scan-downloads")
        assert resp.status_code == 409
        assert resp.get_json()["success"] is False
        mock_app.process_incoming_wanted_issues.assert_not_called()

    @patch("routes.series.app_state")
    def test_a_failing_scan_is_a_500(self, mock_state, client):
        mock_state.target_sweep_running.return_value = False
        mock_app = MagicMock()
        mock_app.process_incoming_wanted_issues.side_effect = RuntimeError("boom")
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.post("/api/scan-downloads")
        assert resp.status_code == 500


class TestRefreshWanted:

    @patch("routes.series.app_state")
    def test_refresh_started(self, mock_state, client):
        mock_state.wanted_refresh_in_progress = False
        mock_app = MagicMock()
        with patch.dict("sys.modules", {"app": mock_app}):
            resp = client.post("/api/refresh-wanted")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    @patch("routes.series.app_state")
    def test_already_refreshing(self, mock_state, client):
        mock_state.wanted_refresh_in_progress = True
        resp = client.post("/api/refresh-wanted")
        assert resp.status_code == 200
        assert "already" in resp.get_json()["message"].lower()


class TestWantedStatus:

    @patch("routes.series.app_state")
    @patch("core.database.get_wanted_cache_age", return_value="5 minutes")
    @patch("core.database.get_cached_wanted_issues", return_value=[{"id": 1}])
    def test_wanted_status(self, mock_cached, mock_age, mock_state, client):
        mock_state.wanted_refresh_in_progress = False
        resp = client.get("/api/wanted-status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["count"] == 1
        assert data["refreshing"] is False


class TestLibrariesApi:

    @patch("core.database.get_libraries", return_value=[
        {"id": 1, "name": "Comics", "path": "/data/comics", "enabled": True},
    ])
    def test_get_libraries(self, mock_libs, client):
        resp = client.get("/api/libraries")
        data = resp.get_json()
        assert data["success"] is True
        assert len(data["libraries"]) == 1

    @patch("core.database.add_library", return_value=1)
    def test_add_library(self, mock_add, client, tmp_path):
        lib_path = str(tmp_path / "comics")
        import os
        os.makedirs(lib_path)

        mock_app = MagicMock()
        with patch.dict("sys.modules", {"app": mock_app}), \
             patch("core.database.sync_file_index_incremental"), \
             patch("core.database.invalidate_browse_cache"):
            resp = client.post("/api/libraries", json={
                "name": "Comics", "path": lib_path,
            })
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    @patch("core.database.add_library", return_value=1)
    def test_add_library_returns_a_followable_operation(self, mock_add, client, tmp_path):
        """The Guided Setup polls /api/operation/<op_id> for the index rebuild."""
        import os
        import core.app_state as app_state

        lib_path = str(tmp_path / "comics")
        os.makedirs(lib_path)
        mock_app = MagicMock()
        mock_app.scan_filesystem_for_sync.return_value = [{"path": "x"}]
        with patch.dict("sys.modules", {"app": mock_app}), \
             patch("core.database.sync_file_index_incremental") as sync, \
             patch("core.database.invalidate_browse_cache"):
            resp = client.post("/api/libraries", json={"name": "Comics", "path": lib_path})
            op_id = resp.get_json()["op_id"]
            for _ in range(200):
                op = app_state.get_operation(op_id)
                if op and op["status"] != "running":
                    break
                time.sleep(0.01)

        assert op["op_type"] == "index"
        assert op["status"] == "completed"
        sync.assert_called_once_with([{"path": "x"}], walked_roots=[])

    @patch("core.database.add_library", return_value=1)
    def test_failed_index_rebuild_marks_the_operation(self, mock_add, client, tmp_path):
        import os
        import core.app_state as app_state

        lib_path = str(tmp_path / "comics")
        os.makedirs(lib_path)
        mock_app = MagicMock()
        mock_app.scan_filesystem_for_sync.side_effect = OSError("mount gone")
        with patch.dict("sys.modules", {"app": mock_app}), \
             patch("core.database.invalidate_browse_cache"):
            op_id = client.post("/api/libraries", json={
                "name": "Comics", "path": lib_path}).get_json()["op_id"]
            for _ in range(200):
                op = app_state.get_operation(op_id)
                if op and op["status"] != "running":
                    break
                time.sleep(0.01)

        assert op["status"] == "error"

    def test_add_library_missing_name(self, client):
        with patch.dict("sys.modules", {"app": MagicMock()}):
            resp = client.post("/api/libraries", json={"path": "/tmp"})
        assert resp.status_code == 400

    @patch("core.database.get_library_by_id", return_value={"id": 1, "name": "Old"})
    @patch("core.database.update_library", return_value=True)
    def test_update_library(self, mock_update, mock_get, client):
        resp = client.put("/api/libraries/1", json={"name": "New Name"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    @patch("core.database.get_library_by_id", return_value=None)
    def test_update_nonexistent(self, mock_get, client):
        resp = client.put("/api/libraries/999", json={"name": "X"})
        assert resp.status_code == 404

    @patch("core.database.get_library_by_id", return_value={"id": 1, "name": "Comics"})
    @patch("core.database.delete_library", return_value=True)
    def test_delete_library(self, mock_del, mock_get, client):
        resp = client.delete("/api/libraries/1")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True


class TestPublishersApi:

    @patch("core.database.get_all_publishers", return_value=[
        {"id": 10, "name": "DC Comics"},
    ])
    def test_get_publishers(self, mock_get, client):
        resp = client.get("/api/publishers")
        data = resp.get_json()
        assert data["success"] is True
        assert len(data["publishers"]) == 1

    @patch("core.database.get_db_connection")
    @patch("core.database.save_publisher", return_value=True)
    def test_add_publisher(self, mock_save, mock_conn, client):
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = [None]
        mock_db = MagicMock()
        mock_db.cursor.return_value = mock_cursor
        mock_conn.return_value = mock_db

        resp = client.post("/api/publishers", json={"name": "Test Pub"})
        assert resp.status_code == 200

    def test_add_publisher_no_name(self, client):
        resp = client.post("/api/publishers", json={})
        assert resp.status_code == 400

    @patch("core.database.delete_publisher", return_value=True)
    def test_delete_publisher(self, mock_del, client):
        resp = client.delete("/api/publishers/10")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    @patch("core.database.delete_publisher", return_value=True)
    def test_delete_negative_publisher(self, mock_del, client):
        resp = client.delete("/api/publishers/-1")
        assert resp.status_code == 200

    @patch("routes.series.metron")
    @patch("core.database.save_publisher", return_value=True)
    def test_sync_publishers_from_metron(self, mock_save, mock_metron, client, app):
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        pub1 = MagicMock()
        pub1.id = 1
        pub1.name = "DC Comics"
        pub2 = MagicMock()
        pub2.id = 2
        pub2.name = "Marvel"

        mock_api = MagicMock()
        mock_api.publishers_list.return_value = [pub1, pub2]
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False

        resp = client.post("/api/publishers/sync")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["count"] == 2
        assert mock_save.call_count == 2

    @patch("routes.series.metron")
    @patch("core.database.save_publisher", return_value=True)
    def test_sync_publishers_while_metron_is_paused_saves_nothing(
        self, mock_save, mock_metron, client
    ):
        _real_client(mock_metron, MagicMock())
        _pause_metron()
        mock_metron.paused_reason.return_value = "Metron rejected the saved credentials"

        resp = client.post("/api/publishers/sync")

        assert resp.status_code == 503
        assert resp.get_json()["error"] == "Metron rejected the saved credentials"
        mock_save.assert_not_called()

    @patch("routes.series.metron")
    def test_sync_publishers_no_metron(self, mock_metron, client):
        mock_metron.get_flask_api.return_value = None
        resp = client.post("/api/publishers/sync")
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False


class TestSeriesSubscription:

    @patch("core.database.set_series_subscription", return_value=True)
    def test_toggle_subscription_enable(self, mock_set, client):
        resp = client.post("/api/series/100/subscription",
                           json={"enabled": True})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        mock_set.assert_called_once_with(100, True)

    @patch("core.database.set_series_subscription", return_value=True)
    def test_toggle_subscription_disable(self, mock_set, client):
        resp = client.post("/api/series/100/subscription",
                           json={"enabled": False})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        mock_set.assert_called_once_with(100, False)


class TestSeriesMonitored:

    @patch("core.database.set_series_monitored", return_value=True)
    def test_toggle_monitored_enable(self, mock_set, client):
        resp = client.post("/api/series/100/monitored", json={"enabled": True})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        mock_set.assert_called_once_with(100, True)

    @patch("core.database.set_series_monitored", return_value=True)
    def test_toggle_monitored_disable(self, mock_set, client):
        resp = client.post("/api/series/100/monitored", json={"enabled": False})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        mock_set.assert_called_once_with(100, False)


class TestSeriesBulkMonitored:

    @patch("core.database.set_series_monitored_bulk", return_value=3)
    def test_bulk_enable(self, mock_set, client):
        resp = client.post(
            "/api/series/bulk-monitored",
            json={"series_ids": [1, 2, 3], "enabled": True},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["updated"] == 3
        mock_set.assert_called_once_with([1, 2, 3], True)

    @patch("core.database.set_series_monitored_bulk", return_value=2)
    def test_bulk_disable_coerces_ids(self, mock_set, client):
        resp = client.post(
            "/api/series/bulk-monitored",
            json={"series_ids": ["4", "5", "bad"], "enabled": False},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        # Non-int ids are dropped, the rest coerced to ints.
        mock_set.assert_called_once_with([4, 5], False)

    @patch("core.database.set_series_monitored_bulk", return_value=0)
    def test_bulk_empty(self, mock_set, client):
        resp = client.post(
            "/api/series/bulk-monitored", json={"series_ids": [], "enabled": True}
        )
        assert resp.status_code == 200
        assert resp.get_json()["updated"] == 0
        mock_set.assert_called_once_with([], True)


class TestSeriesPageSearchYear:
    """Same on the series page: the row and its search button carry the
    issue's publication year so both GetComics and Usenet can narrow."""

    def test_row_and_button_carry_issue_year(self, app, client_with_data):
        app.jinja_env.globals["generate_series_slug"] = (
            lambda name, sid, volume=None: f"{sid}-slug"
        )
        resp = client_with_data.get("/series/batman-v2020-100")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        # Seeded issues have store_date 2020-mm-10.
        assert 'data-issue-year="2020"' in html
        assert "searchGetComics(this.dataset.series, this.dataset.issue, this.dataset.year)" in html


class _MetronSeries:
    """Stand-in for the mokkari Series model the route gets back from Metron."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def model_dump(self, mode=None):
        return dict(self.__dict__)


class TestSeriesPageForceRefresh:
    """The page's Refresh button (?refresh=1) has to show what Metron holds now.

    Skipping CLU's own cache isn't enough: mokkari answers api.series() from its
    own SQLite response cache, which never expires on read, so without a purge
    the refetch replays the old body and an edited Summary never appears.
    """

    @staticmethod
    def _register_slug_global(app):
        app.jinja_env.globals["generate_series_slug"] = (
            lambda name, sid, volume=None: f"{sid}-slug"
        )

    @patch("routes.series.metron")
    def test_purges_response_cache_before_refetching(
        self, mock_metron, app, client_with_data
    ):
        self._register_slug_global(app)
        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        calls = []
        mock_api = MagicMock()

        def _series(series_id):
            calls.append("fetch")
            return _MetronSeries(
                id=series_id,
                name="Batman",
                desc="Summary edited on Metron",
                volume=2020,
                status="Ongoing",
                issue_count=3,
                year_began=2020,
                year_end=None,
            )

        mock_api.series.side_effect = _series
        api = _real_client(mock_metron, mock_api)
        mock_metron.is_connection_error.return_value = False
        mock_metron.get_all_issues_for_series.return_value = []
        mock_metron.purge_series_cache.side_effect = lambda *a, **k: calls.append("purge")

        resp = client_with_data.get("/series/batman-v2020-100?refresh=1")

        assert resp.status_code == 200
        mock_metron.purge_series_cache.assert_called_once_with(100, api=api)
        # Purging after the fetch would be useless.
        assert calls == ["purge", "fetch"]
        assert "Summary edited on Metron" in resp.get_data(as_text=True)

    @patch("routes.series.metron")
    def test_normal_load_keeps_the_cache(self, mock_metron, app, client_with_data):
        """Without ?refresh=1 the page serves the DB copy and touches neither
        Metron nor its cache."""
        self._register_slug_global(app)

        resp = client_with_data.get("/series/batman-v2020-100")

        assert resp.status_code == 200
        mock_metron.purge_series_cache.assert_not_called()


class TestSyncSeriesDescription:

    @patch("routes.series.metron")
    def test_sync_purges_cache_and_updates_changed_desc(
        self, mock_metron, client_with_data
    ):
        from core.database import get_series_by_id

        mock_api = MagicMock()
        mock_api.series.return_value = {"id": 100, "desc": "Rewritten summary"}
        api = _real_client(mock_metron, mock_api)
        mock_metron.get_all_issues_for_series.return_value = []

        resp = client_with_data.post("/api/sync/series/100")

        assert resp.status_code == 200
        mock_metron.purge_series_cache.assert_called_once_with(100, api=api)
        # The seeded row already had a description; a changed one must still land.
        assert get_series_by_id(100)["desc"] == "Rewritten summary"


class TestWantedPage:
    """The /wanted page seeds each search with the issue's own year — without
    it "Iron Man 8" matches every volume that ever had an #8."""

    @staticmethod
    def _register_slug_global(app):
        app.jinja_env.globals["generate_series_slug"] = (
            lambda name, sid, volume=None: f"{sid}-slug"
        )

    def _seed_wanted(self, store_date="2026-01-14", cover_date="2026-03-01"):
        from core.database import save_wanted_issues_for_series
        save_wanted_issues_for_series(100, "Iron Man", 2020, [{
            "id": 5001, "number": "8", "name": "Chapter Eight",
            "store_date": store_date, "cover_date": cover_date, "image": None,
        }])

    def test_search_button_carries_issue_year(self, app, client_with_data):
        self._register_slug_global(app)
        self._seed_wanted()

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert 'data-year="2026"' in html
        assert "searchGetComics(this.dataset.series, this.dataset.issue, this.dataset.year)" in html

    def test_toolbar_count_and_rows(self, app, client_with_data):
        self._register_slug_global(app)
        self._seed_wanted()
        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert 'id="wantedToolbar" aria-label="Filter wanted issues"' in html
        assert 'placeholder="Search series and reading lists…"' in html
        assert 'id="wantedCount" aria-live="polite">1 wanted issue</span>' in html
        # One table for every wanted issue; status and source are filters.
        assert html.count('class="wanted-row"') == 1
        for control in ("wantedStatus", "wantedSource", "wantedPublisher",
                        "wantedFrom", "wantedTo", "wantedPerPage", "wantedPagination"):
            assert f'id="{control}"' in html
        assert "missingCollapse" not in html and "upcomingCollapse" not in html
        assert "CLU.createServerPager(" in html

    def test_falls_back_to_cover_date(self, app, client_with_data):
        self._register_slug_global(app)
        self._seed_wanted(store_date=None, cover_date="2019-05-01")

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert 'data-year="2019"' in html

    def test_no_dates_sends_no_year(self, app, client_with_data):
        self._register_slug_global(app)
        self._seed_wanted(store_date=None, cover_date=None)

        html = client_with_data.get("/wanted").get_data(as_text=True)
        # Better to search without a year than to guess the wrong one.
        assert 'data-year=""' in html


# What only a reading-list row carries. "from reading lists" alone is also the
# stat-card label, which renders whether or not there are any rows.
SECTION = "bi-journal-bookmark"


class TestWantedPageReadingLists:
    """Unmatched entries of opted-in reading lists show as wanted issues.

    Nothing is stored for these: the section is derived from
    reading_list_entries, which is why mapping an issue by hand takes it off
    the page with no hook anywhere.
    """

    @staticmethod
    def _register_slug_global(app):
        app.jinja_env.globals["generate_series_slug"] = (
            lambda name, sid, volume=None: f"{sid}-slug"
        )

    def _tracked_list(self, name="Crisis", series="Swamp Thing",
                      issue_number="21", year=1984):
        from tests.factories.db_factories import (
            create_reading_list, create_reading_list_entry,
        )
        from core.database import set_reading_list_track_wanted

        list_id = create_reading_list(name=name)
        entry_id = create_reading_list_entry(
            list_id, series=series, issue_number=issue_number, year=year,
        )
        set_reading_list_track_wanted(list_id, True)
        return list_id, entry_id

    def test_untracked_list_does_not_render(self, app, client_with_data):
        from tests.factories.db_factories import (
            create_reading_list, create_reading_list_entry,
        )
        self._register_slug_global(app)
        list_id = create_reading_list(name="Untracked")
        create_reading_list_entry(list_id, series="Swamp Thing", issue_number="21")

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert SECTION not in html

    def test_tracked_list_renders_its_unmatched_entries(self, app, client_with_data):
        self._register_slug_global(app)
        self._tracked_list()

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert SECTION in html
        assert "Swamp Thing" in html
        assert "Crisis" in html

    def test_the_row_links_back_to_its_reading_list(self, app, client_with_data):
        self._register_slug_global(app)
        list_id, _ = self._tracked_list()

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert f"/reading-lists/{list_id}" in html

    def test_search_button_carries_the_issue_year(self, app, client_with_data):
        self._register_slug_global(app)
        self._tracked_list(year=1984)

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert 'data-year="1984"' in html

    def test_mapping_the_entry_removes_the_section(self, app, client_with_data):
        from core.database import update_reading_list_entry_match

        self._register_slug_global(app)
        _, entry_id = self._tracked_list()
        assert SECTION in client_with_data.get("/wanted").get_data(as_text=True)

        update_reading_list_entry_match(entry_id, "/data/DC/Swamp Thing 021.cbz")
        assert SECTION not in client_with_data.get("/wanted").get_data(as_text=True)

    def test_an_issue_the_mapped_cache_already_lists_is_not_shown_twice(
        self, app, client_with_data
    ):
        """The mapped-series row has a series page and a Metron link; the
        reading-list copy has neither, so it is the one suppressed."""
        from core.database import save_wanted_issues_for_series

        self._register_slug_global(app)
        save_wanted_issues_for_series(100, "Iron Man", 2020, [{
            "id": 5001, "number": "8", "name": "Chapter Eight",
            "store_date": "2026-01-14", "cover_date": "2026-03-01", "image": None,
        }])
        self._tracked_list(series="Iron Man", issue_number="008", year=2026)

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert SECTION not in html

    def test_a_future_issue_still_shows_on_the_page(self, app, client_with_data):
        """Only the sweep gates on release; the page shows the whole gap."""
        self._register_slug_global(app)
        self._tracked_list(year=2099)

        html = client_with_data.get("/wanted").get_data(as_text=True)
        assert SECTION in html


class TestWantedPaging:
    """/wanted renders one page, filtered and sorted on the server, and
    /api/wanted/rows serves every later one from the same row partial."""

    @staticmethod
    def _seed():
        from core.database import save_wanted_issues_for_series
        from tests.factories.db_factories import (
            create_reading_list, create_reading_list_entry,
        )
        from core.database import set_reading_list_track_wanted

        # Series 100 and 101 are the fixture's; 100 has a publisher.
        save_wanted_issues_for_series(100, "Batman", 2020, [
            {"id": 7000 + n, "number": str(n), "name": f"Part {n}",
             "store_date": f"2020-01-{n:02d}", "cover_date": None, "image": None}
            for n in range(1, 31)
        ] + [{"id": 7999, "number": "99", "name": "Not Out Yet",
              "store_date": "2999-06-01", "cover_date": None, "image": None}])
        list_id = create_reading_list(name="Crisis")
        create_reading_list_entry(list_id, series="Swamp Thing", issue_number="21", year=1984)
        set_reading_list_track_wanted(list_id, True)
        return list_id

    @staticmethod
    def _rows(client, query=""):
        resp = client.get("/api/wanted/rows" + query)
        assert resp.status_code == 200
        return resp.get_json()

    def test_first_page_only(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        html = client_with_data.get("/wanted?per_page=24").get_data(as_text=True)
        assert html.count('class="wanted-row"') == 24
        assert "Showing 1–24 of 32 wanted issues" in html
        assert 'data-total-pages="2"' in html

    def test_later_pages_come_from_the_rows_endpoint(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        data = self._rows(client_with_data, "?per_page=24&page=2")
        assert data["success"] and data["total"] == 32
        assert data["page"] == 2 and data["total_pages"] == 2
        assert data["html"].count('class="wanted-row"') == 8

    def test_status_is_a_filter(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        upcoming = self._rows(client_with_data, "?status=upcoming")
        assert upcoming["total"] == 1 and "Not Out Yet" in upcoming["html"]
        assert self._rows(client_with_data, "?status=missing")["total"] == 31
        # A status the page does not offer is "All", not an empty list.
        assert self._rows(client_with_data, "?status=bogus")["total"] == 32

    def test_source_filter(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        list_id = self._seed()
        data = self._rows(client_with_data, "?source=reading_list")
        assert data["total"] == 1
        assert "Swamp Thing" in data["html"] and f"/reading-lists/{list_id}" in data["html"]
        assert self._rows(client_with_data, "?source=series")["total"] == 31

    def test_search_matches_series_title_and_reading_list(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        assert self._rows(client_with_data, "?q=swamp")["total"] == 1
        assert self._rows(client_with_data, "?q=crisis")["total"] == 1
        assert self._rows(client_with_data, "?q=batman+part+30")["total"] == 1
        none = self._rows(client_with_data, "?q=zzzz")
        assert none["total"] == 0 and 'id="wantedClear"' in none["html"]

    def test_date_range(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        data = self._rows(client_with_data, "?from=2020-01-10&to=2020-01-12")
        assert data["total"] == 3
        # A reading-list entry has only a year, so it is matched by year.
        assert self._rows(client_with_data, "?from=1984-06-01&to=1984-12-31")["total"] == 1
        # Not a date: ignored rather than matching nothing.
        assert self._rows(client_with_data, "?from=soon")["total"] == 32

    def test_date_presets(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        # The 30 issues of 2020 and the 1984 reading-list entry; not 2999.
        assert self._rows(client_with_data, "?when=older")["total"] == 31
        none = self._rows(client_with_data, "?when=30d")
        assert none["total"] == 0 and "Clear filters" in none["html"]
        assert self._rows(client_with_data, "?when=next30")["total"] == 0
        # Dates beside a preset are not on screen, so they do not apply.
        assert self._rows(client_with_data, "?when=older&from=2020-01-10&to=2020-01-12")["total"] == 31
        assert self._rows(client_with_data, "?when=custom&from=2020-01-10&to=2020-01-12")["total"] == 3
        # Unknown: ignored rather than matching nothing.
        assert self._rows(client_with_data, "?when=someday")["total"] == 32

    def test_date_select_shows_what_the_url_says(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        html = client_with_data.get("/wanted?when=older").get_data(as_text=True)
        assert '<option value="older" selected>' in html
        assert 'clu-select d-none" id="wantedCustomRange"' in html
        # Dates alone are a custom range, and the inputs show.
        html = client_with_data.get("/wanted?from=2020-01-10").get_data(as_text=True)
        assert '<option value="custom" selected>' in html
        assert 'clu-select" id="wantedCustomRange"' in html
        assert 'id="wantedFrom" value="2020-01-10"' in html

    def test_publisher_filter(self, app, client_with_data):
        from core.database import get_series_by_id

        TestWantedPage._register_slug_global(app)
        self._seed()
        publisher_id = get_series_by_id(100)["publisher_id"]
        assert publisher_id
        assert self._rows(client_with_data, f"?publisher={publisher_id}")["total"] == 31
        # The page offers it, and only publishers with a wanted issue.
        html = client_with_data.get("/wanted").get_data(as_text=True)
        select = html.split('id="wantedPublisher"', 1)[1].split("</select>", 1)[0]
        assert f'value="{publisher_id}"' in select
        assert select.count("<option") == 2

    def test_sort_and_direction(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        first = self._rows(client_with_data, "?sort=date&dir=desc&per_page=24")["html"]
        assert first.index("Not Out Yet") < first.index("Part 30")
        # No date goes last in both directions.
        assert "Swamp Thing" not in first
        by_series = self._rows(client_with_data, "?sort=series&dir=desc&per_page=24")["html"]
        assert by_series.index("Swamp Thing") < by_series.index("Batman")

    def test_page_past_the_end_is_the_last_page(self, app, client_with_data):
        TestWantedPage._register_slug_global(app)
        self._seed()
        assert self._rows(client_with_data, "?per_page=24&page=99")["page"] == 2


class TestPullListPage:
    """The /pull-list page must render with per-series collection status
    coloring and the status filter/legend controls."""

    @staticmethod
    def _register_slug_global(app):
        # app.py registers this Jinja global; the test harness doesn't.
        app.jinja_env.globals["generate_series_slug"] = (
            lambda name, sid, volume=None: f"{sid}-slug"
        )

    def test_renders_with_status_controls(self, app, client_with_data):
        self._register_slug_global(app)
        resp = client_with_data.get("/pull-list")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        # Legend/filter chips and per-row color hooks are present.
        assert 'id="statusFilter"' in html
        assert "data-status-color=" in html
        # The status colour sits on the icon; every button stays outline-secondary.
        status = html.split('id="statusFilter"', 1)[1].split("</div>", 1)[0]
        assert "bi-square-fill text-danger" in status
        assert "btn-outline-danger" not in status and "btn-outline-success" not in status
        # Multi-select controls for the bulk Monitored toggle.
        assert 'id="selectAll"' in html
        assert "row-select" in html
        assert "data-series-id=" in html
        assert 'id="bulkToolbar"' in html

    def test_unmonitored_series_marked(self, app, client_with_data):
        self._register_slug_global(app)
        from core.database import set_series_monitored
        set_series_monitored(100, False)

        resp = client_with_data.get("/pull-list")
        html = resp.get_data(as_text=True)
        # A non-monitored series is greyed and labelled.
        assert 'data-status-color="unmonitored"' in html
        assert "Not monitored" in html


class TestPullListPaging:
    """/pull-list renders one page, filtered and sorted on the server, and
    /api/pull-list/rows and /ids serve the later pages and select-all."""

    @staticmethod
    def _seed(n=30):
        from tests.factories.db_factories import create_series
        for i in range(n):
            create_series(series_id=5000 + i, name=f"Zeta {i:02d}", publisher_id=10)

    def test_first_page_only(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        self._seed()
        html = client_with_data.get("/pull-list?per_page=24").get_data(as_text=True)
        # 32 mapped series (Batman, Spider-Man and 30 Zetas), 24 on the page.
        assert html.count("data-series-id=") == 24
        assert 'data-total-pages="2"' in html
        assert "Showing 1–24 of 32 series" in html

    def test_filters_from_the_query_string(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        self._seed()
        html = client_with_data.get(
            "/pull-list?publisher=20&sort=name&dir=desc"
        ).get_data(as_text=True)
        assert html.count("data-series-id=") == 1
        assert 'data-series-id="200"' in html
        assert '<option value="20" selected>' in html
        assert "bi bi-chevron-down text-primary ms-1" in html

    def test_bad_params_fall_back_to_defaults(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        resp = client_with_data.get(
            "/pull-list?page=abc&per_page=7&publisher=x&sort=evil;--&status=nope"
        )
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert html.count("data-series-id=") == 2
        # 7 is not a size: it snaps to the nearest one (helpers.paging).
        assert 'data-per-page="24"' in html

    def test_page_size_falls_back_to_the_remembered_one(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        self._seed()
        client_with_data.set_cookie("clu_per_page_pull_list", "24")
        html = client_with_data.get("/pull-list").get_data(as_text=True)
        assert html.count("data-series-id=") == 24
        assert '<option value="24" selected>' in html
        assert 'data-per-page-cookie="clu_per_page_pull_list"' in html
        data = client_with_data.get("/api/pull-list/rows?page=2").get_json()
        assert (data["per_page"], data["page"]) == (24, 2)
        # The URL wins over the cookie, and a junk cookie is ignored.
        # A junk ?per_page falls through to the cookie (#681); a size outside
        # the set snaps to the nearest one, here 24 as well.
        for bad in ("abc", "7"):
            html = client_with_data.get("/pull-list?per_page=" + bad).get_data(as_text=True)
            assert 'data-per-page="24"' in html
        html = client_with_data.get("/pull-list?per_page=120").get_data(as_text=True)
        assert 'data-per-page="120"' in html
        client_with_data.set_cookie("clu_per_page_pull_list", "junk")
        html = client_with_data.get("/pull-list").get_data(as_text=True)
        assert 'data-per-page="60"' in html

    def test_page_sizes_and_default(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        html = client_with_data.get("/pull-list").get_data(as_text=True)
        assert 'data-per-page="60"' in html
        assert 'data-default-per-page="60"' in html
        select = html.split('id="plPerPage"', 1)[1].split("</select>", 1)[0]
        assert re.findall(r'<option value="(\d+)"', select) == ["24", "60", "120", "240"]

    def test_a_size_from_the_old_set_snaps_to_the_nearest(self, app, client_with_data):
        """The select used to offer 24/50/100/250: a remembered 50 or 250
        must not reset to the default."""
        TestPullListPage._register_slug_global(app)
        for old, new in (("50", "60"), ("250", "240"), ("100", "120")):
            client_with_data.set_cookie("clu_per_page_pull_list", old)
            html = client_with_data.get("/pull-list").get_data(as_text=True)
            assert f'data-per-page="{new}"' in html, old

    def test_rows_endpoint(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        self._seed()
        data = client_with_data.get(
            "/api/pull-list/rows?per_page=24&page=2"
        ).get_json()
        assert data["success"] is True
        assert (data["page"], data["total"], data["total_pages"]) == (2, 32, 2)
        assert data["html"].count("data-series-id=") == 8

    def test_year_column_and_sort(self, app, client_with_data):
        """Same-named volumes are told apart by a sortable Year column."""
        from tests.factories.db_factories import create_series
        TestPullListPage._register_slug_global(app)
        create_series(series_id=6001, name="Avengers", publisher_id=10, year_began=2018)
        create_series(series_id=6002, name="Avengers", publisher_id=10, year_began=1998)
        html = client_with_data.get("/pull-list?sort=year&dir=desc").get_data(as_text=True)
        assert 'data-col="year" data-sort="year"' in html
        assert html.index('data-series-id="6001"') < html.index('data-series-id="6002"')
        data = client_with_data.get("/api/pull-list/rows?q=avengers 1998").get_json()
        assert data["total"] == 1
        assert '<small class="text-muted">1998</small>' in data["html"]

    def test_optional_columns_default_to_shown(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        html = client_with_data.get("/pull-list").get_data(as_text=True)
        assert 'id="plColumnsMenu"' in html
        for key in ("year", "status", "publisher", "collection", "synced"):
            assert f'id="plCol-{key}"' in html
            assert f"pl-hide-{key} [data-col=\"{key}\"]" in html
        table_tag = html[html.index("<table"):html.index('id="seriesTable"')]
        assert "pl-hide-" not in table_tag
        assert html.count('class="form-check-input pl-col-toggle"') == 5
        # Every optional cell in every row carries its column key.
        rows = html.count("data-series-id=")
        for key in ("year", "status", "publisher", "collection", "synced"):
            cells = (html.count(f'<td class="text-center" data-col="{key}">')
                     + html.count(f'<td data-col="{key}">'))
            assert cells == rows, key

    def test_save_columns_hides_them_on_the_next_render(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        resp = client_with_data.post("/api/pull-list/columns",
                                     json={"hidden": ["synced", "year", "bogus", "year", 7]})
        assert resp.status_code == 200
        # Unknown keys and duplicates dropped; kept in table order.
        assert resp.get_json() == {"success": True, "hidden": ["year", "synced"]}

        html = client_with_data.get("/pull-list").get_data(as_text=True)
        table_tag = html[html.index("<table"):html.index('id="seriesTable"')]
        assert "pl-hide-year" in table_tag and "pl-hide-synced" in table_tag
        assert "pl-hide-status" not in table_tag
        menu = html[html.index('id="plColumnsMenu"'):html.index('id="plPerPage"')]
        assert 'value="year" >' in menu and 'value="synced" >' in menu
        assert 'value="status" checked>' in menu

        # Showing everything again clears it.
        client_with_data.post("/api/pull-list/columns", json={"hidden": []})
        html = client_with_data.get("/pull-list").get_data(as_text=True)
        assert "pl-hide-year" not in html[html.index("<table"):html.index('id="seriesTable"')]

    @pytest.mark.parametrize("body", [None, {}, {"hidden": "year"}, ["year"]])
    def test_save_columns_rejects_a_malformed_body(self, client_with_data, body):
        resp = client_with_data.post("/api/pull-list/columns", json=body)
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_save_columns_reports_a_failed_write(self, client_with_data):
        with patch("core.database.set_user_setting", return_value=False):
            resp = client_with_data.post("/api/pull-list/columns", json={"hidden": ["year"]})
        assert resp.status_code == 500

    def test_rows_endpoint_no_match(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        data = client_with_data.get("/api/pull-list/rows?q=nothing").get_json()
        assert data["total"] == 0
        assert "No series match “nothing”" in data["html"]
        assert "Clear search" in data["html"] and 'id="plClear"' in data["html"]
        data = client_with_data.get("/api/pull-list/rows?q=nothing&status=missing").get_json()
        assert "No series match these filters" in data["html"]
        assert "Clear filters" in data["html"]

    def test_count_uses_the_shared_wording(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        self._seed()
        html = client_with_data.get("/pull-list?q=nothing").get_data(as_text=True)
        count = html.split('id="resultCount"', 1)[1].split(">", 1)[1].split("</span>", 1)[0]
        assert count.startswith("Showing 0 of ") and count.endswith(" series")
        assert "Search series…" in html and "matching (" not in html

    def test_ids_endpoint_spans_pages(self, client_with_data):
        self._seed()
        data = client_with_data.get("/api/pull-list/ids?q=zeta").get_json()
        assert data["success"] is True
        assert data["ids"] == list(range(5000, 5030))

    def test_a_database_error_is_an_error_not_no_match(self, app, client_with_data):
        """A failed query used to answer an empty page: "No series match"."""
        from unittest.mock import patch
        TestPullListPage._register_slug_global(app)
        failed = {"rows": [], "total": 0, "page": 1, "per_page": 50,
                  "total_pages": 1, "error": "Could not read the pull list"}
        with patch("core.database.get_pull_list_page", return_value=failed):
            resp = client_with_data.get("/api/pull-list/rows")
            assert resp.status_code == 500 and resp.get_json()["success"] is False
            html = client_with_data.get("/pull-list").get_data(as_text=True)
            assert "Could not read the pull list" in html
            assert "No series match these filters" not in html
            count = html.split('id="resultCount"', 1)[1].split(">", 1)[1].split("</span>", 1)[0]
            assert "No series match" not in count
        with patch("core.database.get_pull_list_matching_ids", return_value=None):
            resp = client_with_data.get("/api/pull-list/ids")
            assert resp.status_code == 500 and resp.get_json()["success"] is False

    def test_bulk_monitored_url_follows_the_script_root(self, app, client_with_data):
        """CLU runs behind ProxyFix(x_prefix=1); a hardcoded /api/ 404s
        under a subpath."""
        TestPullListPage._register_slug_global(app)
        html = client_with_data.get(
            "/pull-list", environ_overrides={"SCRIPT_NAME": "/clu"}
        ).get_data(as_text=True)
        assert '"/clu/api/series/bulk-monitored"' in html
        assert "'/api/series/bulk-monitored'" not in html

    def test_a_stale_letter_or_publisher_is_dropped(self, app, client_with_data):
        """A bookmark naming a letter or publisher the bar no longer offers
        would filter on something the page shows as "All"."""
        TestPullListPage._register_slug_global(app)
        html = client_with_data.get("/pull-list?letter=Q&publisher=999").get_data(as_text=True)
        assert html.count("data-series-id=") == 2
        bar = html.split('id="alphabetFilter"', 1)[1].split("</div>", 1)[0]
        assert re.search(r'class="btn btn-outline-secondary active"\s+data-value=""\s+aria-pressed="true"', bar)

    def test_letters_and_publishers_render(self, app, client_with_data):
        TestPullListPage._register_slug_global(app)
        html = client_with_data.get("/pull-list?letter=B").get_data(as_text=True)
        bar = html.split('id="alphabetFilter"', 1)[1].split("</div>", 1)[0]
        assert 'data-value="A"' in bar and 'data-value="B"' in bar
        assert re.search(r'class="btn btn-outline-secondary active"\s+data-value="B" aria-pressed="true"', bar)
        assert 'data-value="A" aria-pressed="false"' in bar
        assert html.count("data-series-id=") == 1


def _post_import(client, payload, *, raw=None, filename="pull-list.json"):
    """Helper: POST a JSON payload (or raw bytes) to the import endpoint."""
    if raw is None:
        raw = json.dumps(payload).encode("utf-8")
    return client.post(
        "/api/pull-list/import",
        data={"file": (io.BytesIO(raw), filename)},
        content_type="multipart/form-data",
    )


class TestPullListExport:

    def test_returns_attachment_json(self, client_with_data):
        resp = client_with_data.get("/api/pull-list/export")
        assert resp.status_code == 200
        assert resp.mimetype == "application/json"
        disp = resp.headers.get("Content-Disposition", "")
        assert disp.startswith("attachment;")
        assert "pull-list-" in disp

        body = json.loads(resp.get_data(as_text=True))
        assert body["version"] == 1
        assert body["series_count"] == 2
        ids = {s["id"] for s in body["series"]}
        assert ids == {100, 200}

    def test_excludes_unmapped(self, client_with_data):
        from tests.factories.db_factories import create_series
        from core.database import get_db_connection
        create_series(series_id=300, name="Unmapped", volume=2021,
                      publisher_id=10)
        conn = get_db_connection()
        conn.execute("UPDATE series SET mapped_path = NULL WHERE id = ?", (300,))
        conn.commit()
        conn.close()

        body = json.loads(
            client_with_data.get("/api/pull-list/export").get_data(as_text=True)
        )
        ids = {s["id"] for s in body["series"]}
        assert 300 not in ids
        assert body["series_count"] == 2

    def test_omits_runtime_fields(self, client_with_data):
        body = json.loads(
            client_with_data.get("/api/pull-list/export").get_data(as_text=True)
        )
        for entry in body["series"]:
            assert "cover_image" not in entry
            assert "last_synced_at" not in entry
            assert "created_at" not in entry
            assert "updated_at" not in entry
            assert "issue_count" not in entry
            assert "desc" not in entry

    def test_includes_publisher_name(self, client_with_data):
        body = json.loads(
            client_with_data.get("/api/pull-list/export").get_data(as_text=True)
        )
        batman = next(s for s in body["series"] if s["id"] == 100)
        assert batman["publisher_name"] == "DC Comics"
        assert batman["mapped_path"] == "/data/DC Comics/Batman"


@pytest.mark.usefixtures("data_library_roots")
class TestPullListImport:

    def test_rejects_missing_file(self, client_with_data):
        resp = client_with_data.post("/api/pull-list/import")
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_rejects_malformed_json(self, client_with_data):
        resp = _post_import(client_with_data, None, raw=b"{not json")
        assert resp.status_code == 400
        assert "Invalid JSON" in resp.get_json()["error"]

    def test_rejects_wrong_version(self, client_with_data):
        resp = _post_import(client_with_data, {"version": 99, "series": []})
        assert resp.status_code == 400
        assert "Unsupported" in resp.get_json()["error"]

    def test_rejects_missing_series_array(self, client_with_data):
        resp = _post_import(client_with_data, {"version": 1})
        assert resp.status_code == 400
        assert "series" in resp.get_json()["error"]

    def test_imports_new_series(self, client_with_data):
        from core.database import get_series_by_id
        payload = {
            "version": 1,
            "series": [{
                "id": 999,
                "name": "New Series",
                "volume": 2024,
                "volume_year": 2024,
                "status": "Ongoing",
                "publisher_id": 10,
                "publisher_name": "DC Comics",
                "mapped_path": "/data/DC Comics/New Series",
            }],
        }
        resp = _post_import(client_with_data, payload)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["imported_new"] == 1
        assert data["updated_existing"] == 0
        assert data["errors"] == []

        row = get_series_by_id(999)
        assert row is not None
        assert row["mapped_path"] == "/data/DC Comics/New Series"
        assert row["name"] == "New Series"
        assert row["publisher_id"] == 10

    def test_existing_updates_mapped_path_only(self, client_with_data):
        from core.database import get_series_by_id
        payload = {
            "version": 1,
            "series": [{
                "id": 100,
                "name": "CLOBBERED",
                "status": "Cancelled",
                "mapped_path": "/data/DC Comics/Batman (relocated)",
                "publisher_id": 10,
                "publisher_name": "DC Comics",
            }],
        }
        resp = _post_import(client_with_data, payload)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["imported_new"] == 0
        assert data["updated_existing"] == 1

        row = get_series_by_id(100)
        assert row["mapped_path"] == "/data/DC Comics/Batman (relocated)"
        # Synced metadata must be preserved on update
        assert row["name"] == "Batman"
        assert row["status"] != "Cancelled"

    def test_upserts_unknown_publisher(self, client_with_data):
        from core.database import get_series_by_id, get_db_connection
        payload = {
            "version": 1,
            "series": [{
                "id": 888,
                "name": "Indie Comic",
                "volume": 2024,
                "publisher_name": "Brand New Pub",
                "mapped_path": "/data/Indie/Indie Comic",
            }],
        }
        resp = _post_import(client_with_data, payload)
        assert resp.status_code == 200
        assert resp.get_json()["imported_new"] == 1

        row = get_series_by_id(888)
        assert row is not None
        assert row["publisher_id"] is not None

        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "SELECT name FROM publishers WHERE id = ?", (row["publisher_id"],)
        )
        pub_row = c.fetchone()
        conn.close()
        assert pub_row is not None
        assert pub_row["name"] == "Brand New Pub"

    def test_per_row_error_isolated(self, client_with_data):
        from core.database import get_series_by_id
        payload = {
            "version": 1,
            "series": [
                {"name": "no-id"},                       # invalid: missing id
                {"id": 777, "name": "Good", "mapped_path": "/data/g"},
            ],
        }
        resp = _post_import(client_with_data, payload)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["imported_new"] == 1
        assert len(data["errors"]) == 1
        assert get_series_by_id(777) is not None


class TestSearchAliases:
    """GET/PUT /api/series/<id>/search-aliases."""

    @patch("models.getcomics.get_sitemap_subseries_aliases", return_value=["2000ad"])
    @patch("models.getcomics.get_series_aliases", return_value="2000ad")
    @patch("routes.series.get_series_by_id", return_value={"name": "2000 AD"})
    def test_get_returns_success_and_aliases(self, mock_series, mock_aliases, mock_cands, client):
        resp = client.get("/api/series/100/search-aliases")
        assert resp.status_code == 200
        data = resp.get_json()
        # The missing `success` flag was why the UI stayed stuck on "Loading..."
        assert data["success"] is True
        assert data["current_aliases"] == "2000ad"
        assert data["candidate_aliases"] == ["2000ad"]

    @patch("routes.series.get_series_by_id", return_value=None)
    def test_get_series_not_found(self, mock_series, client):
        resp = client.get("/api/series/999/search-aliases")
        assert resp.status_code == 404
        assert resp.get_json()["success"] is False

    @patch("models.getcomics.update_series_aliases", return_value=2)
    @patch("routes.series.get_series_by_id", return_value={"name": "2000 AD"})
    def test_put_saves_aliases(self, mock_series, mock_update, client):
        resp = client.put("/api/series/100/search-aliases",
                           json={"aliases": "2000ad"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["entries_updated"] == 2
        mock_update.assert_called_once_with("2000 AD", "2000ad")


class TestGetSeriesAliasesPersistence:
    """models.getcomics.get_series_aliases falls back to the alias table."""

    def test_falls_back_to_alias_table_when_no_scrape_row(self, app):
        from core.database import get_db_connection
        from models.getcomics import (
            update_series_aliases,
            get_series_aliases,
        )
        # No getcomics_urls row exists for this series, so update touches 0
        # scrape-index entries -- but the alias must still persist.
        updated = update_series_aliases("2000 AD", "2000ad")
        assert updated == 0
        # Reading back must surface the alias via the canonical alias table.
        assert "2000ad" in get_series_aliases("2000 AD")


class TestSyncComicVineSeries:
    """POST /api/sync/series/<id> for a ComicVine-sourced id. It used to require
    a ComicVine API key, so a user running only the local ComicVine dump could
    not sync at all."""

    def _cv_series_id(self):
        from helpers.comicvine_ids import make_comicvine_series_id
        return make_comicvine_series_id(18705)

    def test_syncs_from_the_local_db_without_an_api_key(self, client):
        cv_issues = [
            {"id": 1, "cv_id": 500, "number": "1", "name": "One",
             "cover_date": "2016-06-01", "store_date": None,
             "image": None, "resource_url": None},
        ]
        with patch("models.comicvine_source._local_available", return_value=True), \
             patch("models.comicvine_source._api_key", return_value=None), \
             patch("models.comicvine_sqlite.get_all_issues_for_volume",
                   return_value=cv_issues), \
             patch("routes.series.get_series_by_id", return_value={"id": 1, "name": "Saga"}), \
             patch("routes.series.delete_issues_for_series"), \
             patch("routes.series.save_issues_bulk"), \
             patch("routes.series.update_series_sync_time"), \
             patch("core.database.clear_wanted_cache_for_series"):
            resp = client.post(f"/api/sync/series/{self._cv_series_id()}")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["issue_count"] == 1

    def test_errors_only_when_no_comicvine_source_at_all(self, client):
        with patch("models.comicvine_source._local_available", return_value=False), \
             patch("models.comicvine_source._api_key", return_value=None):
            resp = client.post(f"/api/sync/series/{self._cv_series_id()}")

        assert resp.status_code == 500
        assert "ComicVine not configured" in resp.get_json()["error"]


class TestPullListAddFolder:
    """POST /api/pull-list/add-folder -- Scan Library for a single folder,
    driven by the folder dropdowns in the File Manager and collection grid."""

    ENDPOINT = "/api/pull-list/add-folder"

    def test_missing_folder_is_rejected(self, client):
        resp = client.post(self.ENDPOINT, json={})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_applied_folder_reports_the_series(self, client):
        with patch("models.library_automap.add_folder_to_pull_list",
                   return_value={"status": "applied", "series_id": 555,
                                 "series_name": "Batman",
                                 "source": "series.json:metron_id"}) as add:
            resp = client.post(self.ENDPOINT, json={"folder": "/data/DC/Batman"})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["status"] == "applied"
        assert data["series_name"] == "Batman"
        assert add.call_args[0][0] == "/data/DC/Batman"

    def test_manual_pick_passes_series_id_and_fallback(self, client):
        with patch("models.library_automap.add_folder_to_pull_list",
                   return_value={"status": "applied", "series_id": 42,
                                 "series_name": "Chosen"}) as add:
            resp = client.post(self.ENDPOINT, json={
                "folder": "/data/DC/Batman", "series_id": 42,
                "series_name": "Chosen", "publisher_name": "DC", "year": 2011,
            })

        assert resp.status_code == 200
        kwargs = add.call_args[1]
        assert kwargs["series_id"] == 42
        assert kwargs["fallback"]["series_name"] == "Chosen"
        assert kwargs["fallback"]["publisher_name"] == "DC"
        assert kwargs["fallback"]["year"] == 2011

    def test_needs_match_is_not_an_error(self, client):
        # A folder with no sidecar is a prompt to pick the series, not a failure.
        with patch("models.library_automap.add_folder_to_pull_list",
                   return_value={"status": "needs_match",
                                 "suggested_name": "Some Series",
                                 "reason": "No series.json or cvinfo file in this folder"}):
            resp = client.post(self.ENDPOINT, json={"folder": "/data/DC/Some Series"})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["status"] == "needs_match"
        assert data["suggested_name"] == "Some Series"

    def test_failed_status_carries_an_error(self, client):
        with patch("models.library_automap.add_folder_to_pull_list",
                   return_value={"status": "failed",
                                 "message": "Folder is not inside a configured library"}):
            resp = client.post(self.ENDPOINT, json={"folder": "/downloads/Batman"})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is False
        assert "not inside a configured library" in data["error"]

    def test_unexpected_error_is_a_500(self, client):
        with patch("models.library_automap.add_folder_to_pull_list",
                   side_effect=RuntimeError("boom")):
            resp = client.post(self.ENDPOINT, json={"folder": "/data/DC/Batman"})

        assert resp.status_code == 500
        assert resp.get_json()["success"] is False



class TestReleasesPublisherFilter:
    """
    Weekly Releases publisher filter.

    Metron's issue-list payload carries the series but no publisher, so the page
    groups releases through the metron_series_publishers cache and fills the
    misses in a bounded background pass.
    """

    ENDPOINT = "/api/releases/publishers"

    @pytest.fixture(autouse=True)
    def _reset_warm_state(self, db_connection):
        from routes import series as series_routes

        series_routes._publisher_warm_active.clear()
        series_routes._publisher_warm_state.clear()
        yield
        series_routes._publisher_warm_active.clear()
        series_routes._publisher_warm_state.clear()

    @staticmethod
    def _issue(issue_id, series_id):
        issue = MagicMock()
        issue.id = issue_id
        issue.number = "1"
        issue.cover_date = "2024-01-10"
        issue.image = "http://example.test/cover.jpg"
        issue.series = MagicMock()
        issue.series.id = series_id
        issue.series.name = f"Series {series_id}"
        issue.series.volume = 1
        return issue

    def _releases_context(self, client, app, releases):
        """Render /releases with Metron stubbed, returning the template context."""
        from datetime import datetime

        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"

        captured = {}

        def fake_render(template, **context):
            captured.update(context)
            captured["_template"] = template
            return "ok"

        with patch("routes.series.metron") as mock_metron, \
                patch("routes.series.render_template", side_effect=fake_render):
            mock_metron.get_flask_api.return_value = MagicMock()
            mock_metron.calculate_comic_week.return_value = (
                datetime(2024, 1, 7),
                datetime(2024, 1, 13),
            )
            mock_metron.get_releases.return_value = releases
            resp = client.get("/releases?date=2024-01-10")

        assert resp.status_code == 200
        return captured

    # -- page context -----------------------------------------------------
    def test_page_maps_series_to_cached_publishers(self, client, app):
        from core.database import save_series_publishers

        save_series_publishers({11: "Marvel", 22: "DC Comics"})

        ctx = self._releases_context(
            client, app, [self._issue(1, 11), self._issue(2, 22)]
        )

        assert ctx["publisher_map"] == {11: "Marvel", 22: "DC Comics"}
        # Everything resolved -> no background work, no client polling.
        assert ctx["publisher_pending"] is False
        assert ctx["query_after"] == "2024-01-07"
        assert ctx["query_before"] == "2024-01-13"

    def test_page_starts_warm_pass_for_unknown_series(self, client, app):
        from core.database import save_series_publishers

        save_series_publishers({11: "Marvel"})

        with patch("routes.series._start_publisher_warm",
                   return_value=True) as mock_warm:
            ctx = self._releases_context(
                client, app, [self._issue(1, 11), self._issue(2, 99)]
            )

        assert ctx["publisher_pending"] is True
        args = mock_warm.call_args[0]
        assert args[1] == "2024-01-07" and args[2] == "2024-01-13"
        assert list(args[3]) == [99]  # only the unresolved series

    def test_page_survives_metron_being_unconfigured(self, client, app):
        # The template always reads publisher_map/publisher_pending, so the
        # error branch has to supply them too.
        resp = client.get("/releases")
        assert resp.status_code == 200

    def _render_releases_page(self, client, app):
        """Render /releases with two issues (one publisher known) and return the HTML."""
        from datetime import datetime
        from core.database import save_series_publishers

        app.config["METRON_USERNAME"] = "user"
        app.config["METRON_PASSWORD"] = "pass"
        app.jinja_env.globals["generate_series_slug"] = lambda *a, **k: "slug-1"
        save_series_publishers({11: "Marvel"})

        with patch("routes.series.metron") as mock_metron, \
                patch("routes.series._start_publisher_warm", return_value=True):
            mock_metron.get_flask_api.return_value = MagicMock()
            mock_metron.calculate_comic_week.return_value = (
                datetime(2024, 1, 7), datetime(2024, 1, 13),
            )
            mock_metron.get_releases.return_value = [
                self._issue(1, 11), self._issue(2, 99),
            ]
            resp = client.get("/releases?date=2024-01-10")

        assert resp.status_code == 200
        return resp.get_data(as_text=True)

    def test_page_renders_the_filter_and_tags_every_card(self, client, app):
        # The pills are built client-side from these two things: the serialized
        # map and a data-series-id on each card. If either stops rendering, the
        # filter silently disappears.
        html = self._render_releases_page(client, app)

        assert 'id="publisher-filter"' in html
        # Both views carry the tag -- the filter hides cards and rows alike.
        assert html.count('class="grid-item release-card') == 2
        assert html.count('class="release-row"') == 2
        assert html.count("data-series-id=") == 4
        # JSON keys are strings, matching the dataset lookup in the template.
        assert 'const publisherMap = {"11": "Marvel"}' in html
        assert "const pendingWarm = true" in html

    def test_subscribed_sticker_matches_on_series_id(self, client, app):
        # A mapped series whose stored name/volume differs from what the
        # releases feed reports still has to be flagged: the Metron id is the
        # reliable key, (name, volume) only the fallback.
        with patch("core.database.get_mapped_series_ids", return_value={11}), \
                patch("core.database.get_tracked_series_lookup", return_value=set()):
            html = self._render_releases_page(client, app)

        # Series 11 is subscribed (cover ribbon + table badge); series 99 is not.
        assert html.count('<div class="release-ribbon">Subscribed</div>') == 1
        assert html.count('<span class="badge bg-success ms-1">Subscribed</span>') == 1

    def test_cards_are_the_shared_cover_card(self, client, app):
        # Releases uses collection.css's cover card like every other cover
        # grid: no page-built card, tracked border or entrance animation.
        html = self._render_releases_page(client, app)

        assert "css/collection.css" in html
        # releases-grid only widens the columns: release covers are bigger.
        assert '<div class="file-grid releases-grid" id="releases-cards">' in html
        assert "minmax(200px, 1fr)" in html
        cards = html[html.index('id="releases-cards"'):html.index('id="releases-table"')]
        assert cards.count('class="thumbnail-container"') == 2
        assert cards.count('class="item-name text-truncate"') == 2
        # The top-right corner belongs to the Subscribed ribbon, so the issue
        # number is in the caption, not the gold issue sticker.
        assert "issue-badge" not in cards
        assert cards.count("#1 &middot; ") == 2
        for old in ("stagger-load", "fade-in",
                    "release-cover", "no-cover-placeholder"):
            assert old not in html
        from pathlib import Path
        source = (Path(__file__).resolve().parents[2] / "templates/releases.html").read_text(encoding="utf-8")
        assert "@keyframes" not in source

    def test_cards_and_rows_carry_their_subscription_state(self, client, app):
        # The Subscription filter reads data-subscribed client-side, on both
        # views, so it has to agree with the sticker/badge for every release.
        with patch("core.database.get_mapped_series_ids", return_value={11}), \
                patch("core.database.get_tracked_series_lookup", return_value=set()):
            html = self._render_releases_page(client, app)

        assert html.count('data-subscribed="1"') == 2  # series 11: card + row
        assert html.count('data-subscribed="0"') == 2  # series 99: card + row

    def test_search_box_filters_by_series(self, client, app):
        html = self._render_releases_page(client, app)
        assert 'id="releasesSearch" aria-label="Search series"' in html
        # Search first in the toolbar's first row, before the count.
        assert html.index('id="releasesSearch"') < html.index('id="releases-count"')
        assert 'data-title="series 11"' in html  # cards and rows both carry it
        assert "if (query && (el.dataset.title || '').indexOf(query.toLowerCase()) === -1) return false;" in html
        assert "if (query) url.searchParams.set('q', query); else url.searchParams.delete('q');" in html
        assert "CLU.bindSearch(searchEl, function (v) { query = v; update(); }, { delay: 0 });" in html
        # Clear resets the pills and the box; the no-match state follows the search.
        assert "noun: 'releases', query: query" in html

    def test_page_renders_every_filter_group(self, client, app):
        html = self._render_releases_page(client, app)

        # One group per FILTERS entry; the script finds each group by its key
        # and reads/writes the matching URL param.
        for key in ("subscribed", "publisher"):
            assert f'data-filter-group="{key}"' in html
            assert f"key: '{key}',\n                param: '{key}'," in html
        # Subscription is known server-side, so its group is never hidden; the
        # publisher group waits for the map.
        assert '<div class="clu-toolbar-row" data-filter-group="subscribed">' in html
        assert 'id="publisher-filter" hidden' in html
        # Both groups are the shared filter_bar, filled by the script with
        # counts; the old pill-shaped buttons and their badges are gone.
        assert 'id="subscription-pills" role="group"' in html
        assert 'aria-labelledby="subscription-pills-label"' in html
        assert 'id="publisher-pills" role="group"' in html
        assert html.count("data-clu-toggle-off") >= 2
        assert "CLU.renderFilterOptions(pillsEl" in html
        assert not re.search(r"publisher-pill(?!s)", html)
        assert "function pill(" not in html
        # Toolbar rows are display:flex, which beats Bootstrap's bare [hidden]
        # rule, so without this override `group.hidden = true` hides nothing.
        from pathlib import Path
        page_css = (Path(__file__).resolve().parents[2] / "static/css/clu-page.css").read_text()
        assert ".clu-toolbar-row[hidden] {\n    display: none !important;" in page_css
        # A publisher carried over from another week must survive until the
        # map has finished loading, rather than being cleared on first render.
        assert "if (selected[f.key] && !warming" in html
        assert "if (!data.pending) warming = false;" in html
        # Filtering everything away says so, with a way back.
        assert 'id="releases-no-match"' in html
        assert 'id="clear-filters"' in html
        assert "No releases match these filters" in html

    def test_week_navigation_links_are_tagged_to_keep_filters(self, client, app):
        # syncUrl() rewrites a.week-nav so Previous/Next keeps the filters on.
        html = self._render_releases_page(client, app)

        # The week links sit in the page header's top right, ahead of the
        # toolbar and the cards.
        header = html[:html.index('id="release-filters"')]
        assert header.count('class="btn btn-sm btn-outline-secondary week-nav"') == 3
        assert "This Week" in header
        assert "document.querySelectorAll('a.week-nav')" in html

    def test_page_renders_both_views_with_a_toggle(self, client, app):
        # Cards and the table are rendered together and swapped client-side, so
        # the table needs no pagination and the toggle no round trip.
        html = self._render_releases_page(client, app)

        assert 'id="view-toggle"' in html
        assert 'id="releases-cards"' in html
        assert 'id="releases-table"' in html
        # Table starts hidden: cards are the default until localStorage says otherwise.
        assert 'class="card border-0 shadow-sm d-none" id="releases-table"' in html
        assert "const VIEW_KEY = 'releasesViewMode'" in html

        # Covers belong to the cards; the table stays compact and text-only.
        cards = html[html.index('id="releases-cards"'):html.index('id="releases-table"')]
        table = html[html.index('id="releases-table"'):html.index("<style>")]
        assert cards.count("<img") == 2  # one per card
        assert "<img" not in table

    def test_table_view_sorts_on_publisher_title_and_issue(self, client, app):
        html = self._render_releases_page(client, app)

        for key in ("publisher", "title", "issue"):
            assert f'sortable" data-sort="{key}"' in html
        # Publisher is resolved client-side, so each row ships an empty cell
        # that syncPublisherCells() fills as the map arrives.
        assert html.count('class="publisher-cell text-muted"') == 2
        # The card and the row both carry the title: the search matches on it.
        assert html.count('data-title="series 11"') == 2
        assert html.count('data-issue="1"') == 2

    # -- warm pass --------------------------------------------------------
    def test_warm_pass_bulk_resolves_by_known_publisher(self, db_connection):
        # One publisher-filtered call resolves every series that publisher
        # shipped in the window -- the whole point of the bulk phase.
        from core.database import get_series_publishers, save_series_publishers
        from routes import series as series_routes

        save_series_publishers({1: "Marvel"})
        unknown = list(range(100, 130))  # > the per-series cap, so bulk runs

        def fake_get_releases(api, date_after, date_before, publisher_name=None):
            if publisher_name == "Marvel":
                return [self._issue(i, sid) for i, sid in enumerate(unknown[:25])]
            return []

        with patch("routes.series.metron") as mock_metron:
            mock_metron.get_releases.side_effect = fake_get_releases
            mock_metron.get_series_details.return_value = {"publisher_name": "Image"}
            series_routes._warm_release_publishers(
                MagicMock(), "2024-01-07", "2024-01-13", unknown, "k"
            )

        cached = get_series_publishers(unknown)
        assert cached[100] == "Marvel"
        assert cached[124] == "Marvel"
        # The bulk phase missed the tail; per-series lookups picked it up.
        assert cached[125] == "Image"

    def test_warm_pass_uses_series_lookup_for_small_tail(self, db_connection):
        from core.database import get_series_publishers
        from routes import series as series_routes

        with patch("routes.series.metron") as mock_metron:
            mock_metron.get_series_details.return_value = {"publisher_name": "Boom"}
            series_routes._warm_release_publishers(
                MagicMock(), "2024-01-07", "2024-01-13", [55], "k"
            )
            # A 1-series tail is not worth a bulk sweep.
            mock_metron.get_releases.assert_not_called()

        assert get_series_publishers([55]) == {55: "Boom"}

    def test_warm_pass_that_learns_nothing_stops_retrying(self, db_connection):
        from routes import series as series_routes

        with patch("routes.series.metron") as mock_metron:
            mock_metron.get_series_details.return_value = None
            series_routes._warm_release_publishers(
                MagicMock(), "2024-01-07", "2024-01-13", [55], "2024-01-07|2024-01-13"
            )

        assert series_routes._publisher_warm_state["2024-01-07|2024-01-13"]["exhausted"]
        # Exhausted window -> no further passes are started.
        with patch("routes.series.threading.Thread") as mock_thread:
            started = series_routes._start_publisher_warm(
                MagicMock(), "2024-01-07", "2024-01-13", [55]
            )
        assert started is False
        mock_thread.assert_not_called()

    def test_warm_pass_is_not_started_twice_for_a_window(self, db_connection):
        from routes import series as series_routes

        with patch("routes.series.threading.Thread") as mock_thread:
            first = series_routes._start_publisher_warm(
                MagicMock(), "2024-01-07", "2024-01-13", [55]
            )
            second = series_routes._start_publisher_warm(
                MagicMock(), "2024-01-07", "2024-01-13", [55]
            )

        assert first is True and second is True
        assert mock_thread.call_count == 1

    def test_warm_pass_is_capped_per_window(self, db_connection):
        from routes import series as series_routes

        with patch("routes.series.threading.Thread"):
            for _ in range(series_routes._PUBLISHER_WARM_MAX_PASSES):
                series_routes._start_publisher_warm(
                    MagicMock(), "2024-01-07", "2024-01-13", [55]
                )
                series_routes._publisher_warm_active.clear()

            assert series_routes._start_publisher_warm(
                MagicMock(), "2024-01-07", "2024-01-13", [55]
            ) is False

    # -- poll endpoint ----------------------------------------------------
    def test_api_returns_cached_publishers(self, client):
        from core.database import save_series_publishers

        save_series_publishers({11: "Marvel"})

        resp = client.post(self.ENDPOINT, json={"series_ids": [11]})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["publishers"] == {"11": "Marvel"}
        assert data["unknown"] == 0
        assert data["pending"] is False

    def test_api_rearms_the_warm_pass_for_unknown_series(self, client):
        with patch("routes.series._start_publisher_warm",
                   return_value=True) as mock_warm:
            resp = client.post(self.ENDPOINT, json={
                "series_ids": [77],
                "date_after": "2024-01-07",
                "date_before": "2024-01-13",
            })

        data = resp.get_json()
        assert data["unknown"] == 1
        assert data["pending"] is True
        assert mock_warm.call_args[0][1] == "2024-01-07"

    def test_api_rejects_a_bad_date(self, client):
        resp = client.post(self.ENDPOINT, json={
            "series_ids": [1], "date_after": "not-a-date",
        })
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    def test_api_ignores_unusable_series_ids(self, client):
        resp = client.post(self.ENDPOINT, json={"series_ids": ["abc", None, "12"]})

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["unknown"] == 1  # only the coercible "12" counted

    def test_api_handles_an_empty_body(self, client):
        resp = client.post(self.ENDPOINT, json={})
        assert resp.status_code == 200
        assert resp.get_json()["publishers"] == {}
