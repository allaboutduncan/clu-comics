"""A subscription to a second series must leave the first series' files alone."""
from pathlib import Path
from unittest.mock import patch

import pytest

from core.database import get_series_mapping, save_series_mapping


@pytest.mark.parametrize("operation", ["subscribe", "force", "map"])
@pytest.mark.parametrize("owned", [True, False], ids=["mapped", "unmapped"])
def test_destination_ownership(operation, owned, client, data_dir_library):
    folder = Path(data_dir_library) / "Paper Lantern (2026)"
    folder.mkdir()
    first = {"id": 10, "name": "Paper Lantern", "cv_id": 441, "year_began": 2026}
    second = {"id": 11, "name": "Paper Lantern", "year_began": 2026}
    if owned:
        assert save_series_mapping(first, str(folder))
    assert save_series_mapping(second, None)
    cvinfo, metadata = folder / "cvinfo", folder / "series.json"
    if owned:
        cvinfo.write_bytes(b"https://comicvine.gamespot.com/volume/4050-441/\nseries_id: 10\n")
        metadata.write_bytes(b'{"metadata":{"series":"Paper Lantern","year":2026}}\n')
    snapshot = (cvinfo.read_bytes(), metadata.read_bytes()) if owned else None

    # Suppress external discovery, not mapping, sidecar writes or the database.
    with patch("models.getcomics.prepopulate_series_index"), \
         patch("models.metron.get_flask_api", return_value=None), \
         patch("core.series_json_builder.with_description_fallback", side_effect=lambda s, p: s):
        if operation == "map":
            response = client.post("/api/series/11/map", json={
                "mapped_path": str(folder), "series": second})
        else:
            response = client.post("/api/series/11/subscribe", json={
                "path": str(folder), "force": operation == "force"})

    if owned:
        assert (response.status_code, get_series_mapping(11),
                cvinfo.read_bytes(), metadata.read_bytes()) == (409, None, *snapshot)
        assert get_series_mapping(10) == str(folder)
    else:
        assert response.status_code == 200
        assert get_series_mapping(11) == str(folder)
        assert b"series_id: 11" in cvinfo.read_bytes()
        assert metadata.is_file()


def test_same_series_can_keep_its_folder(client, data_dir_library):
    folder = Path(data_dir_library) / "Still Here"
    folder.mkdir()
    series = {"id": 41, "name": "Still Here", "year_began": 2025}
    assert save_series_mapping(series, str(folder))
    with patch("models.metron.get_flask_api", return_value=None), \
         patch("core.series_json_builder.with_description_fallback", side_effect=lambda s, p: s):
        response = client.post("/api/series/41/map", json={
            "series": series, "mapped_path": str(folder)})
    assert response.status_code == 200
    assert get_series_mapping(41) == str(folder)
    assert b"series_id: 41" in (folder / "cvinfo").read_bytes()


def test_simultaneous_mappings_have_one_winner(db_connection, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from core.database import SeriesFolderInUse

    folder = str(tmp_path / "Shared")
    ready = Barrier(2)

    def assign(series_id):
        ready.wait(timeout=10)
        try:
            return save_series_mapping(
                {"id": series_id, "name": "Shared"}, folder,
                protect_destination=True,
            )
        except SeriesFolderInUse:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, (13, 14)))
    assert sorted(results) == [False, True]
    assert [bool(get_series_mapping(i)) for i in (13, 14)] == results


