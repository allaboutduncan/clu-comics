"""Tests for reading_lists.py blueprint -- reading list API endpoints."""
import re
import pytest
from unittest.mock import patch, MagicMock
from io import BytesIO


class TestReadingListIndex:

    def test_index_page(self, client):
        resp = client.get("/reading-lists")
        assert resp.status_code == 200

    @patch("routes.reading_lists.get_reading_list", return_value=None)
    def test_view_nonexistent_list(self, mock_get, client):
        resp = client.get("/reading-lists/999")
        # Should redirect when list not found
        assert resp.status_code == 302


class TestReadingListGridPaging:
    """/reading-lists renders one page of cards, tag-filtered and sorted on
    the server; /api/reading-lists/page and /ids serve later pages and
    "Select All"."""

    @staticmethod
    def _seed(n=65):
        from core.database import create_reading_list, update_reading_list_tags
        ids = []
        for i in range(n):
            list_id = create_reading_list(f"List {i:02d}")
            update_reading_list_tags(list_id, ["even"] if i % 2 == 0 else ["odd"])
            ids.append(list_id)
        return ids

    def test_first_page_only(self, client):
        self._seed()
        html = client.get("/reading-lists").get_data(as_text=True)
        assert html.count('class="reading-list-card') == 60
        assert 'data-total-pages="2"' in html
        assert 'data-total-lists="65"' in html

    def test_search_narrows_by_name_on_the_server(self, client):
        from core.database import create_reading_list
        self._seed(5)
        create_reading_list("Batman: Year One")
        create_reading_list("The Dark Knight Returns")
        html = client.get("/reading-lists?q=batman").get_data(as_text=True)
        assert html.count('class="reading-list-card') == 1
        assert "Batman: Year One" in html
        # The box keeps the search, worded like every other list's.
        assert 'id="rlSearch" aria-label="Search reading lists"' in html
        assert 'placeholder="Search reading lists…" value="batman"' in html
        assert 'id="rlCount" aria-live="polite">Showing 1 of 7 reading lists</span>' in html
        data = client.get("/api/reading-lists/page?q=dark").get_json()
        assert data["total"] == 1 and "The Dark Knight Returns" in data["html"]
        ids = client.get("/api/reading-lists/ids?q=dark&tag=odd").get_json()["ids"]
        assert ids == []  # the search and the tag combine

    def test_search_matches_percent_and_underscore_literally(self, client):
        from core.database import create_reading_list
        create_reading_list("100% Marvel")
        create_reading_list("X_Men Events")
        create_reading_list("Plain List")
        assert client.get("/api/reading-lists/page?q=%25").get_json()["total"] == 1
        assert client.get("/api/reading-lists/page?q=_").get_json()["total"] == 1

    def test_search_with_no_match_offers_clear_search(self, client):
        self._seed(3)
        html = client.get("/api/reading-lists/page?q=zzzqx").get_json()["html"]
        assert "No reading lists match “zzzqx”" in html
        assert 'id="rlClearFilters">Clear search</button>' in html
        html = client.get("/api/reading-lists/page?q=zzzqx&tag=odd").get_json()["html"]
        assert "No reading lists match these filters" in html
        assert 'id="rlClearFilters">Clear filters</button>' in html

    def test_tag_and_sort_from_the_query_string(self, client):
        self._seed()
        html = client.get("/reading-lists?tag=odd&sort=name-asc").get_data(as_text=True)
        assert html.count('class="reading-list-card') == 32
        tags = html.split('id="rlTags"', 1)[1].split("</div>", 1)[0]
        assert 'data-clu-filter="multi"' in tags
        assert re.search(r'class="btn btn-sm btn-outline-secondary active"\s+data-value="odd" aria-pressed="true"', tags)
        assert 'data-value="" aria-pressed="false"' in tags
        sort = html.split('id="rlSort"', 1)[1].split("</div>", 1)[0]
        assert re.search(r'class="btn btn-sm btn-outline-secondary active"\s+data-value="name-asc" aria-pressed="true"', sort)
        assert html.index("List 01") < html.index("List 03")

    def test_unknown_tag_and_bad_params_fall_back(self, client):
        self._seed(3)
        resp = client.get("/reading-lists?tag=gone&per_page=13&page=x")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert html.count('class="reading-list-card') == 3
        # 13 is not a size: it snaps to the nearest one (helpers.paging).
        assert 'data-per-page="24"' in html

    def test_page_size_falls_back_to_the_remembered_one(self, client):
        self._seed()
        client.set_cookie("clu_per_page_reading_lists", "24")
        html = client.get("/reading-lists").get_data(as_text=True)
        assert html.count('class="reading-list-card') == 24
        assert 'data-per-page-cookie="clu_per_page_reading_lists"' in html
        assert client.get("/api/reading-lists/page").get_json()["per_page"] == 24
        # A junk ?per_page falls through to the cookie (#681); a size outside
        # the set snaps to the nearest one, here 24 as well.
        for bad in ("abc", "7"):
            html = client.get("/reading-lists?per_page=" + bad).get_data(as_text=True)
            assert 'data-per-page="24"' in html
        html = client.get("/reading-lists?per_page=120").get_data(as_text=True)
        assert 'data-per-page="120"' in html
        client.set_cookie("clu_per_page_reading_lists", "abc")
        html = client.get("/reading-lists").get_data(as_text=True)
        assert 'data-per-page="60"' in html

    def test_page_sizes_and_default(self, client):
        self._seed(3)
        html = client.get("/reading-lists").get_data(as_text=True)
        assert 'data-per-page="60"' in html and 'data-default-per-page="60"' in html
        select = html.split('id="rlPerPage"', 1)[1].split("</select>", 1)[0]
        assert re.findall(r'<option value="(\d+)"', select) == ["24", "60", "120", "240"]

    def test_a_size_from_the_old_set_snaps_to_the_nearest(self, client):
        """The select used to offer 20/40/80/160/300: a remembered size must
        not reset to the default. Nearest, ties to the smaller."""
        self._seed(3)
        for old, new in (("40", "24"), ("300", "240"), ("20", "24"), ("80", "60"), ("160", "120")):
            client.set_cookie("clu_per_page_reading_lists", old)
            html = client.get("/reading-lists").get_data(as_text=True)
            assert f'data-per-page="{new}"' in html, old

    def test_page_endpoint(self, client):
        self._seed()
        data = client.get("/api/reading-lists/page?page=2").get_json()
        assert data["success"] is True
        assert (data["page"], data["total"], data["total_pages"]) == (2, 65, 2)
        assert data["html"].count('class="reading-list-card') == 5

    def test_page_endpoint_sends_the_unnarrowed_total(self, client):
        # The count's "of N" reads this, so a list created or deleted since
        # the page rendered is reflected on the next search or tag change.
        self._seed()
        data = client.get("/api/reading-lists/page?q=zzzqx").get_json()
        assert (data["total"], data["all_total"]) == (0, 65)

    def test_page_endpoint_no_match(self, client):
        self._seed(2)
        data = client.get("/api/reading-lists/page?tag=even&tag=odd").get_json()
        assert data["total"] == 0
        assert "reading-list-no-match" in data["html"]
        assert "No reading lists match these filters" in data["html"]
        assert 'id="rlClearFilters"' in data["html"]

    def test_toolbar_count_uses_the_shared_wording(self, client):
        self._seed()
        html = client.get("/reading-lists").get_data(as_text=True)
        assert "Showing 1\u201360 of 65 reading lists" in html
        assert "No reading lists match (" not in html

    def test_non_string_tags_do_not_take_the_page_down(self, client, db_connection):
        """A tag stored as a number made the tag-bar sort raise for everyone,
        and a non-array tags value offered buttons that filtered to nothing."""
        from core.database import create_reading_list
        good = create_reading_list("Good")
        odd = create_reading_list("Odd")
        db_connection.execute("UPDATE reading_lists SET tags = ? WHERE id = ?",
                              ('["dc", 2024, null]', good))
        db_connection.execute("UPDATE reading_lists SET tags = ? WHERE id = ?",
                              ('{"marvel": 1}', odd))
        db_connection.commit()
        resp = client.get("/reading-lists")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        tags = html.split('id="rlTags"', 1)[1].split("</div>", 1)[0]
        assert 'data-value="dc"' in tags
        assert 'data-value="2024"' not in tags and 'data-value="marvel"' not in tags

    def test_covers_follow_the_script_root(self, client, db_connection):
        """A hardcoded /api/thumbnail 404s behind a subpath proxy."""
        from core.database import create_reading_list, update_reading_list_thumbnail
        list_id = create_reading_list("Covered")
        update_reading_list_thumbnail(list_id, "/data/x.cbz")
        html = client.get(
            "/reading-lists", environ_overrides={"SCRIPT_NAME": "/clu"}
        ).get_data(as_text=True)
        assert 'url("/clu/api/thumbnail?path=' in html

    def test_a_cover_path_with_an_apostrophe_keeps_its_css_string(self, client):
        """url_for leaves ' unencoded; inside a single-quoted CSS url('')
        it would end the string and drop the cover."""
        import re
        from core.database import create_reading_list, update_reading_list_thumbnail
        list_id = create_reading_list("Quinn")
        update_reading_list_thumbnail(list_id, "/data/Harley Quinn's (2020)/a.cbz")
        html = client.get("/reading-lists").get_data(as_text=True)
        styles = re.findall(r"style='background-image: url\(\"([^\"]*)\"\);'", html)
        assert any("Harley+Quinn&#39;s" in s for s in styles)

    def test_ids_endpoint_spans_pages(self, client):
        ids = self._seed()
        data = client.get("/api/reading-lists/ids?tag=even").get_json()
        assert data["success"] is True
        assert data["ids"] == sorted(ids[0::2])


