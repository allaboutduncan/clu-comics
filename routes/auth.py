"""
Browser login gate + per-request identity resolution.

Authentication is *opt-in*: while only the implicit Store Owner exists, has no
password, and no CLU_USERNAME/CLU_PASSWORD env gate is configured, the app
requires no login and runs as the owner, exactly as the single-user app did.
Login/RBAC activate as soon as any account has a password, a second account
exists, or the env gate is set (see core.auth.is_login_required).

Credentials are validated against the ``users`` table (werkzeug-hashed
passwords); the legacy CLU_USERNAME/CLU_PASSWORD are migrated into a hashed
owner account at startup, so they continue to work through this same path.

OPDS, static, and /api/v1 routes are exempt from the browser gate (OPDS and the
token API carry their own identity).
"""
from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    current_app,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from core import sso
from core.auth import (
    check_request_permitted,
    current_user,
    is_login_required,
    load_current_user,
    path_matches_prefix,
    sso_outcome,
)
from core.auth_throttle import (
    SCOPE_LOGIN,
    client_address,
    retry_after_text,
    throttle as auth_throttle,
)
from core.config import apply_session_cookie_policy
from core.request_origin import check_current_request
from helpers.redirects import login_next_target, safe_redirect_target
from helpers.paging import PAGE_SIZES, DEFAULT_PER_PAGE, COLLECTION_DEFAULT_PER_PAGE
from core.database import (
    accounts_have_password,
    create_api_token,
    delete_api_token,
    delete_user_setting,
    get_user_preference,
    get_user_setting,
    get_user_setting_override,
    list_api_tokens,
    set_user_setting,
    update_last_login,
    verify_password,
)
from core.page_width import (
    DEFAULT_PAGE_WIDTH,
    chrome_container,
    is_valid_page_width,
    shell_classes,
)
from core.settings import get_setting, set_setting
from core.static_assets import STATIC_MAX_AGE, asset_version
from core.version import __version__
from core.themes import (
    BOOTSWATCH_THEMES,
    is_dark_theme,
    is_valid_theme,
    theme_display_name,
    theme_previews,
    theme_stylesheets,
)

auth_bp = Blueprint("auth", __name__)


def _resolve_request_theme():
    """The theme for this request: personal override, else the site default.

    ``app.config["BOOTSTRAP_THEME"]`` is the site default (loaded at startup by
    core.config.load_flask_config and kept live by /api/config/styling), so the
    middle link of the fallback chain costs no query — only an identified user
    with an override triggers a lookup, and that is one indexed PK hit.

    Memoized on ``g`` because a single render can call the context processor
    more than once. The teardown below clears the memo; without that,
    pytest-flask's shared app context would leak one user's theme into another
    user's request.
    """
    memo = getattr(g, "_clu_theme", None)
    if memo is not None:
        return memo

    theme = None
    try:
        user = getattr(g, "current_user", None)
        if user:
            theme = get_user_setting_override("bootstrap_theme", user_id=user["id"])
    except Exception:
        # This runs on every render, including error pages — a DB hiccup here
        # must degrade to the site default, not break the whole app.
        theme = None

    theme = theme or current_app.config.get("BOOTSTRAP_THEME", "default")
    g._clu_theme = theme
    return theme


def _site_page_width():
    """The owner's site-default page width (5s settings snapshot, no query)."""
    width = get_setting("PAGE_WIDTH")
    return width if is_valid_page_width(width) else DEFAULT_PAGE_WIDTH


def _resolve_request_page_width():
    """The page width this request renders with: the user's own choice, else the
    site default, else ``auto``.

    Same shape and the same reasons as _resolve_request_theme: memoized on
    ``g`` (cleared in _reset_request_identity), and a DB hiccup degrades to
    the site default rather than breaking the render.
    """
    memo = getattr(g, "_clu_page_width", None)
    if memo is not None:
        return memo

    width = None
    try:
        user = getattr(g, "current_user", None)
        if user:
            width = get_user_setting_override("page_width", user_id=user["id"])
    except Exception:
        width = None

    if not is_valid_page_width(width):
        try:
            width = _site_page_width()
        except Exception:
            width = DEFAULT_PAGE_WIDTH
    g._clu_page_width = width
    return width


