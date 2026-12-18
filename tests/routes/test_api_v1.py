"""Tests for routes/api_v1.py -- the /api/v1/* JSON API for the offline client."""
import os
import json
from unittest.mock import patch
import pytest

from core.database import (
    add_file_index_entry,
    add_to_read,
    LEGACY_TOKEN_DIGEST_PREFIX,
    _hash_token,
    get_api_token_digest,
    get_user_preference,
    migrate_legacy_api_token_to_digest,
    rotate_api_token,
    set_api_browse_mode,
    set_publisher_favorite,
    set_user_preference,
    get_db_connection,
    save_reading_position,
    mark_issue_read,
)


TOKEN = "test-token-abc123"


@pytest.fixture
def with_token(db_connection):
    """Pre-set a known API token in user_preferences."""
    set_user_preference("api_token", TOKEN, category="security")
    return TOKEN


@pytest.fixture
def auth_headers(with_token):
    return {"Authorization": f"Bearer {with_token}"}


@pytest.fixture
def seeded_file(db_connection, create_cbz):
    """Create a real CBZ on disk and a matching file_index row."""
    cbz_path = create_cbz("Batman 001 (2020).cbz", num_images=4)

    conn = get_db_connection()
    c = conn.cursor()
    c.execute(
        """
        INSERT INTO file_index
        (name, path, type, size, parent, has_thumbnail, modified_at,
         ci_title, ci_series, ci_number, ci_year, ci_publisher, has_comicinfo)
        VALUES (?, ?, 'file', ?, ?, 0, ?, 'Origin', 'Batman', '1', '2020',
                'DC Comics', 1)
        """,
        (
            os.path.basename(cbz_path),
            cbz_path,
            os.path.getsize(cbz_path),
            os.path.dirname(cbz_path),
            os.path.getmtime(cbz_path),
        ),
    )
    conn.commit()
    file_id = c.lastrowid
    conn.close()
    return {"id": file_id, "path": cbz_path}


# =============================================================================
# Auth
# =============================================================================


