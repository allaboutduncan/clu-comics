"""core/flaresolverr_supervisor.py: start on demand, stop when idle.

The child is a fake process and the readiness probe a flag, so these tests
never launch a browser. ``threaded=False`` runs the start inline. One test
drives the real thread to check that concurrent callers share one spawn.
"""
import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from core import flaresolverr_supervisor as sup


class FakeProc:
    def __init__(self, exit_code=None):
        self.returncode = exit_code
        self.pid = 4242
        self.terminated = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.terminated = True
        self.returncode = -9


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Harness:
    """A supervisor whose solver becomes ready ``ready_after`` probes after spawn."""

    def __init__(self, ready_after=1, exit_code=None, installed=True, threaded=False,
                 idle_seconds=600.0, start_timeout=30.0, spawn_error=None,
                 port_busy=False, output=""):
        self.clock = Clock()
        self.spawned = []
        self.ready = False
        self.ready_after = ready_after
        self.exit_code = exit_code
        self.spawn_error = spawn_error
        self._probes_since_spawn = 0
        self.sup = sup.FlareSolverrSupervisor(
            spawn=self._spawn, probe=self._probe, installed=lambda: installed,
            clock=self.clock, sleep=self.clock.sleep,
            idle_seconds=lambda: idle_seconds, start_timeout=start_timeout,
            threaded=threaded, port_busy=lambda: port_busy,
            output_tail=lambda: output,
        )

    def _spawn(self):
        if self.spawn_error:
            raise self.spawn_error
        proc = FakeProc(self.exit_code)
        self.spawned.append(proc)
        self._probes_since_spawn = 0
        return proc

    def _probe(self, _url):
        if self.spawned and self.spawned[-1].poll() is None:
            self._probes_since_spawn += 1
            if self._probes_since_spawn >= self.ready_after:
                self.ready = True
        return self.ready


@pytest.fixture(autouse=True)
def _no_real_signals():
    # _terminate uses killpg on the fake pid; route it to the fake instead.
    def fake_terminate(proc):
        if proc is not None and proc.poll() is None:
            proc.terminate()
    with patch.object(sup, "_terminate", side_effect=fake_terminate):
        yield


class TestEnsureRunning:
    def test_not_installed_is_none_and_spawns_nothing(self):
        h = Harness(installed=False)
        assert h.sup.ensure_running() is None
        assert h.spawned == []

    def test_starts_on_first_call_and_returns_the_local_url(self):
        h = Harness(ready_after=3)
        assert h.sup.ensure_running() == sup.BASE_URL
        assert len(h.spawned) == 1

    def test_reuses_a_running_solver(self):
        h = Harness()
        h.sup.ensure_running()
        h.sup.ensure_running()
        assert len(h.spawned) == 1

    def test_reuses_a_solver_already_on_the_port(self):
        # An orphan from a killed worker, or one run by hand.
        h = Harness()
        h.ready = True
        assert h.sup.ensure_running() == sup.BASE_URL
        assert h.spawned == []

    def test_child_that_exits_during_startup_fails(self):
        h = Harness(exit_code=1)
        assert h.sup.ensure_running() is None

    def test_child_that_never_answers_is_terminated(self):
        h = Harness(ready_after=10**9, start_timeout=5.0)
        assert h.sup.ensure_running() is None
        assert h.spawned[0].terminated

    def test_launch_error_is_swallowed(self):
        h = Harness(spawn_error=OSError("no such file"))
        assert h.sup.ensure_running() is None


