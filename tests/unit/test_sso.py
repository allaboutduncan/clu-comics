"""core/sso.py: the parsing and the trust decision of trusted-header sign-in (#860).

The request-level behaviour is in tests/routes/test_sso_login.py.
"""
import os
import re
from types import SimpleNamespace

import pytest

from core import sso

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _values(**over):
    values = {
        "SSO_ENABLED": True,
        "SSO_TRUSTED_PROXIES": "10.0.0.2",
        "SSO_USER_HEADER": "X-authentik-username",
        "SSO_GROUPS_HEADER": "X-authentik-groups",
        "SSO_GROUP_ROLES": "",
        "SSO_DEFAULT_ROLE": "reader",
        "SSO_AUTO_CREATE": True,
        "SSO_LOGOUT_URL": "",
    }
    values.update(over)
    return values


def _config(**over):
    config, errors = sso.build_config(_values(**over))
    assert errors == []
    return config


def _request(peer, headers=None, orig_peer=None):
    environ = {"REMOTE_ADDR": peer}
    if orig_peer is not None:
        environ["werkzeug.proxy_fix.orig"] = {"REMOTE_ADDR": orig_peer}
    return SimpleNamespace(environ=environ, headers=headers or {})


class TestParseNetworks:
    def test_addresses_and_ranges(self):
        networks, errors = sso.parse_networks("10.0.0.2, 172.18.0.0/29 fd00::1\n::1")
        assert errors == []
        assert [str(n) for n in networks] == [
            "10.0.0.2/32", "172.18.0.0/29", "fd00::1/128", "::1/128",
        ]

    def test_host_bits_are_accepted(self):
        networks, errors = sso.parse_networks("172.18.0.5/24")
        assert errors == [] and str(networks[0]) == "172.18.0.0/24"

    def test_empty(self):
        assert sso.parse_networks("") == ([], [])
        assert sso.parse_networks(None) == ([], [])

    def test_garbage_is_an_error(self):
        networks, errors = sso.parse_networks("10.0.0.2, proxy.local")
        assert len(networks) == 1 and len(errors) == 1

    @pytest.mark.parametrize("everything", ["0.0.0.0/0", "::/0"])
    def test_trusting_every_address_is_refused(self, everything):
        networks, errors = sso.parse_networks(everything)
        assert networks == [] and len(errors) == 1


class TestGroups:
    def test_authentik_separator(self):
        assert sso.split_groups("comics-admins|authentik Admins") == [
            "comics-admins", "authentik Admins"]

    def test_authelia_and_oauth2_proxy_separator(self):
        assert sso.split_groups("admins, readers ,") == ["admins", "readers"]

    def test_empty(self):
        assert sso.split_groups(None) == []

    def test_map_by_comma_or_line(self):
        mapping, errors = sso.parse_group_roles("Admins=owner, staff = clerk\nfamily=reader")
        assert errors == []
        assert mapping == {"admins": "owner", "staff": "clerk", "family": "reader"}

    def test_group_name_may_contain_spaces_and_equals(self):
        mapping, errors = sso.parse_group_roles("authentik Admins=owner\na=b=clerk")
        assert errors == []
        assert mapping == {"authentik admins": "owner", "a=b": "clerk"}

    @pytest.mark.parametrize("bad", ["admins", "admins=god", "=owner"])
    def test_bad_entries(self, bad):
        mapping, errors = sso.parse_group_roles(bad)
        assert mapping == {} and len(errors) == 1


class TestRoleForGroups:
    def test_highest_mapped_role_wins(self):
        config = _config(SSO_GROUP_ROLES="readers=reader,staff=clerk,admins=owner")
        assert sso.role_for_groups(["readers", "ADMINS", "staff"], config) == "owner"

    def test_default_when_nothing_maps(self):
        config = _config(SSO_GROUP_ROLES="admins=owner", SSO_DEFAULT_ROLE="clerk")
        assert sso.role_for_groups(["other"], config) == "clerk"
        assert sso.role_for_groups([], config) == "clerk"

    def test_default_none_is_no_access(self):
        config = _config(SSO_GROUP_ROLES="admins=owner", SSO_DEFAULT_ROLE="none")
        assert sso.role_for_groups(["other"], config) is None
        assert sso.role_for_groups(["admins"], config) == "owner"


class TestUsername:
    def test_stripped(self):
        assert sso.clean_username("  phil ") == "phil"

    @pytest.mark.parametrize("bad", ["", "   ", None, "a\nb", "a" + chr(0) + "b",
                                     "x" * (sso.MAX_USERNAME_LENGTH + 1)])
    def test_unusable(self, bad):
        assert sso.clean_username(bad) is None


