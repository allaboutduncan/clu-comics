"""Runs the bundled FlareSolverr only while something needs it.

FlareSolverr (a real Chromium driven through undetected-chromedriver) ships in
the image so that a Cloudflare "Just a moment..." challenge on a GetComics
mirror can be passed without the user installing a second container. It costs
200-500 MB of RAM while a browser is up, and most installs hit a challenge
rarely, so it is **started on the first challenge and stopped after an idle
window** rather than at boot. Starting it at import would also put a browser
launch on gunicorn's import thread, inside its ``--timeout 120`` budget.

Things that look arbitrary and are not:

- **One long-lived thread owns the child.** ``PR_SET_PDEATHSIG`` (set by
  ``core/flaresolverr_launch.py``) fires when the *thread* that forked the child
  exits, not the process. Forking from whichever download worker happened to
  see the challenge would tie the solver's life to that thread. So callers ask
  this thread to start it, and wait.
- **PDEATHSIG is what stops an orphan.** A gunicorn worker killed on
  ``--timeout`` leaves no supervisor behind to ``terminate()`` anything -- the
  same hazard ``monitor.py``'s parent-pid check covers for the folder monitor.
  The child is also its own process group, so ``stop()`` takes Chromium and
  Xvfb down with it.
- **A server already answering on the port is reused.** That is the normal
  state while an orphan from a killed worker winds down, and it is also how a
  developer can point CLU at a FlareSolverr run by hand.
- **The port is not FlareSolverr's own default (8191).** CLU is often run with
  ``network_mode: service:<vpn>``, where every container in the namespace
  shares one loopback, and a standalone FlareSolverr for Prowlarr is commonly
  one of them. On 8191 whichever of the two started second died with
  ``EADDRINUSE`` (#782) -- and when that was the standalone one, Prowlarr lost
  its solver whenever a GetComics run happened to have ours up. Nothing outside
  CLU needs to find this port, so it does not have to be the well-known one.
  ``FLARESOLVERR_PORT`` overrides it; setting it to 8191 on purpose is how to
  share a standalone solver in the same namespace.
- **A start that fails on a taken port says so.** Without the check the log
  reads "exited during startup (code 1)" and names neither the port nor the
  variable that moves it.
- **The child's output goes to ``flaresolverr.log``, never ``/dev/null``.** It
  was discarded once, so a support report for a solver that would not start
  held one line -- "exited during startup (code 1)" -- and the reason (a
  Chromium that cannot launch on that host, say) existed nowhere. The file is
  truncated on every start, which bounds it: the solver runs only until idle.
  A failed start quotes the output's last line, which is the exception line of
  the solver's traceback, and the debug package ships the file.
- **Loopback never goes through a proxy.** With ``HTTP_PROXY`` set on the
  container (common behind a VPN or a corporate proxy) and no ``NO_PROXY``,
  selenium sent its own ``http://localhost:<port>/session`` call to the proxy
  instead of to chromedriver. The proxy's error page came back as
  "Error getting browser User-Agent. Message: server error" and the solver
  exited 1 before it ever launched a browser. So the child gets the loopback
  names appended to ``NO_PROXY`` (the proxy itself is kept: Chromium must
  leave through the same address as CLU's own requests), and CLU's calls to
  the solver pass ``LOCAL_PROXIES``, since ``requests`` reads the same
  variables.
- **A failed start backs off.** Without it every challenged download would pay
  a full browser start that is going to fail again. Announced on the
  transition, per the logging budget in CLAUDE.md.
- **Not installed means "not available", never an error.** Local runs on
  Windows, and any image built without it, behave exactly as before.

Single-worker gunicorn is load-bearing here, as for the monitor supervisor.
"""
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import requests

from core.app_logging import LOG_DIR, app_logger

INSTALL_DIR = os.environ.get("FLARESOLVERR_HOME", "/opt/flaresolverr")
PYTHON = os.environ.get("FLARESOLVERR_PYTHON", "/opt/flaresolverr-venv/bin/python")
HOST = "127.0.0.1"
UPSTREAM_DEFAULT_PORT = 8191   # what a standalone FlareSolverr listens on
DEFAULT_PORT = 18191


