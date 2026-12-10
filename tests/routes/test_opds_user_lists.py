"""OPDS feeds for the user's own lists: Want to Read and On the Stack.

On the Stack is the next unread issue of each subscribed series and of each
bookmarked reading list, merged by ``core.database.get_stack_items`` -- the
same function behind the dashboard, so a reader app shows the same stack.
"""
import os
import xml.etree.ElementTree as ET
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from core.database import (
    add_reading_list_to_read,
    add_to_read,
    mark_issue_read,
)
from tests.factories.db_factories import create_reading_list, create_reading_list_entry
from tests.routes.test_opds_streaming import (  # noqa: F401  (fixtures)
    ATOM, PSE, REL_ACQUISITION, REL_STREAM, REL_THUMBNAIL, _basic, _cbz,
    _entries, _index_file, _local, lib, users,
)

OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


def _stack(client, headers, **params):
    return client.get("/opds/on-the-stack", headers=headers, query_string=params)


def _elements(resp):
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return [e for e in ET.fromstring(resp.data).findall(ATOM + "entry")]


def _titles(resp):
    return [e.find(ATOM + "title").text for e in _elements(resp)]


def _series_item(path, series="Saga", number="2", last_read_at="2026-01-02 10:00:00"):
    return {
        "series_id": 1, "series_name": series, "issue_number": number,
        "file_path": path, "file_name": os.path.basename(path),
        "cover_image": None, "last_read_at": last_read_at, "series_status": "Ongoing",
    }


def _list_item(path, list_name="Annihilation", series="Nova", number="1",
               added_at="2026-01-01 09:00:00", last_read_at=None):
    return {
        "series_id": None, "series_name": series, "issue_number": number,
        "file_path": path, "file_name": os.path.basename(path), "cover_image": None,
        "last_read_at": last_read_at, "series_status": None, "source": "reading_list",
        "reading_list_id": 7, "reading_list_name": list_name, "added_at": added_at,
    }


@pytest.fixture
def stack(lib):
    """Patch the two stack sources; returns a setter for what each yields."""
    with patch("core.database.get_on_the_stack_items", return_value=[]) as series, \
            patch("core.database.get_reading_list_stack_items", return_value=[]) as lists:
        def set_items(series_items=(), list_items=()):
            series.return_value = list(series_items)
            lists.return_value = list(list_items)
        yield set_items


