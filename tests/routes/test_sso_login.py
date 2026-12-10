"""Trusted-header single sign-on at the request level (#860, core/sso.py).

Every assertion about who is signed in is made through a fresh request, never
by reading ``g.current_user`` (pytest-flask shares one context per test, and
the cached user leaks on Linux CI).
"""
import pytest
from werkzeug.middleware.proxy_fix import ProxyFix

from core import settings
from core.auth import is_login_required
from core.database import (
    create_user,
    get_user_by_username,
    seed_owner_if_needed,
    update_user,
)

PROXY = {"REMOTE_ADDR": "10.0.0.2"}
ELSEWHERE = {"REMOTE_ADDR": "172.18.0.9"}
OWNER_ONLY = "/api/admin/users"


def _as(username, groups=None):
    headers = {"X-authentik-username": username}
    if groups is not None:
        headers["X-authentik-groups"] = groups
    return headers


def _enable(**over):
    values = {
        "SSO_ENABLED": True,
        "SSO_TRUSTED_PROXIES": "10.0.0.2",
        "SSO_GROUP_ROLES": "admins=owner,staff=clerk",
    }
    values.update(over)
    for key, value in values.items():
        assert settings.set_setting(key, value)


@pytest.fixture(autouse=True)
def _no_env_gate(monkeypatch):
    monkeypatch.delenv("CLU_USERNAME", raising=False)
    monkeypatch.delenv("CLU_PASSWORD", raising=False)


@pytest.fixture
def open_install(db_connection):
    """A fresh install: the placeholder owner, no password, no login."""
    seed_owner_if_needed()


