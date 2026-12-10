"""OPDS search (OpenSearch) and feed paging (#839).

Search is the metadata browser's search, so it matches the file name, the
series and the title and applies folder grants in SQL. Every test builds its
library under ``tmp_path`` and replaces the library table with it.
"""
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlsplit

import pytest

from core.database import get_db_connection, invalidate_metadata_browser_cache
from tests.routes.test_opds_streaming import (  # noqa: F401  (fixtures)
    ATOM, REL_ACQUISITION, REL_STREAM, _basic, _browse, _cbz, _entries,
    _index_file, _local, lib, users,
)

OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


@pytest.fixture(autouse=True)
def _fresh_browse_cache():
    """Search results are cached in memory for a while, across databases."""
    invalidate_metadata_browser_cache()
    yield
    invalidate_metadata_browser_cache()


def _feed_links(resp):
    """``{rel: href}`` for the feed-level links."""
    assert resp.status_code == 200, resp.get_data(as_text=True)
    root = ET.fromstring(resp.data)
    return {link.get("rel"): link.get("href") for link in root.findall(ATOM + "link")}


def _total(resp):
    return int(ET.fromstring(resp.data).find(OPENSEARCH + "totalResults").text)


def _search(client, headers, q, **params):
    params["q"] = q
    return client.get("/opds/search", headers=headers, query_string=params)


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


class TestDescription:
    def test_every_feed_links_to_the_description(self, client, lib, users):
        for resp in (client.get("/opds/", headers=users.reader),
                     client.get("/opds/browse", headers=users.reader),
                     _browse(client, users.reader, lib.open),
                     client.get("/opds/to-read", headers=users.reader),
                     _search(client, users.reader, "issue")):
            assert urlsplit(_feed_links(resp)["search"]).path == "/opds/opensearch.xml"

    def test_the_description_names_the_search_url(self, client, lib, users):
        resp = client.get("/opds/opensearch.xml", headers=users.reader)
        assert resp.status_code == 200
        assert resp.mimetype == "application/opensearchdescription+xml"
        url = ET.fromstring(resp.data).find(OPENSEARCH + "Url")
        template = url.get("template")
        assert urlsplit(template).path == "/opds/search"
        assert template.endswith("?q={searchTerms}"), \
            "the reader has to find the placeholder unescaped"
        assert "kind=acquisition" in url.get("type")

    def test_the_description_carries_a_proxy_prefix(self, client, lib, users):
        resp = client.get("/opds/opensearch.xml", headers=users.reader,
                          base_url="http://localhost/clu")
        template = ET.fromstring(resp.data).find(OPENSEARCH + "Url").get("template")
        assert urlsplit(template).path == "/clu/opds/search"

    def test_the_description_needs_the_credential(self, client, lib, users):
        assert client.get("/opds/opensearch.xml").status_code == 401


class TestSearch:
    def test_matches_the_file_name(self, client, lib, users):
        resp = _search(client, users.reader, "issue 001")
        assert set(_entries(resp)) == {"Issue 001.cbz"}
        assert "kind=acquisition" in resp.content_type

    def test_a_result_has_the_same_links_as_browse(self, client, lib, users):
        links = _entries(_search(client, users.reader, "issue"))["Issue 001.cbz"]
        assert urlsplit(links[REL_ACQUISITION].get("href")).path == f"/opds/download/{lib.issue_id}"
        assert REL_STREAM in links

    def test_matches_the_series_and_the_title(self, client, lib, users):
        _tag(lib.issue, ci_series="Saga of the Swamp Thing", ci_title="The Anatomy Lesson")
        # A tagged result is titled from its ComicInfo, not its file name.
        titled = {"Saga of the Swamp Thing: The Anatomy Lesson"}
        assert set(_entries(_search(client, users.reader, "swamp"))) == titled
        assert set(_entries(_search(client, users.reader, "anatomy"))) == titled

    def test_is_case_insensitive(self, client, lib, users):
        assert set(_entries(_search(client, users.reader, "ISSUE"))) == {"Issue 001.cbz"}

    def test_results_are_scoped_to_the_users_grants(self, client, lib, users):
        assert _entries(_search(client, users.reader, "secret")) == {}
        assert set(_entries(_search(client, users.owner, "secret"))) == {"Secret 001.cbz"}

    def test_the_total_counts_only_what_the_user_may_see(self, client, lib, users):
        assert _total(_search(client, users.reader, "001")) == 1
        assert _total(_search(client, users.owner, "001")) == 2

    @pytest.mark.parametrize("q", ["", " ", "i"])
    def test_a_query_too_short_to_run_is_an_empty_feed(self, client, lib, users, q):
        resp = _search(client, users.owner, q)
        assert _entries(resp) == {}
        assert _total(resp) == 0

    def test_no_match_is_an_empty_feed(self, client, lib, users):
        assert _entries(_search(client, users.owner, "zzzz-nothing")) == {}

    def test_a_wildcard_query_stays_within_the_grants(self, client, lib, users):
        """The query reaches a LIKE; whatever it matches is still scoped."""
        assert "Secret 001.cbz" not in _entries(_search(client, users.reader, "%%"))

    def test_needs_the_credential(self, client, lib, users):
        assert client.get("/opds/search?q=issue").status_code == 401

    def test_works_with_no_login(self, client, lib):
        assert "Issue 001.cbz" in _entries(_search(client, {}, "issue"))


