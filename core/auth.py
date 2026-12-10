"""
Multi-user identity & role-based access control (RBAC).

This module owns the notion of "who is the current user" and "may they do
this". It is deliberately additive: until a password is set on any account
(and while only one account exists) the app runs in *implicit-owner* mode —
every request is treated as the Store Owner and no login is required — so a
single-user install that never set a password behaves exactly as before. A
password means login (see is_login_required), and so does trusted-header
single sign-on (core/sso.py).

Role hierarchy (ascending privilege):

    reader  — read/view comics, personal reading data
    clerk   — reader + file ops, metadata/scrape, downloads, pull list
    owner   — clerk + app settings, user management, library grants

Identity is resolved once per request into ``flask.g.current_user`` (a plain
dict from the ``users`` table, or None). The browser path is wired from
``routes/auth.py``; the ``/api/v1`` token path sets ``g.current_user`` from its
own bearer-token ``before_request`` hook.
"""
import functools
import os

from flask import g, request, redirect, url_for, jsonify, flash

from core import sso
from core.database import (
    accounts_require_login,
    get_owner_user,
    get_user_by_id,
)

# Ascending privilege. Unknown roles sort to 0 (deny everything).
ROLE_LEVELS = {"reader": 1, "clerk": 2, "owner": 3}


def role_at_least(user, minimum):
    """True if ``user`` holds at least the ``minimum`` role."""
    if not user:
        return False
    return ROLE_LEVELS.get(user.get("role"), 0) >= ROLE_LEVELS.get(minimum, 99)


def get_owner():
    """Return the Store Owner account (the implicit-mode identity)."""
    return get_owner_user()


def is_login_required():
    """Whether the app should force login.

    A password means login. True as soon as any account has a password (the
    owner setting one on a single-account install included), when more than
    one account exists, or when the legacy ``CLU_USERNAME``/``CLU_PASSWORD``
    env gate is configured. Only an install where no password was ever set
    stays login-free, with everyone acting as the owner
    (core.database.accounts_require_login).

    Also True while trusted-header single sign-on is on (core/sso.py): a
    request that did not come through the proxy must never be the implicit
    owner, whether or not any account has a password.
    """
    if os.environ.get("CLU_USERNAME") and os.environ.get("CLU_PASSWORD"):
        return True
    if sso.is_enabled():
        return True
    return accounts_require_login()


def sso_outcome():
    """``(identity, user, refusal)`` for a proxy-asserted sign-in, memoised.

    ``identity`` is None for every request that is not one (SSO off, the peer
    is not a trusted proxy, no user header). Otherwise exactly one of ``user``
    and ``refusal`` is set. Cached on ``g`` and cleared at teardown with the
    rest of the request identity (routes/auth.py).
    """
    cached = getattr(g, "_clu_sso", None)
    if cached is None:
        identity = sso.header_identity(request)
        if identity is None:
            cached = (None, None, None)
        else:
            cached = (identity,) + sso.user_for_identity(identity)
        g._clu_sso = cached
    return cached


def resolve_current_user():
    """Resolve the effective user for this request.

    The user a trusted proxy names, when there is one: it wins over a session
    cookie, and a refused one is nobody (never the session's user). Otherwise
    the session-authenticated user if present; otherwise the implicit owner
    when login is not required; otherwise None (anonymous / must log in).
    """
    from flask import session

    identity, sso_user, _refusal = sso_outcome()
    if identity is not None:
        return sso_user

    uid = session.get("user_id")
    if uid:
        user = get_user_by_id(uid)
        if user and user.get("is_active"):
            return user
    if not is_login_required():
        return get_owner()
    return None


def load_current_user():
    """Populate ``g.current_user`` for the request. Idempotent."""
    if getattr(g, "current_user", None) is None:
        g.current_user = resolve_current_user()
    return g.current_user


def current_user():
    """Return the request's current user, resolving lazily if needed."""
    user = getattr(g, "current_user", None)
    if user is None:
        user = load_current_user()
    return user