class TestUploadList:

    def test_upload_no_file(self, client):
        resp = client.post("/api/reading-lists/upload")
        data = resp.get_json()
        assert data["success"] is False
        assert "No file part" in data["message"]

    def test_upload_empty_filename(self, client):
        data = {"file": (BytesIO(b""), "")}
        resp = client.post("/api/reading-lists/upload",
                           content_type="multipart/form-data", data=data)
        json_data = resp.get_json()
        assert json_data["success"] is False

    @patch("routes.reading_lists.threading.Thread")
    @patch("routes.reading_lists.uuid.uuid4", return_value="test-uuid-1234")
    def test_upload_valid_cbl(self, mock_uuid, mock_thread, client):
        cbl_content = b"""<?xml version="1.0"?>
        <ReadingList><Name>Test</Name><Books></Books></ReadingList>"""
        data = {"file": (BytesIO(cbl_content), "test.cbl")}
        resp = client.post("/api/reading-lists/upload",
                           content_type="multipart/form-data", data=data)
        json_data = resp.get_json()
        assert json_data["success"] is True
        assert json_data["background"] is True
        assert json_data["task_id"] == "test-uuid-1234"


CBL = b"<ReadingList><Name>Test</Name><Books></Books></ReadingList>"


@pytest.fixture
def web(monkeypatch):
    """A fake internet below requests: its own redirect handling still runs.

    ``pages`` maps url -> (status, headers, body) or an exception to raise,
    ``dns`` maps host -> address, ``sent`` lists every url that went out.
    """
    import io
    import types
    import requests
    from core import url_guard

    state = types.SimpleNamespace(
        pages={}, sent=[], allow_private=False,
        dns={"example.com": "93.184.216.34", "github.com": "140.82.112.3",
             "raw.githubusercontent.com": "185.199.108.133"})

    def send(self, request, **kwargs):
        state.sent.append(request.url)
        page = state.pages[request.url]
        if isinstance(page, Exception):
            raise page
        resp = requests.Response()
        resp.status_code, headers, body = page
        resp.headers.update(headers)
        resp.raw = io.BytesIO(body)
        resp.url = request.url
        resp.request = request
        return resp

    def resolve(host, port):
        if host not in state.dns:
            raise OSError(f"no such host {host}")
        return [state.dns[host]]

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(url_guard, "_resolve", resolve)
    monkeypatch.setattr(url_guard, "private_hosts_allowed", lambda: state.allow_private)
    return state


