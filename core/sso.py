"""
Trusted-header single sign-on (#860).

An auth proxy in front of CLU (Authentik, Authelia, oauth2-proxy, Tailscale
serve) has already signed the user in and says who they are in a request
header. When this is switched on, a request whose **TCP peer** is one of the
configured proxies and which carries that header is that user: the account is
created on first sight with a role mapped from the proxy's groups.

Things that look arbitrary and are not:

- **The peer is the socket address, never ``request.remote_addr``.** app.py
  wraps the app in ``ProxyFix(x_for=1)``, which takes ``remote_addr`` from
  ``X-Forwarded-For`` -- a header any client that reaches the port directly can
  write. ``socket_peer`` reads the address ProxyFix saved.
- **A header sign-in never writes a session cookie.** A cookie minted from a
  header would go on working for a request that walks around the proxy. The
  header is read on every request instead.
- **A request from any other address is not looked at here at all.** It gets
  the normal login (local passwords still work), and with SSO on it never gets
  the implicit owner: ``core.auth.is_login_required`` is True.
- **Settings are read per call** (the 5s snapshot in core.settings); only the
  parse of an unchanged value is memoised.
- **``CLU_SSO_DISABLED`` is an environment variable on purpose**, like
  ``CLU_TRUSTED_ORIGINS``: an owner locked out by a wrong proxy address could
  not save a setting to get back in.

This is inbound identity only. It has nothing to do with the outbound "Custom
Headers" download setting (core/url_guard.py), and the two never read each
other's values.
"""
import ipaddress
import os
import re
import threading
import time
from collections import namedtuple

from core.app_logging import app_logger

# Ascending privilege; mirrors core.auth.ROLE_LEVELS (core.auth imports this
# module, so it cannot be imported from there).
ROLE_LEVELS = {"reader": 1, "clerk": 2, "owner": 3}
DEFAULT_ROLE_CHOICES = ("reader", "clerk", "none")

MAX_USERNAME_LENGTH = 150
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Authentik joins groups with "|", Authelia and oauth2-proxy with ",".
_GROUP_SPLIT_RE = re.compile(r"[|,]")
_LIST_SPLIT_RE = re.compile(r"[,\s]+")
_MAP_SPLIT_RE = re.compile(r"[,\n]")

LAST_LOGIN_INTERVAL = 3600.0

SsoConfig = namedtuple(
    "SsoConfig",
    "enabled networks user_header groups_header group_roles default_role "
    "auto_create logout_url",
)
Identity = namedtuple("Identity", "username groups")

# The schema keys, in SsoConfig order, and the JSON names the settings route
# and page use for them.
SETTING_KEYS = (
    ("SSO_ENABLED", "enabled"),
    ("SSO_TRUSTED_PROXIES", "trustedProxies"),
    ("SSO_USER_HEADER", "userHeader"),
    ("SSO_GROUPS_HEADER", "groupsHeader"),
    ("SSO_GROUP_ROLES", "groupRoles"),
    ("SSO_DEFAULT_ROLE", "defaultRole"),
    ("SSO_AUTO_CREATE", "autoCreate"),
    ("SSO_LOGOUT_URL", "logoutUrl"),
)

_memo_lock = threading.Lock()
_memo = (None, None)          # (raw settings tuple, SsoConfig)
_last_login_stamp = {}        # user id -> time.monotonic() of the last write


def reset_state():
    """Forget the parsed config and the sign-in stamps (tests, a restore)."""
    global _memo
    with _memo_lock:
        _memo = (None, None)
    _last_login_stamp.clear()