class TestOnTheStack:
    def test_an_empty_stack_is_an_empty_acquisition_feed(self, client, lib, users, stack):
        resp = _stack(client, users.reader)
        assert _titles(resp) == []
        assert "kind=acquisition" in resp.content_type

    def test_lists_series_and_reading_list_issues_together(self, client, lib, users, stack):
        stack([_series_item(lib.issue)], [_list_item(lib.secret)])
        assert set(_titles(_stack(client, users.owner))) == {"Saga #2", "Nova #1"}

    def test_most_recently_read_comes_first(self, client, lib, users, stack):
        stack([_series_item(lib.issue, last_read_at="2026-01-02 10:00:00")],
              [_list_item(lib.secret, last_read_at="2026-03-01 10:00:00")])
        assert _titles(_stack(client, users.owner)) == ["Nova #1", "Saga #2"]

    def test_an_issue_both_sources_name_is_shown_once(self, client, lib, users, stack):
        stack([_series_item(lib.issue)], [_list_item(lib.issue)])
        assert len(_titles(_stack(client, users.owner))) == 1

    def test_an_entry_says_what_it_is_next_in(self, client, lib, users, stack):
        stack([_series_item(lib.issue)], [_list_item(lib.secret)])
        content = {e.find(ATOM + "title").text: e.find(ATOM + "content").text
                   for e in _elements(_stack(client, users.owner))}
        assert content == {"Saga #2": "Next in this series", "Nova #1": "Next in Annihilation"}

    def test_an_entry_has_the_same_links_as_browse(self, client, lib, users, stack):
        stack([_series_item(lib.issue)])
        links = _entries(_stack(client, users.reader))["Saga #2"]
        assert urlsplit(links[REL_ACQUISITION].get("href")).path == f"/opds/download/{lib.issue_id}"
        assert links[REL_STREAM].get(PSE + "count") == "3"
        resp = client.get(_local(links[REL_THUMBNAIL].get("href")), headers=users.reader)
        assert resp.status_code == 200

    def test_an_issue_outside_the_users_grants_is_not_named(self, client, lib, users, stack):
        stack([_series_item(lib.issue)], [_list_item(lib.secret)])
        assert _titles(_stack(client, users.reader)) == ["Saga #2"]

    def test_an_item_without_a_series_falls_back_to_the_file_name(self, client, lib, users, stack):
        stack([_series_item(lib.issue, series="", number="")])
        assert _titles(_stack(client, users.owner)) == ["Issue 001.cbz"]

    def test_updated_is_an_atom_date(self, client, lib, users, stack):
        stack([_series_item(lib.issue)])
        stamp = _elements(_stack(client, users.owner))[0].find(ATOM + "updated").text
        assert stamp == "2026-01-02T10:00:00Z"

    def test_is_paged(self, client, lib, users, stack, monkeypatch):
        import routes.opds as opds
        monkeypatch.setattr(opds, "OPDS_PAGE_SIZE", 1)
        stack([_series_item(lib.issue)], [_list_item(lib.secret)])
        first = _stack(client, users.owner)
        assert len(_titles(first)) == 1
        assert ET.fromstring(first.data).find(OPENSEARCH + "totalResults").text == "2"
        assert len(_titles(_stack(client, users.owner, page=2))) == 1

    def test_a_failing_source_is_an_empty_feed_not_a_500(self, client, lib, users):
        with patch("core.database.get_on_the_stack_items", side_effect=RuntimeError("boom")):
            assert _titles(_stack(client, users.owner)) == []

    def test_needs_the_credential(self, client, lib, users):
        assert client.get("/opds/on-the-stack").status_code == 401

    def test_works_with_no_login(self, client, lib, stack):
        stack([_series_item(lib.issue)])
        assert _titles(_stack(client, {})) == ["Saga #2"]


class TestOnTheStackFromARealList:
    """Unpatched: a bookmarked reading list puts its next unread issue here."""

    @pytest.fixture
    def reading_list(self, lib, users):
        self.second = _cbz(os.path.join(lib.open, "Issue 002.cbz"))
        _index_file(self.second)
        list_id = create_reading_list(name="Read These")
        create_reading_list_entry(list_id, series="Open Series", issue_number="1",
                                  matched_file_path=lib.issue)
        create_reading_list_entry(list_id, series="Open Series", issue_number="2",
                                  matched_file_path=self.second)
        add_reading_list_to_read(list_id, user_id=users.reader_id)
        return list_id

    def test_the_first_unread_entry_is_next(self, client, lib, users, reading_list):
        assert _titles(_stack(client, users.reader)) == ["Open Series #1"]

    def test_reading_an_issue_advances_the_stack(self, client, lib, users, reading_list):
        mark_issue_read(lib.issue, user_id=users.reader_id)
        assert _titles(_stack(client, users.reader)) == ["Open Series #2"]

    def test_the_stack_is_per_user(self, client, lib, users, reading_list):
        assert _titles(_stack(client, users.owner)) == []


class TestWantToRead:
    def test_the_feed_is_titled_want_to_read(self, client, lib, users):
        root = ET.fromstring(client.get("/opds/to-read", headers=users.reader).data)
        assert root.find(ATOM + "title").text == "Want to Read"

    def test_lists_marked_issues_and_folders(self, client, lib, users):
        add_to_read(lib.issue, item_type="file", user_id=users.reader_id)
        add_to_read(lib.open, item_type="folder", user_id=users.reader_id)
        entries = _entries(client.get("/opds/to-read", headers=users.reader))
        assert set(entries) == {"Issue 001.cbz", "Open"}
        assert urlsplit(entries["Open"]["subsection"].get("href")).path == "/opds/browse"
        assert REL_STREAM in entries["Issue 001.cbz"]