def bearer_token_from_header(auth_header):
    """The token in an ``Authorization: Bearer <token>`` value, or None.

    None means *no credential was presented* (no header, another scheme, or an
    empty token), which is an unauthenticated request rather than a failed
    guess and is never counted by the throttle.
    """
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    presented = auth_header[len("Bearer "):].strip()
    return presented or None


def user_for_bearer_token(presented, legacy_digest=None):
    """``(matched, user)`` for a presented API token.

    ``matched`` is False when the token is unknown. The legacy global token
    matches as the Store Owner, which may be None on a database with no owner
    row; that is still a match, as it always was.

    Both kinds are stored only as a sha256 digest, so the presented token is
    hashed and the digests compared; no secret is compared directly. The
    legacy digest is compared with ``hmac.compare_digest`` over bytes.
    """
    import hmac
    from core.database import (
        _hash_token, get_api_token_digest, get_user_by_token_hash,
    )

    if not presented:
        return False, None
    presented_digest = _hash_token(presented)
    user = get_user_by_token_hash(presented_digest)
    if user:
        return True, user
    if legacy_digest is None:
        legacy_digest = get_api_token_digest()
    if legacy_digest and hmac.compare_digest(
        presented_digest.encode("utf-8"), str(legacy_digest).encode("utf-8")
    ):
        return True, get_owner()
    return False, None


def resolve_optional_bearer_user(auth_header):
    """Resolve an optional ``Authorization: Bearer <token>`` header to a user.

    For endpoints that are public by default but can be *personalised* with an
    API token (e.g. ``/api/insights`` for a Homepage widget). Returns a
    ``(status, value)`` tuple:

        ("anonymous", None)  no Bearer credentials — the caller should fall
                             back to its default identity (the Store Owner).
        ("ok", user_dict)    a valid per-user token, or the legacy global token
                             (which maps to the Store Owner).
        ("invalid", None)    a Bearer token was presented but matched nothing —
                             the caller should reject with 401 so a
                             misconfigured token isn't silently served as the
                             owner's data.
        ("throttled", secs)  this client address failed too many token checks
                             (core/auth_throttle.py); the token was NOT
                             checked. The caller answers 429 with
                             ``Retry-After: secs``.

    Unlike the ``/api/v1`` gate this never 503s: a missing token is a valid
    anonymous state, not an error. The per-user tokens are the same ones minted
    in Settings → Users and used by ``/api/v1``.
    """
    from core.auth_throttle import (
        SCOPE_TOKEN, client_address, throttle, token_account_key,
    )

    presented = bearer_token_from_header(auth_header)
    if presented is None:
        return "anonymous", None

    address = client_address()
    token_key = token_account_key(presented)
    wait = throttle.retry_after(SCOPE_TOKEN, address, token_key)
    if wait:
        return "throttled", wait

    matched, user = user_for_bearer_token(presented)
    if matched:
        throttle.record_success(SCOPE_TOKEN, address, token_key)
        return "ok", user

    throttle.record_failure(SCOPE_TOKEN, address, token_key)
    return "invalid", None


def _wants_json():
    """True when the caller expects a JSON error rather than an HTML redirect."""
    return request.path.startswith("/api/") or request.path.startswith("/opds")


def _deny(status=403):
    if _wants_json():
        return jsonify({"error": "forbidden" if status == 403 else "unauthorized"}), status
    if status == 401:
        from helpers.redirects import login_next_target
        return redirect(url_for("auth.login", next=login_next_target()))
    flash("You don't have permission to do that.")
    # index is the app-level landing route; fall back to root if unavailable.
    try:
        return redirect(url_for("index"))
    except Exception:
        return redirect("/")