def killed_by_env():
    """True when ``CLU_SSO_DISABLED`` switches the feature off."""
    return os.environ.get("CLU_SSO_DISABLED", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ---------------------------------------------------------------------------
# Parsing and validation
# ---------------------------------------------------------------------------

def parse_networks(text):
    """``(networks, errors)`` for a comma/space separated list of IPs and CIDRs.

    A ``/0`` network is refused: it trusts every address, which is the
    situation this feature exists to end.
    """
    networks, errors = [], []
    for item in _LIST_SPLIT_RE.split(str(text or "").strip()):
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            errors.append(f"'{item}' is not an IP address or CIDR range")
            continue
        if network.prefixlen == 0:
            errors.append(f"'{item}' would trust every address")
            continue
        networks.append(network)
    return networks, errors


def parse_group_roles(text):
    """``(mapping, errors)`` for ``group=role`` pairs (comma or line separated).

    Group names are matched case-insensitively and may contain spaces.
    """
    mapping, errors = {}, []
    for item in _MAP_SPLIT_RE.split(str(text or "")):
        item = item.strip()
        if not item:
            continue
        group, sep, role = item.rpartition("=")
        group, role = group.strip(), role.strip().lower()
        if not sep or not group:
            errors.append(f"'{item}' is not in the form group=role")
            continue
        if role not in ROLE_LEVELS:
            errors.append(f"'{role}' is not a role (reader, clerk or owner)")
            continue
        mapping[group.lower()] = role
    return mapping, errors


def split_groups(value):
    """The groups in a groups header value, for either separator."""
    return [g.strip() for g in _GROUP_SPLIT_RE.split(str(value or "")) if g.strip()]


def clean_username(value):
    """The username a header carries, or None when it is not usable."""
    name = str(value or "").strip()
    if not name or len(name) > MAX_USERNAME_LENGTH or _CONTROL_RE.search(name):
        return None
    return name


def build_config(values):
    """``(SsoConfig, errors)`` from ``{schema key: value}``.

    The config is returned even with errors (its bad parts empty), so a caller
    can show what was understood; nothing may be saved unless ``errors`` is
    empty.
    """
    errors = []
    networks, net_errors = parse_networks(values.get("SSO_TRUSTED_PROXIES"))
    errors.extend(net_errors)
    group_roles, map_errors = parse_group_roles(values.get("SSO_GROUP_ROLES"))
    errors.extend(map_errors)

    user_header = str(values.get("SSO_USER_HEADER") or "").strip()
    if not _HEADER_NAME_RE.match(user_header):
        errors.append("The user header must be a header name, e.g. X-authentik-username")
        user_header = ""
    groups_header = str(values.get("SSO_GROUPS_HEADER") or "").strip()
    if groups_header and not _HEADER_NAME_RE.match(groups_header):
        errors.append("The groups header must be a header name, or empty")
        groups_header = ""

    default_role = str(values.get("SSO_DEFAULT_ROLE") or "").strip().lower()
    if default_role not in DEFAULT_ROLE_CHOICES:
        errors.append("The default role must be reader, clerk or none")
        default_role = "none"

    logout_url = str(values.get("SSO_LOGOUT_URL") or "").strip()
    if logout_url and (
        _CONTROL_RE.search(logout_url)
        or not logout_url.startswith(("https://", "http://", "/"))
        or logout_url.startswith("//")
    ):
        errors.append("The sign-out URL must start with https://, http:// or /")
        logout_url = ""

    enabled = bool(values.get("SSO_ENABLED"))
    if enabled and not networks and not net_errors:
        errors.append("Add the address of the proxy before switching this on")

    config = SsoConfig(
        enabled=enabled,
        networks=tuple(networks),
        user_header=user_header,
        groups_header=groups_header,
        group_roles=group_roles,
        default_role=default_role,
        auto_create=bool(values.get("SSO_AUTO_CREATE")),
        logout_url=logout_url,
    )
    return config, errors


def stored_values():
    """``{schema key: value}`` as stored."""
    from core.settings import get_setting
    return {key: get_setting(key) for key, _name in SETTING_KEYS}


def current_config():
    """The stored configuration, parsed. Memoised on the raw values."""
    global _memo
    values = stored_values()
    raw = tuple(values[key] for key, _name in SETTING_KEYS)
    with _memo_lock:
        if _memo[0] == raw:
            return _memo[1]
    config, _errors = build_config(values)
    with _memo_lock:
        _memo = (raw, config)
    return config


def is_enabled(config=None):
    """Whether header sign-in is in force (and the implicit owner is not)."""
    if killed_by_env():
        return False
    config = config or current_config()
    return bool(config.enabled and config.networks and config.user_header)


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------

def socket_peer(environ):
    """The address of the TCP peer, as a string ('' when there is none).

    ProxyFix replaces ``REMOTE_ADDR`` with the forwarded address and keeps the
    real one under ``werkzeug.proxy_fix.orig``; without ProxyFix (the test app)
    ``REMOTE_ADDR`` is already the peer.
    """
    orig = environ.get("werkzeug.proxy_fix.orig") or {}
    return str(orig.get("REMOTE_ADDR") or environ.get("REMOTE_ADDR") or "")


def _peer_address(environ):
    peer = socket_peer(environ).split("%", 1)[0]
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def peer_is_trusted(environ, config=None):
    """True when the TCP peer is one of the configured proxies."""
    config = config or current_config()
    address = _peer_address(environ)
    if address is None:
        return False
    return any(
        address.version == network.version and address in network
        for network in config.networks
    )


def identity_in(request, config):
    """The identity ``config`` reads from ``request``, ignoring on/off.

    None unless the peer is a trusted proxy and the user header holds a usable
    name. The settings route uses this to try a configuration before it is
    saved; everything else goes through ``header_identity``.
    """
    if not config.user_header or not peer_is_trusted(request.environ, config):
        return None
    username = clean_username(request.headers.get(config.user_header))
    if not username:
        return None
    groups = ()
    if config.groups_header:
        groups = tuple(split_groups(request.headers.get(config.groups_header)))
    return Identity(username, groups)


def header_identity(request, config=None):
    """The proxy-asserted identity of ``request``, or None."""
    config = config or current_config()
    if not is_enabled(config):
        return None
    return identity_in(request, config)


def role_for_groups(groups, config=None):
    """The role ``groups`` earn: the highest mapped one, else the default.

    None when nothing maps and the default role is ``none`` (no access).
    """
    config = config or current_config()
    best = None
    for group in groups or ():
        role = config.group_roles.get(group.lower())
        if role and (best is None or ROLE_LEVELS[role] > ROLE_LEVELS[best]):
            best = role
    if best:
        return best
    return config.default_role if config.default_role in ROLE_LEVELS else None


def user_for_identity(identity, config=None):
    """``(user, refusal)`` for a proxy-asserted identity.

    Exactly one of the two is set. ``refusal`` is a sentence for the 403 page.
    An account the proxy created (``auth_source='sso'``) has its role follow
    the proxy's groups while a group map is configured; a local account that
    happens to share the username keeps the role CLU gave it.
    """
    from core.database import (
        count_owners,
        create_user,
        get_user_by_username,
        update_user,
    )

    config = config or current_config()
    mapped = bool(config.groups_header and config.group_roles)
    user = get_user_by_username(identity.username)

    if user is None:
        if not config.auto_create:
            return None, (
                f"There is no CLU account for '{identity.username}'. "
                "Ask the Store Owner to create one."
            )
        role = role_for_groups(identity.groups, config)
        if role is None:
            return None, (
                f"'{identity.username}' is not in a group that has access to CLU."
            )
        user_id = create_user(identity.username, password=None, role=role,
                              auth_source="sso")
        # None is also what a second request for the same new user gets when
        # it loses the insert (UNIQUE): the account exists, so read it.
        user = get_user_by_username(identity.username)
        if user is None:
            return None, "The account could not be created. See the CLU log."
        if user_id:
            app_logger.info(
                f"SSO: created account '{identity.username}' as {role}"
            )

    if not user.get("is_active"):
        return None, f"The account '{user['username']}' is disabled."

    if mapped and user.get("auth_source") == "sso":
        role = role_for_groups(identity.groups, config)
        if role != user.get("role"):
            last_owner = user.get("role") == "owner" and count_owners() <= 1
            if last_owner:
                pass  # never leave the install without an owner
            elif role is None:
                return None, (
                    f"'{user['username']}' is not in a group that has access to CLU."
                )
            elif update_user(user["id"], role=role):
                app_logger.info(
                    f"SSO: '{user['username']}' is now {role} (was {user.get('role')})"
                )
                user = dict(user, role=role)

    _touch_last_login(user["id"])
    return user, None


def _touch_last_login(user_id):
    """Record a sign-in at most once an hour per user, not once per request."""
    now = time.monotonic()
    stamp = _last_login_stamp.get(user_id)
    if stamp is not None and now - stamp < LAST_LOGIN_INTERVAL:
        return
    _last_login_stamp[user_id] = now
    from core.database import update_last_login
    update_last_login(user_id)


def describe_request(request, config=None):
    """What ``config`` makes of ``request``, for the Settings page readout."""
    config = config or current_config()
    trusted = peer_is_trusted(request.environ, config)
    identity = identity_in(request, config)
    user_value = request.headers.get(config.user_header) if config.user_header else None
    groups_value = (
        request.headers.get(config.groups_header) if config.groups_header else None
    )
    return {
        "peer": socket_peer(request.environ),
        "peerTrusted": trusted,
        # Shown only for a trusted peer: from anywhere else the header is the
        # client's own claim and is not read.
        "userHeaderPresent": bool(user_value),
        "username": identity.username if identity else None,
        "groups": list(identity.groups) if identity else (
            split_groups(groups_value) if trusted else []
        ),
        "role": role_for_groups(identity.groups, config) if identity else None,
        "recognised": identity is not None,
    }


def why_not_recognised(request, config):
    """One sentence on why ``config`` does not sign ``request`` in."""
    if not peer_is_trusted(request.environ, config):
        peer = socket_peer(request.environ) or "an unknown address"
        return (
            f"This request reached CLU from {peer}, which is not in the trusted "
            "proxy list. Open CLU through the proxy, or add that address."
        )
    return (
        f"This request has no usable {config.user_header} header. Check the "
        "header name and that the proxy sends it to CLU."
    )