@pytest.mark.parametrize("operation", ["subscribe", "map"])
@pytest.mark.parametrize(("filename", "identity"), [
    ("cvinfo", "series_id: 14"),
    ("cvinfo", "https://comicvine.gamespot.com/volume/4050-500/"),
    ("series.json", '{"metadata":{"metron_id":14}}'),
    ("series.json", '{"metadata":{"comicid":"500"}}'),
])
def test_foreign_sidecar_is_not_replaced(operation, filename, identity, client, data_dir_library):
    # The folder can predate its DB mapping (or have been selected via an alias).
    folder = Path(data_dir_library) / "Archive"
    folder.mkdir()
    sidecar = folder / filename
    sidecar.write_text(identity)
    series = {"id": 15, "cv_id": 501, "name": "Archive"}
    assert save_series_mapping(series, None)
    with patch("models.getcomics.prepopulate_series_index"), \
         patch("models.metron.get_flask_api", return_value=None), \
         patch("core.series_json_builder.with_description_fallback", side_effect=lambda s, p: s):
        payload = ({"path": str(folder), "force": True} if operation == "subscribe"
                   else {"mapped_path": str(folder), "series": series})
        response = client.post("/api/series/15/" + operation, json=payload)
    assert response.status_code == 409
    assert sidecar.read_text() == identity
    assert list(folder.iterdir()) == [sidecar]
    assert get_series_mapping(15) is None


def _post(client, operation, series, folder, **extra):
    """Map or subscribe ``series`` to ``folder`` with discovery suppressed."""
    with patch("models.getcomics.prepopulate_series_index"), \
         patch("models.metron.get_flask_api", return_value=None), \
         patch("core.series_json_builder.with_description_fallback", side_effect=lambda s, p: s):
        payload = ({"path": str(folder), **extra} if operation == "subscribe"
                   else {"mapped_path": str(folder), "series": series, **extra})
        return client.post(f"/api/series/{series['id']}/{operation}", json=payload)


def _folder(data_dir_library, name, cvinfo=None, series_json=None):
    folder = Path(data_dir_library) / name
    folder.mkdir()
    if cvinfo is not None:
        (folder / "cvinfo").write_text(cvinfo)
    if series_json is not None:
        (folder / "series.json").write_text(series_json)
    return folder


CV_441 = "https://comicvine.gamespot.com/volume/4050-441/\n"


@pytest.mark.parametrize("operation", ["subscribe", "map"])
@pytest.mark.parametrize(("cvinfo", "series_json"), [
    # Two Metron rows for one ComicVine volume: the cvinfo carries the other
    # row's id beside the shared volume.
    (CV_441 + "series_id: 10\n", None),
    # The same, split over the two sidecars.
    ("series_id: 10\n", '{"metadata":{"comicid":441}}'),
    (CV_441, '{"metadata":{"metron_id":10}}'),
])
def test_a_matching_id_makes_it_this_series_folder(
        operation, cvinfo, series_json, client, data_dir_library):
    """The folder "Use existing folder" (#796) points at must be usable."""
    folder = _folder(data_dir_library, "Twin Rows", cvinfo, series_json)
    series = {"id": 11, "cv_id": 441, "name": "Twin Rows"}
    assert save_series_mapping(series, None)

    response = _post(client, operation, series, folder)

    assert response.status_code == 200, response.get_json()
    assert get_series_mapping(11) == str(folder)
    assert b"series_id: 11" in (folder / "cvinfo").read_bytes()


@pytest.mark.parametrize("operation", ["subscribe", "map"])
@pytest.mark.parametrize("cvinfo", [
    CV_441 + "series_id: 10\n",   # tagged through Metron, same volume
    "series_id: 10\n",            # Metron id only: nothing comparable
])
def test_comicvine_row_is_not_compared_as_a_metron_series(
        operation, cvinfo, client, data_dir_library):
    from helpers.comicvine_ids import make_comicvine_series_id

    folder = _folder(data_dir_library, "Vine Only", cvinfo)
    series = {"id": make_comicvine_series_id(441), "cv_id": 441, "name": "Vine Only"}
    assert save_series_mapping(series, None)

    response = _post(client, operation, series, folder)

    assert response.status_code == 200, response.get_json()
    assert get_series_mapping(series["id"]) == str(folder)


@pytest.mark.parametrize(("cv_id", "status"), [(441, 200), (500, 409)])
def test_offset_id_stored_in_cvinfo_is_a_comicvine_volume(
        cv_id, status, client, data_dir_library):
    """Map and Subscribe write a ComicVine row's offset key as ``series_id:``."""
    from helpers.comicvine_ids import make_comicvine_series_id

    folder = _folder(data_dir_library, "Offset",
                     f"series_id: {make_comicvine_series_id(441)}\n")
    series = {"id": 11, "cv_id": cv_id, "name": "Offset"}
    assert save_series_mapping(series, None)

    assert _post(client, "map", series, folder).status_code == status