def require_role(minimum):
    """Decorator: require the current user to hold at least ``minimum`` role.

    Emits JSON 403 for API/OPDS routes, redirect/flash for HTML routes. In
    implicit-owner mode the owner satisfies every role.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            if not is_login_required():
                return fn(*args, **kwargs)  # implicit-owner mode: unrestricted
            user = current_user()
            if user is None:
                return _deny(401)
            if not role_at_least(user, minimum):
                return _deny(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorator


# ---------------------------------------------------------------------------
# Folder-level access
#
# Library grants (library_permissions) are the coarse gate; folder grants
# (user_folder_permissions) refine access WITHIN a granted library. A grant on a
# folder covers that folder and every descendant (nested inheritance). A granted
# library with no folder grants shows nothing. A grant equal to the library root
# = the whole library. Owners and single-user (implicit-owner) installs bypass
# all of this and get full access.
#
# folder_access_level() returns one of:
#   'full'     — view + read files here (path at/under a grant).
#   'traverse' — path is an ancestor of a grant: list it so the user can navigate
#                down, but its direct contents must be filtered (grant siblings
#                stay hidden). NOT sufficient to serve a file.
#   'none'     — no access.
# ---------------------------------------------------------------------------


def _load_scope(user):
    """Fetch a non-owner's scope once so a whole listing can be filtered without
    per-item DB hits. Returns (libraries, granted_library_ids, grant_paths)."""
    from core.database import get_libraries, get_user_folder_paths

    libraries = get_libraries(enabled_only=True)
    granted = accessible_library_ids(user)
    grants = (
        [os.path.normpath(g) for g in get_user_folder_paths(user["id"])]
        if user else []
    )
    return libraries, granted, grants


def _under_root(norm, root):
    """Separator-bounded: ``/data/X`` is under ``/data`` but not ``/data/X-Men``."""
    if norm == root:
        return True
    prefix = root if root.endswith(os.sep) else root + os.sep
    return norm.startswith(prefix)


def _containing_library(norm, libraries):
    """``(root, id)`` of the MOST SPECIFIC library containing ``norm``, or None.

    Libraries can nest (a library root inside another). The innermost one owns
    the path: its grants decide access, whichever order the libraries are
    listed in. Taking the first match instead let an outer library listed first
    shadow every grant on the inner one.
    """
    best = None
    for lib in libraries:
        root = os.path.normpath(lib["path"])
        if _under_root(norm, root) and (best is None or len(root) > len(best[0])):
            best = (root, lib["id"])
    return best


def _level_for(path, libraries, granted, grants):
    """Pure access-level computation against pre-loaded scope (see _load_scope)."""
    if not path:
        return "none"
    norm = os.path.normpath(path)

    found = _containing_library(norm, libraries)
    if found is None:
        return "none"
    lib_root, lib_id = found
    if lib_id not in granted:
        return "none"

    in_lib = [g for g in grants if _under_root(g, lib_root)]
    if not in_lib:
        return "none"  # granted library, no folder picks -> nothing

    for g in in_lib:
        if norm == g or norm.startswith(g + os.sep):
            return "full"
    for g in in_lib:
        if g.startswith(norm + os.sep):
            return "traverse"
    return "none"


def folder_access_level(user, path):
    """Return 'full' | 'traverse' | 'none' for ``user`` accessing ``path``."""
    if not is_login_required():
        return "full"
    if not user:
        return "none"
    if user.get("role") == "owner":
        return "full"
    if not path:
        return "none"
    libraries, granted, grants = _load_scope(user)
    return _level_for(path, libraries, granted, grants)


def accessible_folder_prefixes(user):
    """Return the absolute folder prefixes a user may see, or None when
    unrestricted (owner / implicit-owner mode).

    Used by DB-aggregate readers (the metadata browser) to constrain rows to the
    user's granted subtrees. A non-owner with granted libraries but no folder
    picks — and an anonymous user in multi-user mode — returns [] (sees nothing).
    """
    if not is_login_required():
        return None
    if user and user.get("role") == "owner":
        return None
    if not user:
        return []
    libraries, granted, grants = _load_scope(user)
    out = []
    for g in grants:
        # The grant belongs to the most specific library containing it, the
        # same rule _level_for applies to the paths it is compared against.
        found = _containing_library(g, libraries)
        if found and found[1] in granted:
            out.append(g)
    return out


def user_can_access_path(user, path):
    """True if ``user`` may fully view and read files under ``path``.

    Owners bypass all scoping. Non-owners need the containing library granted AND
    a folder grant covering the path. This is the strict check used by
    file-serve, the reader, OPDS and the token API — a 'traverse'-only ancestor
    directory does NOT satisfy it.
    """
    return folder_access_level(user, path) == "full"


# ---------------------------------------------------------------------------
# Centralized route policy (role required per request)
#
# Enforcement is applied ONLY when login is required (multi-user mode). In
# implicit-owner mode the gate is skipped entirely, so single-user installs are
# unaffected. Owners always satisfy every rule.
#
# The policy leans on a safe default: any *mutating* request (POST/PUT/DELETE/
# PATCH) that isn't otherwise classified requires Clerk, while reads default to
# Reader. That means most file/metadata/download mutations are covered without
# enumeration; we only enumerate the Owner surface, the few GET-sensitive Clerk
# areas, and the personal-data writes a Reader must be allowed to perform.
# ---------------------------------------------------------------------------

_MUTATING_METHODS = {"POST", "PUT", "DELETE", "PATCH"}

# Owner-only regardless of method (settings, system, DB, user/token admin).
_OWNER_PREFIXES = (
    "/api/admin",
    "/config",
    "/api/config/",
    "/api/database",
    "/api/komga",
    "/api/kavita",             # site-wide Kavita sync settings (a user's own link is /api/account/kavita)
    "/api/save-",              # schedule save endpoints
    "/schedules",
    "/gcd-import",
    "/restart",
    "/api/rebuild-file-index",
    "/api/providers",          # provider credentials (secrets)
    "/users",                  # user-management page
    "/library-health",         # Library Health page (damaged-file worklist, duplicates)
    "/problem-files",          # its old URL (redirects)
    "/api/problem-files",
    "/setup-owner",            # first-run owner setup page
    "/import",                 # Mylar3 importer page (writes client/indexer secrets)
    "/api/import",
    "/api/setup",              # Guided Setup (preflight reads paths, uid, owner state)
    "/setup",                  # Guided Setup page (also covers /setup-owner above)
    # Download client and indexer configuration holds credentials, and the
    # only pages that manage it (/config, /setup) are owner-only. The two
    # /api/download-clients routes Clerk pages use are listed just below.
    "/api/download-clients",
    "/api/indexers",
)

# Under an owner prefix but used by Clerk pages: the manual search modal reads
# the source order, and the Status page clears finished Usenet/DC++ rows.
# Neither reads or writes client configuration. Exact paths, so a new
# /api/download-clients route is owner-only until someone decides otherwise.
_CLERK_PATHS_UNDER_OWNER_PREFIXES = frozenset({
    "/api/download-clients/sources",
    "/api/download-clients/downloads/clear",
})

# GET is Reader (browsing), but creating/editing/deleting requires Owner.
_OWNER_MUTATION_PREFIXES = (
    "/api/libraries",
    "/api/publishers",
)

# Personal-data writes a Reader may perform on their own data. Trailing slashes
# keep these from swallowing unrelated paths (e.g. "/api/reading-lists").
_READER_WRITE_PREFIXES = (
    "/api/read/",              # /api/read/<path>/page/<n>
    "/api/mark-comic-read",    # records the reader's own read history
    "/api/reading-position",
    "/api/reading-stats",
    "/api/favorites",          # favorites_bp
    "/api/to-read",
    "/to-read",
    "/api/continue-reading",
    "/api/on-the-stack",
    "/api/account/",           # a user managing their OWN API tokens (self-service)
)

# Read-only endpoints that use POST purely to carry a request body (a batch of
# paths), not to mutate anything. Without an explicit entry these fall through
# to the "mutation → clerk" default and 403 for Readers, breaking the parts of
# the collection grid that load lazily via these batch endpoints — folder
# thumbnails and folder/file counts — which every role must be able to view.
# Keep this list to genuine reads.
_READER_READ_POST_PREFIXES = (
    "/api/browse-thumbnails",  # batch folder-thumbnail lookup
    "/api/browse-metadata",    # batch folder/file counts
)

# Clerk-level areas where even GET is a Clerk feature (not just Reader viewing).
_CLERK_PREFIXES = (
    "/api/getcomics",
    "/api/download-runs",      # automatic download run reports (Status page)
    "/download_status",        # download queue rows (Status page): /download_status/<id>, /download_status_all
    "/api/usenet",
    "/api/dcpp",
    "/api/pull-list",
    "/api/releases",           # publisher map behind the Clerk-only /releases page
    "/api/bulk-metadata",
    "/api/source-wall",
    "/api/weekly-packs",
    "/logs/tail",              # raw app/monitor log content (can expose system info)
    "/stream/",                # runs delete/convert/rebuild scripts over GET (GHSA-4v7f-qm46-8fw4)
    "/list-downloads",         # the File Manager's WATCH/TARGET listing
)

# Browser *pages* that are Clerk features (file management, pull list,
# releases/wanted, downloads, weekly packs, series search, publishers, metadata
# history). These are GET routes that would otherwise default to Reader; listing
# them here keeps Readers off both the page (direct-URL access → 403/redirect)
# and its nav entry (the template gates on the same role). The API endpoints
# backing them are already covered by _CLERK_PREFIXES / _OWNER_* above. Matched
# by exact path so a prefix can't swallow an unrelated reader route.
_CLERK_PAGE_PATHS = frozenset({
    "/files",            # File Manager
    "/pull-list",        # My Pull List
    "/releases",         # Weekly Releases
    "/wanted",           # Wanted Issues
    "/status",           # Download Status
    "/weekly-packs",     # Weekly Packs
    "/series-search",    # Series Search
    "/publishers",       # Publishers
    "/metadata/history",  # Metadata History
    "/source-wall",      # Source Wall
    "/logs",             # Logs viewer (can expose system info)
    "/app-logs",         # Logs alias (redirects to /logs)
    "/mon-logs",         # Logs alias (redirects to /logs)
})


def path_matches_prefix(path, prefixes):
    """True if ``path`` is one of ``prefixes`` or below one on a ``/`` boundary.

    A prefix that already ends in ``/`` matches what follows it. Otherwise
    ``/api/favorites`` matches ``/api/favorites`` and ``/api/favorites/x`` but
    not ``/api/favorites-admin``. Used where a prefix *grants* (the Reader
    tables, the login exemptions), so a future route whose name merely starts
    the same way is not swept in.
    """
    for prefix in prefixes:
        if prefix.endswith("/"):
            if path.startswith(prefix):
                return True
        elif path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def required_role_for_request():
    """Return the minimum role required for the current request's path+method."""
    path = request.path
    mutating = request.method in _MUTATING_METHODS

    if path in _CLERK_PATHS_UNDER_OWNER_PREFIXES:
        return "clerk"
    if path.startswith(_OWNER_PREFIXES):
        return "owner"
    if mutating and path.startswith(_OWNER_MUTATION_PREFIXES):
        return "owner"
    # The Reader tables lower the bar, so they match on a segment boundary.
    # The Owner/Clerk tables raise it and keep plain prefix matching.
    if path_matches_prefix(path, _READER_WRITE_PREFIXES):
        return "reader"
    if path_matches_prefix(path, _READER_READ_POST_PREFIXES):
        return "reader"
    if path in _CLERK_PAGE_PATHS:
        return "clerk"
    if path.startswith(_CLERK_PREFIXES):
        return "clerk"
    if mutating:
        return "clerk"
    return "reader"


