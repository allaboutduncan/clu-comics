"""Helper for tests that pin a setting's round trip through App Settings.

Each section of /config saves only its own fields. A plain setting is an
input tagged ``data-setting="<key>"`` inside a section whose Save bar calls
``saveSettingsSection('<section>')`` (static/js/settings-page.js), which posts
the section's tagged values to /api/setup/settings, the Guided Setup's
partial save, whose whitelist is ``core.setup_settings.WIZARD_SETTINGS``. A
field that is rendered but untagged, tagged with a key the whitelist lacks,
or placed in another section is silently unsaveable, so all three are pinned.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]


def config_html():
    return (ROOT / "templates" / "config.html").read_text(encoding="utf-8")


def section_source(html, section_id):
    marker = f'<section class="clu-settings-section" id="{section_id}"'
    assert marker in html, f"no {section_id} section"
    return html.split(marker)[1].split("</section>")[0]


def input_tag(html, element_id):
    match = re.search(r'<(?:input|select|textarea)\b[^>]*\bid="%s"[^>]*>' % re.escape(element_id),
                      html, re.S)
    assert match, f'no input id="{element_id}"'
    return match.group(0)


def assert_saved_by_section(html, element_id, key, section_id):
    """``element_id`` is saved as ``key`` by section ``section_id``'s Save."""
    from core.setup_settings import WIZARD_SETTINGS

    section = section_source(html, section_id)
    tag = input_tag(section, element_id)
    assert f'data-setting="{key}"' in tag, f"{element_id} is not tagged {key}"
    assert f"settings_save_bar('save-{section_id}-btn', 'saveSettingsSection', '{section_id}')" in section
    assert key in WIZARD_SETTINGS, f"/api/setup/settings does not accept {key}"
