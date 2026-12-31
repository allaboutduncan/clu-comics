"""
PR2: RBAC enforcement + admin user management.

Covers the centralized route policy (required_role_for_request), the per-role
403 matrix through the real before_app_request gate, the /api/admin/users CRUD
surface, and first-run owner setup.
"""
import pytest

from core.auth import required_role_for_request
from core.database import (
    adopt_env_credentials_for_placeholder_owner,
    count_users,
    count_owners_who_can_sign_in,
    create_user,
    delete_user,
    get_db_connection,
    get_owner_user,
    get_user_by_username,
    list_users,
    seed_owner_if_needed,
    update_user,
    verify_password,
)


def _login(client, username, password):
    return client.post("/login", data={"username": username, "password": password})


# ---------------------------------------------------------------------------
# Policy classification (unit-level, via a request context)
# ---------------------------------------------------------------------------
class TestRolePolicy:
    @pytest.mark.parametrize("method,path,expected", [
        ("GET", "/", "reader"),
        ("GET", "/collection", "reader"),
        ("GET", "/api/libraries", "reader"),          # browsing libraries
        ("POST", "/api/favorites/toggle", "reader"),  # personal data write
        ("POST", "/api/mark-comic-read", "reader"),    # reader records own reads
        ("POST", "/api/browse-thumbnails", "reader"),  # read-only batch (POST body)
        ("POST", "/api/browse-metadata", "reader"),    # read-only batch (POST body)
        ("GET", "/api/continue-reading", "reader"),
        # Insights: a Reader sees their own summary and sets their own goal.
        ("GET", "/api/reading-insights/summary", "reader"),
        ("GET", "/api/reading-insights/clock", "reader"),
        ("GET", "/api/reading-insights/constellation", "reader"),
        ("GET", "/api/reading-insights/day/2024-06-10", "reader"),
        ("POST", "/api/account/reading-goal", "reader"),
        ("POST", "/api/account/wrapped-style", "reader"),
        # Bookmarking a reading list is personal data. These live under
        # /api/favorites precisely so _READER_WRITE_PREFIXES classifies them as
        # reader-writable; moving them under /api/reading-lists/* would fall
        # through to the "mutation → clerk" default and 403 every Reader.
        ("GET", "/api/favorites/to-read/reading-lists", "reader"),
        ("POST", "/api/favorites/to-read/reading-lists", "reader"),
        ("DELETE", "/api/favorites/to-read/reading-lists", "reader"),
        ("POST", "/rename", "clerk"),                 # default: mutation → clerk
        ("DELETE", "/api/delete-file", "clerk"),
        ("GET", "/api/getcomics/search", "clerk"),    # clerk-only read area
        # Backs the clerk-only /releases page; must not be reader-visible.
        ("POST", "/api/releases/publishers", "clerk"),
        ("POST", "/api/bulk-metadata/start", "clerk"),
        # Clerk-only browser pages (hidden from Readers in the nav + blocked by
        # direct URL). Enumerated so a Reader can't reach them via GET.
        ("GET", "/files", "clerk"),
        ("GET", "/pull-list", "clerk"),
        ("GET", "/releases", "clerk"),
        ("GET", "/wanted", "clerk"),
        ("GET", "/status", "clerk"),
        ("GET", "/weekly-packs", "clerk"),
        ("GET", "/series-search", "clerk"),
        ("GET", "/publishers", "clerk"),
        ("GET", "/metadata/history", "clerk"),
        ("GET", "/source-wall", "clerk"),
        # Logs viewer + raw log data are clerk-only (can expose system info).
        ("GET", "/logs", "clerk"),
        ("GET", "/logs/tail", "clerk"),
        ("GET", "/app-logs", "clerk"),
        ("GET", "/mon-logs", "clerk"),
        # The File Manager's Downloads listing (WATCH/TARGET) backs a Clerk page.
        ("GET", "/list-downloads", "clerk"),
        # Self-service API tokens: a user manages their OWN tokens at any role.
        ("GET", "/account", "reader"),
        ("GET", "/api/account/tokens", "reader"),
        ("POST", "/api/account/tokens", "reader"),
        ("DELETE", "/api/account/tokens/5", "reader"),
        # Per-user personalization. These live under /api/account/ precisely so
        # _READER_WRITE_PREFIXES classifies them as reader-writable; a rename to
        # e.g. /api/settings/* would silently 403 every Reader.
        ("POST", "/api/account/appearance", "reader"),
        ("POST", "/api/account/dashboard", "reader"),
        ("POST", "/api/account/page-width", "reader"),
        # The CBZ editor: opening renames and extracts the archive, so /edit
        # is a POST and needs the same Clerk write role as /save.
        ("POST", "/edit", "clerk"),
        ("POST", "/save", "clerk"),
        ("GET", "/config", "owner"),
        # The site-default page width is in routes/auth.py, but its path is
        # what makes it owner-only.
        ("POST", "/api/config/page-width", "owner"),
        ("POST", "/api/config/file-processing", "owner"),
        ("POST", "/api/config/folder-paths", "owner"),
        ("GET", "/api/database/stats", "owner"),
        # Local ComicVine DB auto-update. These live under /api/providers, not
        # /api/preferences, precisely so the owner prefix covers them: the
        # generic preference route is not on that list (it gates per key, via
        # core.settings.PREFERENCE_WRITE_ROLES), and a Clerk must not be able
        # to switch on a site-wide 541 MB download.
        ("GET", "/api/providers/comicvine_sqlite/update-status", "owner"),
        ("POST", "/api/providers/comicvine_sqlite/auto-update", "owner"),
        ("POST", "/api/providers/comicvine_sqlite/update", "owner"),
        # The destructive ones. These are owner-only by path prefix, not by a
        # decorator, so a new endpoint inherits the gate -- which is exactly
        # why it is worth asserting that the prefix really does cover them.
        ("POST", "/api/database/compact", "owner"),
        ("POST", "/api/database/salvage", "owner"),
        ("POST", "/api/database/salvage/apply", "owner"),
        ("POST", "/api/database/checkpoint", "owner"),
        ("GET", "/api/database/health", "owner"),
        ("GET", "/api/setup/preflight", "owner"),
        ("GET", "/api/admin/users", "owner"),
        ("POST", "/api/libraries", "owner"),          # library CRUD → owner
        ("DELETE", "/api/publishers/10", "owner"),
        ("GET", "/users", "owner"),
        # Library Health: the page and its API are both owner-only, and
        # /api/problem-files is NOT covered by the /api/config/ prefix.
        ("GET", "/library-health", "owner"),
        ("GET", "/problem-files", "owner"),           # old URL, redirects
        ("GET", "/api/problem-files", "owner"),
        ("POST", "/api/problem-files/retry", "owner"),
        ("POST", "/api/problem-files/delete", "owner"),
        ("POST", "/api/problem-files/bulk/delete-check", "owner"),
        ("POST", "/api/problem-files/replace", "owner"),
        ("POST", "/api/problem-files/replacements/apply", "owner"),
        # Download client / indexer configuration holds credentials and is
        # managed only from /config and /setup, both owner-only.
        ("GET", "/api/download-clients", "owner"),
        ("POST", "/api/download-clients/sabnzbd/config", "owner"),
        ("POST", "/api/download-clients/sabnzbd/test", "owner"),
        ("GET", "/api/indexers", "owner"),
        ("POST", "/api/indexers/test", "owner"),
        # ...except the two routes Clerk pages call.
        ("GET", "/api/download-clients/sources", "clerk"),
        ("POST", "/api/download-clients/downloads/clear", "clerk"),
        ("POST", "/api/usenet/search", "clerk"),
        ("POST", "/api/dcpp/grab", "clerk"),
    ])
    def test_required_role(self, app, method, path, expected):
        with app.test_request_context(path, method=method):
            assert required_role_for_request() == expected


