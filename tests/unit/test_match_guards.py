"""core/match_guards.py: second opinions before a file is taken for an issue.

#919: bulk metadata, the auto-taggers and the scan's filename tier decided the
issue from the folder's series and the number in the filename alone.
"""
import pytest

from core import match_guards as mg


class TestSameSeriesLoosely:
    @pytest.mark.parametrize("name, other", [
        ("Batman", "Batman"),
        ("The Flash", "Flash"),
        ("X-Men", "Uncanny X-Men"),
        ("Batman - Knightfall", "Batman"),
        ("Spiderman", "Spider-Man"),
        ("Batman and Robin", "Batman & Robin"),
        ("Batman v3", "Batman (2016)"),
        ("ASM", "Amazing Spider-Man"),
        ("LSH", "Legion of Super-Heroes"),
        ("Cloak and Dagger V01 - Shadows", "Cloak and Dagger"),
        ("", "Batman"),
        ("Batman", ""),
    ])
    def test_same(self, name, other):
        assert mg.same_series_loosely(name, other) is True
        assert mg.same_series_loosely(other, name) is True

    @pytest.mark.parametrize("name, other", [
        ("Amazing Spider-Man Annual", "Spectacular Spider-Man Annual"),
        ("Peter Parker, The Spectacular Spider-Man Annual",
         "Amazing Spider-Man Annual"),
        ("Tomb of Terror", "Chamber of Chills"),
        ("Superman", "Batman"),
    ])
    def test_different(self, name, other):
        assert mg.same_series_loosely(name, other) is False
        assert mg.same_series_loosely(other, name) is False


class TestFilenameSeries:
    @pytest.mark.parametrize("filename, series", [
        ("Batman 497 (1993) - Knightfall, Part 11.cbz", "Batman"),
        ("Spider-Man 2099 005 (1993).cbz", "Spider-Man 2099"),
        ("Cloak and Dagger 002 (1983) (1).cbz", "Cloak and Dagger"),
        ("001.cbz", ""),
        ("300 (1998).cbz", ""),
        ("", ""),
    ])
    def test_reads_the_name(self, filename, series):
        assert mg.filename_series(filename) == series


class TestFolderSeries:
    @pytest.mark.parametrize("folder, series", [
        ("/data/DC/Batman (2016)", "Batman"),
        ("/data/DC/(2016) Batman v3", "Batman v3"),
        ("/data/Saga - Complete", "Saga"),
    ])
    def test_reads_the_name(self, folder, series):
        assert mg.folder_series(folder) == series


class TestForeignSeriesName:
    FOLDER = "/data/Spectacular Spider-Man Annual (1979)"
    OWN = [f"Spectacular Spider-Man Annual {n:03d} (1979).cbz" for n in (1, 2, 3)]

    def _home(self, extra=()):
        return mg.home_names(
            self.FOLDER, ["Spectacular Spider-Man Annual"], self.OWN + list(extra))

    def test_a_file_from_another_series_is_foreign(self):
        stray = "Amazing Spider-Man Annual 006 (1969).cbz"
        assert mg.foreign_series_name(stray, self._home([stray])) == \
            "Amazing Spider-Man Annual"

    def test_the_series_own_file_is_not(self):
        assert mg.foreign_series_name(self.OWN[0], self._home()) is None

    def test_a_file_that_names_no_series_is_not(self):
        assert mg.foreign_series_name("006.cbz", self._home()) is None

    def test_no_known_name_is_no_evidence(self):
        assert mg.foreign_series_name("Superman 001.cbz", []) is None

    def test_a_library_that_spells_the_series_its_own_way(self):
        """Every file says "Web Head"; the provider says something else."""
        files = [f"Web Head {n:03d}.cbz" for n in (1, 2, 3)]
        home = mg.home_names("/data/Odd Folder", ["Spectacular Spider-Man"], files)
        assert mg.foreign_series_name(files[0], home) is None

    def test_a_lone_file_is_its_folders_convention(self):
        home = mg.home_names("/data/Odd Folder", ["Batman"], ["Dark Knight 001.cbz"])
        assert mg.foreign_series_name("Dark Knight 001.cbz", home) is None

    def test_one_stray_beside_one_real_file_is_not_a_convention(self):
        files = ["Batman 001.cbz", "Superman 002.cbz"]
        home = mg.home_names("/data/Batman (2016)", ["Batman"], files)
        assert mg.foreign_series_name("Superman 002.cbz", home) == "Superman"
        assert mg.foreign_series_name("Batman 001.cbz", home) is None

    def test_the_folder_name_is_a_home_name(self):
        home = mg.home_names("/data/Dark Knight (1986)", ["Batman"], [])
        assert mg.foreign_series_name("Dark Knight 001.cbz", home) is None

    def test_an_unreadable_folder_is_no_files(self, tmp_path):
        home = mg.home_names(str(tmp_path / "gone"), ["Batman"])
        assert mg.foreign_series_name("Superman 001.cbz", home) == "Superman"


class TestPageCountMismatch:
    @pytest.mark.parametrize("pages, expected, found", [
        (242, 36, (242, 36)),
        (364, "36", (364, 36)),
        (80, 36, None),
        (22, 36, None),
        (200, None, None),
        (200, "n/a", None),
    ])
    def test_threshold(self, pages, expected, found):
        assert mg.page_count_mismatch(
            "x.cbz", {"PageCount": expected}, lambda _p: pages) == found

    def test_an_uncountable_archive_is_not_a_mismatch(self):
        def boom(_path):
            raise OSError("no")
        assert mg.page_count_mismatch("x.cbz", {"PageCount": 36}, boom) is None


class TestPageOutlier:
    def _count(self, sizes):
        return lambda path: sizes[path]

    def test_a_trade_among_singles(self):
        sizes = {"1": 24, "2": 26, "3": 22, "t": 364}
        assert mg.page_outlier("t", list(sizes), self._count(sizes)) == (364, 24)

    def test_a_single_among_singles(self):
        sizes = {"1": 24, "2": 26, "3": 22, "4": 40}
        assert mg.page_outlier("4", list(sizes), self._count(sizes)) is None

    def test_a_folder_of_digests_flags_none_of_them(self):
        sizes = {str(n): 180 + n for n in range(6)}
        assert mg.page_outlier("3", list(sizes), self._count(sizes)) is None

    def test_too_few_other_comics_is_no_baseline(self):
        sizes = {"1": 24, "2": 26, "t": 364}
        assert mg.page_outlier("t", list(sizes), self._count(sizes)) is None

    def test_uncountable_peers_do_not_count(self):
        def count(path):
            if path in ("2", "3"):
                raise OSError("no")
            return {"1": 24, "4": 25, "t": 364}[path]
        assert mg.page_outlier("t", ["1", "2", "3", "4", "t"], count) is None

    def test_the_cache_is_filled_and_reused(self):
        sizes = {"1": 24, "2": 26, "3": 22, "t": 364}
        calls = []

        def count(path):
            calls.append(path)
            return sizes[path]

        cache = {}
        mg.page_outlier("t", list(sizes), count, cache)
        mg.page_outlier("1", list(sizes), count, cache)
        assert sorted(calls) == ["1", "2", "3", "t"]

    def test_a_long_run_is_sampled(self):
        sizes = {f"{n:03d}": 24 for n in range(200)}
        sizes["t"] = 364
        calls = []

        def count(path):
            calls.append(path)
            return sizes[path]

        assert mg.page_outlier("t", list(sizes), count) == (364, 24)
        assert len(calls) == mg.PAGE_OUTLIER_MAX_PEERS + 1