class TestOff:
    """Off by default, and off means exactly what it meant before."""

    def test_headers_mean_nothing(self, client, open_install):
        assert not is_login_required()
        r = client.get(OWNER_ONLY, headers=_as("mallory", "admins"), environ_base=PROXY)
        assert r.status_code == 200                      # implicit owner, as ever
        assert get_user_by_username("mallory") is None

    def test_headers_do_not_sign_in_on_a_password_install(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        r = client.get("/", headers=_as("boss", "admins"), environ_base=PROXY)
        assert r.status_code == 302 and "/login" in r.headers["Location"]

    def test_kill_switch(self, client, open_install, monkeypatch):
        _enable()
        monkeypatch.setenv("CLU_SSO_DISABLED", "1")
        assert not is_login_required()
        client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        assert get_user_by_username("phil") is None


class TestSignIn:
    def test_trusted_proxy_signs_the_user_in_and_creates_the_account(
            self, client, open_install):
        _enable()
        r = client.get(OWNER_ONLY, headers=_as("phil", "users|admins"), environ_base=PROXY)
        assert r.status_code == 200
        user = get_user_by_username("phil")
        assert user["role"] == "owner"
        assert user["auth_source"] == "sso"
        assert user["password_hash"] is None

    def test_no_session_cookie_is_issued(self, client, open_install):
        """A cookie would keep working for a request that walks around the
        proxy; the header is read on every request instead."""
        _enable()
        r = client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 200
        assert "Set-Cookie" not in r.headers
        # Same client, no header, not from the proxy: nobody.
        r = client.get(OWNER_ONLY, environ_base=ELSEWHERE)
        assert r.status_code == 401

    def test_role_comes_from_the_groups(self, client, open_install):
        _enable()
        client.get("/", headers=_as("sam", "staff"), environ_base=PROXY)
        client.get("/", headers=_as("ria", "family"), environ_base=PROXY)
        assert get_user_by_username("sam")["role"] == "clerk"
        assert get_user_by_username("ria")["role"] == "reader"      # the default
        r = client.get(OWNER_ONLY, headers=_as("sam", "staff"), environ_base=PROXY)
        assert r.status_code == 403

    def test_username_matches_an_existing_account_whatever_its_case(
            self, client, db_connection):
        create_user("Boss", password="pw-for-tests", role="owner")
        _enable()
        r = client.get(OWNER_ONLY, headers=_as("boss"), environ_base=PROXY)
        assert r.status_code == 200
        assert get_user_by_username("boss")["auth_source"] == "local"

    def test_header_wins_over_a_session(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        _enable()
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                    environ_base=ELSEWHERE)
        assert client.get(OWNER_ONLY, environ_base=ELSEWHERE).status_code == 200
        r = client.get(OWNER_ONLY, headers=_as("ria", "family"), environ_base=PROXY)
        assert r.status_code == 403

    def test_header_menu_offers_the_proxy_sign_out(self, client, open_install):
        _enable(SSO_LOGOUT_URL="https://auth.example.com/out")
        r = client.get("/account", headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "https://auth.example.com/out" in html
        assert 'action="/logout"' not in html

    def test_login_page_sends_a_signed_in_user_home(self, client, open_install):
        _enable()
        r = client.get("/login", headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 302 and "/login" not in r.headers["Location"]


class TestNotThroughTheProxy:
    def test_header_from_another_address_is_ignored(self, client, open_install):
        _enable()
        r = client.get("/", headers=_as("phil", "admins"), environ_base=ELSEWHERE)
        assert r.status_code == 302 and "/login" in r.headers["Location"]
        r = client.get(OWNER_ONLY, headers=_as("phil", "admins"), environ_base=ELSEWHERE)
        assert r.status_code == 401
        assert get_user_by_username("phil") is None

    def test_direct_access_is_never_the_implicit_owner(self, client, open_install):
        """The hole the feature closes: no passwords, and something on the
        Docker network reaches the port directly."""
        _enable()
        assert is_login_required()
        assert client.get(OWNER_ONLY, environ_base=ELSEWHERE).status_code == 401
        r = client.post("/api/admin/users", json={"username": "x", "password": "y"},
                        environ_base=ELSEWHERE)
        assert r.status_code == 401
        assert get_user_by_username("x") is None

    def test_trusted_proxy_without_the_header_is_nobody(self, client, open_install):
        _enable()
        assert client.get(OWNER_ONLY, environ_base=PROXY).status_code == 401

    def test_forwarded_for_cannot_claim_to_be_the_proxy(self, app, open_install):
        """As app.py wraps it. X-Forwarded-For becomes request.remote_addr, and
        any direct client can write it."""
        _enable()
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
        client = app.test_client()
        headers = dict(_as("phil", "admins"), **{"X-Forwarded-For": "10.0.0.2"})
        r = client.get(OWNER_ONLY, headers=headers, environ_base=ELSEWHERE)
        assert r.status_code == 401
        assert get_user_by_username("phil") is None
        # And the real proxy still signs in when it forwards a client address.
        headers["X-Forwarded-For"] = "203.0.113.7"
        r = client.get(OWNER_ONLY, headers=headers, environ_base=PROXY)
        assert r.status_code == 200

    def test_login_page_says_to_use_the_proxy_when_no_password_exists(
            self, client, open_install):
        _enable()
        r = client.get("/login", environ_base=ELSEWHERE)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "single sign-on" in html
        assert 'name="password"' not in html

    def test_local_password_still_logs_in(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        _enable()
        r = client.get("/login", environ_base=ELSEWHERE)
        assert 'name="password"' in r.get_data(as_text=True)
        r = client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                        environ_base=ELSEWHERE)
        assert r.status_code == 302
        assert client.get(OWNER_ONLY, environ_base=ELSEWHERE).status_code == 200

    def test_sso_account_cannot_use_the_login_form(self, client, open_install):
        _enable()
        client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        r = client.post("/login", data={"username": "phil", "password": ""},
                        environ_base=ELSEWHERE)
        assert r.status_code == 200          # the form again, not a redirect
        assert client.get(OWNER_ONLY, environ_base=ELSEWHERE).status_code == 401


class TestRefused:
    def test_disabled_account(self, client, open_install):
        _enable()
        client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        create_user("second", role="owner")                # phil is not the last owner
        update_user(get_user_by_username("phil")["id"], is_active=False)
        r = client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 403
        assert "disabled" in r.get_data(as_text=True)
        r = client.get(OWNER_ONLY, headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 403 and r.get_json()["error"] == "forbidden"

    def test_a_refused_header_does_not_fall_back_to_the_session(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        _enable(SSO_AUTO_CREATE=False)
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                    environ_base=PROXY)
        r = client.get(OWNER_ONLY, headers=_as("stranger"), environ_base=PROXY)
        assert r.status_code == 403

    def test_no_group_with_access(self, client, open_install):
        _enable(SSO_DEFAULT_ROLE="none")
        r = client.get("/", headers=_as("ria", "family"), environ_base=PROXY)
        assert r.status_code == 403
        assert get_user_by_username("ria") is None

    def test_auto_create_off(self, client, open_install):
        _enable(SSO_AUTO_CREATE=False)
        r = client.get("/", headers=_as("ria", "admins"), environ_base=PROXY)
        assert r.status_code == 403
        assert get_user_by_username("ria") is None

    def test_auto_create_off_still_admits_a_made_account(self, client, open_install):
        _enable(SSO_AUTO_CREATE=False)
        create_user("ria", role="clerk")
        r = client.get("/", headers=_as("ria"), environ_base=PROXY)
        assert r.status_code == 200


class TestRoleSync:
    def test_sso_account_follows_its_groups(self, client, open_install):
        _enable()
        create_user("anchor", role="owner")
        client.get("/", headers=_as("sam", "admins"), environ_base=PROXY)
        assert get_user_by_username("sam")["role"] == "owner"
        client.get("/", headers=_as("sam", "staff"), environ_base=PROXY)
        assert get_user_by_username("sam")["role"] == "clerk"

    def test_losing_every_group_ends_access_when_the_default_is_none(
            self, client, open_install):
        _enable(SSO_DEFAULT_ROLE="none")
        client.get("/", headers=_as("sam", "staff"), environ_base=PROXY)
        r = client.get("/", headers=_as("sam", "family"), environ_base=PROXY)
        assert r.status_code == 403

    def test_the_last_owner_is_never_demoted(self, client, db_connection):
        _enable()
        client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        r = client.get(OWNER_ONLY, headers=_as("phil", "family"), environ_base=PROXY)
        assert r.status_code == 200
        assert get_user_by_username("phil")["role"] == "owner"

    def test_local_account_keeps_the_role_clu_gave_it(self, client, open_install):
        _enable()
        create_user("lee", role="clerk")
        client.get("/", headers=_as("lee", "admins"), environ_base=PROXY)
        assert get_user_by_username("lee")["role"] == "clerk"

    def test_no_group_map_means_roles_are_managed_in_clu(self, client, open_install):
        _enable(SSO_GROUP_ROLES="")
        client.get("/", headers=_as("sam", "admins"), environ_base=PROXY)
        sam = get_user_by_username("sam")
        assert sam["role"] == "reader"
        update_user(sam["id"], role="clerk")
        client.get("/", headers=_as("sam", "admins"), environ_base=PROXY)
        assert get_user_by_username("sam")["role"] == "clerk"


class TestLastLogin:
    def test_recorded_once_not_per_request(self, client, open_install, monkeypatch):
        import core.database as database

        calls = []
        real = database.update_last_login
        monkeypatch.setattr(database, "update_last_login",
                            lambda user_id: (calls.append(user_id), real(user_id))[1])
        _enable()
        for _ in range(4):
            client.get("/", headers=_as("phil", "admins"), environ_base=PROXY)
        assert len(calls) == 1
        assert get_user_by_username("phil")["last_login_at"]


class TestOtherEntryPointsUnchanged:
    """What SSO must not touch, the browser extension's path first: it reaches
    POST /download with its own custom headers and no identity (#860)."""

    def test_download_stays_auth_free(self, client, open_install):
        _enable()
        r = client.post("/download", json={"url": "https://getcomics.org/x"},
                        headers={"CF-Access-Client-Id": "abc"}, environ_base=ELSEWHERE)
        # The test app has no api.py behind it: anything but the login gate.
        assert r.status_code not in (301, 302, 401, 403)

    def test_api_v1_ignores_the_header(self, client, open_install):
        _enable()
        r = client.get("/api/v1/auth/ping", headers=_as("phil", "admins"),
                       environ_base=PROXY)
        assert r.status_code in (401, 503)
        assert get_user_by_username("phil") is None

    def test_opds_ignores_the_header_and_asks_for_credentials(self, client, open_install):
        _enable()
        r = client.get("/opds/", headers=_as("phil", "admins"), environ_base=PROXY)
        assert r.status_code == 401
        assert get_user_by_username("phil") is None

    def test_custom_download_headers_are_untouched(self, open_install):
        from core import url_guard

        basic = {"User-Agent": "ua"}
        settings.set_setting("HEADERS", '{"CF-Access-Client-Id": "abc"}')
        before = url_guard.download_headers(basic)
        assert before == {"User-Agent": "ua", "CF-Access-Client-Id": "abc"}
        _enable(SSO_USER_HEADER="CF-Access-Client-Id")
        assert url_guard.download_headers(basic) == before
        assert settings.get_setting("HEADERS") == '{"CF-Access-Client-Id": "abc"}'
