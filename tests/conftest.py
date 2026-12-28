"""
Root test configuration and fixtures.

Sets up environment variables BEFORE any app modules are imported,
to prevent import-time side effects (log file creation, config loading, etc.)
from writing to production paths.
"""
import os
import sys
import tempfile
import logging

# ---------------------------------------------------------------------------
# Environment setup (runs at import time, before any test module loads)
# ---------------------------------------------------------------------------
# Create a temp dir for config/logs that persists for the test session
_TEST_CONFIG_DIR = tempfile.mkdtemp(prefix="clu_test_config_")
os.environ["CONFIG_DIR"] = _TEST_CONFIG_DIR

# Ensure the project root is on sys.path so imports work
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# ---------------------------------------------------------------------------
# Shim optional C-extension packages used at production import time but not
# always installed in the test env. Mirrors tests/routes/conftest.py so unit
# tests that touch app_state / providers work the same way.
# ---------------------------------------------------------------------------
import types as _types
from unittest.mock import MagicMock as _MM


def _ensure_fake_module(name, attrs=None):
    if name not in sys.modules:
        mod = _types.ModuleType(name)
        if attrs:
            for k, v in attrs.items():
                setattr(mod, k, v)
        sys.modules[name] = mod
    return sys.modules[name]


try:
    import apscheduler  # noqa: F401
except ImportError:
    _ensure_fake_module("apscheduler")
    _ensure_fake_module("apscheduler.schedulers")
    _ensure_fake_module("apscheduler.schedulers.background",
                        {"BackgroundScheduler": _MM})
    _ensure_fake_module("apscheduler.triggers")
    _ensure_fake_module("apscheduler.triggers.cron", {"CronTrigger": _MM})
    _ensure_fake_module("apscheduler.triggers.date", {"DateTrigger": _MM})

try:
    import cloudscraper  # noqa: F401
except ImportError:
    _cs = _ensure_fake_module("cloudscraper")
    _cs.create_scraper = _MM(return_value=_MM())

try:
    import mokkari  # noqa: F401
except ImportError:
    _ensure_fake_module("mokkari")
    _ensure_fake_module("mokkari.session", {"Session": _MM})
    _ensure_fake_module(
        "mokkari.exceptions",
        {
            "ApiError": type("ApiError", (Exception,), {}),
            "RateLimitError": type("RateLimitError", (Exception,), {}),
        },
    )
    _ensure_fake_module("mokkari.schemas")
    _ensure_fake_module("mokkari.schemas.collection", {"ScrobbleRequest": _MM})

# ---------------------------------------------------------------------------
# Now we can safely import pytest (fixtures below)
# ---------------------------------------------------------------------------
import pytest
import zipfile
import io
from unittest.mock import patch, MagicMock


# ---------------------------------------------------------------------------
# Fixture: Temporary directories
# ---------------------------------------------------------------------------
@pytest.fixture
def tmp_data_dir(tmp_path):
    """Simulated /data mount with sample directory structure."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return data_dir


@pytest.fixture
def tmp_downloads_dir(tmp_path):
    """Simulated /downloads mount with temp/ and processed/ subdirs."""
    dl_dir = tmp_path / "downloads"
    (dl_dir / "temp").mkdir(parents=True)
    (dl_dir / "processed").mkdir(parents=True)
    return dl_dir


@pytest.fixture
def tmp_config_dir(tmp_path):
    """Temporary config directory for a single test."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    return config_dir


# ---------------------------------------------------------------------------
# Fixture: Database
# ---------------------------------------------------------------------------
@pytest.fixture
def db_path(tmp_path):
    """Path to a temporary SQLite database file."""
    return str(tmp_path / "test_comic_utils.db")


@pytest.fixture
def db_connection(db_path):
    """
    Create a fresh SQLite database with the full CLU schema.
    Patches get_db_path() so all database.py functions use this test DB.
    """
    with patch("core.database.get_db_path", return_value=db_path):
        from core.database import (
            init_db, get_db_connection, wait_for_background_analyze,
        )

        init_db()
        # init_db() kicks ANALYZE off in a daemon thread that keeps writing to
        # this DB after it returns. Left running it races the test body: a
        # commit landing after a test overwrites the file flushes cached pages
        # back over the garbage, erasing corruption the test just staged (and
        # the thread would outlive the get_db_path patch above, writing to
        # whatever DB the next test is using). Wait for quiet first.
        wait_for_background_analyze()
        # core.settings caches one snapshot of every setting for 5s. This is a
        # new database, so a snapshot taken from the previous test's is stale:
        # without this a setting saved by one test reads back in the next.
        from core import settings as _settings

        _settings.invalidate()
        conn = get_db_connection()
        yield conn
        conn.close()
        _settings.invalidate()


