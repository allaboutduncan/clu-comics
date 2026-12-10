"""The single sign-on settings routes, /api/admin/sso (#860, core/sso.py).

The save is the lock-out guard: switching it on is accepted only from a
request the new settings themselves would sign in.
"""
import pytest

from core import settings, sso
from core.auth import is_login_required
from core.database import (
    count_users,
    create_user,
    get_user_by_username,
    seed_owner_if_needed,
    set_user_password,
)

PROXY = {"REMOTE_ADDR": "10.0.0.2"}
ELSEWHERE = {"REMOTE_ADDR": "172.18.0.9"}
PHIL = {"X-authentik-username": "phil", "X-authentik-groups": "admins"}
ON = {"enabled": True, "trustedProxies": "10.0.0.2"}


@pytest.fixture(autouse=True)
def _no_env_gate(monkeypatch):
    monkeypatch.delenv("CLU_USERNAME", raising=False)
    monkeypatch.delenv("CLU_PASSWORD", raising=False)


@pytest.fixture
def open_install(db_connection):
    seed_owner_if_needed()


def _save(client, body, headers=None, environ=PROXY):
    return client.post("/api/admin/sso", json=body, headers=headers or {},
                       environ_base=environ)


class TestRead:
    def test_defaults_and_this_request(self, client, open_install):
        r = client.get("/api/admin/sso", headers=PHIL, environ_base=PROXY)
        data = r.get_json()
        assert r.status_code == 200
        assert data["enabled"] is False and data["active"] is False
        assert data["userHeader"] == "X-authentik-username"
        assert data["defaultRole"] == "reader" and data["autoCreate"] is True
        assert data["request"]["peer"] == "10.0.0.2"
        assert data["request"]["peerTrusted"] is False        # nothing listed yet

    def test_readout_once_configured(self, client, open_install):
        _save(client, dict(ON, groupRoles="admins=owner"), headers=PHIL)
        seen = client.get("/api/admin/sso", headers=PHIL,
                          environ_base=PROXY).get_json()["request"]
        assert seen == {
            "peer": "10.0.0.2", "peerTrusted": True, "userHeaderPresent": True,
            "username": "phil", "groups": ["admins"], "role": "owner",
            "recognised": True,
        }

    def test_env_kill_switch_is_reported(self, client, open_install, monkeypatch):
        monkeypatch.setenv("CLU_SSO_DISABLED", "1")
        assert client.get("/api/admin/sso").get_json()["disabledByEnv"] is True


class TestSwitchingOn:
    def test_refused_from_an_address_that_is_not_the_proxy(self, client, open_install):
        r = _save(client, ON, headers=PHIL, environ=ELSEWHERE)
        assert r.status_code == 409
        body = r.get_json()
        assert body["code"] == "not_recognised" and "172.18.0.9" in body["error"]
        assert settings.get_setting("SSO_ENABLED") is False
        assert settings.get_setting("SSO_TRUSTED_PROXIES") == ""
        assert not is_login_required()

    def test_refused_without_the_header(self, client, open_install):
        r = _save(client, ON)
        assert r.status_code == 409
        assert "X-authentik-username" in r.get_json()["error"]
        assert not sso.is_enabled()

    def test_refused_with_the_wrong_header_name(self, client, open_install):
        r = _save(client, dict(ON, userHeader="Remote-User"), headers=PHIL)
        assert r.status_code == 409
        assert not sso.is_enabled()

    def test_the_placeholder_owner_takes_the_savers_name(self, client, open_install):
        """A fresh install: the implicit owner's history stays with the person
        switching this on, on the same account, with no second one."""
        placeholder_id = get_user_by_username("owner")["id"]
        r = _save(client, ON, headers=PHIL)
        assert r.status_code == 200
        body = r.get_json()
        assert body["active"] is True and "phil" in body["message"]
        phil = get_user_by_username("phil")
        assert phil["id"] == placeholder_id
        assert phil["role"] == "owner" and phil["auth_source"] == "local"
        assert not phil["needs_setup"]
        assert get_user_by_username("owner") is None
        assert count_users() == 1
        assert is_login_required()
        # ...and is the owner on the next request, with no session.
        assert "Set-Cookie" not in r.headers
        r = client.get("/api/admin/users", headers=PHIL, environ_base=PROXY)
        assert r.status_code == 200
        assert client.get("/api/admin/users", environ_base=ELSEWHERE).status_code == 401

    def test_a_configured_owner_gets_a_second_owner_account(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                    environ_base=PROXY)
        r = _save(client, ON, headers=PHIL)
        assert r.status_code == 200 and "phil" in r.get_json()["message"]
        assert get_user_by_username("phil")["role"] == "owner"
        assert get_user_by_username("boss")["role"] == "owner"

    def test_an_existing_account_is_promoted(self, client, open_install):
        create_user("phil", role="reader")
        set_user_password(get_user_by_username("owner")["id"], "pw-for-tests")
        client.post("/login", data={"username": "owner", "password": "pw-for-tests"},
                    environ_base=PROXY)
        r = _save(client, ON, headers=PHIL)
        assert r.status_code == 200
        assert get_user_by_username("phil")["role"] == "owner"

    def test_changing_the_trusted_proxy_is_checked_too(self, client, open_install):
        assert _save(client, ON, headers=PHIL).status_code == 200
        r = _save(client, {"trustedProxies": "10.9.9.9"}, headers=PHIL)
        assert r.status_code == 409
        assert settings.get_setting("SSO_TRUSTED_PROXIES") == "10.0.0.2"

    def test_other_fields_save_without_the_check(self, client, db_connection):
        """A local owner signed in around the proxy can still edit the map."""
        create_user("boss", password="pw-for-tests", role="owner")
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                    environ_base=ELSEWHERE)
        assert _save(client, ON, headers={"X-authentik-username": "boss"}).status_code == 200
        r = _save(client, {"groupRoles": "admins=owner,staff=clerk",
                           "defaultRole": "none", "logoutUrl": "/out"},
                  environ=ELSEWHERE)
        assert r.status_code == 200
        assert settings.get_setting("SSO_GROUP_ROLES") == "admins=owner,staff=clerk"
        assert settings.get_setting("SSO_DEFAULT_ROLE") == "none"

    @pytest.mark.parametrize("body", [
        {"enabled": True, "trustedProxies": ""},
        {"enabled": True, "trustedProxies": "0.0.0.0/0"},
        {"enabled": True, "trustedProxies": "proxy.local"},
        dict(ON, groupRoles="admins=root"),
        dict(ON, defaultRole="owner"),
        dict(ON, userHeader="bad header"),
        dict(ON, logoutUrl="javascript:alert(1)"),
        dict(ON, enabled="yes"),
        dict(ON, trustedProxies=["10.0.0.2"]),
    ])
    def test_invalid_values_are_refused_and_nothing_is_saved(self, client, open_install, body):
        r = _save(client, body, headers=PHIL)
        assert r.status_code == 400
        assert settings.get_setting("SSO_ENABLED") is False
        assert get_user_by_username("phil") is None


