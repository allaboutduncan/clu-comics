"""core.wanted_list: the Wanted page's filter, sort and page steps.

These work on plain row dicts, so nothing here needs a database; building the
rows from the two sources is covered through the page in
tests/routes/test_series_routes.py (TestWantedPaging).
"""

from core import wanted_list as wl


def _row(series="Batman", number="1", status="missing", source="series",
         date="", year=None, publisher_id=None, publisher="", title="", rl=""):
    return {
        "source": source, "status": status, "series_id": 1, "series_name": series,
        "series_volume": None, "issue_id": 1, "issue_number": number,
        "issue_name": title, "date": date,
        "year": year if year is not None else (int(date[:4]) if date else None),
        "publisher_id": publisher_id, "publisher_name": publisher,
        "reading_list_id": 9 if rl else None, "reading_list_name": rl,
    }


def _numbers(rows):
    return [r["issue_number"] for r in rows]


class TestFilter:
    def test_no_filter_keeps_everything(self):
        rows = [_row(), _row(number="2")]
        assert wl.filter_rows(rows) == rows

    def test_status_source_and_publisher_combine(self):
        rows = [
            _row(number="1", publisher_id=10),
            _row(number="2", publisher_id=10, status="upcoming"),
            _row(number="3", publisher_id=20),
            _row(number="4", source="reading_list"),
        ]
        assert _numbers(wl.filter_rows(rows, status="upcoming")) == ["2"]
        assert _numbers(wl.filter_rows(rows, source="reading_list")) == ["4"]
        assert _numbers(wl.filter_rows(rows, publisher_id=10)) == ["1", "2"]
        assert _numbers(wl.filter_rows(rows, publisher_id=10, status="missing")) == ["1"]

    def test_search_needs_every_word_and_ignores_case(self):
        rows = [
            _row(series="Swamp Thing", number="1", title="The Anatomy Lesson"),
            _row(series="Swamp Thing", number="2", rl="Crisis Prelude"),
            _row(series="Élektra", number="3"),
        ]
        assert _numbers(wl.filter_rows(rows, q="SWAMP anatomy")) == ["1"]
        assert _numbers(wl.filter_rows(rows, q="crisis")) == ["2"]
        assert _numbers(wl.filter_rows(rows, q="élektra")) == ["3"]
        assert wl.filter_rows(rows, q="swamp batman") == []

    def test_date_range_is_inclusive(self):
        rows = [_row(number=str(d), date=f"2020-01-{d:02d}") for d in (9, 10, 12, 13)]
        assert _numbers(wl.filter_rows(rows, date_from="2020-01-10", date_to="2020-01-12")) == ["10", "12"]
        assert _numbers(wl.filter_rows(rows, date_from="2020-01-12")) == ["12", "13"]
        assert _numbers(wl.filter_rows(rows, date_to="2020-01-09")) == ["9"]

    def test_a_year_only_row_is_matched_by_year_and_an_undated_one_never(self):
        rows = [_row(number="1", year=1984), _row(number="2")]
        assert _numbers(wl.filter_rows(rows, date_from="1984-11-01", date_to="1985-01-01")) == ["1"]
        assert wl.filter_rows(rows, date_from="1985-01-01") == []
        assert wl.filter_rows(rows, date_to="1983-12-31") == []