def check_request_permitted(user):
    """Return a deny response if ``user`` lacks the role required for this
    request, else None. Caller is responsible for only invoking this in
    multi-user mode."""
    required = required_role_for_request()
    if not role_at_least(user, required):
        return _deny(403 if user else 401)
    return None


def accessible_library_ids(user):
    """Return the set of library ids ``user`` may access.

    Owners (and, defensively, a missing user in implicit-owner mode) get every
    enabled library; other users get exactly their granted set.
    """
    from core.database import get_libraries, get_user_library_ids

    if not user or user.get("role") == "owner":
        return {lib["id"] for lib in get_libraries(enabled_only=True)}
    return get_user_library_ids(user["id"])


def filter_paths_for_user(user, items, key=None, allow_traverse=False):
    """Filter a list of paths (or dicts) to those the user may access.

    ``key`` names the dict field holding the path when ``items`` are dicts;
    when None, ``items`` are treated as plain path strings. No-op (returns the
    input) in implicit-owner mode so single-user installs are unaffected.

    ``allow_traverse`` keeps navigable ancestor directories (those on the path to
    a grant): pass True when filtering a directory listing so the user can walk
    down to a granted subfolder; keep it False for recent-files / search results,
    which must be fully accessible.
    """
    if not is_login_required():
        return items
    if user and user.get("role") == "owner":
        return items
    if not user:
        return []

    libraries, granted, grants = _load_scope(user)
    allowed = ("full", "traverse") if allow_traverse else ("full",)

    def _ok(path):
        return _level_for(path, libraries, granted, grants) in allowed

    if key is None:
        return [p for p in items if _ok(p)]
    return [it for it in items if _ok(it.get(key))]