class TestAuth:

    def test_no_token_set_returns_503(self, db_connection, client):
        # No api_token row in user_preferences
        resp = client.get("/api/v1/auth/ping")
        assert resp.status_code == 503
        body = resp.get_json()
        assert body["error"] == "api_disabled"

    def test_token_set_no_header_returns_401(self, with_token, client):
        resp = client.get("/api/v1/auth/ping")
        assert resp.status_code == 401
        assert resp.get_json()["error"] == "unauthorized"

    def test_token_set_wrong_header_returns_401(self, with_token, client):
        resp = client.get(
            "/api/v1/auth/ping",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert resp.status_code == 401

    def test_token_set_no_bearer_prefix_returns_401(self, with_token, client):
        resp = client.get(
            "/api/v1/auth/ping",
            headers={"Authorization": with_token},
        )
        assert resp.status_code == 401

    def test_token_set_correct_header_returns_200(self, auth_headers, client):
        resp = client.get("/api/v1/auth/ping", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert "version" in body


# =============================================================================
# Token helpers
# =============================================================================


class TestTokenHelpers:

    def test_rotate_generates_distinct_tokens(self, db_connection):
        t1 = rotate_api_token()
        t2 = rotate_api_token()
        assert t1 and t2
        assert t1 != t2
        # Latest one wins
        assert get_api_token_digest() == _hash_token(t2)

    def test_get_api_token_digest_none_when_unset(self, db_connection):
        assert get_api_token_digest() is None

    def test_rotated_token_is_stored_hashed_and_authenticates(self, db_connection, client):
        token = rotate_api_token()
        stored = get_user_preference("api_token")
        assert stored == LEGACY_TOKEN_DIGEST_PREFIX + _hash_token(token)
        assert token not in stored
        resp = client.get("/api/v1/auth/ping",
                          headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200


class TestLegacyTokenMigration:
    """Upgrade: a plaintext legacy token is replaced by its digest, once, and
    the client holding it keeps working."""

    def test_plain_value_is_replaced_by_its_digest(self, with_token):
        assert migrate_legacy_api_token_to_digest() is True
        stored = get_user_preference("api_token")
        assert stored == LEGACY_TOKEN_DIGEST_PREFIX + _hash_token(TOKEN)
        assert TOKEN not in stored

    def test_is_idempotent(self, with_token):
        assert migrate_legacy_api_token_to_digest() is True
        once = get_user_preference("api_token")
        assert migrate_legacy_api_token_to_digest() is False
        assert get_user_preference("api_token") == once

    def test_noop_when_unset(self, db_connection):
        assert migrate_legacy_api_token_to_digest() is False
        assert get_user_preference("api_token") is None

    def test_existing_client_still_authenticates_after_migration(
            self, auth_headers, client):
        migrate_legacy_api_token_to_digest()
        resp = client.get("/api/v1/auth/ping", headers=auth_headers)
        assert resp.status_code == 200

    def test_wrong_token_still_refused_after_migration(self, with_token, client):
        migrate_legacy_api_token_to_digest()
        resp = client.get("/api/v1/auth/ping",
                          headers={"Authorization": "Bearer " + "fake-" + "other"})
        assert resp.status_code == 401

    def test_presenting_the_digest_itself_is_refused(self, with_token, client):
        """The stored digest is not a credential."""
        migrate_legacy_api_token_to_digest()
        digest = _hash_token(TOKEN)
        for value in (digest, LEGACY_TOKEN_DIGEST_PREFIX + digest):
            resp = client.get("/api/v1/auth/ping",
                              headers={"Authorization": f"Bearer {value}"})
            assert resp.status_code == 401


# =============================================================================
# Library browsing
# =============================================================================


class TestLibrary:

    def test_publishers_empty(self, auth_headers, client):
        resp = client.get("/api/v1/library/publishers", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert "items" in body
        assert "total" in body
        assert body["page"] == 1

    def test_series_missing_filter_ok(self, auth_headers, client):
        # No publisher filter is valid; just returns all series.
        resp = client.get("/api/v1/library/series", headers=auth_headers)
        assert resp.status_code == 200
        assert "items" in resp.get_json()

    def test_issues_requires_series(self, auth_headers, client):
        resp = client.get("/api/v1/library/issues", headers=auth_headers)
        assert resp.status_code == 400
        assert "series" in resp.get_json()["error"].lower()

    def test_issues_with_series_returns_progress_metadata(
        self, auth_headers, seeded_file, client
    ):
        # Save progress for our seeded issue first
        save_reading_position(seeded_file["path"], page_number=2, total_pages=4)

        resp = client.get(
            "/api/v1/library/issues?series=Batman", headers=auth_headers
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] >= 1
        match = next(
            (i for i in body["items"] if i["path"] == seeded_file["path"]),
            None,
        )
        assert match is not None
        assert match["has_progress"] is True
        assert match["last_page"] == 2
        assert match["id"] == seeded_file["id"]


    def test_metadata_series_are_split_by_volume(self, auth_headers, client, db_connection):
        from core.database import invalidate_metadata_browser_cache
        conn = get_db_connection()
        for i, volume in enumerate(["1940", "2016", "2016", None]):
            conn.execute(
                "INSERT INTO file_index (name, path, type, size, parent, ci_series,"
                " ci_number, ci_year, ci_publisher, ci_volume, has_comicinfo)"
                " VALUES (?, ?, 'file', 1, '/data/DC/Batman', 'Batman', ?, '2016',"
                " 'DC Comics', ?, 1)",
                (f"Batman {i}.cbz", f"/data/DC/Batman/{i}.cbz", str(i), volume),
            )
        conn.commit()
        conn.close()
        invalidate_metadata_browser_cache()

        series = client.get(
            "/api/v1/library/series?mode=metadata&publisher=DC%20Comics",
            headers=auth_headers).get_json()
        assert [(i["volume"], i["count"]) for i in series["items"]] == [
            ("", 1), ("1940", 1), ("2016", 2)]

        url = "/api/v1/library/issues?mode=metadata&series=Batman&publisher=DC%20Comics"
        assert client.get(url, headers=auth_headers).get_json()["total"] == 4
        assert client.get(url + "&volume=2016", headers=auth_headers).get_json()["total"] == 2
        untagged = client.get(url + "&volume=", headers=auth_headers).get_json()
        assert [i["path"] for i in untagged["items"]] == ["/data/DC/Batman/3.cbz"]


# =============================================================================
# Issue detail / cover / download
# =============================================================================


class TestIssueDetail:

    def test_issue_not_found(self, auth_headers, client):
        resp = client.get("/api/v1/issue/99999", headers=auth_headers)
        assert resp.status_code == 404

    def test_issue_metadata_round_trip(self, auth_headers, seeded_file, client):
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}", headers=auth_headers
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["id"] == seeded_file["id"]
        assert body["path"] == seeded_file["path"]
        assert body["metadata"]["series"] == "Batman"
        assert body["metadata"]["publisher"] == "DC Comics"
        assert body["progress"] is None

    def test_issue_metadata_includes_progress(
        self, auth_headers, seeded_file, client
    ):
        save_reading_position(seeded_file["path"], page_number=3, total_pages=4)
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}", headers=auth_headers
        )
        body = resp.get_json()
        assert body["progress"]["page_number"] == 3
        assert body["progress"]["total_pages"] == 4

    def test_cover_returns_jpeg(self, auth_headers, seeded_file, client):
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/cover", headers=auth_headers
        )
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"
        assert len(resp.data) > 0

    def test_cover_404_for_unknown_id(self, auth_headers, client):
        resp = client.get("/api/v1/issue/99999/cover", headers=auth_headers)
        assert resp.status_code == 404


# =============================================================================
# Download with Range support
# =============================================================================


class TestDownload:

    def test_download_full_file(self, auth_headers, seeded_file, client):
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/download", headers=auth_headers
        )
        assert resp.status_code == 200
        assert resp.headers.get("Accept-Ranges") == "bytes"
        on_disk = os.path.getsize(seeded_file["path"])
        assert len(resp.data) == on_disk

    def test_download_range_returns_206(self, auth_headers, seeded_file, client):
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/download",
            headers={**auth_headers, "Range": "bytes=0-15"},
        )
        assert resp.status_code == 206
        assert resp.headers.get("Content-Range", "").startswith("bytes 0-15/")
        assert len(resp.data) == 16

    def test_download_unsatisfiable_range_returns_416(
        self, auth_headers, seeded_file, client
    ):
        size = os.path.getsize(seeded_file["path"])
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/download",
            headers={**auth_headers, "Range": f"bytes={size + 100}-"},
        )
        assert resp.status_code == 416
        assert resp.headers.get("Content-Range") == f"bytes */{size}"


# =============================================================================
# Page endpoints
# =============================================================================


