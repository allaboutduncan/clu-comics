"""Tests for cbz_ops/single_file.py -- single file conversion/rebuild."""
import os
import zipfile
import pytest
from unittest.mock import patch, MagicMock


class TestGetFileSizeMb:

    def test_returns_size(self, tmp_path):
        from cbz_ops.single_file import get_file_size_mb

        f = tmp_path / "test.cbz"
        f.write_bytes(b"x" * (1024 * 1024))  # 1 MB
        result = get_file_size_mb(str(f))
        assert abs(result - 1.0) < 0.01

    def test_missing_file(self):
        from cbz_ops.single_file import get_file_size_mb
        assert get_file_size_mb("/nonexistent/file") == 0


class TestConvertSingleRarFile:

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    @patch("cbz_ops.single_file.extract_rar_with_unar")
    def test_successful_conversion(self, mock_extract, mock_db, tmp_path):
        from cbz_ops.single_file import convert_single_rar_file

        rar_path = str(tmp_path / "comic.rar")
        cbz_path = str(tmp_path / "comic.cbz")
        temp_dir = str(tmp_path / "temp_comic")

        def fake_extract(rar, dest):
            os.makedirs(dest, exist_ok=True)
            for i in range(3):
                with open(os.path.join(dest, f"page{i}.jpg"), "w") as f:
                    f.write("fake image data")
            return True, 0

        mock_extract.side_effect = fake_extract

        result = convert_single_rar_file(rar_path, cbz_path, temp_dir)
        assert result is True
        assert os.path.exists(cbz_path)

    @patch("cbz_ops.single_file.extract_rar_with_unar", return_value=(False, 0))
    def test_extraction_failure(self, mock_extract, tmp_path):
        from cbz_ops.single_file import convert_single_rar_file

        result = convert_single_rar_file(
            str(tmp_path / "bad.rar"),
            str(tmp_path / "bad.cbz"),
            str(tmp_path / "temp"),
        )
        assert result is False


class TestRebuildSingleCbzFile:

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    def test_rebuilds_cbz(self, mock_db, create_cbz):
        from cbz_ops.single_file import rebuild_single_cbz_file

        cbz_path = create_cbz("rebuild.cbz", num_images=3)
        result = rebuild_single_cbz_file(cbz_path)

        assert result is True
        assert os.path.exists(cbz_path)
        assert zipfile.is_zipfile(cbz_path)

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    def test_cleanup_after_rebuild(self, mock_db, create_cbz):
        from cbz_ops.single_file import rebuild_single_cbz_file

        cbz_path = create_cbz("cleanup.cbz", num_images=2)
        base = os.path.splitext(cbz_path)[0]

        rebuild_single_cbz_file(cbz_path)

        assert not os.path.exists(base + "_folder")
        assert not os.path.exists(base + ".zip.bak")


class TestHandleCbzFile:

    def test_rejects_non_cbz(self, tmp_path):
        from cbz_ops.single_file import handle_cbz_file

        txt = tmp_path / "test.txt"
        txt.write_text("not a cbz")
        handle_cbz_file(str(txt))

    @patch("cbz_ops.single_file.rebuild_single_cbz_file", return_value=True)
    def test_delegates_to_rebuild(self, mock_rebuild, tmp_path):
        from cbz_ops.single_file import handle_cbz_file

        cbz = tmp_path / "test.cbz"
        cbz.write_bytes(b"fake")
        handle_cbz_file(str(cbz))
        mock_rebuild.assert_called_once_with(str(cbz))


