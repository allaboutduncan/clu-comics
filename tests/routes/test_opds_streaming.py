"""OPDS page streaming, the id-based file routes and Bearer auth (#839).

The feed used to link to ``/api/download`` and ``/api/thumbnail``. Those sit
behind the session login gate and a reader app has no session, so with login
required every download and cover was refused. Nothing caught it because the
test app stubs those two routes. ``TestFeedLinksAreFetchable`` follows the
links a feed hands out with the credential that fetched the feed.

Every test builds its library under ``tmp_path`` and replaces the library
table with it, so a ``/data`` folder on the machine running the suite cannot
leak in.
"""
import base64
import io
import os
import time
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import urlsplit

import pytest
from PIL import Image

from core.database import (
    add_file_index_entry,
    add_library,
    add_to_read,
    create_api_token,
    create_user,
    get_db_connection,
    get_issue_read_date,
    get_libraries,
    get_reading_position,
    get_user_by_username,
    is_issue_read,
    mark_issue_read,
    save_reading_position,
    set_user_folders,
    set_user_libraries,
)

ATOM = "{http://www.w3.org/2005/Atom}"
PSE = "{http://vaemendis.net/opds-pse/ns}"
REL_STREAM = "http://vaemendis.net/opds-pse/stream"
REL_ACQUISITION = "http://opds-spec.org/acquisition"
REL_THUMBNAIL = "http://opds-spec.org/image/thumbnail"