# ---------------------------------------------------------------------------
# Fixture: Sample CBZ creation
# ---------------------------------------------------------------------------
@pytest.fixture
def create_cbz(tmp_path):
    """
    Factory fixture to create minimal CBZ files for testing.

    Usage:
        path = create_cbz("test.cbz", num_images=3, comicinfo_xml="<ComicInfo>...</ComicInfo>")
    """
    def _create_cbz(filename="test.cbz", num_images=3, comicinfo_xml=None):
        from PIL import Image

        cbz_path = tmp_path / filename
        with zipfile.ZipFile(str(cbz_path), "w") as zf:
            for i in range(num_images):
                img = Image.new("RGB", (100, 150), color=(i * 50, 100, 200))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                zf.writestr(f"page_{i:03d}.png", buf.getvalue())
            if comicinfo_xml:
                zf.writestr("ComicInfo.xml", comicinfo_xml)
        return str(cbz_path)

    return _create_cbz


# ---------------------------------------------------------------------------
# Fixture: Background ANALYZE containment (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _contain_background_analyze():
    """Stop init_db()'s ANALYZE thread from outliving the test that spawned it.

    Every init_db() call starts a daemon thread that writes to whatever
    get_db_path() resolved to. Tests patch that path per-test, so a thread
    still running when a test ends writes into the *next* test's database --
    and a commit landing after a file has been replaced flushes cached pages
    back over the new contents. The db_connection fixture waits before handing
    the connection over; this catches the tests that call init_db() themselves.
    """
    yield
    try:
        from core.database import wait_for_background_analyze

        wait_for_background_analyze(timeout=5)
    except ImportError:
        pass


# ---------------------------------------------------------------------------
# Fixture: Plain-requests provider pacing off by default (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_provider_pacing(request):
    """``core.http_client`` spaces every send to a provider's real rate (2s for
    the GCD API), which would turn a paginated test into seconds of sleep.
    Tests that exercise the pacing itself opt back in with
    ``@pytest.mark.real_pacing``."""
    try:
        import core.http_client as http_client
    except ImportError:
        yield
        return
    http_client.reset_pacers()
    if request.node.get_closest_marker("real_pacing"):
        yield
    else:
        from unittest.mock import patch

        with patch.object(http_client._Pacer, "wait_turn", lambda self, timeout: None):
            yield
    http_client.reset_pacers()


# ---------------------------------------------------------------------------
# Fixture: GetComics search pacing off by default (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_getcomics_search_pacing(request):
    """Every GetComics search waits its turn at one shared pacer, and a 429
    holds it for the retry backoff and then starts a cooldown. None of that
    may sleep in, or leak between, tests. ``@pytest.mark.real_pacing`` keeps
    the real ``wait_turn``."""
    import sys

    from core import search_pacer
    from core.download_utils import clear_provider_cooldown

    def _reset():
        clear_provider_cooldown("getcomics_search")
        module = sys.modules.get("models.getcomics")
        if module is not None:
            module._search_pacer.reset()

    _reset()
    if request.node.get_closest_marker("real_pacing"):
        yield
    else:
        from unittest.mock import patch

        with patch.object(search_pacer.SearchPacer, "wait_turn", lambda self: None):
            yield
    _reset()


# ---------------------------------------------------------------------------
# Fixture: Provider latches don't outlive a test (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_provider_latches():
    """Auth lockouts and quota latches are module-level state.

    A test that gets a real 401 (one route test saves a fake ComicVine key and
    then tests it) latches the lockout's in-process memo, and every later test
    in the run would find ComicVine paused. ``forget()`` alone is not enough:
    when the next test's database has no ``user_preferences`` table the read
    fails, and ``blocked()`` answers from the stale memo. So the memo's values
    are cleared too, and the next read comes from that test's own database.
    Only modules already imported are touched; this fixture must not import
    them.
    """
    yield
    import sys

    provider_client = sys.modules.get("core.provider_client")
    if provider_client is not None:
        with provider_client._LOCKOUTS_LOCK:
            lockouts = list(provider_client._LOCKOUTS.values())
        for lockout in lockouts:
            with lockout._lock:
                lockout._loaded = False
                lockout._blocked = False
                lockout._error = None
                lockout._blocked_at = None
    for module_name, latch_name in (
        ("models.comicvine", "_hourly"),
        ("models.gcd_api", "_quota"),
        ("models.metron", "_daily"),
    ):
        module = sys.modules.get(module_name)
        latch = getattr(module, latch_name, None) if module is not None else None
        if latch is not None:
            latch.reset()