def _env_port(environ=None):
    """``FLARESOLVERR_PORT`` when it is a usable port, else ``DEFAULT_PORT``.

    A typo must not raise: this runs at import, and the import sits inside the
    ``try`` of every caller, so a bad value would silently switch the solver
    off instead of being reported.
    """
    raw = (environ if environ is not None else os.environ).get("FLARESOLVERR_PORT", "")
    raw = str(raw).strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        app_logger.warning(
            f"FLARESOLVERR_PORT={raw!r} is not a port number; using {DEFAULT_PORT}"
        )
        return DEFAULT_PORT
    return port


PORT = _env_port()
BASE_URL = f"http://{HOST}:{PORT}"

# For every ``requests`` call to the solver: a None entry stops requests from
# filling that scheme in from HTTP_PROXY / HTTPS_PROXY.
LOCAL_PROXIES = {"http": None, "https": None}
LOOPBACK_NO_PROXY = ("localhost", "127.0.0.1", "::1")

READY_MESSAGE = "FlareSolverr is ready!"
START_TIMEOUT_SECONDS = 60.0
READY_POLL_SECONDS = 1.0
IDLE_CHECK_SECONDS = 30.0
STOP_GRACE_SECONDS = 5.0
BACKOFF_START_SECONDS = 60.0
BACKOFF_MAX_SECONDS = 900.0
DEFAULT_IDLE_MINUTES = 10

OUTPUT_LOG = os.path.join(LOG_DIR, "flaresolverr.log")
OUTPUT_TAIL_BYTES = 16384
OUTPUT_LINE_MAX = 300

_LAUNCHER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flaresolverr_launch.py")


def _script():
    return os.path.join(INSTALL_DIR, "src", "flaresolverr.py")


def is_installed():
    """True when the bundled solver is present (the Docker image, Linux only)."""
    return (sys.platform.startswith("linux")
            and os.path.isfile(_script())
            and os.path.isfile(PYTHON))


def probe_ready(base_url=BASE_URL, timeout=2.0):
    """True when a FlareSolverr on *base_url* answers its index as ready.

    ``requests``, not ``urllib.request.urlopen``: urlopen also honours
    ``file:`` and custom schemes (Bandit B310). The URL is our own constant,
    but there is no reason to keep the wider surface.
    """
    try:
        data = requests.get(base_url + "/", timeout=timeout,
                            proxies=LOCAL_PROXIES).json()
        return READY_MESSAGE.lower() in str(data.get("msg", "")).lower()
    except Exception:
        return False


def port_in_use(host=HOST, port=None, timeout=1.0):
    """True when something accepts connections on the solver's port."""
    try:
        with socket.create_connection((host, PORT if port is None else port),
                                      timeout=timeout):
            return True
    except OSError:
        return False


def _idle_seconds():
    try:
        from core.settings import get_int
        minutes = get_int("FLARESOLVERR_IDLE_MINUTES")
    except Exception:
        minutes = DEFAULT_IDLE_MINUTES
    return max(1, minutes) * 60.0


_home_dir = None
_home_lock = threading.Lock()


def _solver_home():
    """A private HOME for the solver, created once per process.

    Chromium and undetected-chromedriver write a profile and a data dir under
    HOME, and as PUID there may be no writable home at all. ``mkdtemp`` gives a
    unique 0700 directory: a fixed name in the shared temp dir (Bandit B108)
    could be pre-created or symlinked by another user before we use it.
    """
    global _home_dir
    with _home_lock:
        if _home_dir is None or not os.path.isdir(_home_dir):
            _home_dir = tempfile.mkdtemp(prefix="clu-flaresolverr-")
        return _home_dir


def _no_proxy_with_loopback(value):
    """*value* (a NO_PROXY list) with the loopback names added, order kept."""
    entries = [e.strip() for e in str(value or "").split(",") if e.strip()]
    if "*" in entries:
        return ",".join(entries)
    have = {e.lower() for e in entries}
    entries.extend(n for n in LOOPBACK_NO_PROXY if n not in have)
    return ",".join(entries)


def _child_env():
    env = dict(os.environ)
    # Both spellings: urllib reads the lowercase one first, and a tool that
    # reads only one of them must not see a list without loopback.
    merged = _no_proxy_with_loopback(env.get("no_proxy") or env.get("NO_PROXY"))
    env["no_proxy"] = env["NO_PROXY"] = merged
    env.update({
        "HOME": _solver_home(),
        "HOST": HOST,
        "PORT": str(PORT),
        "HEADLESS": "true",
        "LOG_LEVEL": env.get("FLARESOLVERR_LOG_LEVEL", "info"),
        "PYTHONUNBUFFERED": "1",
    })
    # CLU's venv must not leak into FlareSolverr's interpreter.
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONPATH", None)
    return env


