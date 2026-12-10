"""core.comicinfo.read_credits: the credits stored with a "read" record.

Shared by the web reader's mark-read route and the OPDS stream, which marks an
issue read when a reader app finishes it.
"""
import zipfile

from core.comicinfo import read_credits

EMPTY = {"writer": "", "penciller": "", "characters": "", "publisher": ""}

COMICINFO = """<?xml version="1.0" encoding="utf-8"?>
<ComicInfo>
  <Series>Daredevil</Series>
  <Number>250</Number>
  <Writer>Ann Nocenti</Writer>
  <Penciller>John Romita Jr.</Penciller>
  <Characters>Daredevil</Characters>
  <Publisher>Marvel</Publisher>
</ComicInfo>
"""


def _cbz(path, comicinfo=None):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("001.jpg", b"page")
        if comicinfo:
            z.writestr("ComicInfo.xml", comicinfo)
    return str(path)


def test_credits_come_from_comicinfo(tmp_path):
    credits, info = read_credits(_cbz(tmp_path / "Daredevil 250.cbz", COMICINFO))
    assert credits == {"writer": "Ann Nocenti", "penciller": "John Romita Jr.",
                       "characters": "Daredevil", "publisher": "Marvel"}
    assert info["Number"] == "250"


def test_a_cbz_without_comicinfo_has_empty_credits(tmp_path):
    credits, info = read_credits(_cbz(tmp_path / "Plain 001.cbz"))
    assert credits == EMPTY
    assert not info


def test_credits_for_a_non_zip_are_empty(tmp_path):
    cbr = tmp_path / "Issue 001.cbr"
    cbr.write_bytes(b"Rar!\x1a\x07\x00")
    assert read_credits(str(cbr)) == (EMPTY, None)


def test_credits_for_a_missing_or_damaged_file_are_empty(tmp_path):
    assert read_credits(str(tmp_path / "Gone 001.cbz")) == (EMPTY, None)
    junk = tmp_path / "Junk 001.cbz"
    junk.write_bytes(b"this is not a zip")
    assert read_credits(str(junk)) == (EMPTY, None)