class TestImportList:

    @pytest.fixture(autouse=True)
    def thread(self, client):  # client first: database setup starts a thread too
        with patch("routes.reading_lists.threading.Thread") as t:
            yield t

    def _import(self, client, url):
        return client.post("/api/reading-lists/import", json={"url": url}).get_json()

    def test_import_no_url(self, client):
        resp = client.post("/api/reading-lists/import", json={})
        data = resp.get_json()
        assert data["success"] is False

    @patch("routes.reading_lists.uuid.uuid4", return_value="test-uuid-5678")
    def test_import_from_url(self, mock_uuid, client, web, thread):
        url = "https://example.com/list.cbl"
        web.pages[url] = (200, {}, CBL)
        data = self._import(client, url)
        assert data["success"] is True
        assert data["task_id"] == "test-uuid-5678"
        assert thread.call_args.kwargs["args"][1:4] == (CBL.decode(), "list.cbl", url)

    def test_github_blob_url_is_fetched_raw(self, client, web):
        raw = "https://raw.githubusercontent.com/o/r/main/list.cbl"
        web.pages[raw] = (200, {}, CBL)
        assert self._import(client, "https://github.com/o/r/blob/main/list.cbl")["success"] is True
        assert web.sent == [raw]

    def test_public_redirect_is_followed(self, client, web):
        web.pages["https://example.com/a"] = (
            302, {"Location": "https://raw.githubusercontent.com/o/r/main/list.cbl"}, b"")
        web.pages["https://raw.githubusercontent.com/o/r/main/list.cbl"] = (200, {}, CBL)
        assert self._import(client, "https://example.com/a")["success"] is True
        assert len(web.sent) == 2

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:5577/list.cbl",
        "http://[::1]/list.cbl",
        "http://192.168.1.10/list.cbl",
        "http://169.254.169.254/latest/meta-data/",
        "http://user:pw@127.0.0.1/list.cbl",
        "http://internal.example/list.cbl",
        "file:///etc/passwd",
    ])
    def test_non_public_url_is_refused_unsent(self, client, web, thread, url):
        web.dns["internal.example"] = "10.0.0.5"
        web.pages[url] = (200, {}, CBL)
        data = self._import(client, url)
        assert data["success"] is False
        assert web.sent == []
        thread.assert_not_called()

    def test_redirect_to_a_private_address_is_refused(self, client, web, thread):
        web.pages["https://example.com/a"] = (302, {"Location": "http://127.0.0.1/x"}, b"")
        web.pages["http://127.0.0.1/x"] = (200, {}, CBL)
        data = self._import(client, "https://example.com/a")
        assert data["success"] is False
        assert web.sent == ["https://example.com/a"]
        thread.assert_not_called()

    def test_refusal_names_the_setting_that_allows_it(self, client, web):
        data = self._import(client, "http://192.168.1.10/list.cbl")
        assert "allow private network addresses" in data["message"]

    def test_owner_opt_out_allows_a_lan_host(self, client, web):
        web.allow_private = True
        web.pages["http://192.168.1.10/list.cbl"] = (200, {}, CBL)
        assert self._import(client, "http://192.168.1.10/list.cbl")["success"] is True

    def test_failures_do_not_say_what_went_wrong(self, client, web):
        """Status, refusal and timeout read alike, so the route is no probe."""
        import requests
        url = "https://example.com/list.cbl"
        messages = set()
        for page in ((404, {}, b""), (500, {}, b""),
                     requests.ConnectionError("refused-detail"),
                     requests.Timeout("timeout-detail")):
            web.pages[url] = page
            data = self._import(client, url)
            assert data["success"] is False
            messages.add(data["message"])
        assert len(messages) == 1


class TestMapEntry:

    @patch("routes.reading_lists.update_reading_list_entry_match", return_value=True)
    def test_map_entry_success(self, mock_update, client):
        resp = client.post("/api/reading-lists/1/map",
                           json={"entry_id": 42, "file_path": "/data/comic.cbz"})
        data = resp.get_json()
        assert data["success"] is True

    @patch("routes.reading_lists.update_reading_list_entry_match", return_value=True)
    @patch("routes.reading_lists.clear_thumbnail_if_matches_entry")
    def test_clear_mapping(self, mock_clear, mock_update, client):
        resp = client.post("/api/reading-lists/1/map",
                           json={"entry_id": 42, "file_path": None})
        data = resp.get_json()
        assert data["success"] is True
        mock_clear.assert_called_once_with(1, 42)

    def test_map_entry_missing_entry_id(self, client):
        resp = client.post("/api/reading-lists/1/map", json={})
        data = resp.get_json()
        assert data["success"] is False