# Every theme global for the <head> and the theme picker, in one place.
# Registered on this blueprint rather than in app.py so the test app, which
# registers the blueprints but cannot import app.py, renders the same head.
@auth_bp.app_context_processor
def _inject_theme_assets():
    theme = _resolve_request_theme()
    return {
        "bootstrap_theme": theme,
        "theme_is_dark": is_dark_theme(theme),
        "bootswatch_themes": BOOTSWATCH_THEMES,
        "theme_stylesheets": theme_stylesheets,
        "theme_display_name": theme_display_name,
        "theme_previews": theme_previews(
            lambda path: url_for("static", filename=path)),
        # Page width (core/page_width.py): base.html resolves the shell from
        # these, and header.html/footer.html follow it.
        "page_width": _resolve_request_page_width(),
        "page_width_shell": shell_classes,
        "page_width_chrome": chrome_container,
        # Signed in by a reverse proxy's header (core/sso.py): there is no
        # session to end, so header.html offers the proxy's sign-out URL.
        **_sso_template_values(),
    }


def _sso_template_values():
    signed_in = has_request_context() and sso_outcome()[1] is not None
    return {
        "sso_signed_in": signed_in,
        "sso_logout_url": sso.current_config().logout_url if signed_in else "",
    }


# The page sizes every "Per page" select offers (partials/filters.html
# per_page_select). A template global rather than a context value, because
# macros imported without context still see globals.
@auth_bp.app_template_global("clu_page_sizes")
def _clu_page_sizes():
    return PAGE_SIZES


# JS/CSS URL with a content-hash token: ``{{ asset('js/clu-toast.js') }}``.
# Never ``url_for('static', ...)`` plus a hand-made ``?v=`` -- a random suffix
# defeats the cache and a manual one goes stale (tests/unit/test_static_asset_urls.py).
# A file that cannot be found still renders (it 404s, as a typo did before),
# versioned with the app release instead.
@auth_bp.app_template_global("asset")
def _asset(filename):
    token = asset_version(current_app.static_folder, filename) or __version__
    return url_for("static", filename=filename, v=token)


# Only a static URL carrying the file's *current* token may be cached for a
# year: its bytes can never change under that URL. Anything else (no token, a
# stale token from an old page, a 404) keeps werkzeug's no-cache + ETag.
# Deliberately not SEND_FILE_MAX_AGE_DEFAULT, which is the default for every
# send_file in the app -- covers, downloads, page images.
@auth_bp.after_app_request
def _cache_versioned_static(response):
    try:
        if (
            request.endpoint == "static"
            and response.status_code in (200, 304)
            and request.args.get("v")
            and request.args.get("v") == asset_version(
                current_app.static_folder, (request.view_args or {}).get("filename")
            )
        ):
            cc = response.cache_control
            cc.no_cache = None
            cc.public = True
            cc.max_age = STATIC_MAX_AGE
            cc.immutable = True
            response.expires = datetime.now(timezone.utc) + timedelta(
                seconds=STATIC_MAX_AGE)
    except Exception:
        pass
    return response


# The size a list starts on (helpers/paging.py). per_page_select writes it onto
# the select as data-default-per-page, which is where the page scripts read it
# (CLU.defaultPerPage), so the browser never keeps a second copy of it.
@auth_bp.app_template_global("clu_default_per_page")
def _clu_default_per_page(kind=None):
    return COLLECTION_DEFAULT_PER_PAGE if kind == "collection" else DEFAULT_PER_PAGE


@auth_bp.record_once
def _apply_session_cookie_policy(state):
    """SameSite/HttpOnly session cookie on whichever app registers auth_bp
    (the real app also sets it in core.config.load_flask_config)."""
    apply_session_cookie_policy(state.app)