def enforce_path_access(path, mode="full"):
    """Return a deny response if the current user may not access ``path``, else
    None. No-op in implicit-owner mode.

    ``mode='full'`` (default) is the strict check for file-serve / reader routes.
    ``mode='browse'`` also permits a 'traverse'-only ancestor directory, so a
    browse/list route can render the directory (its contents must then be run
    through ``filter_paths_for_user(..., allow_traverse=True)``).

    Call this inline *after* the path has been normalised to an absolute
    filesystem path.
    """
    if not is_login_required():
        return None
    user = current_user()
    if user is None:
        return _deny(401)
    level = folder_access_level(user, path)
    allowed = ("full", "traverse") if mode == "browse" else ("full",)
    if level not in allowed:
        return _deny(403)
    return None


def file_op_refusal(*paths):
    """Return ``(message, status)`` if the current user may not act on every one
    of ``paths`` through a file-management route, else None.

    The File Manager routes (``routes/files.py``) take raw absolute paths from
    the request body and read, write, move or delete them. Their *listing* is a
    live filesystem view, but the operations must still respect the same
    boundary as every other reader (GHSA-3258-jj8j-8878): a Clerk granted only
    ``LibA/Marvel`` could otherwise read ``LibA/DC`` through ``/get-image-data``
    or create and move files there.

    For a non-owner in multi-user mode a path must be either:

    - inside an enabled library, with a folder grant giving ``'full'`` access
      (a 'traverse'-only ancestor is not enough to modify or read it); or
    - inside WATCH or TARGET and *not* inside any library. The download staging
      folders carry no folder grants, and Clerks own the download pipeline.

    Anything else -- ``/config``, ``/etc``, a relative path, a ``..`` escape --
    is refused. Owners and implicit-owner (single-user) mode are unrestricted,
    exactly as ``folder_access_level`` treats them.

    Every path is normalised first, so ``/data/Marvel/../DC`` is judged as
    ``/data/DC``. Callers must check *every* path an operation touches: the
    source and the destination of a move, each entry of a batch.
    """
    if not is_login_required():
        return None
    user = current_user()
    if user is None:
        return "Login required", 401
    if user.get("role") == "owner":
        return None

    libraries, granted, grants = _load_scope(user)
    lib_roots = [os.path.normpath(lib["path"]) for lib in libraries]

    from core.config import get_watch_dir, get_target_dir
    staging = [os.path.normpath(d) for d in (get_watch_dir(), get_target_dir()) if d]

    def _under(norm, roots):
        return any(norm == r or norm.startswith(r + os.sep) for r in roots)

    for path in paths:
        if not path or not isinstance(path, str):
            return "Access denied", 403
        norm = os.path.normpath(path)
        if _under(norm, lib_roots):
            if _level_for(norm, libraries, granted, grants) != "full":
                return "Access denied - you do not have access to this folder", 403
        elif not _under(norm, staging):
            return "Access denied - path is outside the library", 403
    return None


def require_library_access(path_arg="path"):
    """Decorator: require the current user to have access to the library that
    contains the request's target path.

    The path is read (in order) from the view kwargs, query string, then form
    body, under the name ``path_arg``.
    """
    def decorator(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            if not is_login_required():
                return fn(*args, **kwargs)  # implicit-owner mode: unrestricted
            user = current_user()
            if user is None:
                return _deny(401)
            target = (
                kwargs.get(path_arg)
                or request.args.get(path_arg)
                or request.form.get(path_arg)
            )
            if not user_can_access_path(user, target):
                return _deny(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorator
