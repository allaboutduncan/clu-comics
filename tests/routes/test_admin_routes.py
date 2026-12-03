"""Tests for routes/admin.py -- /api/admin/api-token endpoints used by the config page."""
import io
import json
import zipfile

from core.database import (
    LEGACY_TOKEN_DIGEST_PREFIX,
    _hash_token,
    get_api_browse_mode,
    get_api_token_digest,
    get_user_preference,
    set_user_preference,
)


class TestGetApiToken:

    def test_returns_unconfigured_when_no_token(self, db_connection, client):
        resp = client.get("/api/admin/api-token")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["configured"] is False
        assert "token" not in body

    def test_reports_configured_but_never_the_token(self, db_connection, client):
        """The token is stored as a hash: the page can say "set", not show it."""
        value = "fake-" + "preset"
        set_user_preference("api_token", value, category="security")
        resp = client.get("/api/admin/api-token")
        body = resp.get_json()
        assert body["configured"] is True
        assert value not in resp.get_data(as_text=True)


class TestRotateApiToken:

    def test_rotate_generates_token_when_none_exists(self, db_connection, client):
        assert get_api_token_digest() is None
        resp = client.post("/api/admin/api-token/rotate")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["token"]
        # Only the digest is persisted, never the token.
        stored = get_user_preference("api_token")
        assert stored == LEGACY_TOKEN_DIGEST_PREFIX + _hash_token(body["token"])
        assert body["token"] not in stored
        assert get_api_token_digest() == _hash_token(body["token"])

    def test_rotate_replaces_existing_token(self, db_connection, client):
        old = "fake-" + "old"
        set_user_preference("api_token", old, category="security")
        resp = client.post("/api/admin/api-token/rotate")
        body = resp.get_json()
        assert body["success"] is True
        assert body["token"] != old
        assert get_api_token_digest() == _hash_token(body["token"])

    def test_rotated_tokens_are_distinct(self, db_connection, client):
        first = client.post("/api/admin/api-token/rotate").get_json()["token"]
        second = client.post("/api/admin/api-token/rotate").get_json()["token"]
        assert first and second
        assert first != second
        # The latest rotation wins
        assert get_api_token_digest() == _hash_token(second)

    def test_status_after_rotate_does_not_echo_the_token(self, db_connection, client):
        token = client.post("/api/admin/api-token/rotate").get_json()["token"]
        resp = client.get("/api/admin/api-token")
        assert resp.get_json()["configured"] is True
        assert token not in resp.get_data(as_text=True)


