"""App Settings (/config): every section saves on its own, through the Guided
Setup's partial save.

The page used to have tab-wide Saves that posted every field of the tab to
``/api/config/file-processing``, ``/download-api`` and ``/system-perf``, which
reset whatever the body left out. One of them sent ``enableAutoMove`` from an
element the page never rendered, so every File Processing save switched
auto-move off. Now a section's Save sends only its own ``data-setting``
inputs to ``/api/setup/settings``, which writes only the keys it is sent.
"""
import re

import pytest

from tests.unit.settings_page_wiring import ROOT, config_html, section_source


@pytest.fixture(scope="module")
def html():
    return config_html()


@pytest.fixture(scope="module")
def page_js():
    return (ROOT / "static" / "js" / "settings-page.js").read_text(encoding="utf-8")


def _tagged(html):
    """(element tag, key) for every data-setting input on the page."""
    return [(m.group(0), m.group(1)) for m in
            re.finditer(r'<(?:input|select|textarea)\b[^>]*\bdata-setting="([a-z_]+)"[^>]*>', html, re.S)]


def _generic_sections(html):
    return re.findall(r"settings_save_bar\('save-([a-z-]+)-btn', 'saveSettingsSection', '\1'\)", html)


def test_every_tagged_key_is_accepted_by_the_partial_save(html):
    from core.setup_settings import WIZARD_SETTINGS

    keys = {key for _tag, key in _tagged(html)}
    assert len(keys) > 40
    assert keys <= set(WIZARD_SETTINGS), keys - set(WIZARD_SETTINGS)


def test_every_tagged_input_sits_in_a_section_whose_save_sends_it(html):
    """A tagged input in a section without the generic Save is never sent."""
    owner = {}
    for section_id in _generic_sections(html):
        for _tag, key in _tagged(section_source(html, section_id)):
            owner.setdefault(key, set()).add(section_id)
    for _tag, key in _tagged(html):
        assert len(owner.get(key, ())) == 1, f"{key} is not in exactly one section that saves it"


def test_the_types_match_what_the_partial_save_expects(html):
    """settingValue rules: checkbox -> bool, number -> int, else a string."""
    from core.setup_settings import WIZARD_SETTINGS

    for tag, key in _tagged(html):
        typ = WIZARD_SETTINGS[key][0]
        if 'type="checkbox"' in tag:
            assert typ == "bool", key
        elif 'type="number"' in tag:
            assert typ == "int", key
        else:
            assert typ == "str", key


def test_the_page_no_longer_posts_the_tab_wide_saves(html):
    for url in ("/api/config/file-processing", "/api/config/download-api", "/api/config/system-perf"):
        assert url not in html
    for gone in ("saveFileProcessingSettings", "saveDownloadApiSettings", "saveSystemPerfSettings"):
        assert gone not in html


def test_the_comicvine_auto_move_switch_is_back_in_file_processing(html):
    """From about February 2026 until v7.6 the page had no control for
    ENABLE_AUTO_MOVE, so anyone whose save had switched it off could not turn
    it back on. It is a section input now, saved through the partial save."""
    from core.setup_settings import WIZARD_SETTINGS

    section = section_source(html, "file-processing")
    tag = re.search(r'<input\b[^>]*\bdata-setting="enable_auto_move"[^>]*>', section, re.S)
    assert tag, "the auto-move switch is not in File Processing"
    assert 'type="checkbox"' in tag.group(0)
    assert "{% if enableAutoMove %}checked{% endif %}" in tag.group(0)
    assert WIZARD_SETTINGS["enable_auto_move"][0] == "bool"



def test_the_save_goes_to_the_setup_endpoint(html, page_js):
    assert "data-settings-url=\"{{ url_for('setup.api_setup_settings_save') }}\"" in html
    fn = page_js.split("window.saveSettingsSection = async function (id) {")[1].split("\n    };\n")[0]
    assert "postSettings(layout.dataset.settingsUrl, body)" in fn
    assert "section.querySelectorAll('[data-setting]')" in page_js.split("function collect(section)")[1]


def test_the_value_rules_follow_the_setup_wizard(page_js):
    collect = page_js.split("function collect(section)")[1].split("\n    }\n")[0]
    assert "input.type === 'checkbox'" in collect and "body[key] = input.checked" in collect
    assert "input.type === 'number'" in collect and "parseInt(input.value, 10)" in collect
    assert "if (input.checked) body[key] = input.value" in collect  # a radio group
    wizard = (ROOT / "static" / "js" / "setup-wizard.js").read_text(encoding="utf-8")
    assert "if (input.type === 'checkbox') return input.checked;" in wizard
    assert "if (input.type === 'number') return parseInt(input.value, 10);" in wizard


def test_values_an_input_cannot_carry_are_added_by_their_section(html):
    assert "settingsSectionExtras['naming'] = {" in html
    assert "body.rename_char_replacements = collectCharMap()" in html
    assert "settingsSectionExtras['direct-downloads'] = {" in html
    assert "body.download_provider_priority = getProviderPriorityValue()" in html


def test_folder_paths_and_the_monitor_switch_use_the_routes_setup_uses(html):
    """WATCH/TARGET are checked against the libraries, and the switch starts
    the monitor: both have routes of their own, which the wizard uses too."""
    extras = html.split("settingsSectionExtras['folder-monitoring'] = {")[1].split("\n    };\n")[0]
    assert "layout.dataset.folderPathsUrl" in extras
    assert "layout.dataset.folderMonitorUrl" in extras
    assert "refreshMonitorStatusSoon()" in extras
    assert "url_for('folder_monitor.api_folder_paths_set')" in html
    assert "url_for('folder_monitor.api_folder_monitor_set')" in html
    for element_id in ("watch", "target", "monitorEnabled"):
        assert 'data-setting' not in re.search(
            r'<input\b[^>]*\bid="%s"[^>]*>' % element_id, html, re.S).group(0)


def test_a_full_save_clears_the_unsaved_marker(html, page_js):
    run = html.split("async function runTabSave(buttonId, steps, savedMessage)")[1].split("\n    }\n")[0]
    assert "new CustomEvent('clu:settings-saved', { bubbles: true })" in run
    assert run.index("failed.length) CLU.toast") < run.index("clu:settings-saved")
    assert "document.addEventListener('clu:settings-saved'" in page_js


def test_refused_keys_are_reported_by_their_label(page_js):
    assert "function readableError(section, error)" in page_js
    assert "return failure ? readableError(section, failure) : null;" in page_js


def test_the_database_section_loads_when_it_is_opened():
    js = (ROOT / "static" / "js" / "database_panel.js").read_text(encoding="utf-8")
    assert "shown.bs.tab" not in js
    assert "document.addEventListener('clu:settings-section'" in js


def test_scripts_load_before_the_inline_script_that_fills_the_extras(html):
    scripts = html.split("{% block scripts %}")[1]
    assert scripts.index("js/settings-page.js") < scripts.index("settingsSectionExtras[")


def test_every_section_closes_what_it_opens(html):
    """Sections were cut out of the old tabs; a <div> left open nests the next
    panel inside the previous one."""
    for match in re.finditer(r'<section class="clu-settings-section" id="([a-z-]+)"(.*?)</section>', html, re.S):
        body = match.group(2)
        assert len(re.findall(r"<div\b", body)) == len(re.findall(r"</div>", body)), match.group(1)