class TestDeleteList:

    @patch("routes.reading_lists.delete_reading_list", return_value=True)
    def test_delete_success(self, mock_del, client):
        resp = client.delete("/api/reading-lists/1")
        assert resp.get_json()["success"] is True

    @patch("routes.reading_lists.delete_reading_list", return_value=False)
    def test_delete_failure(self, mock_del, client):
        resp = client.delete("/api/reading-lists/1")
        assert resp.get_json()["success"] is False


class TestBulkDeleteLists:

    @patch("routes.reading_lists.delete_reading_list", return_value=True)
    def test_bulk_delete_by_ids(self, mock_del, client):
        resp = client.post("/api/reading-lists/bulk-delete",
                           json={"ids": [1, 2, 3]})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert sorted(data["deleted"]) == [1, 2, 3]
        assert data["failed"] == []
        assert mock_del.call_count == 3

    @patch("routes.reading_lists.delete_reading_list", return_value=True)
    @patch("routes.reading_lists.get_reading_lists",
           return_value=[{"id": 10}, {"id": 11}])
    def test_bulk_delete_all(self, mock_get, mock_del, client):
        resp = client.post("/api/reading-lists/bulk-delete",
                           json={"all": True})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert sorted(data["deleted"]) == [10, 11]
        assert mock_del.call_count == 2

    def test_bulk_delete_empty_ids(self, client):
        resp = client.post("/api/reading-lists/bulk-delete",
                           json={"ids": []})
        assert resp.status_code == 400
        data = resp.get_json()
        assert data["success"] is False

    def test_bulk_delete_no_body(self, client):
        resp = client.post("/api/reading-lists/bulk-delete", json={})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False

    @patch("routes.reading_lists.delete_reading_list", return_value=False)
    def test_bulk_delete_invalid_id_returns_failed(self, mock_del, client):
        resp = client.post("/api/reading-lists/bulk-delete",
                           json={"ids": [99999]})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is False
        assert data["failed"] == [99999]
        assert data["deleted"] == []

    @patch("routes.reading_lists.delete_reading_list", return_value=True)
    @patch("routes.reading_lists.get_reading_lists", return_value=[])
    def test_bulk_delete_all_when_none_exist(self, mock_get, mock_del, client):
        resp = client.post("/api/reading-lists/bulk-delete",
                           json={"all": True})
        assert resp.status_code == 400
        assert resp.get_json()["success"] is False


class TestImportStatus:

    def test_unknown_task(self, client):
        resp = client.get("/api/reading-lists/import-status/nonexistent")
        data = resp.get_json()
        assert data["success"] is False

    def test_known_task(self, client):
        # Inject a task into the in-memory store
        from routes.reading_lists import import_tasks
        import_tasks["test-task"] = {
            "status": "complete",
            "message": "Done",
            "processed": 10,
            "total": 10,
            "list_id": 1,
            "list_name": "Test",
        }
        resp = client.get("/api/reading-lists/import-status/test-task")
        data = resp.get_json()
        assert data["success"] is True
        assert data["status"] == "complete"
        assert data["processed"] == 10
        # Clean up
        del import_tasks["test-task"]

    def test_store_prunes_finished_tasks(self):
        from core.task_registry import TaskRegistry
        from routes.reading_lists import import_tasks

        assert isinstance(import_tasks, TaskRegistry)

    def test_polling_a_finished_task_keeps_it(self, client, monkeypatch):
        from routes.reading_lists import import_tasks

        now = [1000.0]
        monkeypatch.setattr(import_tasks, "_clock", lambda: now[0])
        monkeypatch.setattr(import_tasks, "_retention", 60)
        import_tasks["polled"] = {"status": "complete", "message": "Done"}
        try:
            import_tasks.prune()                   # retention starts at 1000
            now[0] = 1050
            assert client.get(
                "/api/reading-lists/import-status/polled").get_json()["success"]
            now[0] = 1100                          # 100s since finished, 50s since poll
            import_tasks.prune()
            assert "polled" in import_tasks
            now[0] = 1110
            import_tasks.prune()
            data = client.get("/api/reading-lists/import-status/polled").get_json()
            assert data["success"] is False
        finally:
            import_tasks.pop("polled", None)