class TestPaging:
    @pytest.fixture
    def small_pages(self, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 2)

    @pytest.fixture
    def many(self, lib):
        """Five indexed comics in Library/Open, beside the two unreadable extras."""
        import os
        for n in range(2, 6):
            _index_file(_cbz(os.path.join(lib.open, f"Issue {n:03d}.cbz")))

    def test_a_feed_that_fits_has_no_paging_links(self, client, lib, users):
        links = _feed_links(_browse(client, users.reader, lib.open))
        assert "next" not in links and "previous" not in links and "first" not in links

    def test_browse_is_cut_into_pages(self, client, lib, users, many, small_pages):
        first = _browse(client, users.owner, lib.open)
        assert len(_entries(first)) == 2
        assert _total(first) == 7
        links = _feed_links(first)
        assert parse_qs(urlsplit(links["next"]).query)["page"] == ["2"]
        assert "previous" not in links

    def test_following_next_reaches_every_entry_once(self, client, lib, users, many, small_pages):
        seen = []
        resp = _browse(client, users.owner, lib.open)
        for _ in range(10):
            seen.extend(_entries(resp))
            nxt = _feed_links(resp).get("next")
            if not nxt:
                break
            resp = client.get(_local(nxt), headers=users.owner)
        assert len(seen) == 7 and len(set(seen)) == 7

    def test_a_later_page_links_back(self, client, lib, users, many, small_pages):
        resp = client.get("/opds/browse", headers=users.owner,
                          query_string={"path": lib.open, "page": 2})
        links = _feed_links(resp)
        assert "page" not in parse_qs(urlsplit(links["previous"]).query), \
            "page 1 has one URL"
        assert "page" not in parse_qs(urlsplit(links["first"]).query)
        assert parse_qs(urlsplit(links["self"]).query)["page"] == ["2"]

    def test_a_page_past_the_end_is_empty_not_an_error(self, client, lib, users, small_pages):
        resp = client.get("/opds/browse", headers=users.owner,
                          query_string={"path": lib.open, "page": 99})
        assert _entries(resp) == {}

    @pytest.mark.parametrize("page", ["0", "-3", "two"])
    def test_an_unusable_page_is_page_one(self, client, lib, users, page):
        resp = client.get("/opds/browse", headers=users.owner,
                          query_string={"path": lib.open, "page": page})
        assert "Issue 001.cbz" in _entries(resp)

    def test_only_the_page_served_has_its_pages_counted(self, client, lib, users, many, small_pages):
        """Paging is also what bounds the archive opens of a first listing."""
        client.get("/opds/browse", headers=users.owner, query_string={"path": lib.open})
        conn = get_db_connection()
        try:
            counted = conn.execute(
                "SELECT COUNT(*) FROM file_index WHERE page_count IS NOT NULL").fetchone()[0]
        finally:
            conn.close()
        assert counted == 2

    def test_search_is_paged(self, client, lib, users, many, small_pages):
        first = _search(client, users.owner, "issue")
        assert len(_entries(first)) == 2
        assert _total(first) == 5
        nxt = _feed_links(first)["next"]
        query = parse_qs(urlsplit(nxt).query)
        assert query["q"] == ["issue"] and query["page"] == ["2"]
        assert len(_entries(client.get(_local(nxt), headers=users.owner))) == 2

    def test_to_read_is_paged(self, client, lib, users, many, small_pages):
        import os
        from core.database import add_to_read
        for n in range(1, 4):
            add_to_read(os.path.join(lib.open, f"Issue {n:03d}.cbz"),
                        item_type="file", user_id=users.reader_id)
        first = client.get("/opds/to-read", headers=users.reader)
        assert len(_entries(first)) == 2
        assert _total(first) == 3
        assert "next" in _feed_links(first)
