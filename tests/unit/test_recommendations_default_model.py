"""The default recommendation model, and what happens to a retired one.

The settings form always posts the model field, so an install that saved
Settings while ``gemini-2.0-flash`` was the default has it stored as an
explicit value. Changing the default alone never reaches those installs:
the stored ID has to be mapped where it is read.
"""
import os
import re

import pytest

import recommendations

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TEMPLATE = os.path.join(ROOT, "templates", "config.html")
APP_PY = os.path.join(ROOT, "app.py")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class TestResolveModel:
    def test_retired_model_becomes_the_default(self):
        assert recommendations.resolve_model("gemini-2.0-flash") == recommendations.DEFAULT_MODEL

    def test_retired_match_ignores_case_and_padding(self):
        assert recommendations.resolve_model(" Gemini-2.0-Flash ") == recommendations.DEFAULT_MODEL

    @pytest.mark.parametrize("model", ["gpt-4.1", "mistral", "gemini-2.0-flash-custom"])
    def test_other_models_are_untouched(self, model):
        assert recommendations.resolve_model(model) == model

    @pytest.mark.parametrize("model", ["", None])
    def test_blank_stays_blank(self, model):
        """A local provider with no model falls back to OPENAI_MODEL."""
        assert recommendations.resolve_model(model) == model

    def test_default_is_not_retired(self):
        assert recommendations.DEFAULT_MODEL not in recommendations.RETIRED_MODELS


class TestAppUsesTheOneDefault:
    """app.py cannot be imported in tests, so this is read from its source."""

    def test_no_gemini_model_literal_in_app(self):
        assert not re.findall(r"""["']gemini-[\w.\-]+["']""", _read(APP_PY))

    def test_every_rec_model_read_is_resolved(self):
        source = _read(APP_PY)
        reads = [m.start() for m in re.finditer(r'get_user_preference\(\s*"rec_model"', source)]
        assert len(reads) == 2
        for pos in reads:
            assert "recommendations.resolve_model(" in source[pos - 200:pos]

    def test_save_resolves_the_posted_model(self):
        source = _read(APP_PY)
        pos = source.index('data.get("recModel"')
        assert "recommendations.resolve_model(" in source[pos - 100:pos]


class TestSettingsPage:
    def test_default_is_a_gemini_suggestion(self):
        html = _read(TEMPLATE)
        block = html[html.index("REC_MODEL_SUGGESTIONS = {"):html.index("openai: [")]
        assert f"value: '{recommendations.DEFAULT_MODEL}'" in block

    def test_no_retired_model_is_suggested(self):
        html = _read(TEMPLATE)
        block = html[html.index("REC_MODEL_SUGGESTIONS = {"):html.index("function updateModelOptions")]
        for model in recommendations.RETIRED_MODELS:
            assert f"'{model}'" not in block

    def test_retired_model_is_replaced_on_provider_switch(self):
        html = _read(TEMPLATE)
        assert "REC_RETIRED_MODELS = {{ rec_retired_models" in html
        body = html[html.index("function updateModelOptions"):]
        assert "REC_RETIRED_MODELS.includes(current.toLowerCase())" in body
