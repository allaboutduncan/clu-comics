"""Unit tests for the bulk metadata orchestrator.

These verify the auto-accept gate (exact name + year match) without touching
real providers — providers are mocked at the module level.
"""
import os
import zipfile
from unittest.mock import patch, MagicMock

import pytest

from models.providers import ProviderType
from models.providers.base import SearchResult, IssueResult


def _make_search(provider, title, year, **kw):
    return SearchResult(
        provider=provider,
        id=str(kw.get('id', '1')),
        title=title,
        year=year,
        publisher=kw.get('publisher'),
        issue_count=kw.get('issue_count'),
        cover_url=None,
        description=None,
    )


def _make_issue(provider, series_id, number, issue_id='1'):
    return IssueResult(
        provider=provider,
        id=str(issue_id),
        series_id=str(series_id),
        issue_number=str(number),
        title=None,
        cover_date=None,
        store_date=None,
        cover_url=None,
        summary=None,
    )


class TestAutoAcceptGate:

    def test_exact_name_and_year_accepts(self, db_connection):
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'Batman', 2020, id='42'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, agg = bm._resolve_series_auto(['metron'], 'Batman', 2020)
        assert provider == 'metron'
        assert accepted is not None
        assert accepted.id == '42'

    def test_name_match_but_wrong_year_queues(self, db_connection):
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'Batman', 1985, id='1'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, agg = bm._resolve_series_auto(['metron'], 'Batman', 2020)
        assert accepted is None
        assert len(agg) == 1

    def test_missing_year_never_auto_accepts(self, db_connection):
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'Batman', 2020, id='1'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, agg = bm._resolve_series_auto(['metron'], 'Batman', None)
        assert accepted is None

    def test_multiple_exact_matches_queues(self, db_connection):
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'Batman', 2020, id='1'),
            _make_search(ProviderType.METRON, 'Batman', 2020, id='2'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, agg = bm._resolve_series_auto(['metron'], 'Batman', 2020)
        assert accepted is None
        assert len(agg) == 2

    def test_normalises_case_and_punctuation(self, db_connection):
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'The Amazing Spider-Man', 2018, id='5'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            # Caller queries with a slightly different surface form.
            provider, accepted, agg = bm._resolve_series_auto(
                ['metron'], 'the amazing spider man', 2018
            )
        assert accepted is not None
        assert accepted.id == '5'

    def test_accepts_when_year_is_string(self, db_connection):
        """ComicVine's Simyan adapter returns start_year as a string. The
        auto-accept gate must coerce both sides before comparing — a raw
        ``"1989" == 1989`` is False and would wrongly send the file to review."""
        from core import bulk_metadata as bm

        fake = MagicMock()
        # year deliberately a string here (ComicVine path).
        fake.search_series.return_value = [
            _make_search(ProviderType.COMICVINE, 'Avengers Spotlight', '1989', id='4218'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, agg = bm._resolve_series_auto(
                ['comicvine'], 'Avengers Spotlight', 1989
            )
        assert accepted is not None
        assert accepted.id == '4218'

    def test_years_match_helper(self, db_connection):
        from core.bulk_metadata import _years_match
        assert _years_match(1989, 1989) is True
        assert _years_match('1989', 1989) is True
        assert _years_match(1989, '1989') is True
        assert _years_match('1989', '1989') is True
        assert _years_match(None, 1989) is False
        assert _years_match(1989, None) is False
        assert _years_match('not-a-year', 1989) is False
        assert _years_match(1988, 1989) is False

    def test_strips_embedded_year_from_candidate_title(self, db_connection):
        """Metron sometimes returns series names with the year embedded
        (e.g. 'Avengers Spotlight (1989)'). The auto-accept gate must still
        match against a parsed needle of 'Avengers Spotlight'."""
        from core import bulk_metadata as bm

        fake = MagicMock()
        fake.search_series.return_value = [
            _make_search(ProviderType.METRON, 'Avengers Spotlight (1989)', 1989, id='7963'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=fake):
            provider, accepted, _ = bm._resolve_series_auto(
                ['metron'], 'Avengers Spotlight', 1989
            )
        assert accepted is not None
        assert accepted.id == '7963'

    def test_normalize_series_handles_embedded_year(self, db_connection):
        from core.bulk_metadata import _normalize_series
        assert _normalize_series('Avengers Spotlight (1989)') == 'avengers spotlight'
        assert _normalize_series('Avengers Spotlight') == 'avengers spotlight'
        assert _normalize_series('The Flash (2016)') == 'the flash'


class TestSeriesYearForFolder:
    """Annuals/Specials live in a parent folder that doesn't carry the
    keyword. Provider lookups must search the *file's* full series name in
    those cases — 'Avengers West Coast Annual' is a distinct series at
    Metron and ComicVine, separate from 'Avengers West Coast'."""

    def test_promotes_filename_when_annual_suffix(self, tmp_path, db_connection):
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'Avengers West Coast'
        folder.mkdir()
        f = folder / 'Avengers West Coast Annual 004 (1989).cbz'
        f.touch()
        series, year = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'Avengers West Coast Annual'
        assert year == 1989

    def test_no_promotion_when_no_suffix_match(self, tmp_path, db_connection):
        """If the filename adds an unrecognised token (e.g. 'v1') we keep the
        safer folder-derived name to avoid breaking provider lookups."""
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'Captain Britain'
        folder.mkdir()
        f = folder / 'Captain Britain v1 001.cbz'
        f.touch()
        series, _ = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'Captain Britain'

    def test_no_promotion_when_filename_matches_folder(self, tmp_path, db_connection):
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'Batman'
        folder.mkdir()
        f = folder / 'Batman 001 (2020).cbz'
        f.touch()
        series, year = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'Batman'
        assert year == 2020

    def test_promotes_for_special_suffix(self, tmp_path, db_connection):
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'X-Men'
        folder.mkdir()
        f = folder / 'X-Men Special 001 (1990).cbz'
        f.touch()
        series, _ = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'X-Men Special'

    def test_falls_back_to_filename_when_folder_empty(self, tmp_path, db_connection):
        """Edge: folder name strips down to empty — use filename series."""
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / '(1989)'  # Strips to ''
        folder.mkdir()
        f = folder / 'Avengers 001 (1989).cbz'
        f.touch()
        series, _ = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'Avengers'

    def test_prefers_folder_year_over_file_year(self, tmp_path, db_connection):
        """Folder year tracks the series start (e.g. 'v2002'), file year
        tracks the individual issue's publication date. For series matching
        the folder year is the right signal — otherwise the provider ranks
        wrong-year volumes first."""
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'v2002'
        folder.mkdir()
        f = folder / 'Captain Marvel 015 (2003).cbz'
        f.touch()
        series, year = _series_year_for_folder(str(folder), [str(f)])
        assert series == 'Captain Marvel'
        assert year == 2002

    def test_falls_back_to_file_year_when_folder_has_no_year(self, tmp_path, db_connection):
        from core.bulk_metadata import _series_year_for_folder
        folder = tmp_path / 'Batman'
        folder.mkdir()
        f = folder / 'Batman 001 (2020).cbz'
        f.touch()
        _, year = _series_year_for_folder(str(folder), [str(f)])
        assert year == 2020

    def test_falls_through_providers_until_match(self, db_connection):
        from core import bulk_metadata as bm

        empty = MagicMock()
        empty.search_series.return_value = []
        hit = MagicMock()
        hit.search_series.return_value = [
            _make_search(ProviderType.COMICVINE, 'Saga', 2012, id='9'),
        ]

        def factory(name):
            return empty if name == 'metron' else hit

        with patch.object(bm, '_instantiate_provider', side_effect=factory):
            provider, accepted, agg = bm._resolve_series_auto(
                ['metron', 'comicvine'], 'Saga', 2012
            )
        assert provider == 'comicvine'
        assert accepted is not None


class TestIssueMatching:

    def test_single_match_returns_chosen(self, db_connection):
        from core import bulk_metadata as bm

        provider = MagicMock()
        provider.get_issues.return_value = [
            _make_issue(ProviderType.METRON, '42', '001', issue_id='1'),
            _make_issue(ProviderType.METRON, '42', '002', issue_id='2'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=provider):
            chosen, all_issues = bm._resolve_issue('metron', '42', '1')
        assert chosen is not None
        assert chosen.id == '1'

    def test_leading_zeros_are_ignored(self, db_connection):
        from core import bulk_metadata as bm

        provider = MagicMock()
        provider.get_issues.return_value = [
            _make_issue(ProviderType.METRON, '42', '1', issue_id='X'),
        ]
        with patch.object(bm, '_instantiate_provider', return_value=provider):
            chosen, _ = bm._resolve_issue('metron', '42', '001')
        assert chosen is not None and chosen.id == 'X'


class TestScopeExpansion:

    def test_files_groups_by_parent(self, tmp_path):
        from core.bulk_metadata import _group_files_by_folder

        f1 = tmp_path / 'a' / 'one.cbz'
        f2 = tmp_path / 'a' / 'two.cbz'
        f3 = tmp_path / 'b' / 'three.cbz'
        for p in (f1, f2, f3):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()

        buckets = _group_files_by_folder([str(f1), str(f2), str(f3)])
        assert len(buckets) == 2
        assert str(f1.parent) in buckets
        assert sorted(buckets[str(f1.parent)]) == sorted([str(f1), str(f2)])


class TestReadExistingComicinfo:

    def _make_cbz(self, path, comicinfo=None):
        with zipfile.ZipFile(str(path), 'w') as zf:
            zf.writestr('page1.png', b'fake')
            if comicinfo is not None:
                zf.writestr('ComicInfo.xml', comicinfo)

    def test_returns_none_when_absent(self, tmp_path):
        from core.bulk_metadata import _read_existing_comicinfo_bytes
        p = tmp_path / 'no_meta.cbz'
        self._make_cbz(p)
        assert _read_existing_comicinfo_bytes(str(p)) is None

    def test_returns_bytes_when_present(self, tmp_path):
        from core.bulk_metadata import _read_existing_comicinfo_bytes
        p = tmp_path / 'with_meta.cbz'
        self._make_cbz(p, comicinfo=b'<ComicInfo><Series>X</Series></ComicInfo>')
        data = _read_existing_comicinfo_bytes(str(p))
        assert data is not None
        assert b'<Series>X</Series>' in data


class TestSeriesFolderCoverLookup:
    """A series folder with no cvinfo asks the covers before the name search."""

    HIT = {"series_id": 55, "series_name": "Crimson", "series_year": 1998,
           "issue_number": "1", "file": "x"}

    def _run(self, tmp_path, hit, providers=('metron', 'comicvine'),
             folder_name='Crimson', series_year=1998):
        from core import bulk_metadata as bm

        folder = tmp_path / folder_name
        folder.mkdir()
        files = []
        for n in (2, 1):
            cbz = folder / f'Crimson {n:03d} (1999).cbz'
            with zipfile.ZipFile(cbz, 'w') as z:
                z.writestr('001.jpg', b'x')
            files.append(str(cbz))

        fake = MagicMock()
        fake.get_series.return_value = _make_search(
            ProviderType.METRON, '', series_year, id='55', publisher='Image')
        fake.get_issues.return_value = []
        fake.search_series.return_value = []

        with patch.object(bm, '_is_oneshot_folder', return_value=False), \
                patch.object(bm, '_instantiate_provider', return_value=fake), \
                patch('models.metron.resolve_series_by_cover', return_value=hit) as cover, \
                patch.object(bm, '_resolve_series_auto', return_value=(None, None, [])) as by_name, \
                patch.object(bm, 'ensure_folder_sidecars') as sidecars, \
                patch.object(bm, 'add_review_item') as review, \
                patch.object(bm, 'update_bulk_job_counts'), \
                patch.object(bm, 'app_state'):
            bm._process_folder(
                job_id='job-1', op_id='op-1', folder_path=str(folder), files=files,
                providers=list(providers), overwrite_existing=False,
                progress={"done": 0},
            )
        return cover, by_name, sidecars, review, sorted(files)

    def test_a_cover_hit_names_the_series_and_skips_the_name_search(self, tmp_path):
        cover, by_name, sidecars, _, files = self._run(tmp_path, self.HIT)

        by_name.assert_not_called()
        # Hashed in issue order, whatever order the bucket listed them in.
        assert [s[0] for s in cover.call_args.args[1]] == files
        folder, provider, series = sidecars.call_args.args
        assert provider == 'metron'
        assert series.id == '55'
        # Metron's series detail carries no name; the cover hit's is kept.
        assert series.title == 'Crimson'

    def test_no_cover_answer_resolves_by_name_as_before(self, tmp_path):
        _, by_name, sidecars, review, _ = self._run(tmp_path, None)

        by_name.assert_called_once()
        sidecars.assert_not_called()
        assert review.call_args.kwargs['reason'] == 'series_no_match'

    def test_covers_are_not_asked_when_metron_is_not_a_job_provider(self, tmp_path):
        cover, by_name, _, _, _ = self._run(tmp_path, self.HIT, providers=('comicvine',))

        cover.assert_not_called()
        by_name.assert_called_once()

    def test_a_folder_year_that_contradicts_the_series_still_goes_to_review(
            self, tmp_path, monkeypatch):
        from core.metadata_dates import MODE_ENFORCE

        monkeypatch.setattr("core.metadata_dates.date_check_mode", lambda: MODE_ENFORCE)
        monkeypatch.setattr("core.metadata_dates.date_check_tolerance", lambda: 2)
        _, _, sidecars, review, _ = self._run(
            tmp_path, self.HIT, folder_name='Crimson (2015)', series_year=1998)

        assert review.call_args.kwargs['reason'] == 'date_conflict'
        sidecars.assert_not_called()


def _page_cbz(path, pages):
    with zipfile.ZipFile(path, 'w') as z:
        for n in range(pages):
            z.writestr(f'{n:03d}.jpg', b'x')
    return str(path)


class TestMappedFolderIds:
    """Which provider ids CLU's own series mapping gives a folder (#907)."""

    def test_an_unmapped_folder_has_no_answer(self, db_connection, tmp_path):
        from core.series_json_builder import mapped_folder_ids

        assert mapped_folder_ids(str(tmp_path / 'Nothing')) is None

    def test_a_metron_series_gives_its_own_id(self, db_connection, tmp_path):
        from core.series_json_builder import mapped_folder_ids
        from tests.factories.db_factories import create_series

        folder = str(tmp_path / 'Batman and Robin (2011)')
        create_series(series_id=1450, mapped_path=folder)

        assert mapped_folder_ids(folder) == {
            "metron_id": 1450, "cv_id": None, "ambiguous": False}
        # The stored path is found with a trailing separator too.
        assert mapped_folder_ids(folder + os.sep)["metron_id"] == 1450

    def test_a_comicvine_range_series_gives_the_volume_id_and_no_metron_id(
            self, db_connection, tmp_path):
        from core.series_json_builder import mapped_folder_ids
        from tests.factories.db_factories import create_series

        folder = str(tmp_path / 'Batman and Robin Volume 01 (2012)')
        create_series(series_id=2_000_050_161, mapped_path=folder)

        assert mapped_folder_ids(folder) == {
            "metron_id": None, "cv_id": 50161, "ambiguous": False}

    def test_two_different_series_on_one_folder_are_ambiguous(self, db_connection, tmp_path):
        from core.series_json_builder import mapped_folder_ids
        from tests.factories.db_factories import create_series

        folder = str(tmp_path / 'Shared')
        create_series(series_id=10, mapped_path=folder)
        create_series(series_id=11, mapped_path=folder)

        assert mapped_folder_ids(folder) == {
            "metron_id": None, "cv_id": None, "ambiguous": True}


class TestMappedSeriesBeatsTheCover:
    """A folder CLU has mapped to a series is never resolved by its covers or
    its name (#907): a trade reuses its #1 cover, so the covers named the
    singles series and that went into a new cvinfo."""

    COVER_HIT = {"series_id": 1450, "series_name": "Batman and Robin",
                 "series_year": 2011, "issue_number": "1", "file": "x"}

    def _run(self, tmp_path, mapping, providers=('metron', 'comicvine'),
             mapped_on=('comicvine',)):
        from core import bulk_metadata as bm

        folder = tmp_path / 'Batman and Robin Volume 01 (2012)'
        folder.mkdir()
        files = [_page_cbz(folder / 'Batman and Robin 001 (2011).cbz', 3)]

        def provider_for(name):
            fake = MagicMock(name=name)
            fake.get_series.return_value = (
                _make_search(ProviderType.COMICVINE, 'Batman and Robin', 2012, id='50161')
                if name in mapped_on else None)
            fake.get_issues.return_value = []
            return fake

        with patch.object(bm, '_is_oneshot_folder', return_value=False), \
                patch.object(bm, '_instantiate_provider', side_effect=provider_for), \
                patch('core.series_json_builder.mapped_folder_ids', return_value=mapping), \
                patch('models.metron.get_series_id_by_comicvine_id', return_value=None), \
                patch('models.metron.resolve_series_by_cover',
                      return_value=self.COVER_HIT) as cover, \
                patch.object(bm, '_resolve_series_auto', return_value=(None, None, [])) as by_name, \
                patch.object(bm, 'ensure_folder_sidecars') as sidecars, \
                patch.object(bm, 'add_review_item') as review, \
                patch.object(bm, 'update_bulk_job_counts'), \
                patch.object(bm, 'app_state'):
            bm._process_folder(
                job_id='job-1', op_id='op-1', folder_path=str(folder), files=files,
                providers=list(providers), overwrite_existing=False,
                progress={"done": 0},
            )
        return cover, by_name, sidecars, review

    MAPPING = {"metron_id": None, "cv_id": 50161, "ambiguous": False}

    def test_the_mapped_series_is_used_and_the_covers_are_not_asked(self, tmp_path):
        cover, by_name, sidecars, _ = self._run(tmp_path, self.MAPPING)

        cover.assert_not_called()
        by_name.assert_not_called()
        _, provider, series = sidecars.call_args.args
        assert provider == 'comicvine'
        assert series.id == '50161'

    def test_a_mapping_no_job_provider_can_return_goes_to_review(self, tmp_path):
        """A re-tag forced to Metron, for a volume Metron does not have."""
        cover, by_name, sidecars, review = self._run(
            tmp_path, self.MAPPING, providers=('metron',))

        cover.assert_not_called()
        by_name.assert_not_called()
        sidecars.assert_not_called()
        assert review.call_args.kwargs['reason'] == 'series_no_match'

    def test_an_ambiguous_mapping_goes_to_review(self, tmp_path):
        cover, by_name, sidecars, review = self._run(
            tmp_path, {"metron_id": None, "cv_id": None, "ambiguous": True})

        cover.assert_not_called()
        by_name.assert_not_called()
        sidecars.assert_not_called()
        assert review.call_args.kwargs['reason'] == 'series_no_match'

    def test_an_unmapped_folder_still_asks_the_covers(self, tmp_path):
        cover, _, _, _ = self._run(tmp_path, None, mapped_on=('metron',))

        cover.assert_called_once()


class TestPageCountMismatch:
    """A file with far more pages than the matched issue is a collected
    edition, not that issue (#907: 242 pages tagged as a 36-page single)."""

    @pytest.mark.parametrize("pages, expected, mismatch", [
        (242, 36, True),
        (164, 36, True),
        (36, 36, False),
        (22, 36, False),      # ad-free digital copy
        (80, 36, False),      # giant-size: under the 50-page margin
        (90, 40, False),      # 50 more pages but only 2.25x
        (200, None, False),   # the provider has no count
        (200, 0, False),
    ])
    def test_threshold(self, tmp_path, pages, expected, mismatch):
        from core import bulk_metadata as bm

        cbz = _page_cbz(tmp_path / 'x.cbz', pages)
        assert bm._page_count_mismatch(cbz, {"PageCount": expected}) is mismatch

    def test_an_archive_that_cannot_be_counted_is_not_a_mismatch(self, tmp_path):
        from core import bulk_metadata as bm

        bad = tmp_path / 'bad.cbz'
        bad.write_bytes(b'not a zip')
        assert bm._page_count_mismatch(str(bad), {"PageCount": 36}) is False

    def _write(self, tmp_path, pages, **kwargs):
        from core import bulk_metadata as bm

        cbz = _page_cbz(tmp_path / 'Batman and Robin 005 (2011).cbz', pages)
        fake = MagicMock()
        fake.to_comicinfo.return_value = {"Series": "Batman and Robin", "Number": "5",
                                          "PageCount": 36}
        with patch.object(bm, '_instantiate_provider', return_value=fake), \
                patch.object(bm, 'add_comicinfo_to_cbz') as add, \
                patch.object(bm, 'log_bulk_audit'), \
                patch('cbz_ops.rename.rename_comic_from_metadata',
                      return_value=(cbz, False)), \
                patch('core.database.update_file_index_from_comicinfo'):
            result = bm._write_metadata(
                job_id='j', folder_path=str(tmp_path), file_path=cbz,
                provider_name='metron', series=None,
                issue=_make_issue(ProviderType.METRON, 1450, 5),
                matched_via='cover', parsed_year=2011, **kwargs)
        return result, add

    def test_an_automatic_write_is_refused_and_nothing_is_written(self, tmp_path):
        from core import bulk_metadata as bm

        result, add = self._write(tmp_path, 242, check_pages=True)

        assert result is bm.PAGE_COUNT_MISMATCH
        assert not result
        add.assert_not_called()

    def test_a_match_the_user_chose_is_written(self, tmp_path):
        result, add = self._write(tmp_path, 242)

        assert result is True
        add.assert_called_once()


class TestSidecarsWaitForAWrite:
    """A series guessed from a cover is not recorded in cvinfo when the files
    contradict it: the cvinfo would exempt the folder from being re-resolved."""

    def _run(self, tmp_path, outcomes, via_cvinfo=False):
        from core import bulk_metadata as bm

        folder = tmp_path / 'Batman and Robin'
        folder.mkdir()
        files = [_page_cbz(folder / f'Batman and Robin {n:03d} (2011).cbz', 2)
                 for n in range(1, len(outcomes) + 1)]
        if via_cvinfo:
            (folder / 'cvinfo').write_text('series_id: 1450\n', encoding='utf-8')

        fake = MagicMock()
        fake.get_series.return_value = _make_search(
            ProviderType.METRON, 'Batman and Robin', 2011, id='1450')
        fake.get_issues.return_value = [
            _make_issue(ProviderType.METRON, 1450, n, issue_id=n)
            for n in range(1, len(outcomes) + 1)]
        hit = {"series_id": 1450, "series_name": "Batman and Robin",
               "series_year": 2011, "issue_number": "1", "file": "x"}

        with patch.object(bm, '_is_oneshot_folder', return_value=False), \
                patch.object(bm, '_instantiate_provider', return_value=fake), \
                patch('core.series_json_builder.mapped_folder_ids', return_value=None), \
                patch('models.metron.parse_cvinfo_for_metron_id', return_value=1450), \
                patch('models.metron.resolve_series_by_cover', return_value=hit), \
                patch.object(bm, '_write_metadata', side_effect=list(outcomes)), \
                patch.object(bm, 'ensure_folder_sidecars') as sidecars, \
                patch.object(bm, 'add_review_item') as review, \
                patch.object(bm, 'update_bulk_job_counts'), \
                patch.object(bm, 'app_state'):
            bm._process_folder(
                job_id='job-1', op_id='op-1', folder_path=str(folder), files=files,
                providers=['metron'], overwrite_existing=False,
                progress={"done": 0},
            )
        return sidecars, review

    def test_every_file_mismatched_writes_no_sidecar(self, tmp_path):
        from core.bulk_metadata import PAGE_COUNT_MISMATCH

        sidecars, review = self._run(tmp_path, [PAGE_COUNT_MISMATCH] * 3)

        sidecars.assert_not_called()
        assert [c.kwargs['reason'] for c in review.call_args_list] == \
            ['page_count_mismatch'] * 3
        assert review.call_args.kwargs['candidates'][0]['series_id'] == '1450'

    def test_a_written_file_records_the_series_once(self, tmp_path):
        from core.bulk_metadata import PAGE_COUNT_MISMATCH

        sidecars, review = self._run(tmp_path, [PAGE_COUNT_MISMATCH, True, True])

        sidecars.assert_called_once()
        assert review.call_count == 1

    def test_a_failed_write_alone_still_records_the_series(self, tmp_path):
        """Only a contradiction holds the cvinfo back, not an error."""
        sidecars, _ = self._run(tmp_path, [False])

        sidecars.assert_called_once()

    def test_a_series_from_cvinfo_is_recorded_whatever_the_files_say(self, tmp_path):
        from core.bulk_metadata import PAGE_COUNT_MISMATCH

        sidecars, _ = self._run(tmp_path, [PAGE_COUNT_MISMATCH], via_cvinfo=True)

        sidecars.assert_called_once()


class TestSecondOpinionsOnTheFolderSeries:
    """#919: a series folder's files were matched on the folder's series and
    the number in the filename, with nothing asked of the file itself."""

    SERIES = 'Spectacular Spider-Man Annual'

    def _run(self, tmp_path, extra, overwrite=False, own_pages=2, with_counts=True):
        """A folder of three ordinary issues plus ``extra`` [(name, pages, xml)]."""
        from core import bulk_metadata as bm

        folder = tmp_path / f'{self.SERIES} (1979)'
        folder.mkdir()
        (folder / 'cvinfo').write_text('series_id: 1450\n', encoding='utf-8')
        files = [_page_cbz(folder / f'{self.SERIES} {n:03d} (1979).cbz', own_pages)
                 for n in (1, 2, 3)]
        for name, pages, xml in extra:
            path = folder / name
            with zipfile.ZipFile(path, 'w') as z:
                for n in range(pages):
                    z.writestr(f'{n:03d}.jpg', b'x')
                if xml:
                    z.writestr('ComicInfo.xml', xml)
            files.append(str(path))

        fake = MagicMock()
        fake.get_series.return_value = _make_search(
            ProviderType.METRON, self.SERIES, 1979, id='1450')
        fake.get_issues.return_value = [
            _make_issue(ProviderType.METRON, 1450, n, issue_id=n) for n in range(1, 10)]
        info = {"Series": self.SERIES, "Number": "1"}
        if with_counts:
            info["PageCount"] = 36
        fake.to_comicinfo.return_value = info

        with patch.object(bm, '_is_oneshot_folder', return_value=False), \
                patch.object(bm, '_instantiate_provider', return_value=fake), \
                patch('core.series_json_builder.mapped_folder_ids', return_value=None), \
                patch('models.metron.parse_cvinfo_for_metron_id', return_value=1450), \
                patch.object(bm, 'add_comicinfo_to_cbz') as add, \
                patch.object(bm, 'log_bulk_audit'), \
                patch('cbz_ops.rename.rename_comic_from_metadata',
                      side_effect=lambda p, m: (p, False)), \
                patch('core.database.update_file_index_from_comicinfo'), \
                patch.object(bm, 'ensure_folder_sidecars'), \
                patch.object(bm, 'add_review_item') as review, \
                patch.object(bm, 'update_bulk_job_counts') as counts, \
                patch.object(bm, 'app_state'):
            bm._process_folder(
                job_id='job-1', op_id='op-1', folder_path=str(folder), files=files,
                providers=['metron'], overwrite_existing=overwrite,
                progress={"done": 0},
            )
        written = sorted(os.path.basename(c.args[0]) for c in add.call_args_list)
        reviews = {os.path.basename(c.kwargs['file_path']): c.kwargs
                   for c in review.call_args_list}
        return written, reviews, counts

    def _own(self):
        return [f'{self.SERIES} {n:03d} (1979).cbz' for n in (1, 2, 3)]

    def test_a_file_naming_another_series_goes_to_review(self, tmp_path):
        stray = 'Amazing Spider-Man Annual 006 (1969).cbz'

        written, reviews, _ = self._run(tmp_path, [(stray, 2, None)])

        assert written == self._own()
        assert reviews[stray]['reason'] == 'series_mismatch'
        # The search box opens on the series the file names...
        assert reviews[stray]['parsed_series'] == 'Amazing Spider-Man Annual'
        # ...and the issue its number names is still on offer.
        assert [c['issue_number'] for c in reviews[stray]['candidates']] == ['6']

    def test_the_series_own_files_are_written(self, tmp_path):
        written, reviews, _ = self._run(tmp_path, [])

        assert written == self._own()
        assert reviews == {}

    def test_tags_naming_another_issue_go_to_review(self, tmp_path):
        """The file was Annual #8, tagged #6 by a wrong match, then renamed."""
        name = f'{self.SERIES} 008 (1979).cbz'
        xml = f'<ComicInfo><Series>{self.SERIES}</Series><Number>6</Number></ComicInfo>'

        written, reviews, _ = self._run(tmp_path, [(name, 2, xml)])

        assert name not in written
        assert reviews[name]['reason'] == 'existing_tag_conflict'
        assert [c['issue_number'] for c in reviews[name]['candidates']] == ['8']

    def test_tags_that_agree_are_skipped_as_before(self, tmp_path):
        name = f'{self.SERIES} 008 (1979).cbz'
        xml = f'<ComicInfo><Series>{self.SERIES}</Series><Number>8</Number></ComicInfo>'

        written, reviews, counts = self._run(tmp_path, [(name, 2, xml)])

        assert name not in written and reviews == {}
        assert any(c.kwargs == {'skipped': 1} for c in counts.call_args_list)

    def test_a_trade_among_singles_with_no_provider_page_count(self, tmp_path):
        """ComicVine reports no page count; the folder's comics are the baseline."""
        name = f'{self.SERIES} 004 (1979).cbz'

        written, reviews, _ = self._run(
            tmp_path, [(name, 364, None)], own_pages=24, with_counts=False)

        assert written == self._own()
        assert reviews[name]['reason'] == 'page_count_mismatch'

    def test_an_ordinary_issue_with_no_provider_page_count_is_written(self, tmp_path):
        name = f'{self.SERIES} 004 (1979).cbz'

        written, reviews, _ = self._run(
            tmp_path, [(name, 40, None)], own_pages=24, with_counts=False)

        assert name in written and reviews == {}