class TestPort:
    """#782: on FlareSolverr's own 8191 the bundled solver and a standalone
    one in the same network namespace killed whichever started second."""

    def test_default_is_not_the_standalone_default(self):
        assert sup.UPSTREAM_DEFAULT_PORT == 8191
        assert sup.DEFAULT_PORT != sup.UPSTREAM_DEFAULT_PORT
        assert sup._env_port({}) == sup.DEFAULT_PORT

    def test_default_is_below_the_ephemeral_range(self):
        # Linux hands out 32768+ to outgoing connections; a port up there
        # could be taken at random by any client in the namespace.
        assert 1024 < sup.DEFAULT_PORT < 32768

    def test_env_overrides(self):
        assert sup._env_port({"FLARESOLVERR_PORT": "8192"}) == 8192
        assert sup._env_port({"FLARESOLVERR_PORT": " 8191 "}) == 8191

    @pytest.mark.parametrize("raw", ["abc", "0", "70000", "-1", "81.91"])
    def test_a_bad_value_falls_back_and_says_so(self, raw):
        with patch.object(sup.app_logger, "warning") as warn:
            assert sup._env_port({"FLARESOLVERR_PORT": raw}) == sup.DEFAULT_PORT
        assert "FLARESOLVERR_PORT" in warn.call_args.args[0]

    def test_empty_value_is_the_default_without_a_warning(self):
        with patch.object(sup.app_logger, "warning") as warn:
            assert sup._env_port({"FLARESOLVERR_PORT": ""}) == sup.DEFAULT_PORT
        warn.assert_not_called()

    def test_base_url_and_child_env_use_the_same_port(self):
        assert sup.BASE_URL == f"http://127.0.0.1:{sup.PORT}"
        assert sup._child_env()["PORT"] == str(sup.PORT)

    def test_a_taken_port_is_named_with_the_variable_that_moves_it(self):
        h = Harness(exit_code=1, port_busy=True)
        with patch.object(sup.app_logger, "warning") as warn:
            assert h.sup.ensure_running() is None
        message = warn.call_args.args[0]
        assert f"127.0.0.1:{sup.PORT}" in message
        assert "FLARESOLVERR_PORT" in message

    def test_any_other_startup_exit_keeps_the_exit_code(self):
        h = Harness(exit_code=3, port_busy=False)
        with patch.object(sup.app_logger, "warning") as warn:
            h.sup.ensure_running()
        assert "exited during startup (code 3)" in warn.call_args.args[0]
        assert "FLARESOLVERR_PORT" not in warn.call_args.args[0]

    def test_a_failing_port_check_does_not_break_the_start_path(self):
        h = Harness(exit_code=1)
        h.sup._port_busy = MagicMock(side_effect=RuntimeError("boom"))
        with patch.object(sup.app_logger, "warning") as warn:
            assert h.sup.ensure_running() is None
        assert "exited during startup (code 1)" in warn.call_args.args[0]

    def test_port_in_use_sees_a_listener_and_its_absence(self):
        import socket
        srv = socket.socket()
        try:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            assert sup.port_in_use(port=port) is True
        finally:
            srv.close()
        assert sup.port_in_use(port=port, timeout=0.5) is False


class TestBackoff:
    def test_a_failed_start_is_not_retried_immediately(self):
        h = Harness(exit_code=1)
        h.sup.ensure_running()
        h.sup.ensure_running()
        assert len(h.spawned) == 1

    def test_retried_after_the_backoff(self):
        h = Harness(exit_code=1)
        h.sup.ensure_running()
        h.clock.now += sup.BACKOFF_START_SECONDS + 1
        h.sup.ensure_running()
        assert len(h.spawned) == 2

    def test_backoff_doubles_and_is_capped(self):
        h = Harness(exit_code=1)
        for _ in range(12):
            h.sup.ensure_running()
            h.clock.now += sup.BACKOFF_MAX_SECONDS + 1
        assert h.sup._backoff == sup.BACKOFF_MAX_SECONDS

    def test_failure_is_announced_once(self):
        h = Harness(exit_code=1)
        with patch.object(sup.app_logger, "warning") as warn:
            for _ in range(3):
                h.sup.ensure_running()
                h.clock.now += sup.BACKOFF_MAX_SECONDS + 1
        assert warn.call_count == 1

    def test_success_resets_the_backoff(self):
        h = Harness(exit_code=1)
        h.sup.ensure_running()
        h.exit_code = None
        h.clock.now += sup.BACKOFF_START_SECONDS + 1
        assert h.sup.ensure_running() is not None
        assert h.sup._backoff == sup.BACKOFF_START_SECONDS
        assert h.sup._failing is False


