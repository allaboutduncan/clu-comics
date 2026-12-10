"""The File Manager renders the select-mode toggle and the Move buttons (#715)."""


def test_files_page_has_select_toggle_and_move_buttons(client):
    html = client.get("/files").get_data(as_text=True)
    assert 'id="filesSelectModeBtn"' in html
    assert 'id="filesBulkMoveSource"' in html
    assert 'id="filesBulkMoveDestination"' in html
    assert "js/files_selection.js" in html
