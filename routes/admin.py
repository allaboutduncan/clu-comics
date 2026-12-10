"""
Admin endpoints for the Settings/config page.

These run on the same browser auth as the rest of the config page (the
optional CLU_USERNAME/CLU_PASSWORD session gate). They are *not* under
/api/v1/ — that namespace is the bearer-token API for offline clients,
and the token managed here is the very thing it authenticates against.
"""

from flask import Blueprint, Response, jsonify, request, session

from core import sso
from core.app_logging import app_logger
from core.auth import current_user, is_login_required, require_role, sso_outcome
from core.database import (
    accounts_require_login,
    count_owners,
    count_owners_who_can_sign_in,
    create_api_token,
    create_user,
    delete_api_token,
    delete_user,
    list_api_tokens,
    get_api_browse_mode,
    get_api_token_digest,
    get_libraries,
    get_owner_user,
    get_user_by_id,
    get_user_by_username,
    get_user_folder_paths,
    get_user_library_ids,
    list_users,
    rotate_api_token,
    set_api_browse_mode,
    set_user_folders,
    set_user_libraries,
    set_user_password,
    update_user,
)
from core.debug_package import build_debug_package
from core.version import __version__


admin_bp = Blueprint("admin", __name__, url_prefix="/api/admin")

VALID_ROLES = ("reader", "clerk", "owner")


@admin_bp.route("/api-token", methods=["GET"])
def get_token():
    """Whether the legacy global API token is set.

    The token is stored only as a hash, so it cannot be shown again; the
    page offers Rotate, which returns a new token once.
    """
    return jsonify({
        "success": True,
        "configured": bool(get_api_token_digest()),
    })