# ---------------------------------------------------------------------------
# End-to-end 403 matrix through the auth gate
# ---------------------------------------------------------------------------
class TestRbacMatrix:
    @pytest.fixture(autouse=True)
    def _users(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("clerk", password="clerkpass", role="clerk")
        create_user("reader", password="readerpass", role="reader")
        yield

    # Reader
    def test_reader_can_browse(self, client):
        _login(client, "reader", "readerpass")
        assert client.get("/").status_code == 200

    def test_reader_denied_owner_page(self, client):
        _login(client, "reader", "readerpass")
        # HTML owner page → redirect home with a flash (not a 403 body).
        assert client.get("/config").status_code == 302

    def test_reader_denied_admin_api(self, client):
        _login(client, "reader", "readerpass")
        assert client.get("/api/admin/users").status_code == 403

    def test_reader_denied_clerk_mutation(self, client):
        _login(client, "reader", "readerpass")
        assert client.delete("/api/delete-file").status_code == 403

    def test_reader_can_batch_fetch_folder_thumbnails(self, client):
        # Regression for #446: folder thumbnails load lazily via this read-only
        # POST endpoint. RBAC must not treat it as a clerk mutation, or the
        # thumbnails silently fail to render for non-admin users.
        _login(client, "reader", "readerpass")
        resp = client.post("/api/browse-thumbnails", json={"paths": ["/data"]})
        assert resp.status_code != 403

    def test_reader_can_batch_fetch_folder_metadata(self, client):
        _login(client, "reader", "readerpass")
        resp = client.post("/api/browse-metadata", json={"paths": ["/data"]})
        assert resp.status_code != 403

    def test_reader_can_mark_comic_read(self, client):
        # Regression for #448: a Reader must be able to record their own reads,
        # or "On the Stack" (next-unread-per-series) can never populate for them.
        _login(client, "reader", "readerpass")
        resp = client.post("/api/mark-comic-read", json={"path": "/data/x.cbz"})
        assert resp.status_code != 403

    @pytest.mark.parametrize("path", [
        "/files", "/pull-list", "/releases", "/wanted", "/status",
        "/weekly-packs", "/series-search", "/publishers", "/metadata/history",
        "/source-wall", "/logs", "/logs/tail", "/app-logs", "/mon-logs",
    ])
    def test_reader_denied_clerk_pages(self, client, path):
        # Clerk-only pages: a Reader hitting them by URL is redirected home
        # (HTML deny → 302), never allowed to render the page. Logs are here
        # because raw app/monitor logs can expose system info.
        _login(client, "reader", "readerpass")
        assert client.get(path).status_code == 302

    def test_clerk_allowed_logs(self, client):
        _login(client, "clerk", "clerkpass")
        # Clerk reaches the logs page and the raw log-tail data (never denied).
        assert client.get("/logs").status_code == 200
        assert client.get("/logs/tail").status_code != 302

    # Clerk
    def test_clerk_allowed_clerk_page(self, client):
        # A Clerk reaches the handler (here a simple stub → 200), never 403/redirect.
        _login(client, "clerk", "clerkpass")
        assert client.get("/status").status_code == 200

    def test_clerk_can_browse(self, client):
        _login(client, "clerk", "clerkpass")
        assert client.get("/").status_code == 200

    def test_clerk_allowed_clerk_mutation(self, client):
        _login(client, "clerk", "clerkpass")
        # Allowed by RBAC → reaches the handler (which may 400/500), never 403.
        assert client.delete("/api/delete-file").status_code != 403

    def test_clerk_denied_owner_api(self, client):
        _login(client, "clerk", "clerkpass")
        assert client.get("/api/admin/users").status_code == 403

    def test_clerk_denied_config(self, client):
        _login(client, "clerk", "clerkpass")
        assert client.get("/config").status_code == 302

    # Owner
    def test_owner_allowed_admin_api(self, client):
        _login(client, "owner", "ownerpass")
        assert client.get("/api/admin/users").status_code == 200

    def test_owner_allowed_config(self, client):
        _login(client, "owner", "ownerpass")
        assert client.get("/config").status_code == 200

    def test_unauthenticated_redirected(self, client):
        r = client.get("/api/admin/users")
        # JSON namespace → 401, not an HTML redirect.
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# Admin user-management API
# ---------------------------------------------------------------------------
class TestAdminUserApi:
    @pytest.fixture(autouse=True)
    def _owner_and_login(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("second", password="secondpass", role="reader")
        yield

    def test_list_users(self, client):
        _login(client, "owner", "ownerpass")
        data = client.get("/api/admin/users").get_json()
        assert data["success"] is True
        assert {u["username"] for u in data["users"]} == {"owner", "second"}
        assert "libraries" in data

    def test_create_user_with_library_grant(self, client, db_connection):
        from tests.factories.db_factories import create_library
        lib = create_library(name="A", path="/data/a")
        _login(client, "owner", "ownerpass")
        resp = client.post("/api/admin/users", json={
            "username": "newclerk", "password": "pw", "role": "clerk",
            "library_ids": [lib],
        })
        assert resp.status_code == 201
        user = resp.get_json()["user"]
        assert user["role"] == "clerk"
        assert user["library_ids"] == [lib]

    def test_create_and_update_folder_grants(self, client, db_connection):
        import os
        from tests.factories.db_factories import create_library
        lib = create_library(name="A", path="/data/a")
        _login(client, "owner", "ownerpass")
        resp = client.post("/api/admin/users", json={
            "username": "folderuser", "password": "pw", "role": "reader",
            "library_ids": [lib], "folder_paths": ["/data/a/X"],
        })
        assert resp.status_code == 201
        assert resp.get_json()["user"]["folder_paths"] == [os.path.normpath("/data/a/X")]

        uid = get_user_by_username("folderuser")["id"]
        resp = client.put(f"/api/admin/users/{uid}",
                          json={"folder_paths": ["/data/a/Y"]})
        assert resp.status_code == 200
        assert resp.get_json()["user"]["folder_paths"] == [os.path.normpath("/data/a/Y")]

    def test_create_duplicate_username_conflicts(self, client):
        _login(client, "owner", "ownerpass")
        resp = client.post("/api/admin/users", json={
            "username": "owner", "password": "pw", "role": "reader",
        })
        assert resp.status_code == 409

    def test_create_requires_password(self, client):
        _login(client, "owner", "ownerpass")
        resp = client.post("/api/admin/users", json={"username": "x", "role": "reader"})
        assert resp.status_code == 400

    def test_update_role_and_password(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("second")["id"]
        resp = client.put(f"/api/admin/users/{uid}", json={
            "role": "clerk", "password": "changed",
        })
        assert resp.status_code == 200
        assert resp.get_json()["user"]["role"] == "clerk"
        assert verify_password("second", "changed")

    def test_update_username(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("second")["id"]
        resp = client.put(f"/api/admin/users/{uid}", json={"username": "renamed"})
        assert resp.status_code == 200
        assert resp.get_json()["user"]["username"] == "renamed"
        assert get_user_by_username("renamed")["id"] == uid
        assert get_user_by_username("second") is None

    def test_update_username_conflict(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("second")["id"]
        # "owner" already exists → renaming "second" to it must 409 and not change.
        resp = client.put(f"/api/admin/users/{uid}", json={"username": "owner"})
        assert resp.status_code == 409
        assert get_user_by_username("second")["id"] == uid

    def test_delete_user(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("second")["id"]
        assert client.delete(f"/api/admin/users/{uid}").status_code == 200
        assert get_user_by_username("second") is None

    def test_cannot_delete_last_owner(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("owner")["id"]
        resp = client.delete(f"/api/admin/users/{uid}")
        assert resp.status_code == 400
        assert get_user_by_username("owner") is not None

    def test_cannot_demote_last_owner(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("owner")["id"]
        resp = client.put(f"/api/admin/users/{uid}", json={"role": "reader"})
        assert resp.status_code == 400
        assert get_user_by_username("owner")["role"] == "owner"

    def test_reader_forbidden_from_admin(self, client):
        _login(client, "second", "secondpass")  # reader
        assert client.get("/api/admin/users").status_code == 403
        assert client.post("/api/admin/users", json={
            "username": "z", "password": "pw",
        }).status_code == 403


# ---------------------------------------------------------------------------
# Reading data resolves to the logged-in user (request-context scoping)
# ---------------------------------------------------------------------------
class TestReadingDataScopedByRequest:
    @pytest.fixture(autouse=True)
    def _users(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("alice", password="alicepass", role="reader")
        create_user("bob", password="bobpass", role="reader")
        yield

    def test_mark_read_scopes_to_logged_in_user(self, app):
        from core.database import is_issue_read

        alice = app.test_client()
        _login(alice, "alice", "alicepass")
        bob = app.test_client()
        _login(bob, "bob", "bobpass")

        assert alice.post("/api/favorites/issues",
                          json={"path": "/data/alice.cbz"}).status_code == 200
        assert bob.post("/api/favorites/issues",
                        json={"path": "/data/bob.cbz"}).status_code == 200

        aid = get_user_by_username("alice")["id"]
        bid = get_user_by_username("bob")["id"]
        # Each user's read history contains only their own issue.
        assert is_issue_read("/data/alice.cbz", user_id=aid) is True
        assert is_issue_read("/data/alice.cbz", user_id=bid) is False
        assert is_issue_read("/data/bob.cbz", user_id=bid) is True
        assert is_issue_read("/data/bob.cbz", user_id=aid) is False


# ---------------------------------------------------------------------------
# Self-service API tokens: any logged-in user manages their OWN tokens
# ---------------------------------------------------------------------------
class TestSelfServiceApiTokens:
    @pytest.fixture(autouse=True)
    def _users(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("reader", password="readerpass", role="reader")
        yield

    def test_reader_can_open_account_page(self, client):
        # The self-service page renders for a reader (also exercises the nav's
        # url_for('auth.account') link resolving).
        _login(client, "reader", "readerpass")
        resp = client.get("/account")
        assert resp.status_code == 200
        assert "API Tokens" in resp.get_data(as_text=True)

    def test_reader_full_token_lifecycle(self, client):
        _login(client, "reader", "readerpass")

        # Create — reader may mint their own token (personal-data write).
        resp = client.post("/api/account/tokens", json={"name": "Phone"})
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["success"] is True
        assert body["token"]  # plaintext returned exactly once

        # List — shows only the reader's own token, metadata only (no plaintext).
        resp = client.get("/api/account/tokens")
        assert resp.status_code == 200
        tokens = resp.get_json()["tokens"]
        assert [t["name"] for t in tokens] == ["Phone"]
        assert "token" not in tokens[0] and "token_hash" not in tokens[0]

        # Revoke — the reader can delete their own token.
        tid = tokens[0]["id"]
        assert client.delete(f"/api/account/tokens/{tid}").status_code == 200
        assert client.get("/api/account/tokens").get_json()["tokens"] == []

    def test_tokens_are_scoped_per_user(self, client):
        # A token minted for the owner must not be listable or revocable by a
        # reader through the self-service surface.
        from core.database import create_api_token, get_user_by_username
        owner_id = get_user_by_username("owner")["id"]
        create_api_token(owner_id, name="owner-token")

        _login(client, "reader", "readerpass")
        assert client.get("/api/account/tokens").get_json()["tokens"] == []

        # Discover the owner's token id (as owner) then try to revoke it as reader.
        owner_client = client.application.test_client()
        _login(owner_client, "owner", "ownerpass")
        owner_tokens = owner_client.get(
            f"/api/admin/users/{owner_id}/tokens").get_json()["tokens"]
        owner_tid = owner_tokens[0]["id"]

        resp = client.delete(f"/api/account/tokens/{owner_tid}")
        assert resp.status_code == 404  # scoped delete: not this reader's token
        # Owner's token survives.
        assert len(owner_client.get(
            f"/api/admin/users/{owner_id}/tokens").get_json()["tokens"]) == 1


# ---------------------------------------------------------------------------
# First-run owner setup (implicit-owner mode)
# ---------------------------------------------------------------------------
class TestSetupOwner:
    def test_setup_placeholder_owner(self, client, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        seed_owner_if_needed()  # creates a needs_setup placeholder owner
        assert get_owner_user()["needs_setup"] == 1

        # Reachable without login in implicit-owner mode.
        resp = client.post("/api/admin/setup-owner", json={
            "username": "boss", "password": "hunter2",
        })
        assert resp.status_code == 200
        owner = get_owner_user()
        assert owner["username"] == "boss"
        assert owner["needs_setup"] == 0
        assert verify_password("boss", "hunter2")

    def test_setup_rejected_once_configured(self, client, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="pw", role="owner")  # already configured
        # A configured owner means login is on: sign in, then be refused.
        _login(client, "owner", "pw")
        resp = client.post("/api/admin/setup-owner", json={
            "username": "x", "password": "y",
        })
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Leaving implicit-owner mode, then adding the first *additional* account
# ---------------------------------------------------------------------------
class TestFirstAdditionalUser:
    """Setting the owner password flips is_login_required() from False to True
    (a password means login; tests/routes/test_password_means_login.py), and
    adding the second account must keep it there without logging anyone out.

    Before the flip nobody has ever logged in, so the owner holds no session.
    These cover the two ways that used to go wrong: the owner being logged out
    the instant the account was created, and a placeholder owner turning login
    on for an install where no password exists to log in with.
    """

    @pytest.fixture(autouse=True)
    def _no_env_gate(self, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)

    def _setup_owner(self, client):
        seed_owner_if_needed()
        resp = client.post("/api/admin/setup-owner", json={
            "username": "boss", "password": "hunter2",
        })
        assert resp.status_code == 200

    def test_owner_keeps_access_after_creating_the_first_user(
            self, client, db_connection):
        self._setup_owner(client)

        resp = client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        assert resp.status_code == 201

        # Login is now required; the owner's browser must still be the owner.
        resp = client.get("/api/admin/users")
        assert resp.status_code == 200
        assert {u["username"] for u in resp.get_json()["users"]} == {"boss", "kid"}

    def test_owner_keeps_access_to_browser_pages_too(self, client, db_connection):
        self._setup_owner(client)
        client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        # Owner-only browser page: a redirect here is the logout users reported.
        assert client.get("/config").status_code == 200

    def test_creating_a_user_does_not_authenticate_a_bystander(
            self, client, db_connection, app):
        """Only the browser that made the call is signed in, not every client."""
        self._setup_owner(client)
        client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        other = app.test_client()
        assert other.get("/api/admin/users").status_code == 401

    def test_stale_session_id_does_not_skip_the_stamp(
            self, client, db_connection, app):
        """A browser holding a dead user_id must still be stamped as the owner.

        An install that returns to implicit-owner mode (here: the reader is
        deleted and the owner's password cleared, the documented recovery for
        a forgotten owner password) leaves a browser whose cookie still names
        the deleted account resolving to the owner again — acting as the owner
        with a truthy-but-dead id in its session. Treating that id as "already
        stamped" would skip the stamp and log that browser out the instant it
        set the owner password again, which is the bug this whole guard exists
        to prevent.
        """
        self._setup_owner(client)
        assert client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        }).status_code == 201
        kid_id = get_user_by_username("kid")["id"]

        # A second browser signs in as the reader, so it holds user_id=<kid>.
        other = app.test_client()
        _login(other, "kid", "pw")
        # 403 (not 401) confirms the reader is authenticated in this browser.
        assert other.get("/api/admin/users").status_code == 403

        # The owner removes that account. One user left, but the owner has a
        # password, so login stays on and the dead cookie is anonymous.
        assert client.delete(f"/api/admin/users/{kid_id}").status_code == 200
        assert count_users() == 1
        assert other.get("/api/admin/users").status_code == 401

        # Clearing the owner's password returns the install to implicit-owner
        # mode; the stale cookie no longer resolves, so this browser is the owner.
        conn = get_db_connection()
        conn.execute("UPDATE users SET password_hash = NULL, needs_setup = 1 "
                     "WHERE role = 'owner'")
        conn.commit()
        conn.close()
        assert other.get("/api/admin/users").status_code == 200

        assert other.post("/api/admin/setup-owner", json={
            "username": "boss", "password": ENV_OWNER_KEY,
        }).status_code == 200

        # Login is on again; without the stamp this browser is now anonymous.
        assert other.get("/api/admin/users").status_code == 200

    def test_placeholder_owner_cannot_turn_login_on(self, client, db_connection):
        """An owner with no password must not be able to lock the install."""
        seed_owner_if_needed()  # placeholder: needs_setup, no password
        assert get_owner_user()["needs_setup"] == 1

        resp = client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        assert resp.status_code == 409
        # The page keys off this code to close its dialog over the message.
        assert resp.get_json()["code"] == "owner_needs_setup"
        assert count_users() == 1  # nothing created

        # The install is still reachable, and first-run setup still works.
        assert client.get("/api/admin/users").status_code == 200
        assert client.post("/api/admin/setup-owner", json={
            "username": "boss", "password": "hunter2",
        }).status_code == 200
        assert client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        }).status_code == 201

    def test_owner_can_still_log_in_normally_afterwards(self, client, db_connection):
        self._setup_owner(client)
        client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        client.post("/logout")
        assert client.get("/api/admin/users").status_code == 401
        _login(client, "boss", "hunter2")
        assert client.get("/api/admin/users").status_code == 200


# ---------------------------------------------------------------------------
# Getting back into an install that is already locked out
# ---------------------------------------------------------------------------
# The CLU_USERNAME/CLU_PASSWORD pair an operator would put in the compose file.
ENV_OWNER, ENV_OWNER_KEY = "envboss", "envpw"


class TestLockedOutInstallRecovery:
    """The whole way back in, through the real login form.

    An install carrying the bug this module covers holds a passwordless owner
    and a second account, so login is required and nothing can satisfy it.
    Setting CLU_USERNAME/CLU_PASSWORD and restarting has to end with the owner
    actually signed in — not merely with a password hash in the table.
    """

    @pytest.fixture(autouse=True)
    def _locked_out_install(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        seed_owner_if_needed()                          # placeholder owner
        create_user("kid", password="pw", role="reader")  # login now required
        yield

    def test_locked_out_before_the_env_vars_are_set(self, client):
        assert client.get("/api/admin/users").status_code == 401
        assert client.post("/login", data={
            "username": "owner", "password": "",
        }).status_code == 200  # the form re-renders: no credentials to match

    def test_env_credentials_restore_access_through_the_login_form(
            self, client, monkeypatch):
        monkeypatch.setenv("CLU_USERNAME", ENV_OWNER)
        monkeypatch.setenv("CLU_PASSWORD", ENV_OWNER_KEY)
        adopt_env_credentials_for_placeholder_owner()  # runs at startup

        resp = _login(client, ENV_OWNER, ENV_OWNER_KEY)
        assert resp.status_code == 302  # redirected in, not re-rendered

        data = client.get("/api/admin/users").get_json()
        assert data["success"] is True
        assert {u["username"] for u in data["users"]} == {ENV_OWNER, "kid"}
        assert client.get("/config").status_code == 200


# ---------------------------------------------------------------------------
# The startup lock-out diagnostic
# ---------------------------------------------------------------------------
class TestLockoutDiagnostic:
    """adopt_env_credentials_for_placeholder_owner()'s startup ERROR line.

    It exists so an operator whose install nobody can sign into learns why at
    startup instead of guessing at a login form. That makes a wrong line worse
    than none: a false alarm sends them hunting a problem they do not have, and
    a missed one leaves the real lock-out unexplained.
    """

    @pytest.fixture(autouse=True)
    def _no_env(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)

    @staticmethod
    def _lockout_errors(caplog):
        return [r for r in caplog.records
                if r.levelname == "ERROR" and "nobody can sign in" in r.message]

    def test_silent_when_another_owner_can_sign_in(self, caplog):
        """get_owner_user() is the *lowest-id* owner, not the only one."""
        seed_owner_if_needed()               # placeholder owner at id 1
        create_user("boss2", password="pw", role="owner")  # a working owner

        with caplog.at_level("ERROR"):
            adopt_env_credentials_for_placeholder_owner()

        # Login is required (two accounts) and the id-1 owner has no password,
        # but boss2 signs in fine, so there is no lock-out to report.
        assert count_users() > 1
        assert self._lockout_errors(caplog) == []

    def test_reports_lockout_behind_a_whitespace_env_username(
            self, caplog, monkeypatch):
        """The env gate reads raw values; adoption strips them."""
        seed_owner_if_needed()  # placeholder owner, the only account
        monkeypatch.setenv("CLU_USERNAME", "   ")
        monkeypatch.setenv("CLU_PASSWORD", "pw")

        with caplog.at_level("ERROR"):
            adopt_env_credentials_for_placeholder_owner()

        # Only one account, so the old count_users() > 1 proxy stayed quiet
        # while the env gate had login on and no password existed to satisfy it.
        assert count_users() == 1
        assert len(self._lockout_errors(caplog)) == 1

    def test_silent_on_an_ordinary_single_user_install(self, caplog):
        seed_owner_if_needed()  # placeholder owner, no env gate: login is off

        with caplog.at_level("ERROR"):
            adopt_env_credentials_for_placeholder_owner()

        assert self._lockout_errors(caplog) == []

    def test_counts_only_owners_who_could_actually_sign_in(self):
        seed_owner_if_needed()  # placeholder: needs_setup, no password_hash
        assert count_owners_who_can_sign_in() == 0

        # A reader with a password is not a way back in: /config and user
        # management stay unreachable, so it must not count.
        create_user("kid", password="pw", role="reader")
        assert count_owners_who_can_sign_in() == 0

        boss_id = create_user("boss2", password="pw", role="owner")
        assert count_owners_who_can_sign_in() == 1

        update_user(boss_id, is_active=False)  # deactivated: cannot sign in
        assert count_owners_who_can_sign_in() == 0


# ---------------------------------------------------------------------------
# A failed adoption must not log success
# ---------------------------------------------------------------------------
class TestAdoptionReportsItsOutcome:
    """update_user() and set_user_password() swallow their write failures.

    An operator recovering a locked-out install reads the success line as
    confirmation: they restart, are rejected at the login form again, and have
    nothing in the log to go on.
    """

    @pytest.fixture(autouse=True)
    def _placeholder_owner_with_env(self, db_connection, monkeypatch):
        seed_owner_if_needed()
        monkeypatch.setenv("CLU_USERNAME", ENV_OWNER)
        monkeypatch.setenv("CLU_PASSWORD", ENV_OWNER_KEY)

    def test_failed_password_write_is_reported_not_celebrated(
            self, caplog, monkeypatch):
        monkeypatch.setattr("core.database.set_user_password",
                            lambda *a, **k: False)

        with caplog.at_level("INFO"):
            adopt_env_credentials_for_placeholder_owner()

        assert not [r for r in caplog.records if "adopted the credentials" in r.message]
        assert [r for r in caplog.records
                if r.levelname == "ERROR" and "Failed to apply CLU_PASSWORD" in r.message]

    def test_failed_rename_still_sets_the_password(self, caplog, monkeypatch):
        """A lost username must not cost the operator the way back in."""
        monkeypatch.setattr("core.database.update_user", lambda *a, **k: False)

        with caplog.at_level("WARNING"):
            adopt_env_credentials_for_placeholder_owner()

        assert [r for r in caplog.records
                if r.levelname == "WARNING" and "Could not apply CLU_USERNAME" in r.message]
        # The owner keeps its original username, but can now sign in with it.
        owner = get_owner_user()
        assert owner["needs_setup"] == 0
        assert verify_password(owner["username"], ENV_OWNER_KEY)


# ---------------------------------------------------------------------------
# The admin user API must not hand out password hashes
# ---------------------------------------------------------------------------
class TestUserPayloadOmitsPasswordHash:
    """Every account response says the same thing, whatever built it.

    list_users() selects an explicit public column list, but the create, update
    and setup-owner responses are built from get_user_by_id(), a ``SELECT *``.
    These pin all four so the two paths cannot drift apart again.
    """

    PUBLIC = {"id", "username", "role", "is_active", "library_ids", "folder_paths"}

    @pytest.fixture(autouse=True)
    def _owner_and_login(self, db_connection, monkeypatch):
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("second", password="secondpass", role="reader")
        yield

    def _assert_clean(self, user):
        assert "password_hash" not in user, f"password hash leaked: {sorted(user)}"
        assert self.PUBLIC <= set(user), f"public fields missing: {sorted(user)}"

    def test_create_response(self, client):
        _login(client, "owner", "ownerpass")
        resp = client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        assert resp.status_code == 201
        self._assert_clean(resp.get_json()["user"])

    def test_update_response(self, client):
        _login(client, "owner", "ownerpass")
        uid = get_user_by_username("second")["id"]
        resp = client.put(f"/api/admin/users/{uid}", json={"role": "clerk"})
        assert resp.status_code == 200
        self._assert_clean(resp.get_json()["user"])

    def test_list_response(self, client):
        _login(client, "owner", "ownerpass")
        for user in client.get("/api/admin/users").get_json()["users"]:
            self._assert_clean(user)

    def test_setup_owner_response(self, db_connection, client, monkeypatch):
        """The first-run response, on an install with only the placeholder."""
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        for user in list_users():
            delete_user(user["id"])
        seed_owner_if_needed()

        resp = client.post("/api/admin/setup-owner", json={
            "username": "boss", "password": "ownerpass",
        })
        assert resp.status_code == 200
        self._assert_clean(resp.get_json()["user"])

    def test_the_hash_is_still_stored(self, client):
        """Dropping it from the response must not stop it being persisted."""
        _login(client, "owner", "ownerpass")
        client.post("/api/admin/users", json={
            "username": "kid", "password": "pw", "role": "reader",
        })
        assert verify_password("kid", "pw")["role"] == "reader"