class TestApiBrowseMode:

    def test_default_is_metadata(self, db_connection, client):
        resp = client.get("/api/admin/api-browse-mode")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["mode"] == "metadata"

    def test_put_persists_filesystem(self, db_connection, client):
        resp = client.put(
            "/api/admin/api-browse-mode",
            data=json.dumps({"mode": "filesystem"}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp.get_json()["mode"] == "filesystem"
        # Subsequent GET reflects it
        assert client.get("/api/admin/api-browse-mode").get_json()["mode"] == "filesystem"
        assert get_api_browse_mode() == "filesystem"

    def test_put_invalid_mode_400(self, db_connection, client):
        resp = client.put(
            "/api/admin/api-browse-mode",
            data=json.dumps({"mode": "bogus"}),
            content_type="application/json",
        )
        assert resp.status_code == 400
        # Preference unchanged (still metadata)
        assert get_api_browse_mode() == "metadata"


class TestDebugPackage:

    def test_returns_zip_attachment(self, db_connection, client):
        resp = client.get("/api/admin/debug-package")
        assert resp.status_code == 200
        assert resp.mimetype == "application/zip"
        assert "attachment" in resp.headers["Content-Disposition"]
        assert "clu-debug-" in resp.headers["Content-Disposition"]

    def test_zip_contains_expected_members(self, db_connection, client):
        resp = client.get("/api/admin/debug-package")
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            names = set(zf.namelist())
        assert {
            "README.txt",
            "system_info.json",
            "root_paths.json",
            "preflight.json",
            "config.ini",
            "db_settings.json",
            "logs/app.log",
            "logs/monitor.log",
        } <= names

    def test_solver_output_is_included_when_there_is_any(self, db_connection, client,
                                                         tmp_path, monkeypatch):
        import core.debug_package as dp
        monkeypatch.setattr(dp, "LOG_DIR", str(tmp_path))
        resp = client.get("/api/admin/debug-package")
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            assert "logs/flaresolverr.log" not in zf.namelist()
        (tmp_path / "flaresolverr.log").write_text(
            "Exception: Error getting browser User-Agent.\n")
        resp = client.get("/api/admin/debug-package")
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            assert b"User-Agent" in zf.read("logs/flaresolverr.log")

    def test_root_paths_reports_roots_and_aliases(self, db_connection, client, tmp_path):
        a = tmp_path / "a"
        a.mkdir()
        set_user_preference("target", str(a), category="file_processing")
        set_user_preference("watch", str(a), category="file_processing")
        resp = client.get("/api/admin/debug-package")
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            payload = json.loads(zf.read("root_paths.json"))
        labels = {r["label"] for r in payload["roots"]}
        assert {"WATCH", "TARGET"} <= labels
        # WATCH and TARGET are the same folder here, and the report says so.
        assert any({"WATCH", "TARGET"} <= set(g) for g in payload["same_folder"])
        assert "target_verdict" in payload

    def test_preflight_included_without_data_folder_names(self, db_connection, client,
                                                          tmp_path, monkeypatch):
        # The checks are in the package, but the names of the folders under
        # /data (publishers, series) are not: only their count.
        data = tmp_path / "data"
        (data / "Marvel").mkdir(parents=True)
        monkeypatch.setattr("core.config.get_data_dir", lambda: str(data))
        resp = client.get("/api/admin/debug-package")
        assert b"Marvel" not in resp.data
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            payload = json.loads(zf.read("preflight.json"))
        checks = {c["id"]: c for c in payload["checks"]}
        assert "database" in checks
        assert "subfolders" not in checks["data_mount"]["details"]
        assert checks["data_mount"]["details"]["subfolder_count"] == 1

    def test_preflight_failure_does_not_break_package(self, db_connection, client,
                                                      monkeypatch):
        def boom():
            raise RuntimeError("preflight exploded")
        monkeypatch.setattr("core.setup_preflight.run_preflight", boom)
        resp = client.get("/api/admin/debug-package")
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            payload = json.loads(zf.read("preflight.json"))
        assert "preflight exploded" in payload["error"]

    def test_db_settings_is_valid_json(self, db_connection, client):
        resp = client.get("/api/admin/debug-package")
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            payload = json.loads(zf.read("db_settings.json"))
        assert "user_preferences" in payload
        assert "tables" in payload

    def test_secret_preference_is_redacted(self, db_connection, client):
        # Seed a preference whose key marks it as sensitive.
        set_user_preference(
            "COMICVINE_API_KEY", "SECRET1234VALUE", category="providers"
        )
        resp = client.get("/api/admin/debug-package")
        # Raw secret must not appear anywhere in the package bytes.
        assert b"SECRET1234VALUE" not in resp.data
        with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
            payload = json.loads(zf.read("db_settings.json"))
        entry = next(
            p for p in payload["user_preferences"] if p["key"] == "COMICVINE_API_KEY"
        )
        assert "SECRET1234VALUE" not in str(entry["value"])
        assert "..." in str(entry["value"])

    def test_nested_header_secrets_redacted(self, db_connection, client):
        # An innocuous-keyed preference whose value carries nested secrets.
        set_user_preference(
            "custom_headers",
            '{"CF-Access-Client-Id": "4tyjwrtyhjdtyj.access", '
            '"CF-Access-Client-Secret": "e5yjthyjfghjsecret"}',
            category="downloads",
        )
        resp = client.get("/api/admin/debug-package")
        assert b"4tyjwrtyhjdtyj.access" not in resp.data
        assert b"e5yjthyjfghjsecret" not in resp.data

    def test_put_missing_mode_400(self, db_connection, client):
        resp = client.put(
            "/api/admin/api-browse-mode",
            data=json.dumps({}),
            content_type="application/json",
        )
        assert resp.status_code == 400
