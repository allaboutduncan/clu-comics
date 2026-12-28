"""The two "which series is mapped to this folder" lookups compare paths the
same way.

``find_series_mapped_to_folder`` (is the folder taken by another series?) and
``list_series_mapped_to_folder`` (which series own it?) were written in
separate pull requests. The first compared ``_folder_key`` of both sides; the
second matched the stored string against a handful of spellings of the path it
was asked about and never normalised the stored side. A mapping stored as
``/data/DC//Batman`` or ``/data/DC/./Batman`` was therefore "taken" for Map and
Subscribe and "unmapped" for bulk metadata, which then resolved the folder by
its covers, the very thing a mapping exists to prevent (#907).
"""

import inspect
import os

import pytest

from tests.factories.db_factories import create_series


def _both(path):
    from core.database import (
        find_series_mapped_to_folder,
        list_series_mapped_to_folder,
    )

    one = find_series_mapped_to_folder(path)
    many = list_series_mapped_to_folder(path)
    return (one["id"] if one else None), [row["id"] for row in many]


def _spellings(folder):
    parent, name = os.path.split(folder)
    return {
        "as stored": folder,
        "trailing separator": folder + os.sep,
        "doubled separator": parent + os.sep + os.sep + name,
        "dot segment": os.path.join(parent, ".", name),
        "parent segment": os.path.join(folder, "x", ".."),
    }


SPELLINGS = list(_spellings(os.path.join("a", "b")))


class TestBothLookupsAgree:
    @pytest.mark.parametrize("stored", SPELLINGS)
    @pytest.mark.parametrize("asked", SPELLINGS)
    def test_every_spelling_of_one_folder_is_found(
            self, db_connection, tmp_path, stored, asked):
        spellings = _spellings(str(tmp_path / "DC" / "Batman (2016)"))
        create_series(series_id=1450, mapped_path=spellings[stored])

        assert _both(spellings[asked]) == (1450, [1450])

    def test_a_sibling_with_a_longer_name_is_another_folder(self, db_connection, tmp_path):
        create_series(series_id=1, mapped_path=str(tmp_path / "Batman"))

        assert _both(str(tmp_path / "Batman Beyond")) == (None, [])

    def test_case_is_judged_the_same_way_by_both(self, db_connection, tmp_path):
        # os.path.normcase folds case on Windows and nowhere else. Whatever it
        # does here, the two lookups must give the same answer.
        folder = str(tmp_path / "Batman")
        create_series(series_id=7, mapped_path=folder)
        other_case = str(tmp_path / "BATMAN")

        folds = os.path.normcase(other_case) == os.path.normcase(folder)
        assert _both(other_case) == ((7, [7]) if folds else (None, []))

    def test_an_unmapped_or_blank_row_is_never_returned(self, db_connection, tmp_path):
        create_series(series_id=3, mapped_path=None)
        create_series(series_id=4, mapped_path="")

        assert _both(str(tmp_path / "Anything")) == (None, [])
        assert _both("") == (None, [])

    def test_the_list_returns_every_series_and_its_ids(self, db_connection, tmp_path):
        from core.database import list_series_mapped_to_folder

        folder = str(tmp_path / "Shared")
        create_series(series_id=11, mapped_path=folder + os.sep)
        create_series(series_id=10, mapped_path=folder)

        rows = list_series_mapped_to_folder(folder)
        assert [row["id"] for row in rows] == [10, 11]
        assert set(rows[0]) >= {"id", "name", "cv_id", "volume_year"}

    def test_find_still_leaves_out_the_excluded_series(self, db_connection, tmp_path):
        from core.database import find_series_mapped_to_folder

        folder = str(tmp_path / "Mine")
        create_series(series_id=5, mapped_path=folder)

        assert find_series_mapped_to_folder(folder + os.sep, exclude_id=5) is None
        assert find_series_mapped_to_folder(folder + os.sep, exclude_id=6)["id"] == 5


class TestOneComparison:
    def test_both_lookups_use_the_folder_key(self):
        import core.database as db

        assert "folder_key(mapped_path)" in inspect.getsource(db._series_mapped_to_folder)
        assert "folder_key(mapped_path)" in inspect.getsource(db.list_series_mapped_to_folder)