class TestSort:
    def test_default_is_date_then_series_then_issue(self):
        rows = [
            _row(series="Batman", number="10", date="2020-02-01"),
            _row(series="Batman", number="2", date="2020-02-01"),
            _row(series="Aquaman", number="5", date="2020-02-01"),
            _row(series="Zatanna", number="1", date="2019-01-01"),
        ]
        ordered = wl.sort_rows(rows)
        assert [(r["series_name"], r["issue_number"]) for r in ordered] == [
            ("Zatanna", "1"), ("Aquaman", "5"), ("Batman", "2"), ("Batman", "10"),
        ]

    def test_undated_rows_go_last_in_both_directions(self):
        rows = [_row(number="1"), _row(number="2", date="2020-01-01"),
                _row(number="3", date="2021-01-01")]
        assert _numbers(wl.sort_rows(rows, "date")) == ["2", "3", "1"]
        assert _numbers(wl.sort_rows(rows, "date", descending=True)) == ["3", "2", "1"]

    def test_a_year_sorts_with_the_dates(self):
        rows = [_row(number="1", date="2020-06-01"), _row(number="2", year=2019),
                _row(number="3", date="2018-01-01")]
        assert _numbers(wl.sort_rows(rows, "date")) == ["3", "2", "1"]

    def test_issue_numbers_sort_as_numbers(self):
        rows = [_row(number=n) for n in ("10", "2", "12.MU", "12.1", "Annual", "12")]
        assert _numbers(wl.sort_rows(rows, "issue")) == ["2", "10", "12", "12.1", "12.MU", "Annual"]

    def test_no_publisher_goes_last(self):
        rows = [_row(number="1"), _row(number="2", publisher_id=2, publisher="marvel"),
                _row(number="3", publisher_id=1, publisher="DC Comics")]
        assert _numbers(wl.sort_rows(rows, "publisher")) == ["3", "2", "1"]
        assert _numbers(wl.sort_rows(rows, "publisher", descending=True)) == ["2", "3", "1"]

    def test_an_unknown_sort_is_the_default(self):
        rows = [_row(number="1", date="2021-01-01"), _row(number="2", date="2020-01-01")]
        assert _numbers(wl.sort_rows(rows, "bogus")) == ["2", "1"]


class TestPage:
    def test_pages_and_totals(self):
        rows = [_row(number=str(n)) for n in range(1, 51)]
        first = wl.page_of(rows, 1, 24)
        assert (first["total"], first["total_pages"], len(first["rows"])) == (50, 3, 24)
        assert _numbers(wl.page_of(rows, 3, 24)["rows"]) == ["49", "50"]

    def test_out_of_range_pages_are_clamped(self):
        rows = [_row(number=str(n)) for n in range(1, 30)]
        assert wl.page_of(rows, 99, 24)["page"] == 2
        assert wl.page_of(rows, 0, 24)["page"] == 1

    def test_an_empty_list_is_one_empty_page(self):
        assert wl.page_of([], 1, 24) == {
            "rows": [], "total": 0, "page": 1, "per_page": 24, "total_pages": 1,
        }


class TestFacets:
    def test_counts_and_publishers(self):
        rows = [
            _row(publisher_id=2, publisher="marvel"),
            _row(publisher_id=1, publisher="DC Comics", status="upcoming"),
            _row(publisher_id=1, publisher="DC Comics"),
            _row(source="reading_list"),
        ]
        f = wl.facets(rows)
        assert f["total"] == 4
        assert f["counts"] == {"missing": 3, "upcoming": 1, "series": 3, "reading_list": 1}
        assert f["publishers"] == [{"id": 1, "name": "DC Comics"}, {"id": 2, "name": "marvel"}]


class TestDatePresets:
    TODAY = "2027-01-02"

    def test_windows_are_relative_to_today(self):
        assert wl.date_range("30d", self.TODAY) == ("2026-12-03", "2027-01-02")
        assert wl.date_range("90d", self.TODAY) == ("2026-10-04", "2027-01-02")
        assert wl.date_range("1y", self.TODAY) == ("2026-01-02", "2027-01-02")
        assert wl.date_range("older", self.TODAY) == ("", "2026-01-01")
        assert wl.date_range("next30", self.TODAY) == ("2027-01-03", "2027-02-01")

    def test_last_year_and_older_do_not_overlap(self):
        assert wl.date_range("older", self.TODAY)[1] < wl.date_range("1y", self.TODAY)[0]

    def test_custom_and_unknown_are_no_range(self):
        assert wl.date_range("custom", self.TODAY) == ("", "")
        assert wl.date_range("", self.TODAY) == ("", "")
        assert wl.date_range("someday", self.TODAY) == ("", "")

    def test_preset_wins_over_the_custom_dates(self):
        rows = [_row(number="1", date="2026-12-20"), _row(number="2", date="2020-05-01"),
                _row(number="3", date="2027-01-20")]
        page = lambda **kw: _numbers(wl.wanted_page(today=self.TODAY, rows=rows, **kw)["rows"])
        assert page(when="30d") == ["1"]
        assert page(when="older") == ["2"]
        assert page(when="next30") == ["3"]
        assert page(when="30d", date_from="2020-01-01", date_to="2020-12-31") == ["1"]
        assert page(when="custom", date_from="2020-01-01", date_to="2020-12-31") == ["2"]
        assert page() == ["2", "1", "3"]