class TestSearchFile:

    @patch("routes.reading_lists.search_file_index", return_value=[
        {"name": "Batman 001.cbz", "path": "/data/Batman 001.cbz"},
    ])
    def test_search(self, mock_search, client):
        resp = client.get("/api/reading-lists/search-file?q=batman")
        data = resp.get_json()
        assert len(data) == 1

    @patch("routes.reading_lists.search_file_index_all_words", return_value=[
        {"name": "Armageddon X-Men CGD 2026 - 001.cbz", "path": "/data/a.cbz",
         "type": "file", "parent": "/data"}
    ])
    @patch("routes.reading_lists.search_file_index", return_value=[])
    def test_search_falls_back_to_all_words(self, mock_exact, mock_words, client):
        resp = client.get("/api/reading-lists/search-file?q=Armageddon X-Men CGD 2026 001")
        assert [r["path"] for r in resp.get_json()] == ["/data/a.cbz"]
        # Split on punctuation, so "X-Men" also finds "X Men"
        mock_words.assert_called_once_with("Armageddon X Men CGD 2026 001", limit=50)

    @patch("routes.reading_lists.search_file_index_all_words", return_value=[
        {"name": "Morbius: The Living Vampire #001 (2013).cbz", "path": "/data/b.cbz",
         "type": "file", "parent": "/data"},
        {"name": "Batman 001.cbz", "path": "/data/a.cbz", "type": "file", "parent": "/data"},
    ])
    @patch("routes.reading_lists.search_file_index", return_value=[
        {"name": "Batman 001.cbz", "path": "/data/a.cbz", "type": "file", "parent": "/data"}
    ])
    def test_search_merges_both_searches(self, mock_exact, mock_words, client):
        """An exact hit used to skip the word search, which is the one that
        reaches a file keeping a ':' its search term spells ' -'."""
        resp = client.get("/api/reading-lists/search-file?q=Batman 001")
        assert [r["path"] for r in resp.get_json()] == ["/data/a.cbz", "/data/b.cbz"]

    @patch("routes.reading_lists.search_file_index_all_words", return_value=[
        {"name": "Morbius: The Living Vampire #001 (1992).cbz", "type": "file",
         "path": "/data/Marvel/Morbius - The Living Vampire (1992)/Morbius: The Living Vampire #001 (1992).cbz"},
        {"name": "Morbius: The Living Vampire #010 (2013).cbz", "type": "file",
         "path": "/data/Marvel/Morbius - The Living Vampire (2013)/Morbius: The Living Vampire #010 (2013).cbz"},
        {"name": "Morbius: The Living Vampire #001 (2013).cbz", "type": "file",
         "path": "/data/Marvel/Morbius - The Living Vampire (2013)/Morbius: The Living Vampire #001 (2013).cbz"},
    ])
    @patch("routes.reading_lists.search_file_index", return_value=[])
    def test_entry_hints_rank_the_right_volume_first(self, mock_exact, mock_words, client):
        resp = client.get("/api/reading-lists/search-file", query_string={
            "q": "Morbius - The Living Vampire #001",
            "series": "Morbius: The Living Vampire", "number": "1",
            "volume": "2013", "year": "2013",
        })
        got = [(r["name"], r["fit"]) for r in resp.get_json()]
        assert got == [
            ("Morbius: The Living Vampire #001 (2013).cbz", "match"),
            ("Morbius: The Living Vampire #001 (1992).cbz", "year_mismatch"),
            ("Morbius: The Living Vampire #010 (2013).cbz", None),
        ]

    @patch("routes.reading_lists.search_file_index_all_words", return_value=[
        {"name": "X 012 (2019).cbz", "type": "file", "path": "/data/X (2019)/X 012 (2019).cbz"},
        {"name": "X 012 (2021).cbz", "type": "file", "path": "/data/X (2019)/X 012 (2021).cbz"},
    ])
    @patch("routes.reading_lists.search_file_index", return_value=[])
    def test_issue_year_is_the_issue_year(self, mock_exact, mock_words, client):
        """A Metron/ComicVine import stores the VOLUME start year in `year`
        and the issue's own in `issue_year`. Issue #12 of a 2019 volume
        published in 2021 must not be "Different year"."""
        resp = client.get("/api/reading-lists/search-file", query_string={
            "q": "X 012", "series": "X", "number": "12",
            "year": "2019", "issue_year": "2021",
        })
        got = {r["name"]: r["fit"] for r in resp.get_json()}
        assert got["X 012 (2021).cbz"] == "match"
        # A file named for the volume's year is not penalised either
        assert got["X 012 (2019).cbz"] == "match"

    def test_search_empty_query(self, client):
        resp = client.get("/api/reading-lists/search-file?q=")
        data = resp.get_json()
        assert data == []


class TestSearchTerm:
    """The Map Issue modal's starting query comes from the matcher's own
    code (#588)."""

    def test_builds_term_from_rename_pattern(self, app, client):
        app.config["CUSTOM_RENAME_PATTERN"] = (
            "{series_name} - {issue_number} ({issue_month_M}, {issue_year})"
        )
        with patch("cbz_ops.rename.load_char_map", return_value={}):
            resp = client.get("/api/reading-lists/search-term",
                              query_string={"series": "Armageddon / X-Men CGD 2026",
                                            "number": "1"})
        assert resp.status_code == 200
        assert resp.get_json() == {"term": "Armageddon X-Men CGD 2026 - 001"}

    def test_follows_char_map(self, app, client):
        app.config["CUSTOM_RENAME_PATTERN"] = "{series_name} {issue_number}"
        with patch("cbz_ops.rename.load_char_map", return_value={":": " -"}):
            resp = client.get("/api/reading-lists/search-term",
                              query_string={"series": "Batman: Year One", "number": "2"})
        assert resp.get_json() == {"term": "Batman - Year One 002"}

    def test_default_pattern_when_unset(self, app, client):
        app.config["CUSTOM_RENAME_PATTERN"] = ""
        resp = client.get("/api/reading-lists/search-term",
                          query_string={"series": "Batman", "number": "12"})
        assert resp.get_json() == {"term": "Batman 012"}


