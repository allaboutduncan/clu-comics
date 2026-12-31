"""core/auto_tag_guard.py and its call sites in the auto-taggers (#919).

The auto-tag-on-move functions take the series from the folder's cvinfo and
the issue from the filename, then write ComicInfo and rename. app.py cannot
be imported in tests, so its two functions are asserted structurally.
"""
import ast
import logging
import os
import zipfile
from unittest.mock import patch

import pytest

from core import auto_tag_guard

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _cbz(path, pages=1, comicinfo=None):
    with zipfile.ZipFile(path, "w") as zf:
        for n in range(pages):
            zf.writestr(f"{n:03d}.jpg", b"x")
        if comicinfo:
            zf.writestr("ComicInfo.xml", comicinfo)
    return str(path)


def _folder(tmp_path, name="Spectacular Spider-Man Annual (1979)"):
    folder = tmp_path / name
    folder.mkdir()
    for n in (1, 2, 3):
        _cbz(folder / f"Spectacular Spider-Man Annual {n:03d} (1979).cbz")
    return folder


class TestRefusal:
    META = {"Series": "Spectacular Spider-Man Annual", "Number": "6"}

    def test_the_series_own_file_is_tagged(self, tmp_path):
        folder = _folder(tmp_path)
        path = _cbz(folder / "Spectacular Spider-Man Annual 006 (1979).cbz")
        assert auto_tag_guard.refusal(path, self.META) is None

    def test_a_file_naming_another_series_is_not(self, tmp_path):
        folder = _folder(tmp_path)
        path = _cbz(folder / "Amazing Spider-Man Annual 006 (1969).cbz")
        reason = auto_tag_guard.refusal(path, self.META)
        assert "Amazing Spider-Man Annual" in reason

    def test_a_trade_is_not_a_single(self, tmp_path):
        folder = _folder(tmp_path)
        path = _cbz(folder / "Spectacular Spider-Man Annual 006 (1979).cbz", pages=364)
        reason = auto_tag_guard.refusal(path, dict(self.META, PageCount=36))
        assert "364 pages" in reason

    def test_no_provider_page_count_is_no_refusal(self, tmp_path):
        folder = _folder(tmp_path)
        path = _cbz(folder / "Spectacular Spider-Man Annual 006 (1979).cbz", pages=364)
        assert auto_tag_guard.refusal(path, self.META) is None


class TestStaleTagNote:
    def test_tags_and_name_agree(self, tmp_path):
        path = str(tmp_path / "Batman 008 (2016).cbz")
        assert auto_tag_guard.stale_tag_note(
            path, {"Series": "Batman", "Number": "8"}) is None

    def test_tags_name_another_issue(self, tmp_path):
        path = str(tmp_path / "Batman 008 (2016).cbz")
        note = auto_tag_guard.stale_tag_note(path, {"Series": "Batman", "Number": "6"})
        assert "#6" in note

    @pytest.mark.parametrize("existing", [None, {}, {"Series": "Batman"}])
    def test_no_number_is_no_note(self, tmp_path, existing):
        path = str(tmp_path / "Batman 008 (2016).cbz")
        assert auto_tag_guard.stale_tag_note(path, existing) is None

    def test_a_name_with_no_number_is_no_note(self, tmp_path):
        path = str(tmp_path / "Batman - Year One.cbz")
        assert auto_tag_guard.stale_tag_note(
            path, {"Series": "Batman", "Number": "1"}) is None

    def test_logged_as_a_warning_once(self, tmp_path, caplog):
        path = str(tmp_path / "Batman 008 (2016).cbz")
        logger = logging.getLogger("test_auto_tag_guard")
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            for _ in range(2):
                auto_tag_guard.log_stale_tag(
                    logger, path, {"Series": "Batman", "Number": "6"})
        levels = [r.levelno for r in caplog.records]
        assert levels == [logging.WARNING, logging.DEBUG]


class TestComicVineAutoTagger:
    """models.comicvine.auto_fetch_metadata_for_folder, the importable one."""

    def _run(self, folder, metadata):
        from models import comicvine

        # The folder's cvinfo has no publisher or year, so the tagger asks for
        # the volume. Unpatched that is a real request with the key "key": a
        # 401, which latches the ComicVine lockout for every later test.
        no_details = {"publisher_name": None, "start_year": None}
        with patch.object(comicvine, "get_metadata_by_volume_id", return_value=metadata), \
                patch.object(comicvine, "get_volume_details", return_value=no_details), \
                patch.object(comicvine, "add_comicinfo_to_archive", return_value=True) as add, \
                patch.object(comicvine, "rename_comic_from_metadata",
                             side_effect=lambda p, m: (p, False)), \
                patch("cbz_ops.rename.rename_comic_from_metadata",
                      side_effect=lambda p, m: (p, False)), \
                patch("core.database.update_file_index_from_comicinfo"), \
                patch("time.sleep"):
            result = comicvine.auto_fetch_metadata_for_folder(str(folder), "key")
        return result, add

    def test_a_file_naming_another_series_is_left_untagged(self, tmp_path):
        folder = tmp_path / "Chamber of Chills (1951)"
        folder.mkdir()
        (folder / "cvinfo").write_text("https://comicvine.gamespot.com/volume/4050-1487/")
        for n in (1, 2):
            _cbz(folder / f"Chamber of Chills {n:03d} (1951).cbz")
        _cbz(folder / "Tomb of Terror 003 (1952).cbz")

        result, add = self._run(folder, {"Series": "Chamber of Chills", "Number": "1"})

        written = sorted(os.path.basename(c.args[0]) for c in add.call_args_list)
        assert written == ["Chamber of Chills 001 (1951).cbz",
                           "Chamber of Chills 002 (1951).cbz"]
        skipped = [d for d in result["details"] if d["status"] == "skipped"]
        assert len(skipped) == 1 and "Tomb of Terror" in skipped[0]["reason"]


def _function(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _call_lines(func, dotted):
    lines = []
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == dotted:
            lines.append(node.lineno)
    return lines


class TestAppAutoTaggersAskFirst:
    @pytest.fixture(scope="class")
    def tree(self):
        with open(os.path.join(REPO, "app.py"), encoding="utf-8") as f:
            return ast.parse(f.read())

    @pytest.mark.parametrize("name", [
        "auto_fetch_metron_metadata", "auto_fetch_comicvine_sqlite_metadata",
    ])
    def test_refusal_is_asked_before_the_write(self, tree, name):
        func = _function(tree, name)
        asked = _call_lines(func, "auto_tag_guard.refusal")
        wrote = _call_lines(func, "add_comicinfo_to_archive")
        assert len(asked) == 1 and len(wrote) == 1
        assert asked[0] < wrote[0]

    @pytest.mark.parametrize("name", [
        "auto_fetch_metron_metadata", "auto_fetch_comicvine_sqlite_metadata",
    ])
    def test_a_skipped_tagged_file_is_compared_with_its_name(self, tree, name):
        func = _function(tree, name)
        assert len(_call_lines(func, "auto_tag_guard.log_stale_tag")) == 1