class TestSwitchingOff:
    def test_always_allowed_and_returns_to_the_open_install(self, client, open_install):
        assert _save(client, ON, headers=PHIL).status_code == 200
        create_user("boss", password="pw-for-tests", role="owner")
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"},
                    environ_base=ELSEWHERE)
        r = _save(client, {"enabled": False}, environ=ELSEWHERE)
        assert r.status_code == 200
        assert r.get_json()["active"] is False and r.get_json()["warning"] is None
        assert not sso.is_enabled()

    def test_an_sso_only_owner_stays_signed_in_and_is_warned(self, client, open_install):
        """Two accounts and no password: login stays on with SSO off, and the
        proxy was this owner's only way in."""
        assert _save(client, ON, headers=PHIL).status_code == 200
        create_user("ria", role="reader")
        r = _save(client, {"enabled": False}, headers=PHIL)
        assert r.status_code == 200
        assert "password" in r.get_json()["warning"]
        assert is_login_required()
        # The header means nothing now; the session this response set does.
        assert client.get("/api/admin/users", environ_base=PROXY).status_code == 200


class TestRoles:
    @pytest.mark.parametrize("role", ["reader", "clerk"])
    def test_owner_only(self, client, db_connection, role):
        create_user("boss", password="pw-for-tests", role="owner")
        create_user("low", password="pw-for-tests", role=role)
        client.post("/login", data={"username": "low", "password": "pw-for-tests"})
        assert client.get("/api/admin/sso").status_code == 403
        assert _save(client, {"enabled": False}).status_code == 403

    def test_anonymous(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        assert client.get("/api/admin/sso").status_code == 401
        assert _save(client, ON, headers=PHIL).status_code == 401
        assert not sso.is_enabled()


class TestUsersWithSso:
    def test_password_is_optional_only_while_sso_is_on(self, client, db_connection):
        create_user("boss", password="pw-for-tests", role="owner")
        client.post("/login", data={"username": "boss", "password": "pw-for-tests"})
        r = client.post("/api/admin/users", json={"username": "ria", "role": "reader"})
        assert r.status_code == 400

        assert _save(client, ON, headers={"X-authentik-username": "boss"}).status_code == 200
        r = client.post("/api/admin/users", json={"username": "ria", "role": "clerk"},
                        headers={"X-authentik-username": "boss"}, environ_base=PROXY)
        assert r.status_code == 201
        ria = get_user_by_username("ria")
        assert ria["password_hash"] is None and ria["auth_source"] == "local"

    def test_list_reports_sso_and_the_account_source(self, client, open_install):
        assert _save(client, dict(ON, groupRoles="staff=clerk"), headers=PHIL).status_code == 200
        client.get("/", headers={"X-authentik-username": "sam",
                                 "X-authentik-groups": "staff"}, environ_base=PROXY)
        data = client.get("/api/admin/users", headers=PHIL, environ_base=PROXY).get_json()
        assert data["sso_active"] is True
        sources = {u["username"]: u["auth_source"] for u in data["users"]}
        assert sources["sam"] == "sso" and sources["phil"] == "local"

    def test_admin_write_by_an_sso_owner_sets_no_session(self, client, open_install):
        """_keep_acting_owner_signed_in must not turn a header sign-in into a
        cookie that works around the proxy."""
        assert _save(client, ON, headers=PHIL).status_code == 200
        r = client.post("/api/admin/users", json={"username": "ria", "role": "reader"},
                        headers=PHIL, environ_base=PROXY)
        assert r.status_code == 201
        assert "Set-Cookie" not in r.headers
        assert client.get("/api/admin/users", environ_base=ELSEWHERE).status_code == 401