@admin_bp.route("/api-token/rotate", methods=["POST"])
def rotate_token():
    """Generate a fresh API token, replacing any existing one.

    The response is the only place the new token ever appears in plain text.
    """
    try:
        token = rotate_api_token()
        return jsonify({"success": True, "token": token})
    except Exception as e:
        app_logger.error(f"Failed to rotate API token: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@admin_bp.route("/api-browse-mode", methods=["GET"])
def get_browse_mode():
    """Return the saved /api/v1/library/* browse mode."""
    return jsonify({"success": True, "mode": get_api_browse_mode()})


@admin_bp.route("/api-browse-mode", methods=["PUT"])
def put_browse_mode():
    """Persist the /api/v1/library/* browse mode (metadata|filesystem)."""
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if not set_api_browse_mode(mode):
        return jsonify({
            "success": False,
            "error": "mode must be 'metadata' or 'filesystem'",
        }), 400
    return jsonify({"success": True, "mode": get_api_browse_mode()})


# ---------------------------------------------------------------------------
# User management (Store Owner only)
# ---------------------------------------------------------------------------


def _user_payload(user):
    """Attach the user's granted library ids and folder paths to a public dict.

    Drops the password hash: the create/update/setup responses build their
    payload from get_user_by_id(), which is a ``SELECT *``, so without this the
    hash is serialized into JSON and sent to the browser. list_users() already
    selects a public column list, and this keeps every response saying the same
    thing regardless of which accessor it came from.
    """
    user = dict(user)
    user.pop("password_hash", None)
    user["library_ids"] = sorted(get_user_library_ids(user["id"]))
    user["folder_paths"] = get_user_folder_paths(user["id"])
    return user


def _keep_acting_owner_signed_in(even_for_sso=False):
    """Keep this browser signed in across a write that may have turned login on.

    Login turns on when any account gets a password or a second account is
    created (core.auth.is_login_required). In implicit-owner mode the owner
    never logged in, so they hold no session and would be anonymous on their
    very next request: the page reports a failure and bounces them to /login
    moments after a successful save. Persist the identity this browser was
    already acting under so the flip is invisible to it. Only the browser that
    made the call is stamped, and only when it was already the owner, so it
    gains no privilege it did not have a moment ago.

    The session is compared against the resolved identity rather than merely
    tested for emptiness. A browser can hold a user_id that no longer
    resolves: an install can return to implicit-owner mode (the accounts that
    had passwords deleted, an env gate removed), where resolve_current_user()
    falls through to the owner and that browser acts as the owner with a stale
    id still in its cookie. Treating that truthy-but-dead value as "already
    stamped" would skip the stamp and reproduce the very lock-out this
    guards against.

    A user signed in by a reverse proxy's header is left alone: that sign-in
    must never become a session cookie, which would keep working for a request
    that walks around the proxy (core/sso.py). ``even_for_sso`` is for the one
    write that ends header sign-in itself, switching single sign-on off.
    """
    if not even_for_sso and sso_outcome()[1] is not None:
        return
    acting = current_user()
    if acting and acting.get("role") == "owner" and session.get("user_id") != acting["id"]:
        session["user_id"] = acting["id"]
        session["authenticated"] = True  # legacy flag, kept for compatibility


@admin_bp.route("/setup-owner", methods=["POST"])
@require_role("owner")
def setup_owner_route():
    """First-run: set real credentials on the placeholder Store Owner.

    Reachable in implicit-owner mode (require_role short-circuits when login
    isn't required) so a fresh install can bootstrap its owner before any login
    is enforced. Setting the password turns login on (a password means login),
    so this browser is signed in as the owner in the same request, and the
    password it just chose is what every other browser is asked for.
    """
    owner = get_owner_user()
    if not owner:
        return jsonify({"success": False, "error": "no owner account"}), 404
    if not owner.get("needs_setup"):
        return jsonify({"success": False, "error": "owner already configured"}), 409

    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not password:
        return jsonify({"success": False, "error": "password is required"}), 400

    if username and username.lower() != owner["username"].lower():
        if not update_user(owner["id"], username=username):
            return jsonify({
                "success": False,
                "error": "username unavailable",
            }), 409
    if not set_user_password(owner["id"], password):  # also clears needs_setup
        return jsonify({"success": False, "error": "could not save the password"}), 500
    _keep_acting_owner_signed_in()
    return jsonify({
        "success": True,
        "login_required": is_login_required(),
        "user": _user_payload(get_user_by_id(owner["id"])),
    })


@admin_bp.route("/users", methods=["GET"])
@require_role("owner")
def list_users_route():
    """List all accounts (no password hashes) with their library grants."""
    users = [_user_payload(u) for u in list_users()]
    libraries = get_libraries()
    # The page says plainly when the install is open: no account has a
    # password, so anyone who can reach it is the Store Owner.
    return jsonify({"success": True, "users": users, "libraries": libraries,
                    "login_required": is_login_required(),
                    # The page makes the password optional for a new account
                    # while the proxy signs users in (core/sso.py).
                    "sso_active": sso.is_enabled()})


@admin_bp.route("/users", methods=["POST"])
@require_role("owner")
def create_user_route():
    """Create a Reader/Clerk/Owner account."""
    body = request.get_json(silent=True) or {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    role = (body.get("role") or "reader").lower()
    display_name = body.get("display_name")
    email = body.get("email")
    library_ids = body.get("library_ids") or []
    folder_paths = body.get("folder_paths") or []

    if not username:
        return jsonify({"success": False, "error": "username is required"}), 400
    # With single sign-on the proxy vouches for the user, so an account made
    # ahead of their first visit (to choose its role and folders) needs none.
    if not password and not sso.is_enabled():
        return jsonify({"success": False, "error": "password is required"}), 400
    if role not in VALID_ROLES:
        return jsonify({"success": False, "error": "invalid role"}), 400

    # A second account (it always has a password) ends implicit-owner mode
    # and turns login on for everyone (core.auth.is_login_required). A placeholder owner has no
    # password and cannot authenticate, so that flip would lock every user out
    # of the install permanently. Refuse until first-run setup has given the
    # owner real credentials.
    owner = get_owner_user()
    if owner and owner.get("needs_setup") and not is_login_required():
        return jsonify({
            "success": False,
            # The page keys off this to close the dialog: nothing in the form
            # can fix this, so the message has to be readable behind it.
            "code": "owner_needs_setup",
            "error": "Set the Store Owner's username and password first — "
                     "adding a second account turns on login, and the owner "
                     "has no password yet.",
        }), 409

    user_id = create_user(username, password=password or None, role=role,
                          display_name=display_name, email=email)
    if not user_id:
        return jsonify({
            "success": False,
            "error": "could not create user (username may already exist)",
        }), 409

    if library_ids:
        set_user_libraries(user_id, library_ids)
    if folder_paths:
        set_user_folders(user_id, folder_paths)

    _keep_acting_owner_signed_in()

    return jsonify({"success": True, "user": _user_payload(get_user_by_id(user_id))}), 201


# ---------------------------------------------------------------------------
# Trusted-header single sign-on (core/sso.py, #860)
# ---------------------------------------------------------------------------

def _sso_payload(values, config):
    payload = {name: values[key] for key, name in sso.SETTING_KEYS}
    payload.update({
        "success": True,
        "active": sso.is_enabled(config),
        "disabledByEnv": sso.killed_by_env(),
        # What these settings make of the request the page itself just sent,
        # which is how the owner checks them before relying on them.
        "request": sso.describe_request(request, config),
    })
    return payload


@admin_bp.route("/sso", methods=["GET"])
@require_role("owner")
def get_sso_route():
    """The single sign-on settings, and how they read this request."""
    values = sso.stored_values()
    config, _errors = sso.build_config(values)
    return jsonify(_sso_payload(values, config))


@admin_bp.route("/sso", methods=["POST"])
@require_role("owner")
def save_sso_route():
    """Validate and save the single sign-on settings together.

    Switching it on (or changing which proxy or header is trusted while it is
    on) is accepted only from a request the new settings themselves sign in:
    one that arrives from a listed proxy carrying the user header. That user
    becomes a Store Owner in the same call. A wrong address or header name is
    therefore refused here, with the reason, instead of locking everyone out
    on the next request. Switching it off has no such condition.
    """
    body = request.get_json(silent=True) or {}
    before = sso.stored_values()
    values = dict(before)
    for key, name in sso.SETTING_KEYS:
        if name in body:
            values[key] = body[name]
    for key in ("SSO_ENABLED", "SSO_AUTO_CREATE"):
        if not isinstance(values[key], bool):
            return jsonify({"success": False, "error": "invalid value"}), 400
    for key, _name in sso.SETTING_KEYS:
        if key not in ("SSO_ENABLED", "SSO_AUTO_CREATE"):
            if not isinstance(values[key], str):
                return jsonify({"success": False, "error": "invalid value"}), 400
            values[key] = values[key].strip()

    config, errors = sso.build_config(values)
    if errors:
        return jsonify({"success": False, "error": " ".join(
            e if e.endswith(".") else e + "." for e in errors)}), 400

    message = None
    trust_changed = any(values[k] != before[k] for k in (
        "SSO_ENABLED", "SSO_TRUSTED_PROXIES", "SSO_USER_HEADER"))
    if config.enabled and trust_changed:
        identity = sso.identity_in(request, config)
        if identity is None:
            return jsonify({
                "success": False,
                "code": "not_recognised",
                "error": sso.why_not_recognised(request, config),
            }), 409
        account = get_user_by_username(identity.username)
        placeholder = get_owner_user()
        if account is None and placeholder and placeholder.get("needs_setup") \
                and not placeholder.get("password_hash"):
            # A fresh install: everything done so far (reading history,
            # favourites) belongs to the placeholder owner, and the person
            # switching this on is that owner. Give the account their name
            # instead of leaving it behind and starting a second one.
            if not update_user(placeholder["id"], username=identity.username,
                               needs_setup=False):
                return jsonify({"success": False,
                                "error": "could not update the owner account"}), 500
            message = f"The Store Owner account is now '{identity.username}'."
        elif account is None:
            # 'local', not 'sso': the person who set this up keeps the owner
            # role whatever the group map says later.
            if not create_user(identity.username, role="owner"):
                return jsonify({"success": False,
                                "error": "could not create the owner account"}), 500
            message = f"'{identity.username}' was added as a Store Owner."
        elif not account.get("is_active"):
            return jsonify({
                "success": False,
                "error": f"The account '{account['username']}' is disabled.",
            }), 409
        elif account.get("role") != "owner":
            if not update_user(account["id"], role="owner"):
                return jsonify({"success": False,
                                "error": "could not update the owner account"}), 500
            message = f"'{account['username']}' is now a Store Owner."

    from core.settings import set_setting
    for key, _name in sso.SETTING_KEYS:
        if values[key] != before[key] and not set_setting(key, values[key]):
            return jsonify({"success": False,
                            "error": "could not save the settings"}), 500

    warning = None
    if before["SSO_ENABLED"] and not config.enabled:
        # The proxy was this owner's only sign-in. Keep this browser signed in
        # so they can set a password if login stays on without it.
        _keep_acting_owner_signed_in(even_for_sso=True)
        if accounts_require_login() and count_owners_who_can_sign_in() == 0:
            warning = ("No Store Owner has a password. Set one on the Users "
                       "page now: this browser stays signed in, others cannot "
                       "sign in.")
    if config.enabled:
        app_logger.info("Single sign-on settings saved (enabled)")
    elif before["SSO_ENABLED"]:
        app_logger.info("Single sign-on switched off")

    payload = _sso_payload(values, config)
    payload["message"] = message
    payload["warning"] = warning
    return jsonify(payload)


@admin_bp.route("/users/<int:user_id>", methods=["PUT"])
@require_role("owner")
def update_user_route(user_id):
    """Update role/status/profile/password/library grants for an account.

    Guards the last active Store Owner from being demoted or deactivated.
    """
    target = get_user_by_id(user_id)
    if not target:
        return jsonify({"success": False, "error": "user not found"}), 404

    body = request.get_json(silent=True) or {}
    role = body.get("role")
    is_active = body.get("is_active")
    display_name = body.get("display_name")
    email = body.get("email")
    password = body.get("password")
    library_ids = body.get("library_ids")
    folder_paths = body.get("folder_paths")

    if role is not None and role.lower() not in VALID_ROLES:
        return jsonify({"success": False, "error": "invalid role"}), 400

    # Resolve a username change (only when it actually differs), guarding
    # against collisions with another account.
    new_username = None
    raw_username = (body.get("username") or "").strip()
    if raw_username and raw_username.lower() != target["username"].lower():
        clash = get_user_by_username(raw_username)
        if clash and clash["id"] != user_id:
            return jsonify({
                "success": False,
                "error": "username already exists",
            }), 409
        new_username = raw_username

    # Protect the last active owner from losing owner access.
    demoting = target["role"] == "owner" and role is not None and role != "owner"
    deactivating = target["role"] == "owner" and is_active is False
    if (demoting or deactivating) and count_owners() <= 1:
        return jsonify({
            "success": False,
            "error": "cannot remove the last Store Owner",
        }), 400

    update_user(
        user_id,
        username=new_username,
        role=role.lower() if role is not None else None,
        display_name=display_name,
        email=email,
        is_active=is_active,
    )
    login_was_required = is_login_required()
    if password:
        set_user_password(user_id, password)
        # The first password on an open install turns login on: keep the
        # owner who set it signed in on this browser.
        _keep_acting_owner_signed_in()
    if library_ids is not None:
        set_user_libraries(user_id, library_ids)
    if folder_paths is not None:
        set_user_folders(user_id, folder_paths)

    login_required = is_login_required()
    return jsonify({
        "success": True,
        "login_required": login_required,
        "login_turned_on": login_required and not login_was_required,
        "user": _user_payload(get_user_by_id(user_id)),
    })


@admin_bp.route("/users/<int:user_id>", methods=["DELETE"])
@require_role("owner")
def delete_user_route(user_id):
    """Delete an account. The last active Store Owner cannot be deleted."""
    target = get_user_by_id(user_id)
    if not target:
        return jsonify({"success": False, "error": "user not found"}), 404
    if target["role"] == "owner" and count_owners() <= 1:
        return jsonify({
            "success": False,
            "error": "cannot delete the last Store Owner",
        }), 400

    delete_user(user_id)
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Per-user API tokens (Store Owner only)
# ---------------------------------------------------------------------------


@admin_bp.route("/users/<int:user_id>/tokens", methods=["GET"])
@require_role("owner")
def list_user_tokens_route(user_id):
    """List a user's API tokens (metadata only — never the plaintext/hash)."""
    if not get_user_by_id(user_id):
        return jsonify({"success": False, "error": "user not found"}), 404
    return jsonify({"success": True, "tokens": list_api_tokens(user_id)})


@admin_bp.route("/users/<int:user_id>/tokens", methods=["POST"])
@require_role("owner")
def create_user_token_route(user_id):
    """Issue a new API token for a user. The plaintext token is returned exactly
    once; only its hash is stored."""
    if not get_user_by_id(user_id):
        return jsonify({"success": False, "error": "user not found"}), 404
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip() or None
    token = create_api_token(user_id, name=name)
    if not token:
        return jsonify({"success": False, "error": "could not create token"}), 500
    return jsonify({"success": True, "token": token, "name": name}), 201


@admin_bp.route("/tokens/<int:token_id>", methods=["DELETE"])
@require_role("owner")
def delete_token_route(token_id):
    """Revoke (delete) an API token by id."""
    if not delete_api_token(token_id):
        return jsonify({"success": False, "error": "token not found"}), 404
    return jsonify({"success": True})


@admin_bp.route("/debug-package", methods=["GET"])
def download_debug_package():
    """Build and return a redacted debug package (config, settings, logs) as a ZIP."""
    try:
        data = build_debug_package()
        return Response(
            data,
            mimetype="application/zip",
            headers={
                "Content-Disposition":
                    f"attachment; filename=clu-debug-{__version__}.zip",
            },
        )
    except Exception as e:
        app_logger.error(f"Failed to build debug package: {e}")
        return jsonify({"success": False, "error": str(e)}), 500