# Cross-site request forgery: every POST/PUT/PATCH/DELETE must come from
# CLU's own pages or a non-browser client (core/request_origin.py). An app-wide
# hook on the first blueprint app.py and the test app register, defined above
# require_login so it runs before anything else: no state may change first.
@auth_bp.before_app_request
def require_same_origin():
    return check_current_request()


# /logout stays exempt from the login gate and the role check: anyone may end
# their own session, and as a POST it would otherwise default to Clerk.
_EXEMPT_PREFIXES = (
    "/login", "/logout", "/static/", "/opds", "/api/insights", "/api/v1/",
)

# POST /download (api.py) is auth-free by design so the browser extension —
# which sends no Flask session cookie — can queue downloads; the GET on the same
# path is its help page. Matched exactly: the queue's status, cancel, retry,
# dismiss and clear endpoints are used by the logged-in Status page and go
# through the normal login and role check (core.auth.required_role_for_request).
_EXEMPT_PATHS = frozenset({"/download"})


@auth_bp.before_app_request
def require_login():
    """Resolve the current user for every request and gate browser access.

    Always populates ``g.current_user`` (to the owner in implicit-owner mode).
    Redirects to /login only when login is required and no user is
    authenticated.
    """
    if request.path in _EXEMPT_PATHS:
        return None
    # On a segment boundary, so /login exempts /login but not a future /login-x.
    if path_matches_prefix(request.path, _EXEMPT_PREFIXES):
        return None

    user = load_current_user()

    if not is_login_required():
        # Implicit-owner mode: no login, no RBAC — single-user behaviour.
        return None

    if user is None:
        # The proxy vouched for someone CLU will not let in (disabled, no
        # group with access, no account). A login form would be a dead end:
        # they are already signed in, as far as the proxy is concerned.
        _identity, _user, refusal = sso_outcome()
        if refusal:
            if request.path.startswith(("/api/", "/opds")):
                return jsonify({"error": "forbidden", "message": refusal}), 403
            return render_template("login.html", error=None, sso_refusal=refusal), 403
        # API namespaces get a JSON 401; browser routes redirect to login.
        if request.path.startswith(("/api/", "/opds")):
            return jsonify({"error": "unauthorized"}), 401
        return redirect(url_for("auth.login", next=login_next_target()))

    # Multi-user mode: enforce role-based access for the resolved user.
    return check_request_permitted(user)


@auth_bp.teardown_app_request
def _reset_request_identity(exc=None):
    """Clear the per-request identity cache at request teardown.

    ``load_current_user`` memoizes the resolved user on ``g.current_user`` for
    the duration of a request. In production each request gets its own
    application context, so this is discarded automatically. When an application
    context spans multiple requests, though — e.g. pytest-flask pushes one shared
    context per test — the cached user would otherwise leak into the next request
    (a logged-out session still reads as authenticated; a second user's write is
    attributed to the first). Popping it here guarantees every request resolves
    its own identity from its own session.

    ``_clu_theme`` (_resolve_request_theme above) is memoized the same way and
    derives from the same identity, so it has to be cleared here for the same
    reason — otherwise one user's theme renders on another user's page.
    ``_clu_page_width`` likewise.
    """
    g.pop("current_user", None)
    g.pop("_clu_sso", None)
    g.pop("_clu_theme", None)
    g.pop("_clu_page_width", None)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if not is_login_required():
        return redirect(url_for("index"))
    # Already signed in by the proxy: the form has nothing to add.
    if request.method == "GET" and sso_outcome()[1] is not None:
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        address = client_address()

        # Refused before the password is checked, so a guess made inside the
        # window teaches nothing. Keyed on (address, attempted username) and
        # never on the account alone: the same page and status whether or
        # not the username exists (core/auth_throttle.py).
        wait = auth_throttle.retry_after(SCOPE_LOGIN, address, username)
        if wait:
            response = current_app.make_response((
                render_template("login.html", error=retry_after_text(wait)),
                429,
            ))
            response.headers["Retry-After"] = str(wait)
            return response

        user = verify_password(username, password)
        if not user:
            auth_throttle.record_failure(SCOPE_LOGIN, address, username)
        if user:
            auth_throttle.record_success(SCOPE_LOGIN, address, username)
            session["user_id"] = user["id"]
            session["authenticated"] = True  # legacy flag, kept for compatibility
            update_last_login(user["id"])
            # Only a same-site path is followed; anything else (an absolute
            # URL, //host, a backslash variant...) lands on the index.
            next_url = safe_redirect_target(
                request.args.get("next"), request.script_root
            ) or url_for("index")
            return redirect(next_url)

        error = "Invalid username or password."

    return render_template("login.html", error=error, sso_only=_sso_only())