class TestIdleAndStop:
    def test_idle_solver_is_stopped(self):
        h = Harness(idle_seconds=600.0)
        h.sup.ensure_running()
        proc = h.spawned[0]
        h.clock.now += 601
        with h.sup._cond:
            h.sup._reap_locked()
        assert proc.terminated
        assert h.sup.is_running() is False

    def test_recent_use_keeps_it_running(self):
        h = Harness(idle_seconds=600.0)
        h.sup.ensure_running()
        h.clock.now += 500
        h.sup.touch()
        h.clock.now += 500
        with h.sup._cond:
            h.sup._reap_locked()
        assert not h.spawned[0].terminated

    def test_dead_child_is_forgotten_and_restarted_on_demand(self):
        h = Harness()
        h.sup.ensure_running()
        h.spawned[0].returncode = 1
        h.ready = False
        with h.sup._cond:
            h.sup._reap_locked()
        assert h.sup.ensure_running() is not None
        assert len(h.spawned) == 2

    def test_stop_terminates_the_child(self):
        h = Harness()
        h.sup.ensure_running()
        h.sup.stop()
        assert h.spawned[0].terminated

    def test_module_stop_is_safe_before_any_start(self):
        with patch.object(sup, "_supervisor", None):
            sup.stop()  # must not raise or create a supervisor
            assert sup._supervisor is None


class TestThreaded:
    def test_concurrent_callers_share_one_spawn(self):
        # A real thread owns the child (PDEATHSIG is per-thread). Three
        # download workers asking at once must get one solver, not three.
        spawned = []
        ready = threading.Event()

        def spawn():
            spawned.append(FakeProc())
            threading.Timer(0.2, ready.set).start()
            return spawned[-1]

        s = sup.FlareSolverrSupervisor(
            spawn=spawn, probe=lambda _u: ready.is_set(), installed=lambda: True,
            sleep=lambda _s: time.sleep(0.02), start_timeout=5.0,
        )
        results = []
        workers = [threading.Thread(target=lambda: results.append(s.ensure_running(timeout=5)))
                   for _ in range(3)]
        try:
            for w in workers:
                w.start()
            for w in workers:
                w.join(10)
            assert len(spawned) == 1
            assert results == [sup.BASE_URL] * 3
            assert s._thread is not None and s._thread.name == "flaresolverr-supervisor"
        finally:
            s.stop()


class TestInstall:
    def test_not_installed_off_linux(self):
        with patch.object(sup.sys, "platform", "win32"):
            assert sup.is_installed() is False

    def test_child_env_binds_localhost_only(self):
        env = sup._child_env()
        assert env["HOST"] == "127.0.0.1"
        assert env["PORT"] == str(sup.PORT)
        assert env["HEADLESS"] == "true"
        assert "VIRTUAL_ENV" not in env

    def test_home_is_a_private_mkdtemp_dir_reused_per_process(self):
        # A fixed /tmp name could be pre-created or symlinked by another user
        # (Bandit B108). mkdtemp is unique and 0700.
        with patch.object(sup, "_home_dir", None):
            first = sup._solver_home()
            assert os.path.isdir(first)
            assert os.path.basename(first).startswith("clu-flaresolverr-")
            assert os.path.basename(first) != "clu-flaresolverr"
            assert sup._solver_home() == first
            if os.name == "posix":
                assert (os.stat(first).st_mode & 0o777) == 0o700
        os.rmdir(first)

    def test_probe_reads_the_ready_message(self):
        resp = MagicMock()
        resp.json.return_value = {"msg": "FlareSolverr is ready!", "version": "3.5.2"}
        with patch.object(sup.requests, "get", return_value=resp) as get:
            assert sup.probe_ready("http://127.0.0.1:8191") is True
        assert get.call_args.args[0] == "http://127.0.0.1:8191/"

    def test_probe_failure_is_false(self):
        with patch.object(sup.requests, "get", side_effect=OSError("refused")):
            assert sup.probe_ready() is False

    def test_spawn_uses_the_pdeathsig_launcher_in_its_own_session(self, tmp_path):
        with patch.object(sup, "OUTPUT_LOG", str(tmp_path / "flaresolverr.log")), \
                patch.object(sup.subprocess, "Popen") as popen:
            sup._spawn()
        argv = popen.call_args.args[0]
        assert argv[0] == sup.PYTHON
        assert argv[1].endswith("flaresolverr_launch.py")
        assert argv[2] == str(sup.os.getpid())
        assert popen.call_args.kwargs["start_new_session"] is True
        assert "preexec_fn" not in popen.call_args.kwargs


