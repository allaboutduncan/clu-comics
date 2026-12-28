"""The Search Variant Settings fields are saved by the Search Variants section.

Publication Types, Variant Types and One-Shot Folders once sat on a tab whose
Save button never sent them, so every edit was silently dropped. They still
live in user_preferences, where the scorer and bulk metadata read them.

app.py cannot be imported in tests, so the page and the endpoint are asserted
against their source.
"""
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

FIELDS = [
    ("publicationTypes", "PUBLICATION_TYPES"),
    ("variantTypes", "VARIANT_TYPES"),
    ("oneshotFolders", "ONESHOT_FOLDERS"),
]
PAGE_KEYS = {
    "publicationTypes": "publication_types",
    "variantTypes": "variant_types",
    "oneshotFolders": "oneshot_folders",
}


@pytest.fixture(scope="module")
def save_handler():
    app_py = (ROOT / "app.py").read_text(encoding="utf-8")
    return app_py.split('@app.route("/api/config/download-api"')[1].split("@app.route")[0]


@pytest.mark.parametrize("field,key", FIELDS)
def test_field_is_saved_by_its_section(field, key):
    from tests.unit.settings_page_wiring import assert_saved_by_section, config_html

    assert_saved_by_section(config_html(), field, PAGE_KEYS[field], "search-variants")


@pytest.mark.parametrize("field,key", FIELDS)
def test_partial_save_writes_the_setting_the_scorer_reads(field, key, tmp_path):
    from unittest.mock import patch

    import core.settings as cs
    from core.setup_settings import save_wizard_settings

    with patch("core.database.get_db_path", return_value=str(tmp_path / "t.db")):
        from core.database import init_db
        init_db()
        cs.invalidate()
        assert save_wizard_settings({PAGE_KEYS[field]: " annual,tpb "})
        assert cs.get_setting(key) == "annual,tpb"
        cs.invalidate()


@pytest.mark.parametrize("field,key", FIELDS)
def test_endpoint_writes_the_setting(save_handler, field, key):
    assert f'("{field}", "{key}")' in save_handler
    assert "set_setting(key" in save_handler


def test_endpoint_writes_only_the_fields_it_was_sent(save_handler):
    assert "if field in data:" in save_handler


def test_endpoint_no_longer_touches_config_ini(save_handler):
    assert "write_config" not in save_handler
    assert 'config["SETTINGS"]' not in save_handler


def test_a_saved_variant_list_applies_without_a_restart(tmp_path):
    """The scorer reads the stored setting, so a save needs no restart."""
    from unittest.mock import patch

    import core.settings as cs
    import models.getcomics as gc

    db_path = str(tmp_path / "test.db")
    with patch("core.database.get_db_path", return_value=db_path):
        from core.database import init_db
        init_db()
        cs.invalidate()
        cs.set_setting("VARIANT_TYPES", "annual,tpb")
        assert gc.get_variant_types() == ["annual", "tpb"]
        cs.set_setting("VARIANT_TYPES", "omnibus")
        assert gc.get_variant_types() == ["omnibus"]
        cs.invalidate()


def test_the_scorer_keeps_no_copy_of_the_variant_lists():
    """A 30s module cache once sat above these getters, under the same names.
    The later definitions replaced it, so it was never read; a second cache
    over ``core.settings``' own would only delay a save."""
    import models.getcomics as gc

    for name in ("_load_config_caches", "_clear_config_caches", "_cached_var_types"):
        assert not hasattr(gc, name)
