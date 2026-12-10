"""Where "mark read when finished in an OPDS app" is wired in.

app.py cannot be imported in tests, so the config page's four sites are
asserted structurally, like tests/unit/test_flaresolverr_wiring.py. The
behaviour itself is in tests/unit/test_opds_completion.py and
TestInferredCompletion in tests/routes/test_opds_streaming.py.
"""
import ast
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def _function(source, name):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _called_names(node):
    names = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            names.add(f.id if isinstance(f, ast.Name) else getattr(f, "attr", ""))
    return names


class TestSetting:
    def test_it_is_a_schema_setting_and_on_by_default(self):
        from core.settings import SETTINGS_SCHEMA
        assert SETTINGS_SCHEMA["OPDS_MARK_READ"].default is True
        assert SETTINGS_SCHEMA["OPDS_MARK_READ"].pref == "opds_mark_read"

    def test_the_stream_asks_per_call(self):
        """Never a module constant: it would freeze the value at import."""
        assert 'get_bool("OPDS_MARK_READ")' in ast.unparse(
            _function(_read("routes", "opds.py"), "_note_stream_fetch")).replace("'", '"')


class TestConfigPage:
    def test_saved_only_when_sent_by_the_handler_the_tab_posts_to(self):
        """The switch is on the System and Performance tab. Its save was once
        written into the Download tab's handler, so the page said "saved" and
        the setting never changed."""
        html = _read("templates", "config.html")
        save_js = html.split("opdsMarkRead: document.getElementById")[1]
        assert save_js.index("/api/config/system-perf") < save_js.index("function ")
        handler = ast.unparse(_function(_read("app.py"), "save_system_perf_config")).replace("'", '"')
        assert '"opdsMarkRead" in data' in handler
        assert 'set_setting("OPDS_MARK_READ"' in handler

    def test_rendered_from_the_setting(self):
        assert 'opdsMarkRead=st["OPDS_MARK_READ"]' in _read("app.py")

    def test_the_switch_is_on_the_page_and_in_the_payload(self):
        html = _read("templates", "config.html")
        assert 'id="opdsMarkRead"' in html
        assert "opdsMarkRead: document.getElementById('opdsMarkRead')?.checked" in html


class TestStreamWritesOnlyCompletion:
    def test_the_stream_reports_every_served_page(self):
        assert "_note_stream_fetch" in _called_names(_function(_read("routes", "opds.py"), "stream"))

    def test_nothing_is_invented(self):
        """An inferred read has no position, sitting, time or scrobble."""
        called = _called_names(_function(_read("routes", "opds.py"), "_note_stream_fetch"))
        assert "mark_issue_read" in called
        assert not called & {"save_reading_position", "note_reading_activity", "scrobble_issue"}