class TestLoopbackBypassesTheProxy:
    """HTTP_PROXY on the container sent selenium's own call to chromedriver
    through the proxy: "Error getting browser User-Agent. Message: server
    error", exit 1, no browser ever launched."""

    def test_child_gets_loopback_in_no_proxy_and_keeps_the_proxy(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://vpn:8888"}, clear=False):
            os.environ.pop("NO_PROXY", None)
            os.environ.pop("no_proxy", None)
            env = sup._child_env()
        assert env["HTTP_PROXY"] == "http://vpn:8888"
        for key in ("NO_PROXY", "no_proxy"):
            assert env[key].split(",") == ["localhost", "127.0.0.1", "::1"]

    def test_an_existing_no_proxy_list_is_extended_not_replaced(self):
        assert sup._no_proxy_with_loopback("10.0.0.0/8, LOCALHOST") == (
            "10.0.0.0/8,LOCALHOST,127.0.0.1,::1")
        assert sup._no_proxy_with_loopback("*") == "*"

    def test_the_readiness_probe_does_not_use_the_environment_proxy(self):
        with patch.object(sup.requests, "get", side_effect=OSError("x")) as get:
            sup.probe_ready()
        assert get.call_args.kwargs["proxies"] == {"http": None, "https": None}

    def test_requests_really_skips_the_proxy_for_those_values(self):
        s = sup.requests.Session()
        with patch.dict(os.environ, {"HTTP_PROXY": "http://vpn:8888",
                                     "http_proxy": "http://vpn:8888"}, clear=False):
            os.environ.pop("NO_PROXY", None)
            os.environ.pop("no_proxy", None)
            merged = s.merge_environment_settings(
                sup.BASE_URL + "/", dict(sup.LOCAL_PROXIES), None, None, None)
            control = s.merge_environment_settings(
                sup.BASE_URL + "/", {}, None, None, None)
        assert not merged["proxies"].get("http")
        assert control["proxies"].get("http") == "http://vpn:8888"


class TestSolverOutput:
    """The solver's own output is kept. A support report once held a single
    line, "exited during startup (code 1)", and the reason existed nowhere."""

    def test_spawn_sends_output_to_the_log_file_not_devnull(self, tmp_path):
        log = tmp_path / "flaresolverr.log"
        log.write_text("left over from the last start\n")
        with patch.object(sup, "OUTPUT_LOG", str(log)), \
                patch.object(sup.subprocess, "Popen") as popen:
            sup._spawn()
        kwargs = popen.call_args.kwargs
        assert kwargs["stdout"].name == str(log)
        assert kwargs["stderr"] is sup.subprocess.STDOUT
        assert kwargs["stdout"].closed          # the parent's copy
        assert log.read_text() == ""            # truncated per start: bounded

    def test_an_unwritable_log_dir_does_not_stop_the_start(self, tmp_path):
        with patch.object(sup, "OUTPUT_LOG", str(tmp_path / "missing" / "x.log")), \
                patch.object(sup.subprocess, "Popen") as popen:
            sup._spawn()
        assert popen.call_args.kwargs["stdout"] is sup.subprocess.DEVNULL

    def test_startup_error_is_the_last_line_of_the_traceback(self, tmp_path):
        log = tmp_path / "flaresolverr.log"
        log.write_text(
            "2026-12-02 17:25:59 INFO     Launching web browser...\n"
            "Traceback (most recent call last):\n"
            '  File "/opt/flaresolverr/src/flaresolverr.py", line 136, in <module>\n'
            "Exception: Error getting browser User-Agent. Chrome failed to start\n\n"
        )
        assert sup.startup_error(str(log)) == (
            "Exception: Error getting browser User-Agent. Chrome failed to start")

    def test_startup_error_is_empty_without_output(self, tmp_path):
        assert sup.startup_error(str(tmp_path / "nope.log")) == ""
        empty = tmp_path / "empty.log"
        empty.write_text("")
        assert sup.startup_error(str(empty)) == ""

    def test_startup_error_is_capped(self, tmp_path):
        log = tmp_path / "flaresolverr.log"
        log.write_text("x" * 5000)
        assert len(sup.startup_error(str(log))) == sup.OUTPUT_LINE_MAX

    def test_a_startup_exit_quotes_the_solver(self):
        h = Harness(exit_code=1, output="Exception: Chrome failed to start")
        with patch.object(sup.app_logger, "warning") as warn:
            assert h.sup.ensure_running() is None
        assert ("exited during startup (code 1): Exception: Chrome failed to start"
                in warn.call_args.args[0])
        assert "Chrome failed to start" in h.sup.last_failure()

    def test_a_taken_port_is_not_blamed_on_the_solver_output(self):
        h = Harness(exit_code=1, port_busy=True, output="OSError: address in use")
        h.sup.ensure_running()
        assert "FLARESOLVERR_PORT" in h.sup.last_failure()
        assert "OSError" not in h.sup.last_failure()

    def test_a_start_that_times_out_quotes_the_solver(self):
        h = Harness(ready_after=10_000, start_timeout=3.0, output="still launching")
        assert h.sup.ensure_running() is None
        assert h.sup.last_failure() == "not ready after 3s: still launching"

    def test_a_failing_output_read_does_not_break_the_start_path(self):
        h = Harness(exit_code=1)
        h.sup._output_tail = MagicMock(side_effect=RuntimeError("boom"))
        assert h.sup.ensure_running() is None
        assert h.sup.last_failure() == "exited during startup (code 1)"

    def test_last_failure_clears_once_it_starts(self):
        h = Harness(exit_code=1, output="boom")
        h.sup.ensure_running()
        assert h.sup.last_failure()
        h.exit_code = None
        h.clock.now += sup.BACKOFF_MAX_SECONDS
        assert h.sup.ensure_running() == sup.BASE_URL
        assert h.sup.last_failure() == ""


class TestLauncher:
    def test_exits_when_parent_already_gone(self):
        from core import flaresolverr_launch as launch
        popen = MagicMock()
        with patch.object(launch.os, "getppid", return_value=1):
            assert launch.main(["x", "999999", "/opt/flaresolverr/src/flaresolverr.py"],
                               popen=popen) == 0
        popen.assert_not_called()

    def test_runs_the_script_as_a_child_under_its_own_interpreter(self):
        # A child, not an exec: the death signal reaches only this process,
        # which must then take Chromium and Xvfb down with it.
        from core import flaresolverr_launch as launch
        popen = MagicMock()
        popen.return_value.wait.return_value = 0
        with patch.object(launch.os, "getppid", return_value=4321), \
                patch.object(launch.signal, "signal"):
            assert launch.main(["x", "4321", "/opt/flaresolverr/src/flaresolverr.py"],
                               popen=popen) == 0
        argv = popen.call_args.args[0]
        assert argv[0] == launch.sys.executable
        assert argv[-1] == "/opt/flaresolverr/src/flaresolverr.py"

    def test_death_signal_kills_the_whole_group(self):
        from core import flaresolverr_launch as launch
        child = MagicMock()
        child.poll.return_value = 0
        with patch.object(launch.os, "killpg", create=True) as killpg, \
                patch.object(launch.signal, "signal"):
            launch._kill_group(child)
        sent = [c.args for c in killpg.call_args_list]
        assert (0, launch.signal.SIGTERM) in sent
        assert sent[-1][0] == 0  # the final SIGKILL is for the group too

    def test_bad_usage(self):
        from core import flaresolverr_launch as launch
        assert launch.main(["x"]) == 2

    def test_launcher_is_standard_library_only(self):
        # It runs under FlareSolverr's interpreter, where CLU's packages are absent.
        import ast
        src = open(launch_path(), encoding="utf-8").read()
        mods = {a.name.split(".")[0] for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.ImportFrom) and n.module}
        assert mods <= {"ctypes", "os", "signal", "subprocess", "sys", "time"}


def launch_path():
    import os
    return os.path.join(os.path.dirname(sup.__file__), "flaresolverr_launch.py")