def _sso_only():
    """True when single sign-on is on and no account could use the form."""
    return sso.is_enabled() and not accounts_have_password()


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    """End the session. POST only: a link or an image on another page must not
    be able to log anyone out. A GET (an old bookmark) changes nothing and
    lands on the index, which sends an anonymous visitor on to /login."""
    if request.method != "POST":
        return redirect(url_for("index"))
    session.clear()
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------------------
# Self-service account page: any logged-in user manages their OWN API tokens.
#
# Token minting used to be owner-only (via /api/admin). These routes let every
# role (reader included) create/list/revoke tokens scoped to themselves. All
# operations pass g.current_user["id"] to the user-scoped DB helpers, so a user
# can never see or delete another user's tokens. The reader-write allowance for
# the POST/DELETE lives in core.auth._READER_WRITE_PREFIXES ("/api/account/").
# A token only ever authenticates as its owner, so it grants no privilege the
# user doesn't already have.
# ---------------------------------------------------------------------------


@auth_bp.route("/account")
def account():
    """Self-service account page: appearance, dashboard layout, API tokens.

    Initial state is rendered server-side (as /config does) rather than fetched,
    so the panes don't flicker and there's no extra GET route to secure.
    """
    from routes.collection import (
        DEFAULT_DASHBOARD_ORDER,
        dashboard_section_meta,
        get_dashboard_order,
    )

    site_theme = get_user_preference("bootstrap_theme", default="default") or "default"
    theme_override = get_user_setting_override("bootstrap_theme")
    site_page_width = _site_page_width()
    page_width_override = get_user_setting_override("page_width")
    if not is_valid_page_width(page_width_override):
        page_width_override = None

    return render_template(
        "account.html",
        # Passed explicitly rather than relying on app.py's context processor, so
        # this page renders standalone (the route tests build their own app).
        bootswatch_themes=BOOTSWATCH_THEMES,
        # Appearance
        account_theme=theme_override or site_theme,
        theme_is_override=theme_override is not None,
        site_theme=site_theme,
        # Page width
        account_page_width=page_width_override or site_page_width,
        page_width_is_override=page_width_override is not None,
        site_page_width=site_page_width,
        # Dashboard layout
        dashboard_order=get_dashboard_order(),
        dashboard_hidden=get_user_setting("dashboard_hidden", default=[]) or [],
        dashboard_is_override=get_user_setting_override("dashboard_order") is not None,
        dashboard_section_meta=dashboard_section_meta(),
        default_dashboard_order=DEFAULT_DASHBOARD_ORDER,
    )


# Per-user personalization. These MUST stay under "/api/account/" — that prefix
# is what core.auth._READER_WRITE_PREFIXES matches to let a Reader POST to their
# own data. Renaming them to e.g. /api/settings/* would 403 every reader.
# tests/routes/test_rbac.py pins this.


@auth_bp.route("/api/account/appearance", methods=["POST"])
def account_save_appearance():
    """Save (or clear) the current user's personal theme override."""
    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401

    body = request.get_json(silent=True) or {}

    if body.get("useSiteDefault"):
        delete_user_setting("bootstrap_theme", user_id=user["id"])
        site = get_user_preference("bootstrap_theme", default="default") or "default"
        return jsonify({"success": True, "theme": site, "override": False})

    theme = (body.get("bootstrapTheme") or "").strip()
    if not is_valid_theme(theme):
        return jsonify({"success": False, "error": "Unknown theme"}), 400

    # Deliberately does NOT touch app.config["BOOTSTRAP_THEME"] — that is the
    # site default, which only the owner changes via /api/config/styling.
    if not set_user_setting("bootstrap_theme", theme, user_id=user["id"]):
        return jsonify({"success": False, "error": "Could not save theme"}), 500
    return jsonify({"success": True, "theme": theme, "override": True})


