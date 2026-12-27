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