def _make_tree(root, files):
    """Create *files* (relative, '/'-separated) under *root*."""
    for rel in files:
        path = os.path.join(str(root), *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("fake image data")


def _tree(root):
    """Every file under *root*, relative and '/'-separated, sorted."""
    found = []
    for base, _dirs, files in os.walk(str(root)):
        for name in files:
            rel = os.path.relpath(os.path.join(base, name), str(root))
            found.append(rel.replace(os.sep, "/"))
    return sorted(found)


class TestFlattenSameNamedWrapper:
    """A wrapper holding a child of its own name (`X/X/page.jpg`), #913.

    Moving that child up one level names the wrapper itself as the
    destination, and shutil.move answers an existing directory by moving
    *into* it: onto the source. Every such CBR failed to convert with
    "Destination path ... already exists".
    """

    def test_inner_folder_named_like_the_wrapper(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        _make_tree(tmp_path, ["X/X/p01.jpg", "X/X/ComicInfo.xml"])
        _flatten_single_wrapper_dir(str(tmp_path))
        assert _tree(tmp_path) == ["ComicInfo.xml", "p01.jpg"]

    def test_file_named_like_the_wrapper(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        _make_tree(tmp_path, ["X/X", "X/p01.jpg"])
        _flatten_single_wrapper_dir(str(tmp_path))
        assert _tree(tmp_path) == ["X", "p01.jpg"]

    def test_nested_single_folders_are_all_collapsed(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        _make_tree(tmp_path, ["A/B/p01.jpg", "A/B/p02.jpg"])
        _flatten_single_wrapper_dir(str(tmp_path))
        assert _tree(tmp_path) == ["p01.jpg", "p02.jpg"]

    def test_stops_once_there_is_more_than_one_entry(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        _make_tree(tmp_path, ["X/X/p01.jpg", "X/extra.txt"])
        _flatten_single_wrapper_dir(str(tmp_path))
        assert _tree(tmp_path) == ["X/p01.jpg", "extra.txt"]

    def test_leaves_nothing_of_its_own_behind(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        _make_tree(tmp_path, ["X/X/p01.jpg"])
        _flatten_single_wrapper_dir(str(tmp_path))
        assert os.listdir(str(tmp_path)) == ["p01.jpg"]

    def test_empty_wrapper_and_flat_and_empty_dirs_are_safe(self, tmp_path):
        from cbz_ops.single_file import _flatten_single_wrapper_dir

        empty = tmp_path / "empty"
        empty.mkdir()
        _flatten_single_wrapper_dir(str(empty))
        assert os.listdir(str(empty)) == []

        hollow = tmp_path / "hollow"
        (hollow / "X").mkdir(parents=True)
        _flatten_single_wrapper_dir(str(hollow))
        assert os.listdir(str(hollow)) == []

        flat = tmp_path / "flat"
        _make_tree(flat, ["p.jpg", "q.jpg"])
        _flatten_single_wrapper_dir(str(flat))
        assert _tree(flat) == ["p.jpg", "q.jpg"]

    @pytest.mark.parametrize("module", ["cbz_ops.single_file", "cbz_ops.convert"])
    def test_conversion_succeeds_with_pages_at_the_root(self, module, tmp_path):
        """Both converters share the helper; each must produce a flat CBZ."""
        import importlib

        mod = importlib.import_module(module)
        cbz_path = str(tmp_path / "comic.cbz")

        def fake_extract(rar, dest):
            _make_tree(dest, [
                "Some Comic 02/Some Comic 02/Some Comic 02 (01).jpg",
                "Some Comic 02/Some Comic 02/Some Comic 02 (02).jpg",
            ])
            return True, 0

        with patch(f"{module}.extract_rar_with_unar", side_effect=fake_extract):
            result = mod.convert_single_rar_file(
                str(tmp_path / "comic.cbr"), cbz_path, str(tmp_path / ".temp_comic"))

        assert result is True
        with zipfile.ZipFile(cbz_path) as zf:
            assert sorted(zf.namelist()) == [
                "Some Comic 02 (01).jpg", "Some Comic 02 (02).jpg"]


class TestFlattenSingleWrapperDir:

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    @patch("cbz_ops.single_file.extract_rar_with_unar")
    def test_flattens_wrapper_directory(self, mock_extract, mock_db, tmp_path):
        from cbz_ops.single_file import convert_single_rar_file

        rar_path = str(tmp_path / "comic.rar")
        cbz_path = str(tmp_path / "comic.cbz")
        temp_dir = str(tmp_path / "temp_comic")

        def fake_extract(rar, dest):
            os.makedirs(dest, exist_ok=True)
            wrapper = os.path.join(dest, "ComicVolume")
            os.makedirs(wrapper, exist_ok=True)
            for i in range(3):
                with open(os.path.join(wrapper, f"page{i}.jpg"), "w") as f:
                    f.write("fake image data")
            with open(os.path.join(wrapper, "ComicInfo.xml"), "w") as f:
                f.write("<ComicInfo/>")
            return True, 0

        mock_extract.side_effect = fake_extract

        result = convert_single_rar_file(rar_path, cbz_path, temp_dir)
        assert result is True
        with zipfile.ZipFile(cbz_path, 'r') as zf:
            names = zf.namelist()
            # All files should be at root, no wrapper directory prefix
            assert "ComicInfo.xml" in names
            for name in names:
                assert "/" not in name and "\\" not in name

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    @patch("cbz_ops.single_file.extract_rar_with_unar")
    def test_preserves_flat_structure(self, mock_extract, mock_db, tmp_path):
        from cbz_ops.single_file import convert_single_rar_file

        rar_path = str(tmp_path / "comic.rar")
        cbz_path = str(tmp_path / "comic.cbz")
        temp_dir = str(tmp_path / "temp_comic")

        def fake_extract(rar, dest):
            os.makedirs(dest, exist_ok=True)
            for i in range(3):
                with open(os.path.join(dest, f"page{i}.jpg"), "w") as f:
                    f.write("fake image data")
            with open(os.path.join(dest, "ComicInfo.xml"), "w") as f:
                f.write("<ComicInfo/>")
            return True, 0

        mock_extract.side_effect = fake_extract

        result = convert_single_rar_file(rar_path, cbz_path, temp_dir)
        assert result is True
        with zipfile.ZipFile(cbz_path, 'r') as zf:
            names = zf.namelist()
            assert "ComicInfo.xml" in names
            assert len(names) == 4

    @patch("cbz_ops.single_file.get_db_connection", create=True, return_value=None)
    @patch("cbz_ops.single_file.extract_rar_with_unar")
    def test_preserves_multi_directory_structure(self, mock_extract, mock_db, tmp_path):
        from cbz_ops.single_file import convert_single_rar_file

        rar_path = str(tmp_path / "comic.rar")
        cbz_path = str(tmp_path / "comic.cbz")
        temp_dir = str(tmp_path / "temp_comic")

        def fake_extract(rar, dest):
            os.makedirs(dest, exist_ok=True)
            dir_a = os.path.join(dest, "DirA")
            dir_b = os.path.join(dest, "DirB")
            os.makedirs(dir_a, exist_ok=True)
            os.makedirs(dir_b, exist_ok=True)
            with open(os.path.join(dir_a, "page1.jpg"), "w") as f:
                f.write("fake image data")
            with open(os.path.join(dir_b, "page2.jpg"), "w") as f:
                f.write("fake image data")
            return True, 0

        mock_extract.side_effect = fake_extract

        result = convert_single_rar_file(rar_path, cbz_path, temp_dir)
        assert result is True
        with zipfile.ZipFile(cbz_path, 'r') as zf:
            names = zf.namelist()
            # Multi-directory structure should be preserved (not flattened)
            dir_prefixes = {name.split("/")[0] for name in names if "/" in name}
            assert "DirA" in dir_prefixes
            assert "DirB" in dir_prefixes


class TestConvertToCbz:

    def test_nonexistent_file(self):
        from cbz_ops.single_file import convert_to_cbz
        # Should not crash
        convert_to_cbz("/nonexistent/file.rar")

    def test_unrecognized_extension(self, tmp_path):
        from cbz_ops.single_file import convert_to_cbz

        txt = tmp_path / "test.txt"
        txt.write_text("not a comic")
        convert_to_cbz(str(txt))

    def test_a_failed_conversion_exits_non_zero(self, tmp_path):
        """/stream reads the subprocess exit code to choose its last event.

        It was always 0, so a failed conversion ended in a success toast.
        """
        import inspect
        import runpy
        import sys

        import cbz_ops.single_file as sf

        with patch.object(sys, "argv", ["single_file.py", str(tmp_path / "gone.cbr")]):
            with pytest.raises(SystemExit) as exc:
                runpy.run_module("cbz_ops.single_file", run_name="__main__")
        assert exc.value.code == 1

        # ...and 0 only when convert_to_cbz says so.
        assert "sys.exit(0 if convert_to_cbz(file_path) else 1)" in inspect.getsource(sf)

    @patch("core.database.add_file_index_entry")
    @patch("core.database.delete_file_index_entry")
    @patch("core.database.invalidate_browse_cache")
    @patch("cbz_ops.single_file.convert_single_rar_file", return_value=True)
    def test_converts_cbr(self, mock_convert, mock_cache, mock_delete, mock_add, tmp_path):
        from cbz_ops.single_file import convert_to_cbz

        cbr = tmp_path / "comic.cbr"
        cbr.write_bytes(b"fake rar")

        # Create the expected CBZ file so os.remove and os.path.getsize work
        cbz = tmp_path / "comic.cbz"
        cbz.write_bytes(b"fake cbz")

        convert_to_cbz(str(cbr))

        mock_convert.assert_called_once()
        mock_cache.assert_called_once()

    @patch("core.database.add_file_index_entry")
    @patch("core.database.delete_file_index_entry")
    @patch("core.database.invalidate_browse_cache")
    @patch("cbz_ops.single_file.convert_single_rar_file", return_value=True)
    def test_converts_cb7(self, mock_convert, mock_cache, mock_delete, mock_add, tmp_path):
        """A .cb7 goes through the same ladder as a .cbr (unrar, 7z, unar):
        the tools read content. It was "not a recognized file" (#915)."""
        from cbz_ops.single_file import convert_to_cbz

        cb7 = tmp_path / "comic.CB7"
        cb7.write_bytes(b"fake 7z")
        cbz = tmp_path / "comic.cbz"
        cbz.write_bytes(b"fake cbz")

        assert convert_to_cbz(str(cb7)) is True

        assert mock_convert.call_args.args[:2] == (str(cb7), str(cbz))
        assert not cb7.exists(), "the source goes once the CBZ is written"

    @patch("core.database.invalidate_browse_cache")
    @patch("cbz_ops.single_file.convert_single_rar_file", return_value=True)
    def test_converting_cbr_carries_the_reading_position_to_the_cbz(
        self, mock_convert, mock_cache, tmp_path, db_connection
    ):
        """CBR->CBZ conversion delete+adds the file_index row rather than
        updating it, so it bypasses the rename choke point. Without an explicit
        move_path_references() the reader's saved page is silently discarded.
        """
        from cbz_ops.single_file import convert_to_cbz
        from core.database import get_reading_position, save_reading_position

        cbr = tmp_path / "comic.cbr"
        cbr.write_bytes(b"fake rar")
        cbz = tmp_path / "comic.cbz"
        cbz.write_bytes(b"fake cbz")

        save_reading_position(str(cbr), page_number=12, total_pages=40,
                              time_spent=600)

        convert_to_cbz(str(cbr))

        assert get_reading_position(str(cbr)) is None
        moved = get_reading_position(str(cbz))
        assert moved is not None, "reading position lost during CBR->CBZ convert"
        assert moved["page_number"] == 12
        assert moved["total_pages"] == 40
        assert moved["time_spent"] == 600

    @patch("cbz_ops.single_file.handle_cbz_file")
    def test_dispatches_cbz(self, mock_handle, tmp_path):
        from cbz_ops.single_file import convert_to_cbz

        cbz = tmp_path / "comic.cbz"
        cbz.write_bytes(b"fake cbz")

        convert_to_cbz(str(cbz))
        mock_handle.assert_called_once_with(str(cbz))


class TestConvertToCbzScratchDir:
    """The extraction scratch dir must be a *hidden* sibling of the source.

    convert_to_cbz extracts next to the file it is converting, so when api.py
    converts a fresh download the scratch dir lands inside WATCH. If it is
    visible, monitor.py's recursive sweep walks in, treats each extracted page as
    a completed download and moves it to TARGET -- littering the library with
    loose JPGs and strip-mining the CBZ still being built from those pages.
    helpers.is_hidden() is the mechanism every monitor walk already prunes on.
    """

    @staticmethod
    def _capture(tmp_path, source_name="Batman 001.cbr", succeed=True):
        """Run convert_to_cbz and return the scratch dir it asked for."""
        from unittest.mock import patch
        from cbz_ops.single_file import convert_to_cbz

        cbr = tmp_path / source_name
        cbr.write_bytes(b"fake rar")
        seen = {}

        def fake_convert(rar_path, cbz_path, temp_extraction_dir,
                         problem_source=None):
            seen["dir"] = temp_extraction_dir
            seen["problem_source"] = problem_source
            os.makedirs(temp_extraction_dir, exist_ok=True)
            with open(os.path.join(temp_extraction_dir, "page001.jpg"), "wb") as f:
                f.write(b"jpeg-bytes")
            if succeed:
                with open(cbz_path, "wb") as f:
                    f.write(b"fake cbz")
            return succeed

        with patch("cbz_ops.single_file.convert_single_rar_file", side_effect=fake_convert), \
                patch("core.database.invalidate_browse_cache"), \
                patch("core.database.delete_file_index_entry"), \
                patch("core.database.add_file_index_entry"), \
                patch("core.database.move_path_references"):
            convert_to_cbz(str(cbr))

        return seen.get("dir"), str(cbr)

    def test_scratch_dir_is_a_hidden_sibling(self, tmp_path):
        from helpers import is_hidden

        scratch, source = self._capture(tmp_path)

        assert scratch is not None, "convert_single_rar_file was never called"
        assert os.path.dirname(os.path.abspath(scratch)) == \
            os.path.dirname(os.path.abspath(source)), "must be a sibling"
        assert os.path.basename(scratch).startswith("."), \
            "scratch dir must be dot-prefixed"
        assert is_hidden(scratch) is True, \
            "monitor.py prunes on is_hidden(); the scratch dir must satisfy it"

    def test_scratch_dir_removed_after_successful_conversion(self, tmp_path):
        scratch, _source = self._capture(tmp_path)
        assert not os.path.exists(scratch), "cleanup must still fire"

    def test_scratch_dir_left_by_a_failed_conversion_is_still_hidden(self, tmp_path):
        """A crashed conversion leaves cruft -- it must at least be invisible to
        the monitor, or the next sweep harvests its pages into TARGET."""
        from helpers import is_hidden

        scratch, _source = self._capture(tmp_path, succeed=False)
        assert os.path.basename(scratch).startswith(".")
        assert is_hidden(scratch) is True