class TestSetThumbnail:

    @patch("routes.reading_lists.update_reading_list_thumbnail", return_value=True)
    def test_set_thumbnail(self, mock_update, client):
        resp = client.post("/api/reading-lists/1/thumbnail",
                           json={"file_path": "/data/Batman.cbz"})
        assert resp.get_json()["success"] is True

    def test_missing_file_path(self, client):
        resp = client.post("/api/reading-lists/1/thumbnail", json={})
        assert resp.get_json()["success"] is False


class TestUpdateName:

    @patch("routes.reading_lists.update_reading_list_name", return_value=True)
    def test_update_name(self, mock_update, client):
        resp = client.post("/api/reading-lists/1/name",
                           json={"name": "New Name"})
        assert resp.get_json()["success"] is True

    def test_empty_name(self, client):
        resp = client.post("/api/reading-lists/1/name", json={"name": ""})
        assert resp.get_json()["success"] is False


class TestUpdateTags:

    @patch("routes.reading_lists.update_reading_list_tags", return_value=True)
    def test_update_tags(self, mock_update, client):
        resp = client.post("/api/reading-lists/1/tags",
                           json={"tags": ["dc", "batman"]})
        assert resp.get_json()["success"] is True
        mock_update.assert_called_once_with(1, ["dc", "batman"])

    def test_invalid_tags_type(self, client):
        resp = client.post("/api/reading-lists/1/tags",
                           json={"tags": "not-a-list"})
        assert resp.get_json()["success"] is False


class TestGetTags:

    @patch("routes.reading_lists.get_all_reading_list_tags", return_value=["dc", "marvel"])
    def test_get_tags(self, mock_get, client):
        resp = client.get("/api/reading-lists/tags")
        data = resp.get_json()
        assert data["tags"] == ["dc", "marvel"]


class TestCreateList:

    @patch("routes.reading_lists.create_reading_list", return_value=42)
    def test_create_success(self, mock_create, client):
        resp = client.post("/api/reading-lists/create", json={"name": "My List"})
        data = resp.get_json()
        assert data["success"] is True
        assert data["list_id"] == 42
        mock_create.assert_called_once_with("My List")

    def test_create_empty_name(self, client):
        resp = client.post("/api/reading-lists/create", json={"name": ""})
        data = resp.get_json()
        assert data["success"] is False

    def test_create_no_body(self, client):
        resp = client.post("/api/reading-lists/create",
                           content_type="application/json", data="{}")
        data = resp.get_json()
        assert data["success"] is False

    @patch("routes.reading_lists.create_reading_list", return_value=None)
    def test_create_failure(self, mock_create, client):
        resp = client.post("/api/reading-lists/create", json={"name": "Fail"})
        data = resp.get_json()
        assert data["success"] is False


class TestAddEntry:

    @patch("routes.reading_lists.add_reading_list_entry", return_value=99)
    @patch("routes.reading_lists.get_file_metadata_for_reading_list", return_value={
        "ci_series": "Batman", "ci_number": "1", "ci_volume": "2016", "ci_year": "2016"
    })
    def test_add_entry_with_metadata(self, mock_meta, mock_add, client):
        resp = client.post("/api/reading-lists/1/add-entry",
                           json={"file_path": "/data/Batman 001.cbz"})
        data = resp.get_json()
        assert data["success"] is True
        assert data["entry_id"] == 99

    @patch("routes.reading_lists.add_reading_list_entry", return_value=100)
    @patch("routes.reading_lists.get_file_metadata_for_reading_list", return_value=None)
    def test_add_entry_no_metadata_fallback(self, mock_meta, mock_add, client):
        resp = client.post("/api/reading-lists/1/add-entry",
                           json={"file_path": "/data/Batman 001.cbz"})
        data = resp.get_json()
        assert data["success"] is True
        # Verify fallback uses filename as series
        call_args = mock_add.call_args[0][1]
        assert call_args["series"] == "Batman 001"

    def test_add_entry_missing_path(self, client):
        resp = client.post("/api/reading-lists/1/add-entry", json={})
        data = resp.get_json()
        assert data["success"] is False

    @patch("routes.reading_lists.add_reading_list_entry", return_value=None)
    @patch("routes.reading_lists.get_file_metadata_for_reading_list", return_value=None)
    def test_add_entry_db_failure(self, mock_meta, mock_add, client):
        resp = client.post("/api/reading-lists/1/add-entry",
                           json={"file_path": "/data/comic.cbz"})
        data = resp.get_json()
        assert data["success"] is False


class TestRemoveEntry:

    @patch("routes.reading_lists.delete_reading_list_entry", return_value=True)
    def test_remove_success(self, mock_del, client):
        resp = client.delete("/api/reading-lists/1/entry/42")
        data = resp.get_json()
        assert data["success"] is True

    @patch("routes.reading_lists.delete_reading_list_entry", return_value=False)
    def test_remove_failure(self, mock_del, client):
        resp = client.delete("/api/reading-lists/1/entry/999")
        data = resp.get_json()
        assert data["success"] is False


class TestReorderEntries:

    @patch("routes.reading_lists.reorder_reading_list_entries", return_value=True)
    def test_reorder_success(self, mock_reorder, client):
        resp = client.post("/api/reading-lists/1/reorder",
                           json={"entry_ids": [3, 1, 2]})
        data = resp.get_json()
        assert data["success"] is True
        mock_reorder.assert_called_once_with(1, [3, 1, 2])

    def test_reorder_empty_ids(self, client):
        resp = client.post("/api/reading-lists/1/reorder",
                           json={"entry_ids": []})
        data = resp.get_json()
        assert data["success"] is False

    @patch("routes.reading_lists.reorder_reading_list_entries", return_value=False)
    def test_reorder_failure(self, mock_reorder, client):
        resp = client.post("/api/reading-lists/1/reorder",
                           json={"entry_ids": [1, 2]})
        data = resp.get_json()
        assert data["success"] is False