# ---------------------------------------------------------------------------
# Fixture: the login gate's last-known answer doesn't outlive a test (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_login_gate_fallback():
    """``core.database.accounts_require_login`` answers a failed read with the
    last value this process read. A test whose database had a password would
    otherwise make a later test with an unreadable database require login.
    Only touched when the module is already imported."""
    yield
    import sys

    database = sys.modules.get("core.database")
    if database is not None and hasattr(database, "_accounts_require_login_last"):
        database._accounts_require_login_last = False


# ---------------------------------------------------------------------------
# Fixture: Failed-login throttle doesn't outlive a test (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_auth_throttle():
    """``core.auth_throttle.throttle`` is process-global. Many tests log in
    with a wrong password on purpose, and every test client shares one
    address, so without this the run would start answering 429 to tests that
    have nothing to do with throttling. Reset on both sides of the test, and
    only if the module is already imported."""
    import sys

    module = sys.modules.get("core.auth_throttle")
    if module is not None:
        module.throttle.reset()
    yield
    module = sys.modules.get("core.auth_throttle")
    if module is not None:
        module.throttle.reset()


# ---------------------------------------------------------------------------
# Fixture: the wanted-scan trigger starts no thread (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_wanted_sweep_trigger(request, monkeypatch):
    """The Usenet and DC++ pollers ask for a TARGET scan when a job completes
    (``core.wanted_sweep_trigger``, #863). The real request starts a daemon
    thread that, ten seconds later, imports ``app`` -- from whatever test is
    running by then. Tests of the trigger itself opt back in with
    ``@pytest.mark.real_sweep_trigger``."""
    if request.node.get_closest_marker("real_sweep_trigger"):
        yield
        return
    try:
        import core.wanted_sweep_trigger as trigger
    except ImportError:
        yield
        return
    monkeypatch.setattr(
        trigger, "request_sweep_after_watch_drains", lambda *a, **k: False
    )
    yield


# ---------------------------------------------------------------------------
# Fixture: Logging suppression (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _suppress_app_logging():
    """Redirect app_logger to a NullHandler to avoid file I/O in tests."""
    try:
        from core.app_logging import app_logger

        # Store original handlers and replace with NullHandler
        original_handlers = app_logger.handlers[:]
        app_logger.handlers = [logging.NullHandler()]
        yield
        app_logger.handlers = original_handlers
    except ImportError:
        yield


# ---------------------------------------------------------------------------
# Fixture: Folder art store (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _folder_art_in_tmp(tmp_path, monkeypatch):
    """Keep core.folder_art's store inside the test's tmp dir.

    Its default root is the fixed /cache volume; a test that generates or
    uploads folder art must never write there. Also clears the in-memory
    disk-miss memo so one test's miss cannot hide another's art.
    """
    try:
        from core import folder_art
    except ImportError:
        yield
        return
    monkeypatch.setattr(folder_art, "get_cache_dir", lambda: str(tmp_path / "cache"))
    folder_art.reset_state()
    yield
    folder_art.reset_state()


@pytest.fixture(autouse=True)
def _wrapped_slides_in_tmp(tmp_path, monkeypatch):
    """Keep core.wrapped_slides' PNG cache inside the test's tmp dir.

    Like folder art, its root is the fixed /cache volume, and any test that
    asks a Wrapped route for a slide writes one.
    """
    try:
        from core import wrapped_slides
    except ImportError:
        yield
        return
    monkeypatch.setattr(wrapped_slides, "get_cache_dir", lambda: str(tmp_path / "cache"))
    yield


# ---------------------------------------------------------------------------
# Fixture: single sign-on state doesn't outlive a test (autouse)
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_sso_state(monkeypatch):
    """``core.sso`` memoises the parsed settings and stamps each user's last
    sign-in in process-global state; user ids repeat across the fresh databases
    tests build, so a stamp from one test would swallow the next one's write.
    The kill-switch variable must not leak in from the developer's shell."""
    import sys

    monkeypatch.delenv("CLU_SSO_DISABLED", raising=False)
    module = sys.modules.get("core.sso")
    if module is not None:
        module.reset_state()
    yield
    module = sys.modules.get("core.sso")
    if module is not None:
        module.reset_state()
