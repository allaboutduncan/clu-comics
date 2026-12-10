"""OPDS reading lists: the list of lists, then one list's issues in order.

Lists are shared between users (as on the Reading Lists page); read counts and
which issues are shown are the viewer's own.
"""
import os
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

import pytest

from core.database import mark_issue_read
from tests.factories.db_factories import create_reading_list, create_reading_list_entry
from tests.routes.test_opds_streaming import (  # noqa: F401  (fixtures)
    ATOM, PSE, REL_ACQUISITION, REL_STREAM, REL_THUMBNAIL, _cbz, _entries,
    _index_file, _local, lib, users,
)

OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


def _get(client, headers, path="/opds/reading-lists", **params):
    return client.get(path, headers=headers, query_string=params)


def _elements(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return ET.fromstring(resp.data).findall(ATOM + "entry")


def _titles(resp):
    return [e.find(ATOM + "title").text for e in _elements(resp)]


def _links(element):
    return {link.get("rel"): link for link in element.findall(ATOM + "link")}


@pytest.fixture
def rl(lib, users):
    """A list of three entries: one readable, one unmatched, one in the
    folder the reader has no grant for."""
    class RL:
        pass
    r = RL()
    r.id = create_reading_list(name="Crisis Order")
    create_reading_list_entry(r.id, series="Open Series", issue_number="1",
                              matched_file_path=lib.issue)
    create_reading_list_entry(r.id, series="Missing Series", issue_number="5")
    create_reading_list_entry(r.id, series="Secret Series", issue_number="9",
                              matched_file_path=lib.secret)
    r.path = f"/opds/reading-lists/{r.id}"
    return r


class TestListOfLists:
    def test_no_lists_is_an_empty_feed(self, client, lib, users):
        assert _titles(_get(client, users.reader)) == []

    def test_every_user_sees_every_list(self, client, lib, users, rl):
        assert _titles(_get(client, users.reader)) == ["Crisis Order"]
        assert _titles(_get(client, users.owner)) == ["Crisis Order"]

    def test_an_entry_links_to_the_list(self, client, lib, users, rl):
        link = _links(_elements(_get(client, users.reader))[0])["subsection"]
        assert urlsplit(link.get("href")).path == rl.path
        assert "kind=acquisition" in link.get("type")

    def test_counts_are_the_viewers_own(self, client, lib, users, rl):
        mark_issue_read(lib.issue, user_id=users.reader_id)
        def content(headers):
            return _elements(_get(client, headers))[0].find(ATOM + "content").text
        assert content(users.reader) == "1 of 3 read \u00b7 2 in library"
        assert content(users.owner) == "0 of 3 read \u00b7 2 in library"

    def test_the_cover_is_fetchable_with_the_same_credential(self, client, lib, users, rl):
        href = _links(_elements(_get(client, users.reader))[0])[REL_THUMBNAIL].get("href")
        assert urlsplit(href).path == f"/opds/cover/{lib.issue_id}"
        assert client.get(_local(href), headers=users.reader).status_code == 200

    def test_a_cover_outside_the_users_grants_is_passed_over(self, client, lib, users):
        list_id = create_reading_list(name="Secret First")
        create_reading_list_entry(list_id, series="Secret Series", issue_number="9",
                                  matched_file_path=lib.secret)
        create_reading_list_entry(list_id, series="Open Series", issue_number="1",
                                  matched_file_path=lib.issue)
        href = _links(_elements(_get(client, users.reader))[0])[REL_THUMBNAIL].get("href")
        assert urlsplit(href).path == f"/opds/cover/{lib.issue_id}"

    def test_newest_list_first(self, client, lib, users):
        from core.database import get_db_connection
        old = create_reading_list(name="Older")
        create_reading_list(name="Newer")
        conn = get_db_connection()
        conn.execute("UPDATE reading_lists SET created_at = '2020-01-01 00:00:00' WHERE id = ?", (old,))
        conn.commit()
        conn.close()
        assert _titles(_get(client, users.reader)) == ["Newer", "Older"]

    def test_is_paged(self, client, lib, users, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 1)
        create_reading_list(name="A")
        create_reading_list(name="B")
        first = _get(client, users.reader)
        assert len(_titles(first)) == 1
        root = ET.fromstring(first.data)
        assert root.find(OPENSEARCH + "totalResults").text == "2"
        rels = {link.get("rel") for link in root.findall(ATOM + "link")}
        assert "next" in rels
        assert len(_titles(_get(client, users.reader, page=2))) == 1
        assert _titles(_get(client, users.reader, page=3)) == []

    def test_needs_the_credential(self, client, lib, users):
        assert client.get("/opds/reading-lists").status_code == 401

    def test_works_with_no_login(self, client, lib):
        create_reading_list(name="Solo")
        assert _titles(_get(client, {})) == ["Solo"]


class TestOneList:
    def test_issues_in_list_order_without_the_unmatched(self, client, lib, users, rl):
        resp = _get(client, users.owner, rl.path)
        assert _titles(resp) == ["Open Series #1", "Secret Series #9"]
        assert "kind=acquisition" in resp.content_type
        assert ET.fromstring(resp.data).find(ATOM + "title").text == "Crisis Order"

    def test_order_follows_sort_order(self, client, lib, users, rl):
        from core.database import get_db_connection
        conn = get_db_connection()
        conn.execute(
            "UPDATE reading_list_entries SET sort_order = -1"
            " WHERE reading_list_id = ? AND series = 'Secret Series'", (rl.id,))
        conn.commit()
        conn.close()
        assert _titles(_get(client, users.owner, rl.path)) == ["Secret Series #9", "Open Series #1"]

    def test_an_issue_outside_the_users_grants_is_not_named(self, client, lib, users, rl):
        assert _titles(_get(client, users.reader, rl.path)) == ["Open Series #1"]

    def test_an_entry_has_the_same_links_as_browse(self, client, lib, users, rl):
        links = _entries(_get(client, users.reader, rl.path))["Open Series #1"]
        assert urlsplit(links[REL_ACQUISITION].get("href")).path == f"/opds/download/{lib.issue_id}"
        assert links[REL_STREAM].get(PSE + "count") == "3"
        resp = client.get(_local(links[REL_ACQUISITION].get("href")), headers=users.reader)
        assert resp.status_code == 200

    def test_an_entry_says_where_it_sits_in_the_list(self, client, lib, users, rl):
        content = {e.find(ATOM + "title").text: e.find(ATOM + "content").text
                   for e in _elements(_get(client, users.owner, rl.path))}
        assert content == {"Open Series #1": "1 of 3 in Crisis Order",
                           "Secret Series #9": "3 of 3 in Crisis Order"}

    def test_a_hand_picked_file_wins(self, client, lib, users):
        list_id = create_reading_list(name="Override")
        create_reading_list_entry(list_id, series="Open Series", issue_number="1",
                                  matched_file_path=lib.secret,
                                  manual_override_path=lib.issue)
        links = _entries(_get(client, users.reader, f"/opds/reading-lists/{list_id}"))
        assert urlsplit(links["Open Series #1"][REL_ACQUISITION].get("href")).path == \
            f"/opds/download/{lib.issue_id}"

    def test_a_file_listed_twice_is_one_entry(self, client, lib, users):
        list_id = create_reading_list(name="Twice")
        for _ in range(2):
            create_reading_list_entry(list_id, series="Open Series", issue_number="1",
                                      matched_file_path=lib.issue)
        assert _titles(_get(client, users.reader, f"/opds/reading-lists/{list_id}")) == ["Open Series #1"]

    def test_an_entry_without_a_series_uses_the_file_name(self, client, lib, users):
        list_id = create_reading_list(name="Bare")
        create_reading_list_entry(list_id, series="", issue_number="",
                                  matched_file_path=lib.issue)
        assert _titles(_get(client, users.reader, f"/opds/reading-lists/{list_id}")) == ["Issue 001.cbz"]

    def test_is_paged_and_keeps_the_list_in_the_links(self, client, lib, users, rl, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 1)
        first = _get(client, users.owner, rl.path)
        assert _titles(first) == ["Open Series #1"]
        root = ET.fromstring(first.data)
        nxt = [l for l in root.findall(ATOM + "link") if l.get("rel") == "next"][0]
        assert urlsplit(nxt.get("href")).path == rl.path
        assert urlsplit(nxt.get("href")).query == "page=2"
        assert _titles(_get(client, users.owner, rl.path, page=2)) == ["Secret Series #9"]

    def test_an_unknown_list_is_404(self, client, lib, users):
        assert client.get("/opds/reading-lists/99999", headers=users.reader).status_code == 404

    def test_needs_the_credential(self, client, lib, users, rl):
        assert client.get(rl.path).status_code == 401
