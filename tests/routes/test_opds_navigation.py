"""OPDS navigation by publisher, series and issue, from ComicInfo (#839).

These feeds read ``file_index`` through ``metadata_browse``, the query behind
the web library, so they follow folder grants the same way. Every test builds
its library under ``tmp_path`` and replaces the library table with it.
"""
import os
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlsplit

import pytest

from core.database import get_db_connection, invalidate_metadata_browser_cache
from tests.routes.test_opds_streaming import (  # noqa: F401  (fixtures)
    ATOM, PSE, REL_ACQUISITION, REL_STREAM, REL_THUMBNAIL, _basic, _cbz,
    _entries, _index_file, _local, lib, users,
)

DC = "{http://purl.org/dc/terms/}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


@pytest.fixture(autouse=True)
def _fresh_browse_cache():
    """Browse results are cached in memory for a while, across databases."""
    invalidate_metadata_browser_cache()
    yield
    invalidate_metadata_browser_cache()


def _tag(path, **columns):
    conn = get_db_connection()
    try:
        sets = ", ".join(f"{name} = ?" for name in columns)
        conn.execute(f"UPDATE file_index SET {sets} WHERE path = ?",
                     list(columns.values()) + [path])
        conn.commit()
    finally:
        conn.close()
    invalidate_metadata_browser_cache()