@auth_bp.route("/api/account/page-width", methods=["POST"])
def account_save_page_width():
    """Save (or clear) the current user's personal page width override."""
    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401

    body = request.get_json(silent=True) or {}

    if body.get("useSiteDefault"):
        delete_user_setting("page_width", user_id=user["id"])
        return jsonify({"success": True, "pageWidth": _site_page_width(), "override": False})

    width = (body.get("pageWidth") or "").strip()
    if not is_valid_page_width(width):
        return jsonify({"success": False, "error": "Unknown page width"}), 400

    if not set_user_setting("page_width", width, user_id=user["id"]):
        return jsonify({"success": False, "error": "Could not save page width"}), 500
    return jsonify({"success": True, "pageWidth": width, "override": True})


# The site default. Lives here rather than in app.py (where /api/config/styling
# is) so it can be tested; "/api/config/" is owner-only in core.auth.
@auth_bp.route("/api/config/page-width", methods=["POST"])
def save_site_page_width():
    """Save the site-default page width."""
    body = request.get_json(silent=True) or {}
    width = (body.get("pageWidth") or "").strip()
    if not is_valid_page_width(width):
        return jsonify({"success": False, "error": "Unknown page width"}), 400

    if not set_setting("PAGE_WIDTH", width):
        return jsonify({"success": False, "error": "Could not save page width"}), 500
    # As with the theme: setting the default also resets the owner to follow
    # it, or an owner with a personal choice would save here and see nothing.
    user = current_user()
    if user is not None:
        delete_user_setting("page_width", user_id=user["id"])
    return jsonify({"success": True, "pageWidth": width})


@auth_bp.route("/api/account/dashboard", methods=["POST"])
def account_save_dashboard():
    """Save (or clear) the current user's personal dashboard layout."""
    from routes.collection import get_dashboard_order, sanitize_dashboard_payload

    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401

    body = request.get_json(silent=True) or {}

    if body.get("useSiteDefault"):
        delete_user_setting("dashboard_order", user_id=user["id"])
        delete_user_setting("dashboard_hidden", user_id=user["id"])
        return jsonify({
            "success": True,
            "override": False,
            "dashboardOrder": get_dashboard_order(user_id=user["id"]),
            "dashboardHidden": get_user_setting(
                "dashboard_hidden", default=[], user_id=user["id"]
            ) or [],
        })

    order, hidden = sanitize_dashboard_payload(
        body.get("dashboardOrder", []), body.get("dashboardHidden", [])
    )
    set_user_setting("dashboard_order", order, user_id=user["id"])
    set_user_setting("dashboard_hidden", hidden, user_id=user["id"])
    return jsonify({
        "success": True,
        "override": True,
        "dashboardOrder": order,
        "dashboardHidden": hidden,
    })


@auth_bp.route("/api/account/tokens", methods=["GET"])
def account_list_tokens():
    """List the current user's API tokens (metadata only)."""
    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({"success": True, "tokens": list_api_tokens(user["id"])})


@auth_bp.route("/api/account/tokens", methods=["POST"])
def account_create_token():
    """Issue a new API token for the current user. Plaintext is returned once."""
    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip() or None
    token = create_api_token(user["id"], name=name)
    if not token:
        return jsonify({"success": False, "error": "could not create token"}), 500
    return jsonify({"success": True, "token": token, "name": name}), 201


@auth_bp.route("/api/account/tokens/<int:token_id>", methods=["DELETE"])
def account_delete_token(token_id):
    """Revoke one of the current user's tokens (scoped to the owner)."""
    user = current_user()
    if user is None:
        return jsonify({"error": "unauthorized"}), 401
    if not delete_api_token(token_id, user_id=user["id"]):
        return jsonify({"success": False, "error": "token not found"}), 404
    return jsonify({"success": True})