def _open_output():
    """The solver's output file, truncated; ``DEVNULL`` if it cannot be opened.

    An unwritable log directory must not be what stops the solver starting.
    """
    try:
        return open(OUTPUT_LOG, "wb")
    except OSError as e:
        app_logger.debug(f"FlareSolverr: cannot write {OUTPUT_LOG} ({e}); output discarded")
        return subprocess.DEVNULL


def startup_error(path=None):
    """The last line the solver wrote, or "".

    When it died at startup that is the exception line of its traceback
    ("Exception: Error getting browser User-Agent. ..."), which is the one line
    worth putting in the app log. Never raises.
    """
    try:
        with open(path or OUTPUT_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - OUTPUT_TAIL_BYTES))
            text = f.read().decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return ""
        from core.log_redact import redact_url
        return redact_url(lines[-1])[:OUTPUT_LINE_MAX]
    except Exception:
        return ""


def _spawn():
    """Start the solver through the PDEATHSIG launcher, in its own group."""
    out = _open_output()
    try:
        return subprocess.Popen(
            [PYTHON, _LAUNCHER, str(os.getpid()), _script()],
            cwd=os.path.dirname(_script()),
            env=_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        # The child has its own copy of the descriptor.
        if out is not subprocess.DEVNULL:
            out.close()


class FlareSolverrSupervisor:
    """Start on demand, stop when idle. See the module docstring."""

    def __init__(self, spawn=_spawn, probe=probe_ready, installed=is_installed,
                 clock=time.monotonic, sleep=time.sleep, idle_seconds=_idle_seconds,
                 start_timeout=START_TIMEOUT_SECONDS, threaded=True,
                 port_busy=port_in_use, output_tail=startup_error):
        self._spawn = spawn
        self._probe = probe
        self._installed = installed
        self._clock = clock
        self._sleep = sleep
        self._idle_seconds = idle_seconds
        self._start_timeout = start_timeout
        self._threaded = threaded
        self._port_busy = port_busy
        self._output_tail = output_tail

        self._cond = threading.Condition()
        self._thread = None
        self._proc = None
        self._start_requested = False
        self._start_generation = 0   # bumped once per finished start attempt
        self._stopping = False
        self._last_used = 0.0
        self._retry_after = 0.0
        self._backoff = BACKOFF_START_SECONDS
        self._failing = False
        self._started_ok = False
        self._last_failure = ""

    # -- public -----------------------------------------------------------
    def base_url(self):
        return BASE_URL

    def ensure_running(self, timeout=None):
        """Return the solver's base URL once it is ready, or None.

        None means unavailable right now: not installed, backing off after a
        failed start, or it did not become ready in time. Never raises.
        """
        try:
            if not self._installed():
                return None
            self.touch()
            if self._probe(BASE_URL):
                return BASE_URL
            with self._cond:
                if self._clock() < self._retry_after:
                    return None
                if not self._threaded:
                    self._start_locked()
                    return BASE_URL if self._started_ok else None
                self._ensure_thread_locked()
                generation = self._start_generation
                self._start_requested = True
                self._cond.notify_all()
                deadline = self._clock() + (timeout or self._start_timeout + 5.0)
                while self._start_generation == generation and not self._stopping:
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        break
                    self._cond.wait(min(remaining, 1.0))
                ready = self._start_generation != generation and self._started_ok
            return BASE_URL if ready else None
        except Exception as e:
            app_logger.warning(f"FlareSolverr: could not start the solver: {e}")
            return None

    def touch(self):
        """Record use, so the idle reaper leaves a busy solver alone."""
        with self._cond:
            self._last_used = self._clock()

    def last_failure(self):
        """Why the last start failed, or "" (never tried, or it worked)."""
        with self._cond:
            return self._last_failure

    def is_running(self):
        with self._cond:
            return self._proc is not None and self._proc.poll() is None

    def stop(self):
        """Stop the solver and the supervising thread (shutdown / restart)."""
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            proc, self._proc = self._proc, None
        _terminate(proc)

    # -- internals --------------------------------------------------------
    def _ensure_thread_locked(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="flaresolverr-supervisor",
                                        daemon=True)
        self._thread.start()

    def _run(self):
        while True:
            with self._cond:
                if self._stopping:
                    return
                if not self._start_requested:
                    self._cond.wait(IDLE_CHECK_SECONDS)
                if self._stopping:
                    return
                if self._start_requested:
                    self._start_requested = False
                    self._start_locked()
                    self._start_generation += 1
                    self._cond.notify_all()
                    continue
                self._reap_locked()

    def _reap_locked(self):
        """Drop a dead child, stop an idle one. Called with the lock held."""
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is not None:
            app_logger.info(f"FlareSolverr exited (code {proc.returncode})")
            self._proc = None
            return
        idle = self._clock() - self._last_used
        if idle >= self._idle_seconds():
            app_logger.info(f"FlareSolverr idle for {int(idle // 60)} min, stopping it")
            self._proc = None
            _terminate(proc)

    def _start_locked(self):
        """Spawn the child and wait for it to answer. Called with the lock held.

        Holding the lock across the wait is deliberate: every other caller is
        waiting on this very start, and a second spawn would only race it for
        the port. ``_started_ok`` carries the verdict to the waiting callers.
        """
        self._started_ok = False
        if self._proc is not None and self._proc.poll() is None:
            if self._probe(BASE_URL):
                self._started_ok = True
                return
            # Alive but not answering: replace it.
            _terminate(self._proc)
            self._proc = None
        if self._probe(BASE_URL):
            # Someone else's (an orphan winding down, or one run by hand).
            self._started_ok = True
            return
        started = self._clock()
        try:
            proc = self._spawn()
        except Exception as e:
            self._note_failure(f"could not launch: {e}")
            return
        while self._clock() - started < self._start_timeout:
            if proc.poll() is not None:
                self._note_failure(self._exit_reason(proc.returncode))
                return
            if self._probe(BASE_URL):
                self._proc = proc
                self._last_used = self._clock()
                self._started_ok = True
                self._note_success(self._clock() - started)
                return
            self._sleep(READY_POLL_SECONDS)
        _terminate(proc)
        self._note_failure(
            f"not ready after {int(self._start_timeout)}s{self._output_detail()}")

    def _exit_reason(self, code):
        """Why the child died at startup, naming the port when that is why.

        Checked after the exit, not before the spawn: by then our own child is
        gone, so whatever still holds the port is somebody else's. It did not
        answer as a FlareSolverr either, or the probe would have reused it.
        """
        try:
            busy = self._port_busy()
        except Exception:
            busy = False
        if busy:
            return (f"could not start: {HOST}:{PORT} is already used by another "
                    f"service (one sharing this container's network, for example "
                    f"behind a VPN container). Set the FLARESOLVERR_PORT environment "
                    f"variable to a free port and restart CLU")
        return f"exited during startup (code {code}){self._output_detail()}"

    def _output_detail(self):
        """": <the solver's last line>", or "" when it wrote nothing."""
        try:
            last = self._output_tail()
        except Exception:
            last = ""
        return f": {last}" if last else ""

    def _note_failure(self, reason):
        self._last_failure = reason
        self._retry_after = self._clock() + self._backoff
        if not self._failing:
            app_logger.warning(
                f"FlareSolverr {reason}; Cloudflare-protected downloads fall back to "
                f"manual. Retrying in {int(self._backoff)}s"
            )
        else:
            app_logger.debug(f"FlareSolverr still failing: {reason}")
        self._failing = True
        self._backoff = min(self._backoff * 2, BACKOFF_MAX_SECONDS)

    def _note_success(self, elapsed):
        app_logger.info(f"FlareSolverr started in {elapsed:.1f}s")
        self._failing = False
        self._last_failure = ""
        self._retry_after = 0.0
        self._backoff = BACKOFF_START_SECONDS


def _terminate(proc):
    """SIGTERM the child's whole group (Chromium, Xvfb), then SIGKILL."""
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except Exception:
        pgid = None
    try:
        if pgid is not None and hasattr(os, "killpg"):
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=STOP_GRACE_SECONDS)
    except Exception:
        try:
            if pgid is not None and hasattr(os, "killpg"):
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass


_supervisor = None
_supervisor_lock = threading.Lock()


def get_supervisor():
    global _supervisor
    with _supervisor_lock:
        if _supervisor is None:
            _supervisor = FlareSolverrSupervisor()
        return _supervisor


def ensure_running(timeout=None):
    return get_supervisor().ensure_running(timeout)


def last_failure():
    return _supervisor.last_failure() if _supervisor is not None else ""


def touch():
    if _supervisor is not None:
        _supervisor.touch()


def stop():
    """Stop the solver if one was ever started. Safe to call at any time."""
    if _supervisor is not None:
        _supervisor.stop()