class TestBuildConfig:
    def test_defaults_are_valid_and_off(self):
        config, errors = sso.build_config(_values(SSO_ENABLED=False, SSO_TRUSTED_PROXIES=""))
        assert errors == []
        assert not sso.is_enabled(config)

    def test_enabled_needs_a_proxy(self):
        config, errors = sso.build_config(_values(SSO_TRUSTED_PROXIES=""))
        assert len(errors) == 1
        assert not sso.is_enabled(config)

    @pytest.mark.parametrize("over", [
        {"SSO_USER_HEADER": ""},
        {"SSO_USER_HEADER": "X Bad: header"},
        {"SSO_GROUPS_HEADER": "bad header"},
        {"SSO_DEFAULT_ROLE": "owner"},
        {"SSO_LOGOUT_URL": "javascript:alert(1)"},
        {"SSO_LOGOUT_URL": "//evil.example"},
        {"SSO_GROUP_ROLES": "admins=root"},
        {"SSO_TRUSTED_PROXIES": "0.0.0.0/0"},
    ])
    def test_refused(self, over):
        _config_, errors = sso.build_config(_values(**over))
        assert errors

    def test_groups_header_is_optional(self):
        assert _config(SSO_GROUPS_HEADER="").groups_header == ""

    @pytest.mark.parametrize("url", ["https://auth.example.com/out", "/outpost/sign_out"])
    def test_logout_url(self, url):
        assert _config(SSO_LOGOUT_URL=url).logout_url == url


class TestKillSwitch:
    def test_env_switches_it_off(self, monkeypatch):
        config = _config()
        assert sso.is_enabled(config)
        monkeypatch.setenv("CLU_SSO_DISABLED", "1")
        assert not sso.is_enabled(config)
        request = _request("10.0.0.2", {"X-authentik-username": "phil"})
        assert sso.header_identity(request, config) is None

    def test_other_values_do_not(self, monkeypatch):
        monkeypatch.setenv("CLU_SSO_DISABLED", "0")
        assert sso.is_enabled(_config())


class TestPeer:
    def test_trusted_peer_with_header(self):
        request = _request("10.0.0.2", {"X-authentik-username": "phil",
                                        "X-authentik-groups": "a|b"})
        identity = sso.header_identity(request, _config())
        assert identity == sso.Identity("phil", ("a", "b"))

    def test_other_peer_is_ignored(self):
        request = _request("10.0.0.3", {"X-authentik-username": "phil"})
        assert sso.header_identity(request, _config()) is None

    def test_no_header(self):
        assert sso.header_identity(_request("10.0.0.2"), _config()) is None

    def test_forwarded_address_is_not_the_peer(self):
        """ProxyFix put the X-Forwarded-For value in REMOTE_ADDR; the socket
        peer it saved is what counts, in both directions."""
        headers = {"X-authentik-username": "phil"}
        spoofed = _request("10.0.0.2", headers, orig_peer="203.0.113.9")
        assert sso.header_identity(spoofed, _config()) is None
        real = _request("203.0.113.9", headers, orig_peer="10.0.0.2")
        assert sso.header_identity(real, _config()).username == "phil"

    def test_ipv4_mapped_ipv6_peer(self):
        request = _request("::ffff:10.0.0.2", {"X-authentik-username": "phil"})
        assert sso.header_identity(request, _config()).username == "phil"

    def test_range_and_ipv6(self):
        config = _config(SSO_TRUSTED_PROXIES="172.18.0.0/29, fd00::/64")
        assert sso.peer_is_trusted({"REMOTE_ADDR": "172.18.0.6"}, config)
        assert not sso.peer_is_trusted({"REMOTE_ADDR": "172.18.0.9"}, config)
        assert sso.peer_is_trusted({"REMOTE_ADDR": "fd00::5"}, config)

    @pytest.mark.parametrize("peer", ["", "unix", None])
    def test_no_address_is_untrusted(self, peer):
        assert not sso.peer_is_trusted({"REMOTE_ADDR": peer}, _config())

    def test_disabled_config_reads_nothing(self):
        config, _errors = sso.build_config(_values(SSO_ENABLED=False))
        request = _request("10.0.0.2", {"X-authentik-username": "phil"})
        assert sso.header_identity(request, config) is None
        # ...but the settings route can still try it before saving.
        assert sso.identity_in(request, config).username == "phil"


class TestSeparateFromCustomHeaders:
    """Inbound identity and the outbound "Custom Headers" download setting
    never read each other's values (#860)."""

    def _source(self, path):
        with open(os.path.join(REPO, path), encoding="utf-8") as handle:
            return handle.read()

    def test_sso_never_reads_the_download_headers(self):
        code = self._source("core/sso.py")
        assert '"HEADERS"' not in code
        assert "custom_headers" not in code
        assert "url_guard" not in re.sub(r'""".*?"""', "", code, flags=re.S)

    @pytest.mark.parametrize("path", ["core/url_guard.py", "api.py"])
    def test_the_download_side_never_reads_sso(self, path):
        assert not re.search(r"\bsso\b|sso_|SSO_", self._source(path))