def _image_bytes(fmt, size, color="red"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


# Reading order is 1.png, 2.jpg, 10.webp: natural, not lexical.
PAGE_ONE = _image_bytes("PNG", (100, 150))
PAGE_TWO = _image_bytes("JPEG", (800, 1200), "blue")
PAGE_THREE = _image_bytes("WEBP", (50, 50), "green")


def _cbz(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("10.webp", PAGE_THREE)
        zf.writestr("2.jpg", PAGE_TWO)
        zf.writestr("1.png", PAGE_ONE)
        zf.writestr("ComicInfo.xml", "<ComicInfo/>")
        zf.writestr("__MACOSX/1.jpg", b"resource fork")
    return path


def _index_file(path):
    add_file_index_entry(
        name=os.path.basename(path), path=path, entry_type="file",
        size=os.path.getsize(path), parent=os.path.dirname(path),
        modified_at=os.path.getmtime(path),
    )
    return _file_id(path)


def _file_id(path):
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT id FROM file_index WHERE path = ?", (path,)).fetchone()
        return row["id"] if row else None
    finally:
        conn.close()


def _stored_page_count(path):
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT page_count FROM file_index WHERE path = ?", (path,)
        ).fetchone()["page_count"]
    finally:
        conn.close()


def _basic(username, password):
    creds = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {creds}"}


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _local(url):
    """An absolute feed URL as a path the test client can request."""
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


def _entries(resp):
    """``{title: {"links": {rel: element}}}`` for every entry of a feed."""
    assert resp.status_code == 200, resp.get_data(as_text=True)
    root = ET.fromstring(resp.data)
    out = {}
    for entry in root.findall(ATOM + "entry"):
        links = {link.get("rel"): link for link in entry.findall(ATOM + "link")}
        out[entry.find(ATOM + "title").text] = links
    return out


def _browse(client, headers, path):
    return client.get("/opds/browse", headers=headers, query_string={"path": path})


@pytest.fixture
def lib(app, db_connection, monkeypatch, tmp_path):
    """Library/
         Open/Issue 001.cbz        (granted to the reader)
         Open/Unindexed 002.cbz    (on disk, not in file_index)
         Open/Notes.pdf            (no page reader)
         Closed/Secret 001.cbz     (not granted)
    """
    monkeypatch.delenv("CLU_USERNAME", raising=False)
    monkeypatch.delenv("CLU_PASSWORD", raising=False)

    from core import thumbnail_cache
    monkeypatch.setattr(thumbnail_cache, "get_cache_dir", lambda: str(tmp_path / "cache"))

    root = tmp_path / "Library"
    open_dir = root / "Open"
    closed_dir = root / "Closed"
    open_dir.mkdir(parents=True)
    closed_dir.mkdir(parents=True)

    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM libraries")
        conn.commit()
    finally:
        conn.close()
    assert add_library("Library", str(root))

    class L:
        pass

    L.root, L.open, L.closed = str(root), str(open_dir), str(closed_dir)
    L.issue = _cbz(str(open_dir / "Issue 001.cbz"))
    L.issue_id = _index_file(L.issue)
    L.unindexed = _cbz(str(open_dir / "Unindexed 002.cbz"))
    L.pdf = str(open_dir / "Notes.pdf")
    with open(L.pdf, "wb") as fh:
        fh.write(b"%PDF-1.4")
    L.pdf_id = _index_file(L.pdf)
    L.secret = _cbz(str(closed_dir / "Secret 001.cbz"))
    L.secret_id = _index_file(L.secret)
    L.lib_id = get_libraries(enabled_only=True)[0]["id"]
    return L


@pytest.fixture
def users(lib):
    """An owner, and a reader granted only Library/Open."""
    owner_id = create_user("opds_owner", password="ownerpass", role="owner")
    create_user("opds_reader", password="readerpass", role="reader")
    reader_id = get_user_by_username("opds_reader")["id"]
    set_user_libraries(reader_id, [lib.lib_id])
    set_user_folders(reader_id, [lib.open])

    class U:
        pass

    U.owner_id, U.reader_id = owner_id, reader_id
    U.owner = _basic("opds_owner", "ownerpass")
    U.reader = _basic("opds_reader", "readerpass")
    U.reader_token = _bearer(create_api_token(reader_id))
    return U


class TestFeedLinksAreFetchable:
    """What a feed links to is served to the credential that fetched the feed."""

    def test_every_file_link_stays_under_opds(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"]
        for rel in (REL_ACQUISITION, REL_STREAM, REL_THUMBNAIL):
            assert urlsplit(links[rel].get("href")).path.startswith("/opds/"), rel

    def test_download_link_serves_the_file(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"]
        resp = client.get(_local(links[REL_ACQUISITION].get("href")), headers=users.reader)
        assert resp.status_code == 200
        with open(lib.issue, "rb") as fh:
            assert resp.data == fh.read()

    def test_download_supports_range(self, client, lib, users):
        headers = dict(users.reader, Range="bytes=0-3")
        resp = client.get(f"/opds/download/{lib.issue_id}", headers=headers)
        assert resp.status_code == 206
        assert resp.data == b"PK\x03\x04"

    def test_cover_link_serves_a_jpeg(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"]
        assert links[REL_THUMBNAIL].get("type") == "image/jpeg"
        resp = client.get(_local(links[REL_THUMBNAIL].get("href")), headers=users.reader)
        assert resp.status_code == 200
        assert resp.mimetype == "image/jpeg"
        assert Image.open(io.BytesIO(resp.data)).format == "JPEG"
        assert "private" in resp.headers["Cache-Control"]

    def test_stream_link_serves_a_page(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"]
        href = links[REL_STREAM].get("href")
        assert "{pageNumber}" in href and "{maxWidth}" in href, \
            "the reader has to find the placeholders unescaped"
        url = _local(href).replace("{pageNumber}", "0").replace("{maxWidth}", "2000")
        resp = client.get(url, headers=users.reader)
        assert resp.status_code == 200
        assert resp.data == PAGE_ONE

    def test_links_need_the_credential(self, client, lib, users):
        for url in (f"/opds/stream/{lib.issue_id}?page=0",
                    f"/opds/download/{lib.issue_id}",
                    f"/opds/cover/{lib.issue_id}"):
            resp = client.get(url)
            assert resp.status_code == 401, url
            assert "Basic" in resp.headers.get("WWW-Authenticate", "")

    def test_a_feed_of_files_is_an_acquisition_feed(self, client, lib, users):
        assert "kind=acquisition" in _browse(client, users.reader, lib.open).content_type
        assert "kind=navigation" in _browse(client, users.reader, lib.root).content_type

    def test_hrefs_carry_a_proxy_prefix(self, client, lib, users):
        resp = client.get("/opds/browse", headers=users.reader, base_url="http://localhost/clu",
                          query_string={"path": lib.open})
        links = _entries(resp)["Issue 001.cbz"]
        for rel in (REL_ACQUISITION, REL_STREAM, REL_THUMBNAIL):
            assert urlsplit(links[rel].get("href")).path.startswith("/clu/opds/"), rel


class TestStreamLink:
    def test_declares_the_page_count(self, client, lib, users):
        link = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"][REL_STREAM]
        assert link.get(PSE + "count") == "3"
        assert link.get("type") == "image/jpeg"
        assert link.get(PSE + "lastRead") is None

    def test_the_count_is_stored_on_first_listing(self, client, lib, users):
        assert _stored_page_count(lib.issue) is None
        _browse(client, users.reader, lib.open)
        assert _stored_page_count(lib.issue) == 3

    def test_a_file_without_a_page_reader_has_no_stream_link(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Notes.pdf"]
        assert REL_ACQUISITION in links
        assert REL_STREAM not in links
        assert REL_THUMBNAIL not in links

    def test_an_unindexed_file_is_listed_without_links(self, client, lib, users):
        links = _entries(_browse(client, users.reader, lib.open))["Unindexed 002.cbz"]
        assert links == {}

    def test_reports_the_users_reading_position(self, client, lib, users):
        save_reading_position(lib.issue, page_number=2, total_pages=3,
                              user_id=users.reader_id)
        link = _entries(_browse(client, users.reader, lib.open))["Issue 001.cbz"][REL_STREAM]
        assert link.get(PSE + "lastRead") == "2"
        stamp = link.get(PSE + "lastReadDate")
        assert stamp.endswith("Z") and "T" in stamp and " " not in stamp

    def test_the_position_is_per_user(self, client, lib, users):
        save_reading_position(lib.issue, page_number=2, total_pages=3,
                              user_id=users.reader_id)
        link = _entries(_browse(client, users.owner, lib.open))["Issue 001.cbz"][REL_STREAM]
        assert link.get(PSE + "lastRead") is None


class TestStream:
    def _page(self, client, users, lib, page, **params):
        params["page"] = page
        return client.get(f"/opds/stream/{lib.issue_id}", headers=users.reader,
                          query_string=params)

    def test_pages_are_zero_based_in_reading_order(self, client, lib, users):
        assert self._page(client, users, lib, 0).data == PAGE_ONE
        assert self._page(client, users, lib, 1).data == PAGE_TWO

    def test_a_page_past_the_end_is_404(self, client, lib, users):
        assert self._page(client, users, lib, 3).status_code == 404

    def test_a_page_that_is_not_a_number_is_400(self, client, lib, users):
        assert self._page(client, users, lib, "two").status_code == 400

    def test_width_shrinks_a_wider_page(self, client, lib, users):
        resp = self._page(client, users, lib, 1, width=400)
        assert resp.mimetype == "image/jpeg"
        assert Image.open(io.BytesIO(resp.data)).size == (400, 600)

    def test_width_never_enlarges_a_page(self, client, lib, users):
        resp = self._page(client, users, lib, 0, width=2000)
        assert resp.data == PAGE_ONE
        assert resp.mimetype == "image/png"

    def test_an_unfilled_width_placeholder_serves_the_page_as_it_is(self, client, lib, users):
        assert self._page(client, users, lib, 0, width="{maxWidth}").data == PAGE_ONE

    def test_a_type_the_spec_does_not_allow_is_sent_as_jpeg(self, client, lib, users):
        """OPDS-PSE allows JPEG, PNG and GIF only; a WebP page is re-encoded."""
        resp = self._page(client, users, lib, 2)
        assert resp.mimetype == "image/jpeg"
        assert Image.open(io.BytesIO(resp.data)).size == (50, 50)

    def test_a_page_is_private_and_short_lived(self, client, lib, users):
        assert self._page(client, users, lib, 0).headers["Cache-Control"] == "private, max-age=300"

    def test_fetching_pages_records_no_position(self, client, lib, users):
        """A reader app prefetches; a fetch says nothing about the page on
        screen. (Completion is inferred separately: TestInferredCompletion.)"""
        for page in range(3):
            self._page(client, users, lib, page)
        assert get_reading_position(lib.issue, user_id=users.reader_id) is None

    def test_a_stale_stored_count_is_corrected(self, client, lib, users):
        conn = get_db_connection()
        try:
            conn.execute("UPDATE file_index SET page_count = 9 WHERE id = ?", (lib.issue_id,))
            conn.commit()
        finally:
            conn.close()
        self._page(client, users, lib, 0)
        assert _stored_page_count(lib.issue) == 3

    def test_a_file_without_a_page_reader_is_404(self, client, lib, users):
        resp = client.get(f"/opds/stream/{lib.pdf_id}?page=0", headers=users.reader)
        assert resp.status_code == 404

    def test_a_damaged_archive_is_a_500_without_a_traceback(self, client, lib, users):
        with open(lib.issue, "wb") as fh:
            fh.write(b"this is not a zip archive at all")
        assert self._page(client, users, lib, 0).status_code == 500


class TestInferredCompletion:
    """OPDS cannot report progress, so an issue streamed to the finish line at
    a reading pace is marked read. The fixture issue has three pages, so its
    finish line is the last one."""

    @pytest.fixture(autouse=True)
    def _tracker(self):
        from core import opds_completion
        opds_completion.reset()
        yield
        opds_completion.reset()

    @pytest.fixture
    def paced(self, monkeypatch):
        """Every fetch counts as reading pace."""
        from core import opds_completion
        monkeypatch.setattr(opds_completion, "MIN_SECONDS_PER_PAGE", 0)

    def _read(self, client, users, lib, pages=(0, 1, 2)):
        return [client.get(f"/opds/stream/{lib.issue_id}", headers=users.reader,
                           query_string={"page": p}) for p in pages]

    def test_a_paced_read_marks_the_issue_read(self, client, lib, users, paced):
        save_reading_position(lib.issue, 2, 3, user_id=users.reader_id)
        assert all(r.status_code == 200 for r in self._read(client, users, lib))
        assert is_issue_read(lib.issue, user_id=users.reader_id)
        assert not is_issue_read(lib.issue, user_id=users.owner_id)
        assert get_reading_position(lib.issue, user_id=users.reader_id) is None

    def test_a_bulk_grab_marks_nothing(self, client, lib, users):
        """An app caching the issue for offline reading fetches it in a moment."""
        self._read(client, users, lib)
        assert not is_issue_read(lib.issue, user_id=users.reader_id)

    def test_stopping_short_marks_nothing(self, client, lib, users, paced):
        self._read(client, users, lib, pages=(0, 1))
        assert not is_issue_read(lib.issue, user_id=users.reader_id)

    def test_the_setting_turns_it_off(self, client, lib, users, paced):
        from core import settings
        assert settings.set_setting("OPDS_MARK_READ", False)
        settings.invalidate()
        try:
            self._read(client, users, lib)
            assert not is_issue_read(lib.issue, user_id=users.reader_id)
        finally:
            settings.invalidate()

    def test_an_issue_already_read_keeps_its_date(self, client, lib, users, paced):
        mark_issue_read(lib.issue, read_at="2020-01-01T00:00:00", user_id=users.reader_id)
        before = get_issue_read_date(lib.issue, user_id=users.reader_id)
        self._read(client, users, lib)
        assert get_issue_read_date(lib.issue, user_id=users.reader_id) == before

    def test_a_marking_failure_still_serves_the_page(self, client, lib, users, paced,
                                                     monkeypatch):
        import routes.opds as opds

        def boom(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(opds, "mark_issue_read", boom)
        responses = self._read(client, users, lib)
        assert [r.status_code for r in responses] == [200, 200, 200]
        assert responses[0].data == PAGE_ONE

    def test_a_failed_mark_is_retried_on_the_next_fetch(self, client, lib, users, paced,
                                                        monkeypatch):
        """The reader has finished; a busy database must not lose the read."""
        import routes.opds as opds
        real = opds.mark_issue_read
        monkeypatch.setattr(opds, "mark_issue_read", lambda *a, **k: False)
        self._read(client, users, lib)
        assert not is_issue_read(lib.issue, user_id=users.reader_id)
        monkeypatch.setattr(opds, "mark_issue_read", real)
        self._read(client, users, lib, pages=(2,))
        assert is_issue_read(lib.issue, user_id=users.reader_id)


class TestFolderGrants:
    """An id says nothing about where a file lives, so each route checks it."""

    @pytest.mark.parametrize("route", ["stream", "download", "cover"])
    def test_an_ungranted_file_is_404(self, client, lib, users, route):
        assert client.get(f"/opds/{route}/{lib.secret_id}", headers=users.reader).status_code == 404
        assert client.get(f"/opds/{route}/{lib.secret_id}", headers=users.owner).status_code == 200

    @pytest.mark.parametrize("route", ["stream", "download", "cover"])
    def test_an_unknown_id_is_404(self, client, lib, users, route):
        assert client.get(f"/opds/{route}/999999", headers=users.owner).status_code == 404

    def test_a_directory_id_is_not_an_issue(self, client, lib, users):
        add_file_index_entry(
            name="Open", path=lib.open, entry_type="directory",
            parent=lib.root, modified_at=time.time(),
        )
        assert client.get(f"/opds/download/{_file_id(lib.open)}",
                          headers=users.owner).status_code == 404

    def test_an_ungranted_folder_is_not_listed(self, client, lib, users):
        assert "Closed" not in _entries(_browse(client, users.reader, lib.root))
        assert "Closed" in _entries(_browse(client, users.owner, lib.root))


class TestBearerAuth:
    def test_a_user_token_is_accepted(self, client, lib, users):
        assert "Issue 001.cbz" in _entries(_browse(client, users.reader_token, lib.open))

    def test_a_token_is_scoped_to_its_user(self, client, lib, users):
        assert client.get(f"/opds/download/{lib.secret_id}",
                          headers=users.reader_token).status_code == 404

    def test_an_unknown_token_is_401(self, client, lib, users):
        assert client.get("/opds/", headers=_bearer("nope")).status_code == 401

    def test_a_token_fetches_what_the_feed_links_to(self, client, lib, users):
        links = _entries(_browse(client, users.reader_token, lib.open))["Issue 001.cbz"]
        resp = client.get(_local(links[REL_ACQUISITION].get("href")),
                          headers=users.reader_token)
        assert resp.status_code == 200


class TestImplicitOwner:
    """No account has a password: no credential is asked for, as before."""

    def test_feed_and_links_work_without_auth(self, client, lib):
        links = _entries(_browse(client, {}, lib.open))["Issue 001.cbz"]
        assert client.get(_local(links[REL_ACQUISITION].get("href"))).status_code == 200
        assert client.get(f"/opds/stream/{lib.issue_id}?page=0").data == PAGE_ONE


class TestToRead:
    def test_a_folder_item_does_not_crash_the_feed(self, client, lib, users):
        """It called a function that was defined nowhere."""
        add_to_read(lib.open, item_type="folder", user_id=users.reader_id)
        assert "Open" in _entries(client.get("/opds/to-read", headers=users.reader))

    def test_a_file_item_has_the_same_links_as_browse(self, client, lib, users):
        add_to_read(lib.issue, item_type="file", user_id=users.reader_id)
        links = _entries(client.get("/opds/to-read", headers=users.reader))["Issue 001.cbz"]
        assert links[REL_STREAM].get(PSE + "count") == "3"
        assert urlsplit(links[REL_ACQUISITION].get("href")).path == f"/opds/download/{lib.issue_id}"

    def test_an_item_outside_the_users_grants_is_not_named(self, client, lib, users):
        add_to_read(lib.secret, item_type="file", user_id=users.reader_id)
        assert _entries(client.get("/opds/to-read", headers=users.reader)) == {}

    def test_updated_is_an_atom_date(self, client, lib, users):
        add_to_read(lib.issue, item_type="file", user_id=users.reader_id)
        root = ET.fromstring(client.get("/opds/to-read", headers=users.reader).data)
        stamp = root.find(ATOM + "entry").find(ATOM + "updated").text
        assert "T" in stamp and stamp.endswith("Z") and " " not in stamp


class TestFolderArt:
    @pytest.fixture
    def art(self, lib):
        Image.new("RGB", (10, 10), "red").save(os.path.join(lib.open, "folder.png"))

    def test_the_feed_links_to_the_opds_route_with_its_type(self, client, lib, users, art):
        link = _entries(_browse(client, users.reader, lib.root))["Open"][REL_THUMBNAIL]
        assert urlsplit(link.get("href")).path == "/opds/folder-art"
        assert link.get("type") == "image/png"

    def test_the_link_serves_the_art(self, client, lib, users, art):
        link = _entries(_browse(client, users.reader, lib.root))["Open"][REL_THUMBNAIL]
        resp = client.get(_local(link.get("href")), headers=users.reader)
        assert resp.status_code == 200
        assert resp.mimetype == "image/png"

    def test_an_ungranted_folder_is_refused(self, client, lib, users):
        Image.new("RGB", (10, 10), "red").save(os.path.join(lib.closed, "folder.png"))
        resp = client.get("/opds/folder-art", headers=users.reader,
                          query_string={"folder": lib.closed, "kind": "folder"})
        assert resp.status_code == 403

    def test_a_folder_outside_every_library_is_refused(self, client, lib, users, tmp_path):
        resp = client.get("/opds/folder-art", headers=users.owner,
                          query_string={"folder": str(tmp_path), "kind": "folder"})
        assert resp.status_code == 403

    def test_no_folder_is_404(self, client, lib, users):
        assert client.get("/opds/folder-art", headers=users.owner).status_code == 404