class TestExportCBL:

    @patch("routes.reading_lists.get_reading_list", return_value={
        "name": "Test List",
        "entries": [
            {"series": "Batman", "issue_number": "1", "volume": "2016", "year": "2016"},
            {"series": "Superman", "issue_number": "5", "volume": None, "year": "2018"},
        ]
    })
    def test_export_success(self, mock_get, client):
        resp = client.get("/api/reading-lists/1/export")
        assert resp.status_code == 200
        assert "application/xml" in resp.content_type
        assert b"Test List" in resp.data
        assert b'Series="Batman"' in resp.data
        assert b'Number="1"' in resp.data
        assert b'Series="Superman"' in resp.data
        assert ".cbl" in resp.headers["Content-Disposition"]

    @patch("routes.reading_lists.get_reading_list", return_value=None)
    def test_export_not_found(self, mock_get, client):
        resp = client.get("/api/reading-lists/999/export")
        assert resp.status_code == 404


class TestSummary:

    @patch("routes.reading_lists.get_user_reading_lists_summary", return_value=[
        {"id": 1, "name": "Batman"},
        {"id": 2, "name": "X-Men"},
    ])
    def test_summary(self, mock_get, client):
        resp = client.get("/api/reading-lists/summary")
        data = resp.get_json()
        assert len(data) == 2
        assert data[0]["name"] == "Batman"


class TestReaderViewOnlyGating:
    """Readers browse shared lists but see no management controls.

    Backs the "let readers view any reading list" change: the grid is global
    (get_reading_lists_page), while create/import/edit/delete/map/reorder controls
    are Clerk/Owner-only in the templates. Mutations stay clerk-gated at the route
    layer (covered in test_rbac.py); this asserts the rendered UI.
    """

    @pytest.fixture(autouse=True)
    def _users(self, db_connection, monkeypatch):
        from core.database import create_user
        monkeypatch.delenv("CLU_USERNAME", raising=False)
        monkeypatch.delenv("CLU_PASSWORD", raising=False)
        create_user("owner", password="ownerpass", role="owner")
        create_user("clerk", password="clerkpass", role="clerk")
        create_user("reader", password="readerpass", role="reader")
        yield

    @staticmethod
    def _login(client, username, password):
        return client.post("/login", data={"username": username, "password": password})

    def test_reader_sees_shared_list_without_controls(self, client):
        from core.database import create_reading_list, get_user_by_username
        clerk_id = get_user_by_username("clerk")["id"]
        create_reading_list("Clerk Shared List", user_id=clerk_id)

        self._login(client, "reader", "readerpass")
        html = client.get("/reading-lists").get_data(as_text=True)

        # Global grid: the reader sees the clerk-imported list...
        assert "Clerk Shared List" in html
        # ...but none of the management controls.
        assert "Create List" not in html
        assert "Delete All" not in html
        assert 'id="readingListBulkActionBar"' not in html
        assert 'id="createListModal"' not in html

    def test_clerk_sees_controls(self, client):
        from core.database import create_reading_list, get_user_by_username
        clerk_id = get_user_by_username("clerk")["id"]
        create_reading_list("Clerk Shared List", user_id=clerk_id)

        self._login(client, "clerk", "clerkpass")
        html = client.get("/reading-lists").get_data(as_text=True)

        assert "Clerk Shared List" in html
        assert "Create List" in html
        assert "Delete All" in html
        assert 'id="readingListBulkActionBar"' in html

    def test_reader_detail_view_is_view_only(self, client):
        from core.database import (
            add_reading_list_entry,
            create_reading_list,
            get_user_by_username,
        )
        clerk_id = get_user_by_username("clerk")["id"]
        list_id = create_reading_list("Shared Arc", user_id=clerk_id)
        add_reading_list_entry(list_id, {"series": "Batman", "issue_number": "1"})

        self._login(client, "reader", "readerpass")
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        assert "Shared Arc" in html
        # Reader can still open/read: the comic reader modal is present.
        assert 'id="comicReaderModal"' in html
        # But no management actions/modals.
        assert "Add Issue" not in html
        assert "Export CBL" not in html
        assert 'id="addIssueModal"' not in html
        assert 'id="mapFileModal"' not in html

    def test_detail_view_uses_the_shared_reader(self, client):
        """This page used to ship its own forked copy of the comic reader, so
        every reader fix had to be made twice and the two drifted apart. It now
        loads static/js/reader.js and only publishes the host bridge.
        """
        from core.database import (
            add_reading_list_entry,
            create_reading_list,
            get_user_by_username,
        )
        clerk_id = get_user_by_username("clerk")["id"]
        list_id = create_reading_list("Shared Arc", user_id=clerk_id)
        # A matched file is what renders the clickable cover.
        add_reading_list_entry(list_id, {
            "series": "Batman",
            "issue_number": "1",
            "matched_file_path": "/data/Batman/Batman 001.cbz",
        })

        self._login(client, "clerk", "clerkpass")
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        # reader.js must be loaded, and before reading_list.js -- the bridge
        # calls window.openComicReader, and load order decides who wins.
        assert "js/reader.js" in html
        assert html.index("js/reader.js") < html.index("js/reading_list.js")

        # Covers delegate through the reorder-mode guard, not straight to the
        # reader.
        assert "openReadingListComic(" in html

        # Controls reader.js expects, plus the toast container its error path
        # needs (the fork used alert(), which CLAUDE.md forbids).
        assert 'id="pageSelector"' in html
        assert 'id="zoomInBtn"' in html
        assert 'id="resumeReadingOverlay"' in html
        assert 'class="toast-container' in html

    def test_clerk_detail_view_has_controls(self, client):
        from core.database import (
            add_reading_list_entry,
            create_reading_list,
            get_user_by_username,
        )
        clerk_id = get_user_by_username("clerk")["id"]
        list_id = create_reading_list("Shared Arc", user_id=clerk_id)
        add_reading_list_entry(list_id, {"series": "Batman", "issue_number": "1"})

        self._login(client, "clerk", "clerkpass")
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        assert "Add Issue" in html
        assert "Export CBL" in html
        assert 'id="addIssueModal"' in html