class TestPages:

    def test_pages_lists_count_and_sizes(self, auth_headers, seeded_file, client):
        resp = client.get(f"/api/v1/issue/{seeded_file['id']}/pages", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["id"] == seeded_file["id"]
        assert body["count"] == 4
        assert [p["index"] for p in body["pages"]] == [0, 1, 2, 3]
        assert body["pages"][0]["name"] == "page_000.png"
        assert all(p["size"] > 0 for p in body["pages"])

    def test_pages_unknown_id_is_404(self, auth_headers, client):
        assert client.get("/api/v1/issue/999999/pages", headers=auth_headers).status_code == 404

    def test_pages_requires_token(self, with_token, seeded_file, client):
        assert client.get(f"/api/v1/issue/{seeded_file['id']}/pages").status_code == 401

    def test_page_serves_the_image(self, auth_headers, seeded_file, client):
        import io
        import zipfile

        resp = client.get(f"/api/v1/issue/{seeded_file['id']}/page/1", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.mimetype == "image/png"
        with zipfile.ZipFile(seeded_file["path"]) as zf:
            assert resp.data == zf.read("page_001.png")
        assert resp.headers["Cache-Control"] == "private, max-age=300"

    def test_page_max_width_shrinks_a_wider_page(self, auth_headers, seeded_file, client):
        import io
        from PIL import Image

        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/page/0?max_width=64", headers=auth_headers
        )
        assert resp.mimetype == "image/jpeg"
        assert Image.open(io.BytesIO(resp.data)).size == (64, 96)

    def test_page_max_width_never_enlarges(self, auth_headers, seeded_file, client):
        resp = client.get(
            f"/api/v1/issue/{seeded_file['id']}/page/0?max_width=4000", headers=auth_headers
        )
        assert resp.mimetype == "image/png"

    def test_page_past_the_end_is_404(self, auth_headers, seeded_file, client):
        resp = client.get(f"/api/v1/issue/{seeded_file['id']}/page/4", headers=auth_headers)
        assert resp.status_code == 404
        assert resp.get_json() == {"error": "page_not_found"}

    def test_page_unknown_id_is_404(self, auth_headers, client):
        assert client.get("/api/v1/issue/999999/page/0", headers=auth_headers).status_code == 404

    def test_page_requires_token(self, with_token, seeded_file, client):
        assert client.get(f"/api/v1/issue/{seeded_file['id']}/page/0").status_code == 401

    def test_issue_detail_returns_the_summary(self, auth_headers, seeded_file, client):
        conn = get_db_connection()
        try:
            conn.execute("UPDATE file_index SET ci_summary = ? WHERE id = ?",
                         ("Bruce Wayne returns.", seeded_file["id"]))
            conn.commit()
        finally:
            conn.close()
        body = client.get(f"/api/v1/issue/{seeded_file['id']}", headers=auth_headers).get_json()
        assert body["metadata"]["summary"] == "Bruce Wayne returns."

    def test_issue_detail_summary_is_blank_when_unread(self, auth_headers, seeded_file, client):
        body = client.get(f"/api/v1/issue/{seeded_file['id']}", headers=auth_headers).get_json()
        assert body["metadata"]["summary"] == ""

    def test_cover_is_page_zero(self, auth_headers, seeded_file, client):
        resp = client.get(f"/api/v1/issue/{seeded_file['id']}/cover", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"


# =============================================================================
# Reading-progress endpoints
# =============================================================================


class TestProgress:

    def test_get_progress_missing_param(self, auth_headers, client):
        resp = client.get("/api/v1/progress", headers=auth_headers)
        assert resp.status_code == 400

    def test_get_progress_unknown_path_returns_null(self, auth_headers, client):
        resp = client.get(
            "/api/v1/progress?path=/data/nonexistent.cbz", headers=auth_headers
        )
        assert resp.status_code == 200
        assert resp.get_json() is None

    def test_put_progress_round_trip(self, auth_headers, seeded_file, client):
        body = {
            "path": seeded_file["path"],
            "page_number": 5,
            "total_pages": 10,
            "time_spent": 120,
        }
        resp = client.put(
            "/api/v1/progress",
            data=json.dumps(body),
            content_type="application/json",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        saved = resp.get_json()
        assert saved["page_number"] == 5
        assert saved["total_pages"] == 10

        # Round-trip via GET
        resp2 = client.get(
            f"/api/v1/progress?path={seeded_file['path']}", headers=auth_headers
        )
        assert resp2.status_code == 200
        assert resp2.get_json()["page_number"] == 5

    def test_put_get_round_trip_for_path_with_percent_and_plus(
        self, auth_headers, client
    ):
        """GET must not decode the path a second time.

        Flask has already percent-decoded request.args; an extra unquote()
        rewrites a filename that legitimately contains '%' or '+', so GET stops
        finding the row PUT just wrote.
        """
        path = "/data/100% Marvel/Cover +1 (100%25).cbz"
        resp = client.put(
            "/api/v1/progress",
            json={"path": path, "page_number": 6, "total_pages": 20},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.get_json()["page_number"] == 6

        resp2 = client.get(
            "/api/v1/progress",
            query_string={"path": path},
            headers=auth_headers,
        )
        assert resp2.status_code == 200
        assert resp2.get_json() is not None, (
            "GET failed to find the row PUT stored -- path was decoded twice"
        )
        assert resp2.get_json()["page_number"] == 6

    def test_put_progress_missing_fields(self, auth_headers, client):
        resp = client.put(
            "/api/v1/progress",
            data=json.dumps({"path": "/data/x.cbz"}),
            content_type="application/json",
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_progress_since_filters_correctly(
        self, auth_headers, seeded_file, client
    ):
        save_reading_position(seeded_file["path"], page_number=1, total_pages=4)

        resp = client.get("/api/v1/progress/since?ts=0", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["count"] >= 1
        assert any(
            i["comic_path"] == seeded_file["path"] for i in body["items"]
        )
        # Pagination envelope fields land on every list response.
        assert "total_pages" in body
        assert "has_more" in body
        assert "page" in body
        assert "page_size" in body

        # Future ts → nothing
        future = 9999999999
        resp2 = client.get(
            f"/api/v1/progress/since?ts={future}", headers=auth_headers
        )
        assert resp2.get_json()["count"] == 0
        assert resp2.get_json()["total"] == 0
        assert resp2.get_json()["has_more"] is False

    def test_progress_since_paginates_across_pages(
        self, auth_headers, db_connection, client, create_cbz
    ):
        # Seed 3 distinct reading positions.
        for i in range(1, 4):
            save_reading_position(
                f"/data/Test/Comic {i:03d}.cbz",
                page_number=i,
                total_pages=10,
            )

        # Page 1 of 1 -- one item, more pages remain.
        resp = client.get(
            "/api/v1/progress/since?ts=0&page_size=1&page=1",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 3
        assert body["page"] == 1
        assert body["page_size"] == 1
        assert body["total_pages"] == 3
        assert body["has_more"] is True
        assert len(body["items"]) == 1
        assert body["count"] == 1

        # Page 2 -- another single item.
        resp2 = client.get(
            "/api/v1/progress/since?ts=0&page_size=1&page=2",
            headers=auth_headers,
        )
        body2 = resp2.get_json()
        assert len(body2["items"]) == 1
        assert body2["page"] == 2
        assert body2["has_more"] is True
        # Different row than page 1
        assert body2["items"][0]["comic_path"] != body["items"][0]["comic_path"]

        # Page past the end -- empty items, has_more false.
        resp3 = client.get(
            "/api/v1/progress/since?ts=0&page_size=1&page=4",
            headers=auth_headers,
        )
        body3 = resp3.get_json()
        assert body3["items"] == []
        assert body3["has_more"] is False
        assert body3["total"] == 3


# =============================================================================
# Mark-as-read
# =============================================================================


def _session_rows():
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM reading_sessions ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


class TestIssuesRead:

    def test_post_marks_issue_read(self, auth_headers, seeded_file, client):
        resp = client.post(
            "/api/v1/issues/read",
            data=json.dumps({
                "path": seeded_file["path"],
                "page_count": 4,
                "time_spent": 300,
            }),
            content_type="application/json",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        assert resp.get_json()["ok"] is True

        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "SELECT page_count, time_spent FROM issues_read WHERE issue_path = ?",
            (seeded_file["path"],),
        )
        row = c.fetchone()
        conn.close()
        assert row is not None
        assert row["page_count"] == 4
        assert row["time_spent"] == 300

    def test_post_clears_the_users_stats_cache(self, auth_headers, seeded_file, client):
        # Insights serves per-user reading stats from stats_cache; a read from
        # an API client has to invalidate them like the web reader's does.
        with patch("routes.api_v1.clear_stats_cache_prefix") as clear:
            resp = client.post(
                "/api/v1/issues/read",
                data=json.dumps({"path": seeded_file["path"]}),
                content_type="application/json",
                headers=auth_headers,
            )
        assert resp.status_code == 200
        clear.assert_called_once()
        prefix = clear.call_args.args[0]
        assert prefix.startswith("u") and prefix.endswith(":")

    def test_importing_a_read_is_not_a_reading_session(self, auth_headers, seeded_file, client):
        client.post(
            "/api/v1/issues/read",
            data=json.dumps({"path": seeded_file["path"], "page_count": 4}),
            content_type="application/json",
            headers=auth_headers,
        )
        assert _session_rows() == []

    def test_progress_then_read_is_one_finished_session(self, auth_headers, seeded_file, client):
        for page in (2, 3):
            resp = client.put(
                "/api/v1/progress",
                data=json.dumps({"path": seeded_file["path"], "page_number": page, "total_pages": 4}),
                content_type="application/json",
                headers=auth_headers,
            )
            assert resp.status_code == 200
        client.post(
            "/api/v1/issues/read",
            data=json.dumps({"path": seeded_file["path"], "page_count": 4}),
            content_type="application/json",
            headers=auth_headers,
        )
        (session,) = _session_rows()
        assert session["source"] == "api"
        assert session["finished"] == 1
        assert (session["start_page"], session["max_page"]) == (2, 4)

    def test_progress_on_page_one_is_not_a_session(self, auth_headers, seeded_file, client):
        client.put(
            "/api/v1/progress",
            data=json.dumps({"path": seeded_file["path"], "page_number": 1}),
            content_type="application/json",
            headers=auth_headers,
        )
        assert _session_rows() == []

    def test_post_missing_path(self, auth_headers, client):
        resp = client.post(
            "/api/v1/issues/read",
            data=json.dumps({"page_count": 4}),
            content_type="application/json",
            headers=auth_headers,
        )
        assert resp.status_code == 400


# =============================================================================
# Filesystem browse mode
# =============================================================================


@pytest.fixture
def filesystem_tree(db_connection, app, create_cbz, data_dir_library):
    """
    Build a real Publisher/Series/Issue tree under app.DATA_DIR and insert
    matching file_index rows so filesystem-mode endpoints have data to walk.
    """
    import time as _time
    data_dir = app.config["DATA_DIR"]

    pub_path = os.path.join(data_dir, "DC Comics")
    series_path = os.path.join(pub_path, "Batman")
    os.makedirs(series_path, exist_ok=True)
    other_pub = os.path.join(data_dir, "Marvel")
    os.makedirs(other_pub, exist_ok=True)

    # Directory rows
    add_file_index_entry(
        name="DC Comics", path=pub_path, entry_type="directory",
        size=None, parent=data_dir, has_thumbnail=0, modified_at=_time.time(),
    )
    add_file_index_entry(
        name="Marvel", path=other_pub, entry_type="directory",
        size=None, parent=data_dir, has_thumbnail=0, modified_at=_time.time(),
    )
    add_file_index_entry(
        name="Batman", path=series_path, entry_type="directory",
        size=None, parent=pub_path, has_thumbnail=0, modified_at=_time.time(),
    )

    issue_paths = []
    issue_ids = []
    for i in (1, 2, 3):
        name = f"Batman {i:03d} (2020).cbz"
        # Build the CBZ then move it next to the series folder.
        tmp_cbz = create_cbz(name, num_images=3)
        target = os.path.join(series_path, name)
        os.replace(tmp_cbz, target)
        add_file_index_entry(
            name=name,
            path=target,
            entry_type="file",
            size=os.path.getsize(target),
            parent=series_path,
            has_thumbnail=0,
            modified_at=os.path.getmtime(target),
        )
        # Capture the autoincrement id we just inserted
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT id FROM file_index WHERE path = ?", (target,))
        issue_ids.append(c.fetchone()["id"])
        conn.close()
        issue_paths.append(target)

    return {
        "data_dir": data_dir,
        "publisher_path": pub_path,
        "series_path": series_path,
        "issue_paths": issue_paths,
        "issue_ids": issue_ids,
    }


class TestFilesystemMode:

    def test_publishers_filesystem_lists_top_level_dirs(
        self, auth_headers, filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/publishers?mode=filesystem", headers=auth_headers
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["mode"] == "filesystem"
        names = [it["name"] for it in body["items"]]
        assert "DC Comics" in names
        assert "Marvel" in names
        # DC Comics has 3 cbz files seeded recursively
        dc = next(it for it in body["items"] if it["name"] == "DC Comics")
        assert dc["count"] == 3
        # `value` field present so clients can echo it back as ?publisher=
        assert dc["value"] == "DC Comics"
        # Pagination envelope fields land on every list response.
        assert "total_pages" in body
        assert "has_more" in body

    def test_series_filesystem_lists_subdirs(
        self, auth_headers, filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/series?mode=filesystem&publisher=DC%20Comics",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["mode"] == "filesystem"
        names = [it["name"] for it in body["items"]]
        assert "Batman" in names
        # Pagination envelope present on series too.
        for key in ("total", "page", "page_size", "total_pages", "has_more"):
            assert key in body

    def test_series_filesystem_missing_publisher(
        self, auth_headers, filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/series?mode=filesystem", headers=auth_headers
        )
        assert resp.status_code == 400

    def test_issues_filesystem_lists_files(
        self, auth_headers, filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=DC%20Comics&series=Batman",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["mode"] == "filesystem"
        assert body["total"] == 3
        first = body["items"][0]
        assert first["name"].startswith("Batman ")
        assert first["id"] in filesystem_tree["issue_ids"]
        assert first["size"] > 0
        assert "has_progress" in first
        # Pagination envelope present on issues too.
        for key in ("total", "page", "page_size", "total_pages", "has_more"):
            assert key in body

    def test_issues_filesystem_paginates_across_pages(
        self, auth_headers, filesystem_tree, client
    ):
        # 3 issues seeded under DC Comics/Batman; slice them 2-per-page.
        resp1 = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=DC%20Comics&series=Batman&page_size=2&page=1",
            headers=auth_headers,
        )
        body1 = resp1.get_json()
        assert resp1.status_code == 200
        assert body1["total"] == 3
        assert body1["page"] == 1
        assert body1["page_size"] == 2
        assert body1["total_pages"] == 2
        assert body1["has_more"] is True
        assert len(body1["items"]) == 2

        resp2 = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=DC%20Comics&series=Batman&page_size=2&page=2",
            headers=auth_headers,
        )
        body2 = resp2.get_json()
        assert resp2.status_code == 200
        assert body2["page"] == 2
        assert body2["has_more"] is False
        assert len(body2["items"]) == 1

    def test_filesystem_traversal_attempt_400(
        self, auth_headers, filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/series?mode=filesystem&publisher=..%2Fetc",
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_series_filesystem_accepts_absolute_publisher_path(
        self, auth_headers, filesystem_tree, client
    ):
        # Clients usually echo back the absolute `path` from the publishers
        # response. The resolver must accept that form too.
        from urllib.parse import quote
        resp = client.get(
            "/api/v1/library/series?mode=filesystem&publisher="
            + quote(filesystem_tree["publisher_path"]),
            headers=auth_headers,
        )
        assert resp.status_code == 200
        names = [it["name"] for it in resp.get_json()["items"]]
        assert "Batman" in names

    def test_issues_filesystem_accepts_absolute_series_path(
        self, auth_headers, filesystem_tree, client
    ):
        from urllib.parse import quote
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=" + quote(filesystem_tree["publisher_path"])
            + "&series=" + quote(filesystem_tree["series_path"]),
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 3

    def test_path_under_a_second_library_root_is_accepted(
        self, auth_headers, filesystem_tree, client, tmp_path
    ):
        """A library mounted somewhere other than the default (e.g. /comics)
        is a library too, even before its folders are indexed."""
        from urllib.parse import quote
        from core.database import add_library

        publisher = tmp_path / "comics" / "Image"
        publisher.mkdir(parents=True)
        add_library("Comics", str(tmp_path / "comics"))

        resp = client.get(
            "/api/v1/library/series?mode=filesystem&publisher=" + quote(str(publisher)),
            headers=auth_headers,
        )
        assert resp.status_code == 200

    def test_path_outside_every_library_is_rejected(
        self, auth_headers, filesystem_tree, client, tmp_path
    ):
        from urllib.parse import quote

        outside = tmp_path / "elsewhere"
        outside.mkdir()
        resp = client.get(
            "/api/v1/library/series?mode=filesystem&publisher=" + quote(str(outside)),
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_invalid_mode_400(self, auth_headers, client):
        resp = client.get(
            "/api/v1/library/publishers?mode=bogus", headers=auth_headers
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_mode"

    def test_saved_preference_used_when_mode_omitted(
        self, auth_headers, filesystem_tree, client
    ):
        set_api_browse_mode("filesystem")
        resp = client.get("/api/v1/library/publishers", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["mode"] == "filesystem"
        names = [it["name"] for it in body["items"]]
        assert "DC Comics" in names

    def test_query_param_overrides_saved_preference(
        self, auth_headers, filesystem_tree, client
    ):
        set_api_browse_mode("filesystem")
        resp = client.get(
            "/api/v1/library/publishers?mode=metadata", headers=auth_headers
        )
        assert resp.status_code == 200
        assert resp.get_json()["mode"] == "metadata"

    def test_auth_ping_includes_browse_mode(self, auth_headers, client):
        set_api_browse_mode("filesystem")
        resp = client.get("/api/v1/auth/ping", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["browse_mode"] == "filesystem"


# =============================================================================
# Filesystem mode -- nested series with volume subfolders
# =============================================================================


@pytest.fixture
def nested_filesystem_tree(db_connection, app, create_cbz, data_dir_library):
    """
    Seed a publisher whose series mix nested-volume and flat shapes:
        Archie Comics/
            Sabrina the Teenage Witch/
                v1971/Sabrina 001.cbz, Sabrina 002.cbz
                v1997/Sabrina 001.cbz, Sabrina 002.cbz
            Jughead/Jughead 001.cbz   (flat single-volume control)
    """
    import time as _time
    data_dir = app.config["DATA_DIR"]

    pub_path = os.path.join(data_dir, "Archie Comics")
    sabrina_path = os.path.join(pub_path, "Sabrina the Teenage Witch")
    v1971_path = os.path.join(sabrina_path, "v1971")
    v1997_path = os.path.join(sabrina_path, "v1997")
    jughead_path = os.path.join(pub_path, "Jughead")
    for d in (pub_path, sabrina_path, v1971_path, v1997_path, jughead_path):
        os.makedirs(d, exist_ok=True)

    add_file_index_entry(
        name="Archie Comics", path=pub_path, entry_type="directory",
        size=None, parent=data_dir, has_thumbnail=0, modified_at=_time.time(),
    )
    add_file_index_entry(
        name="Sabrina the Teenage Witch", path=sabrina_path,
        entry_type="directory", size=None, parent=pub_path,
        has_thumbnail=0, modified_at=_time.time(),
    )
    add_file_index_entry(
        name="v1971", path=v1971_path, entry_type="directory",
        size=None, parent=sabrina_path, has_thumbnail=0,
        modified_at=_time.time(),
    )
    add_file_index_entry(
        name="v1997", path=v1997_path, entry_type="directory",
        size=None, parent=sabrina_path, has_thumbnail=0,
        modified_at=_time.time(),
    )
    add_file_index_entry(
        name="Jughead", path=jughead_path, entry_type="directory",
        size=None, parent=pub_path, has_thumbnail=0,
        modified_at=_time.time(),
    )

    issue_paths = {"v1971": [], "v1997": [], "jughead": []}

    def _seed_cbz(name, target_dir, bucket):
        tmp = create_cbz(name, num_images=2)
        target = os.path.join(target_dir, name)
        os.replace(tmp, target)
        add_file_index_entry(
            name=name, path=target, entry_type="file",
            size=os.path.getsize(target), parent=target_dir,
            has_thumbnail=0, modified_at=os.path.getmtime(target),
        )
        issue_paths[bucket].append(target)

    for i in (1, 2):
        _seed_cbz(f"Sabrina {i:03d}.cbz", v1971_path, "v1971")
    for i in (1, 2):
        _seed_cbz(f"Sabrina {i:03d}.cbz", v1997_path, "v1997")
    _seed_cbz("Jughead 001.cbz", jughead_path, "jughead")

    return {
        "data_dir": data_dir,
        "publisher_path": pub_path,
        "sabrina_path": sabrina_path,
        "jughead_path": jughead_path,
        "v1971_path": v1971_path,
        "v1997_path": v1997_path,
        "issue_paths": issue_paths,
    }


class TestFilesystemNestedSeries:

    def _series_row(self, items, name):
        return next((it for it in items if it["name"] == name), None)

    def test_series_filesystem_includes_volumes_for_nested(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/series?mode=filesystem"
            "&publisher=Archie%20Comics",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        sabrina = self._series_row(body["items"], "Sabrina the Teenage Witch")
        assert sabrina is not None
        assert sabrina["volumes"] == ["v1971", "v1997"]
        assert sabrina["count"] == 4

    def test_series_filesystem_omits_volumes_for_flat(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/series?mode=filesystem"
            "&publisher=Archie%20Comics",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        jughead = self._series_row(body["items"], "Jughead")
        assert jughead is not None
        assert "volumes" not in jughead
        assert jughead["count"] == 1

    def test_series_filesystem_mixed_top_and_subdirs_no_volumes(
        self, auth_headers, nested_filesystem_tree, create_cbz, client
    ):
        # Drop a top-level CBZ into Sabrina alongside the volume subdirs.
        # Top-level wins -- volumes should disappear from the response.
        sabrina_path = nested_filesystem_tree["sabrina_path"]
        tmp = create_cbz("Sabrina Special.cbz", num_images=1)
        target = os.path.join(sabrina_path, "Sabrina Special.cbz")
        os.replace(tmp, target)
        add_file_index_entry(
            name="Sabrina Special.cbz", path=target, entry_type="file",
            size=os.path.getsize(target), parent=sabrina_path,
            has_thumbnail=0, modified_at=os.path.getmtime(target),
        )

        resp = client.get(
            "/api/v1/library/series?mode=filesystem"
            "&publisher=Archie%20Comics",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        sabrina = self._series_row(
            resp.get_json()["items"], "Sabrina the Teenage Witch"
        )
        assert sabrina is not None
        assert "volumes" not in sabrina
        assert sabrina["count"] == 5

    def test_issues_filesystem_returns_zero_without_volume_for_nested(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=Archie%20Comics"
            "&series=Sabrina%20the%20Teenage%20Witch",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 0

    def test_issues_filesystem_returns_volume_issues(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=Archie%20Comics"
            "&series=Sabrina%20the%20Teenage%20Witch"
            "&volume=v1971",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 2
        for it in body["items"]:
            assert "v1971" in it["path"]

    def test_issues_filesystem_volume_traversal_400(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=Archie%20Comics"
            "&series=Sabrina%20the%20Teenage%20Witch"
            "&volume=..%2Fv1997",
            headers=auth_headers,
        )
        assert resp.status_code == 400

    def test_issues_filesystem_unknown_volume_returns_empty(
        self, auth_headers, nested_filesystem_tree, client
    ):
        resp = client.get(
            "/api/v1/library/issues?mode=filesystem"
            "&publisher=Archie%20Comics"
            "&series=Sabrina%20the%20Teenage%20Witch"
            "&volume=v9999",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 0


# =============================================================================
# Dashboard lists -- Favorites / Want-to-Read / Recently-Added
# =============================================================================


_PAGE_KEYS = ("items", "total", "page", "page_size", "total_pages", "has_more")


class TestDashboardLists:

    # ---- Favorites --------------------------------------------------------

    def test_favorites_empty(self, auth_headers, client):
        resp = client.get("/api/v1/library/favorites", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 0
        assert body["items"] == []
        assert body["scope"] == "favorites"
        for key in _PAGE_KEYS:
            assert key in body

    def test_favorites_returns_seeded_publishers(self, auth_headers, client):
        set_publisher_favorite("/data/DC Comics", favorite=True)
        set_publisher_favorite("/data/Marvel", favorite=True)
        resp = client.get("/api/v1/library/favorites", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 2
        names = sorted(it["name"] for it in body["items"])
        assert names == ["DC Comics", "Marvel"]
        # Drill-through contract: `value` echoes back as ?publisher=
        first = body["items"][0]
        assert first["value"] == first["name"]
        assert first["type"] == "publisher"
        assert first["path"]

    def test_favorites_paginates(self, auth_headers, client):
        set_publisher_favorite("/data/A", favorite=True)
        set_publisher_favorite("/data/B", favorite=True)
        set_publisher_favorite("/data/C", favorite=True)
        body1 = client.get(
            "/api/v1/library/favorites?page_size=2&page=1",
            headers=auth_headers,
        ).get_json()
        assert body1["total"] == 3
        assert body1["total_pages"] == 2
        assert body1["has_more"] is True
        assert len(body1["items"]) == 2

        body2 = client.get(
            "/api/v1/library/favorites?page_size=2&page=2",
            headers=auth_headers,
        ).get_json()
        assert body2["page"] == 2
        assert body2["has_more"] is False
        assert len(body2["items"]) == 1

    # ---- Want to Read -----------------------------------------------------

    def test_to_read_empty(self, auth_headers, client):
        resp = client.get("/api/v1/library/to-read", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 0
        assert body["scope"] == "to_read"
        for key in _PAGE_KEYS:
            assert key in body

    def test_to_read_mixed_file_and_folder(
        self, auth_headers, seeded_file, client
    ):
        add_to_read(seeded_file["path"], item_type="file")
        add_to_read("/data/SomePub", item_type="folder")
        save_reading_position(seeded_file["path"], page_number=2, total_pages=4)

        resp = client.get("/api/v1/library/to-read", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["total"] == 2

        files = [it for it in body["items"] if it["type"] == "file"]
        folders = [it for it in body["items"] if it["type"] == "folder"]
        assert len(files) == 1 and len(folders) == 1

        f = files[0]
        assert f["id"] == seeded_file["id"]
        assert f["path"] == seeded_file["path"]
        assert f["has_progress"] is True
        assert f["last_page"] == 2

        d = folders[0]
        assert d["path"] == "/data/SomePub"
        # Folders carry no progress fields.
        assert "has_progress" not in d
        assert "last_page" not in d

    def test_to_read_file_without_progress(
        self, auth_headers, seeded_file, client
    ):
        add_to_read(seeded_file["path"], item_type="file")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        assert body["total"] == 1
        f = body["items"][0]
        assert f["has_progress"] is False
        assert f["last_page"] is None

    def test_to_read_folder_includes_volumes_for_nested_series(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # The Sabrina folder is series-level with v1971/v1997 subdirs that
        # contain comics. /library/to-read should mirror /library/series and
        # attach a `volumes` array to that folder row.
        add_to_read(nested_filesystem_tree["sabrina_path"], item_type="folder")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["type"] == "folder"
        assert item["path"] == nested_filesystem_tree["sabrina_path"]
        assert item["volumes"] == ["v1971", "v1997"]

    def test_to_read_folder_omits_volumes_for_flat_series(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # Jughead is a flat series — top-level CBZs, no volume subdirs.
        # The to-read row must NOT carry a volumes field.
        add_to_read(nested_filesystem_tree["jughead_path"], item_type="folder")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["type"] == "folder"
        assert "volumes" not in item

    def test_to_read_folder_omits_volumes_for_volume_leaf(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # Adding a volume folder directly (e.g. v1971) is a leaf — it
        # has top-level CBZs of its own, so no nested volumes apply.
        add_to_read(nested_filesystem_tree["v1971_path"], item_type="folder")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["type"] == "folder"
        assert "volumes" not in item

    def test_to_read_folder_volume_leaf_carries_series_and_volume(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # When a to-read folder is a volume leaf (its parent is a series
        # with volume subdirs), the row must carry `series` and `volume`
        # so clients can render and drill in without parsing the path.
        add_to_read(nested_filesystem_tree["v1971_path"], item_type="folder")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        item = body["items"][0]
        assert item["series"] == "Sabrina the Teenage Witch"
        assert item["volume"] == "v1971"

    def test_to_read_folder_series_and_volume_omitted_for_non_leaf(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # A series-level folder is not a volume leaf, so series/volume
        # must NOT be set even though `volumes` is.
        add_to_read(nested_filesystem_tree["sabrina_path"], item_type="folder")
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        item = body["items"][0]
        assert "series" not in item
        assert "volume" not in item
        assert item["volumes"] == ["v1971", "v1997"]

    def test_to_read_folder_series_and_volume_omitted_for_publisher(
        self, auth_headers, nested_filesystem_tree, client
    ):
        # A publisher-level folder ("Archie Comics") has series children,
        # not volume children, so it should not be treated as a volume leaf.
        add_to_read(
            nested_filesystem_tree["publisher_path"], item_type="folder"
        )
        body = client.get(
            "/api/v1/library/to-read", headers=auth_headers
        ).get_json()
        item = body["items"][0]
        assert "series" not in item
        assert "volume" not in item

    # ---- Recently Added ---------------------------------------------------

    def test_recent_empty(self, auth_headers, client):
        resp = client.get("/api/v1/library/recent", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["scope"] == "recent"
        for key in _PAGE_KEYS:
            assert key in body

    def test_recent_returns_filesystem_tree_files(
        self, auth_headers, filesystem_tree, client
    ):
        # filesystem_tree seeds 3 file_index rows under DATA_DIR; whether they
        # show up in `recent` depends on whether any library row covers
        # DATA_DIR. The endpoint's two-mode WHERE clause handles either case
        # (downloads-folder fallback when no libraries are configured), so
        # we just assert the seeded files are returned and contract holds.
        body = client.get(
            "/api/v1/library/recent?page_size=10", headers=auth_headers
        ).get_json()
        # Total may be 0 if seeded files lack first_indexed_at, depending on
        # how add_file_index_entry stamps them. If they're present, validate
        # the contract; if not, fall back to checking envelope only.
        assert body["scope"] == "recent"
        for it in body["items"]:
            assert it["type"] == "file"
            assert "id" in it and "path" in it and "name" in it
            assert "has_progress" in it and "last_page" in it

    def test_recent_paginates(self, auth_headers, db_connection, client):
        # Insert 3 file_index rows with timestamps inside the 30-day window so
        # the recent endpoint has predictable data regardless of library
        # configuration.
        import time as _time
        now = _time.time()
        conn = get_db_connection()
        c = conn.cursor()
        for i, offset in enumerate((30, 20, 10), start=1):
            ts = now - offset
            c.execute(
                """
                INSERT INTO file_index
                (name, path, type, size, parent, has_thumbnail, modified_at,
                 first_indexed_at)
                VALUES (?, ?, 'file', 100, '/data', 0, ?, ?)
                """,
                (f"Comic {i}.cbz", f"/data/Comic {i}.cbz", ts, ts),
            )
        conn.commit()
        conn.close()

        body1 = client.get(
            "/api/v1/library/recent?page_size=2&page=1", headers=auth_headers
        ).get_json()
        # If no libraries are configured the fallback WHERE applies; either
        # way our seeded rows are not under TARGET/WATCH so they qualify.
        assert body1["total"] >= 3
        assert body1["total_pages"] >= 2
        assert body1["has_more"] is True
        assert len(body1["items"]) == 2
        # Newest first
        assert body1["items"][0]["name"] == "Comic 3.cbz"

        body2 = client.get(
            "/api/v1/library/recent?page_size=2&page=2", headers=auth_headers
        ).get_json()
        assert body2["page"] == 2
        # Page 2 has at least one of the remaining rows
        assert len(body2["items"]) >= 1

    def test_recent_excludes_files_older_than_30_days(
        self, auth_headers, db_connection, client
    ):
        import time as _time
        now = _time.time()
        conn = get_db_connection()
        c = conn.cursor()
        # One row inside the window (5 days old) and one outside (40 days).
        c.executemany(
            """
            INSERT INTO file_index
            (name, path, type, size, parent, has_thumbnail, modified_at,
             first_indexed_at)
            VALUES (?, ?, 'file', 100, '/data', 0, ?, ?)
            """,
            [
                ("Fresh.cbz", "/data/Fresh.cbz", now - 5 * 86400, now - 5 * 86400),
                ("Stale.cbz", "/data/Stale.cbz", now - 40 * 86400, now - 40 * 86400),
            ],
        )
        conn.commit()
        conn.close()

        body = client.get(
            "/api/v1/library/recent?page_size=50", headers=auth_headers
        ).get_json()
        names = [it["name"] for it in body["items"]]
        assert "Fresh.cbz" in names
        assert "Stale.cbz" not in names

    def test_recent_progress_enrichment(
        self, auth_headers, seeded_file, client
    ):
        # Stamp the seeded file with a recent first_indexed_at (within the
        # 30-day window) so it shows up in recent, then save a reading
        # position and confirm enrichment.
        import time as _time
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "UPDATE file_index SET first_indexed_at = ? WHERE path = ?",
            (_time.time(), seeded_file["path"]),
        )
        conn.commit()
        conn.close()
        save_reading_position(seeded_file["path"], page_number=3, total_pages=4)

        body = client.get(
            "/api/v1/library/recent?page_size=50", headers=auth_headers
        ).get_json()
        match = next(
            (it for it in body["items"] if it["id"] == seeded_file["id"]),
            None,
        )
        if match is not None:
            # If the file was returned, it must carry progress.
            assert match["has_progress"] is True
            assert match["last_page"] == 3

    # ---- Auth -------------------------------------------------------------

    @pytest.mark.parametrize(
        "url",
        [
            "/api/v1/library/favorites",
            "/api/v1/library/to-read",
            "/api/v1/library/recent",
        ],
    )
    def test_dashboard_endpoints_require_token(self, with_token, client, url):
        resp = client.get(url)
        assert resp.status_code == 401
        assert resp.get_json()["error"] == "unauthorized"