def _entry_elements(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return {e.find(ATOM + "title").text: e
            for e in ET.fromstring(resp.data).findall(ATOM + "entry")}


def _feed_links(resp):
    root = ET.fromstring(resp.data)
    return {link.get("rel"): link.get("href") for link in root.findall(ATOM + "link")}


@pytest.fixture
def tagged(lib):
    """Library/Open:   Saga #1, #2, #10 (Image, 2012) and Paper Girls #1 (Image)
       Library/Closed: Batman #1 (DC Comics), which the reader may not see.
    """
    def add(folder, name, **ci):
        path = _cbz(os.path.join(folder, name))
        _index_file(path)
        _tag(path, has_comicinfo=1, **ci)
        return path

    _tag(lib.issue, has_comicinfo=1, ci_series="Saga", ci_number="1", ci_year="2012",
         ci_publisher="Image", ci_title="Chapter One", ci_writer="Brian K. Vaughan, Fiona Staples",
         ci_summary="Two soldiers from opposite sides <of> a war.")
    add(lib.open, "Saga 010.cbz", ci_series="Saga", ci_number="10", ci_year="2013",
        ci_publisher="Image")
    add(lib.open, "Saga 002.cbz", ci_series="Saga", ci_number="2", ci_year="2012",
        ci_publisher="Image")
    add(lib.open, "Paper Girls 001.cbz", ci_series="Paper Girls", ci_number="1",
        ci_year="2015", ci_publisher="Image")
    _tag(lib.secret, has_comicinfo=1, ci_series="Batman", ci_number="1",
         ci_year="2016", ci_publisher="DC Comics")
    return lib


class TestRoot:
    def test_links_to_every_way_in(self, client, tagged, users):
        entries = _entries(client.get("/opds/", headers=users.reader))
        paths = {title: urlsplit(links["subsection"].get("href")).path
                 for title, links in entries.items()}
        assert paths == {
            "Publishers": "/opds/publishers",
            "Series": "/opds/series",
            "Folders": "/opds/browse",
            "Want to Read": "/opds/to-read",
            "Reading Lists": "/opds/reading-lists",
            "On the Stack": "/opds/on-the-stack",
        }


class TestPublishers:
    def test_lists_publishers_with_their_issue_count(self, client, tagged, users):
        entries = _entry_elements(client.get("/opds/publishers", headers=users.owner))
        assert set(entries) == {"DC Comics", "Image"}
        assert entries["Image"].find(ATOM + "content").text == "4 issues"
        assert entries["DC Comics"].find(ATOM + "content").text == "1 issue"

    def test_a_publisher_leads_to_its_series(self, client, tagged, users):
        links = _entries(client.get("/opds/publishers", headers=users.owner))["Image"]
        href = links["subsection"].get("href")
        assert urlsplit(href).path == "/opds/series"
        assert parse_qs(urlsplit(href).query) == {"publisher": ["Image"]}

    def test_a_publisher_shows_one_of_its_covers(self, client, tagged, users):
        links = _entries(client.get("/opds/publishers", headers=users.owner))["Image"]
        resp = client.get(_local(links[REL_THUMBNAIL].get("href")), headers=users.owner)
        assert resp.status_code == 200 and resp.mimetype == "image/jpeg"

    def test_is_scoped_to_the_users_grants(self, client, tagged, users):
        assert set(_entries(client.get("/opds/publishers", headers=users.reader))) == {"Image"}

    def test_is_a_navigation_feed(self, client, tagged, users):
        assert "kind=navigation" in client.get(
            "/opds/publishers", headers=users.owner).content_type

    def test_needs_the_credential(self, client, tagged, users):
        assert client.get("/opds/publishers").status_code == 401


class TestSeries:
    def _series(self, client, headers, **params):
        return client.get("/opds/series", headers=headers, query_string=params)

    def test_lists_a_publishers_series_with_their_start_year(self, client, tagged, users):
        entries = _entry_elements(self._series(client, users.owner, publisher="Image"))
        assert set(entries) == {"Paper Girls (2015)", "Saga (2012)"}
        assert entries["Saga (2012)"].find(ATOM + "content").text == "3 issues"

    def test_without_a_publisher_lists_every_series(self, client, tagged, users):
        entries = _entries(self._series(client, users.owner))
        assert set(entries) == {"Batman (2016)", "Paper Girls (2015)", "Saga (2012)"}

    def test_a_series_leads_to_its_issues(self, client, tagged, users):
        links = _entries(self._series(client, users.owner, publisher="Image"))["Saga (2012)"]
        href = links["subsection"].get("href")
        assert urlsplit(href).path == "/opds/issues"
        assert parse_qs(urlsplit(href).query) == {"series": ["Saga"], "publisher": ["Image"]}

    def test_is_scoped_to_the_users_grants(self, client, tagged, users):
        assert "Batman (2016)" not in _entries(self._series(client, users.reader))
        assert _entries(self._series(client, users.reader, publisher="DC Comics")) == {}

    def test_up_goes_to_publishers_or_the_root(self, client, tagged, users):
        up = _feed_links(self._series(client, users.owner, publisher="Image"))["up"]
        assert urlsplit(up).path == "/opds/publishers"
        up = _feed_links(self._series(client, users.owner))["up"]
        assert urlsplit(up).path == "/opds/"

    def test_is_paged(self, client, tagged, users, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 2)
        first = self._series(client, users.owner)
        assert len(_entries(first)) == 2
        nxt = _feed_links(first)["next"]
        assert parse_qs(urlsplit(nxt).query) == {"page": ["2"]}
        assert len(_entries(client.get(_local(nxt), headers=users.owner))) == 1


class TestIssues:
    def _issues(self, client, headers, **params):
        return client.get("/opds/issues", headers=headers, query_string=params)

    def test_lists_issues_in_issue_order(self, client, tagged, users):
        """#2 before #10: by number, not by the text of it."""
        root = ET.fromstring(self._issues(client, users.owner, series="Saga").data)
        titles = [e.find(ATOM + "title").text for e in root.findall(ATOM + "entry")]
        assert titles == ["Saga #1: Chapter One", "Saga #2", "Saga #10"]

    def test_an_entry_carries_its_comicinfo(self, client, tagged, users):
        entry = _entry_elements(
            self._issues(client, users.owner, series="Saga"))["Saga #1: Chapter One"]
        assert entry.find(DC + "issued").text == "2012"
        assert entry.find(DC + "publisher").text == "Image"
        assert entry.find(ATOM + "summary").text == "Two soldiers from opposite sides <of> a war."
        authors = [a.find(ATOM + "name").text for a in entry.findall(ATOM + "author")]
        assert authors == ["Brian K. Vaughan", "Fiona Staples"]

    def test_an_entry_without_metadata_has_none_of_those_elements(self, client, tagged, users):
        entry = _entry_elements(self._issues(client, users.owner, series="Saga"))["Saga #2"]
        assert entry.find(ATOM + "summary") is None
        assert entry.findall(ATOM + "author") == []

    def test_an_entry_has_the_same_links_as_browse(self, client, tagged, users):
        links = _entries(self._issues(client, users.owner, series="Saga"))["Saga #1: Chapter One"]
        assert urlsplit(links[REL_ACQUISITION].get("href")).path == f"/opds/download/{tagged.issue_id}"
        assert links[REL_STREAM].get(PSE + "count") == "3"
        assert REL_THUMBNAIL in links

    def test_is_an_acquisition_feed(self, client, tagged, users):
        assert "kind=acquisition" in self._issues(
            client, users.owner, series="Saga").content_type

    def test_is_scoped_to_the_users_grants(self, client, tagged, users):
        assert _entries(self._issues(client, users.reader, series="Batman")) == {}
        assert set(_entries(self._issues(client, users.owner, series="Batman"))) == {"Batman #1"}

    def test_the_publisher_narrows_a_shared_series_name(self, client, tagged, users):
        resp = self._issues(client, users.owner, series="Saga", publisher="DC Comics")
        assert _entries(resp) == {}

    def test_up_goes_to_the_publishers_series(self, client, tagged, users):
        up = _feed_links(self._issues(client, users.owner, series="Saga", publisher="Image"))["up"]
        assert urlsplit(up).path == "/opds/series"
        assert parse_qs(urlsplit(up).query) == {"publisher": ["Image"]}

    def test_no_series_is_400(self, client, tagged, users):
        assert self._issues(client, users.owner).status_code == 400

    def test_an_unknown_series_is_an_empty_feed(self, client, tagged, users):
        assert _entries(self._issues(client, users.owner, series="Nothing")) == {}

    def test_is_paged(self, client, tagged, users, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 2)
        first = self._issues(client, users.owner, series="Saga", publisher="Image")
        assert len(_entries(first)) == 2
        query = parse_qs(urlsplit(_feed_links(first)["next"]).query)
        assert query == {"series": ["Saga"], "publisher": ["Image"], "page": ["2"]}


@pytest.fixture
def volumes(tagged):
    """Library/Open gains Batman (DC Comics): 1940 #1, 2016 #1 and #2, and one
    file with no volume. (Library/Closed already holds an untagged Batman #1.)
    """
    for name, volume, number in (("Batman 1940 001.cbz", "1940", "1"),
                                 ("Batman 2016 001.cbz", "2016", "1"),
                                 ("Batman 2016 002.cbz", "2016", "2"),
                                 ("Batman 003.cbz", None, "3"),
                                 ("Batman v3 001.cbz", "3", "1")):
        path = _cbz(os.path.join(tagged.open, name))
        _index_file(path)
        _tag(path, has_comicinfo=1, ci_series="Batman", ci_number=number,
             ci_year="2017", ci_publisher="DC Comics", ci_volume=volume)
    return tagged


class TestSeriesVolumes:
    def _series(self, client, headers):
        return client.get("/opds/series", headers=headers,
                          query_string={"publisher": "DC Comics"})

    def _follow(self, client, headers, title):
        href = _entries(self._series(client, headers))[title]["subsection"].get("href")
        return href, client.get(_local(href), headers=headers)

    def test_one_entry_per_volume(self, client, volumes, users):
        entries = _entry_elements(self._series(client, users.reader))
        assert set(entries) == {"Batman (1940)", "Batman (2016)", "Batman Vol. 3",
                                "Batman (2017)"}
        assert entries["Batman (2016)"].find(ATOM + "content").text == "2 issues"

    def test_an_entry_lists_its_own_volume(self, client, volumes, users):
        href, resp = self._follow(client, users.reader, "Batman (2016)")
        assert parse_qs(urlsplit(href).query) == {
            "series": ["Batman"], "publisher": ["DC Comics"], "volume": ["2016"]}
        assert set(_entries(resp)) == {"Batman #1", "Batman #2"}
        assert ET.fromstring(resp.data).find(ATOM + "title").text == "Batman (2016)"

    def test_the_entry_without_a_volume_lists_only_untagged_files(self, client, volumes, users):
        href, resp = self._follow(client, users.reader, "Batman (2017)")
        assert parse_qs(urlsplit(href).query, keep_blank_values=True)["volume"] == [""]
        assert set(_entries(resp)) == {"Batman #3"}

    def test_no_volume_argument_lists_every_volume(self, client, volumes, users):
        resp = client.get("/opds/issues", headers=users.reader,
                          query_string={"series": "Batman", "publisher": "DC Comics"})
        assert len(ET.fromstring(resp.data).findall(ATOM + "entry")) == 5

    def test_paging_keeps_the_volume(self, client, volumes, users, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 1)
        resp = client.get("/opds/issues", headers=users.reader, query_string={
            "series": "Batman", "publisher": "DC Comics", "volume": "2016"})
        query = parse_qs(urlsplit(_feed_links(resp)["next"]).query)
        assert query == {"series": ["Batman"], "publisher": ["DC Comics"],
                         "volume": ["2016"], "page": ["2"]}

    def test_two_volumes_have_different_feed_ids(self, client, volumes, users):
        ids = {ET.fromstring(self._follow(client, users.reader, t)[1].data)
               .find(ATOM + "id").text
               for t in ("Batman (1940)", "Batman (2016)", "Batman (2017)")}
        assert len(ids) == 3


class TestSeriesTitle:
    @pytest.mark.parametrize("args, expected", [
        (("Batman", "2016", 2016), "Batman (2016)"),
        (("Batman", "3", 2016), "Batman Vol. 3"),
        (("Batman", "", 1989), "Batman (1989)"),
        (("Batman", None, ""), "Batman"),
        (("Batman", " 2016 "), "Batman (2016)"),
    ])
    def test_title(self, args, expected):
        from routes.opds import series_title
        assert series_title(*args) == expected


class TestIssueTitle:
    @pytest.mark.parametrize("item, expected", [
        ({"series": "Saga", "number": "1", "title": "Chapter One"}, "Saga #1: Chapter One"),
        ({"series": "Saga", "number": "1"}, "Saga #1"),
        ({"series": "Saga", "number": ""}, "Saga"),
        ({"series": "Saga", "number": "-1"}, "Saga #-1"),
        ({"series": "Saga", "number": "1.MU"}, "Saga #1.MU"),
        ({"series": "Saga", "number": "1", "title": "saga"}, "Saga #1"),
        ({"series": "", "name": "Loose File.cbz"}, "Loose File.cbz"),
    ])
    def test_title(self, item, expected):
        from routes.opds import issue_title
        assert issue_title(item) == expected