class TestTrackWanted:
    """POST /api/reading-lists/<id>/track-wanted.

    Opting a list in is what puts its unmatched entries on the Wanted page and
    in front of the nightly source sweep, so the default is OFF and the flag
    must round-trip exactly.
    """

    def _list_with_gap(self):
        from core.database import add_reading_list_entry, create_reading_list

        list_id = create_reading_list("Crisis")
        add_reading_list_entry(list_id, {"series": "Swamp Thing",
                                         "issue_number": "21"})
        return list_id

    def _tracking(self, list_id):
        from core.database import get_reading_list

        return get_reading_list(list_id)["track_wanted"]

    def test_unknown_list_is_404(self, client):
        resp = client.post("/api/reading-lists/99999/track-wanted",
                           json={"enabled": True})
        assert resp.status_code == 404
        assert resp.get_json()["success"] is False

    def test_defaults_to_off(self, client):
        assert not self._tracking(self._list_with_gap())

    def test_enabling_persists(self, client):
        list_id = self._list_with_gap()
        resp = client.post(f"/api/reading-lists/{list_id}/track-wanted",
                           json={"enabled": True})
        data = resp.get_json()

        assert resp.status_code == 200
        assert data["success"] is True
        assert data["enabled"] is True
        assert self._tracking(list_id) == 1

    def test_disabling_persists(self, client):
        list_id = self._list_with_gap()
        client.post(f"/api/reading-lists/{list_id}/track-wanted",
                    json={"enabled": True})

        data = client.post(f"/api/reading-lists/{list_id}/track-wanted",
                           json={"enabled": False}).get_json()

        assert data["enabled"] is False
        assert self._tracking(list_id) == 0

    def test_a_missing_body_turns_it_off_rather_than_erroring(self, client):
        """Nothing may switch tracking ON by accident -- it spends bandwidth."""
        list_id = self._list_with_gap()
        client.post(f"/api/reading-lists/{list_id}/track-wanted",
                    json={"enabled": True})

        resp = client.post(f"/api/reading-lists/{list_id}/track-wanted")
        assert resp.status_code == 200
        assert self._tracking(list_id) == 0

    def test_the_toggle_renders_on_the_detail_page(self, client):
        list_id = self._list_with_gap()
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        assert 'id="trackWantedBtn"' in html


class TestExcludeAutoSync:
    """POST /api/reading-lists/<id>/auto-sync.

    Lets a user keep hand edits to a list: an excluded list is skipped by the
    scheduled sync. Default OFF so every existing list keeps syncing.
    """

    SOURCE = "https://github.com/example/lists/blob/main/Crisis.cbl"

    def _list(self, source=SOURCE):
        from core.database import create_reading_list

        return create_reading_list("Crisis", source=source)

    def _excluded(self, list_id):
        from core.database import get_reading_list

        return get_reading_list(list_id)["exclude_auto_sync"]

    def test_unknown_list_is_404(self, client):
        resp = client.post("/api/reading-lists/99999/auto-sync",
                           json={"excluded": True})
        assert resp.status_code == 404
        assert resp.get_json()["success"] is False

    def test_defaults_to_included(self, client):
        assert not self._excluded(self._list())

    def test_excluding_persists(self, client):
        list_id = self._list()
        resp = client.post(f"/api/reading-lists/{list_id}/auto-sync",
                           json={"excluded": True})
        data = resp.get_json()

        assert resp.status_code == 200
        assert data["success"] is True
        assert data["excluded"] is True
        assert self._excluded(list_id) == 1

    def test_including_again_persists(self, client):
        list_id = self._list()
        client.post(f"/api/reading-lists/{list_id}/auto-sync", json={"excluded": True})

        data = client.post(f"/api/reading-lists/{list_id}/auto-sync",
                           json={"excluded": False}).get_json()

        assert data["excluded"] is False
        assert self._excluded(list_id) == 0

    def test_the_toggle_renders_for_a_syncable_list(self, client):
        list_id = self._list()
        client.post(f"/api/reading-lists/{list_id}/auto-sync", json={"excluded": True})
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        assert 'id="excludeAutoSyncBtn"' in html
        assert 'data-excluded="1"' in html

    def test_no_toggle_for_a_list_with_no_source(self, client):
        """An uploaded list is never auto-synced, so there is nothing to exclude."""
        list_id = self._list(source=None)
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)

        assert 'id="excludeAutoSyncBtn"' not in html
        assert 'data-tracking="0"' in html

        client.post(f"/api/reading-lists/{list_id}/track-wanted",
                    json={"enabled": True})
        html = client.get(f"/reading-lists/{list_id}").get_data(as_text=True)
        assert 'data-tracking="1"' in html