@pytest.mark.parametrize("operation", ["subscribe", "map"])
def test_wrong_mapping_can_be_corrected(operation, client, data_dir_library):
    """Removing a mapping leaves its sidecars behind; the right series must
    still be able to take the folder, after being asked."""
    from core.database import remove_series_mapping

    folder = _folder(data_dir_library, "Mismatch")
    wrong = {"id": 10, "cv_id": 441, "name": "Mismatch"}
    right = {"id": 11, "cv_id": 500, "name": "Mismatch"}
    assert save_series_mapping(wrong, None) and save_series_mapping(right, None)
    assert _post(client, "map", wrong, folder).status_code == 200
    assert remove_series_mapping(10)

    refused = _post(client, operation, right, folder, force=True)
    body = refused.get_json()
    assert refused.status_code == 409
    assert (body["reason"], body["can_replace"]) == ("foreign_metadata", True)
    assert "cvinfo" in body["files"]
    # Not the #796 conflict: its buttons ("Create new folder anyway") do not apply.
    assert "conflict" not in body
    assert "441" in body["error"] and "Mismatch" in body["error"]
    assert get_series_mapping(11) is None
    assert b"series_id: 10" in (folder / "cvinfo").read_bytes()

    replaced = _post(client, operation, right, folder, replace_metadata=True)
    assert replaced.status_code == 200, replaced.get_json()
    assert get_series_mapping(11) == str(folder)
    cvinfo = (folder / "cvinfo").read_bytes()
    assert b"series_id: 11" in cvinfo and b"4050-500" in cvinfo


@pytest.mark.parametrize("operation", ["subscribe", "map"])
def test_replace_metadata_never_takes_a_mapped_folder(operation, client, data_dir_library):
    folder = _folder(data_dir_library, "Owned")
    owner = {"id": 10, "cv_id": 441, "name": "Owner Series"}
    other = {"id": 11, "cv_id": 500, "name": "Owned"}
    assert save_series_mapping(owner, None) and save_series_mapping(other, None)
    assert _post(client, "map", owner, folder).status_code == 200
    snapshot = (folder / "cvinfo").read_bytes()

    response = _post(client, operation, other, folder, force=True, replace_metadata=True)

    body = response.get_json()
    assert response.status_code == 409
    assert (body["reason"], body["can_replace"]) == ("mapped_to_other", False)
    assert "Owner Series" in body["error"]
    assert get_series_mapping(11) is None
    assert get_series_mapping(10) == str(folder)
    assert (folder / "cvinfo").read_bytes() == snapshot


def test_map_without_an_id_in_the_body_uses_the_url(client, data_dir_library):
    folder = _folder(data_dir_library, "No Id")
    with patch("models.metron.get_flask_api", return_value=None), \
         patch("core.series_json_builder.with_description_fallback", side_effect=lambda s, p: s):
        response = client.post("/api/series/21/map", json={
            "mapped_path": str(folder), "series": {"name": "No Id"}})
    assert response.status_code == 200, response.get_json()
    assert get_series_mapping(21) == str(folder)
    assert b"series_id: 21" in (folder / "cvinfo").read_bytes()


def test_map_rejects_a_series_that_is_not_an_object(client, data_dir_library):
    folder = _folder(data_dir_library, "Not An Object")
    response = client.post("/api/series/21/map", json={
        "mapped_path": str(folder), "series": "No Id"})
    assert response.status_code == 400


def test_protection_holds_without_an_id(db_connection, tmp_path):
    """``id != NULL`` matches no row; a caller with no id must not walk past."""
    from core.database import SeriesFolderInUse

    folder = str(tmp_path / "Claimed")
    assert save_series_mapping({"id": 30, "name": "Claimed"}, folder)
    with pytest.raises(SeriesFolderInUse):
        save_series_mapping({"name": "Nameless"}, folder, protect_destination=True)
    assert get_series_mapping(30) == folder
