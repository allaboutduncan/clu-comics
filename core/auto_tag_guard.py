"""What the auto-taggers ask before writing an issue's metadata into a file.

The three auto-tag-on-move functions (Metron and local ComicVine in app.py,
ComicVine in models/comicvine.py) take the series from the folder's cvinfo
and the issue from the number in the filename, write ComicInfo and rename the
file to match. Nothing checked that the file was plausibly that issue, and a
file they had tagged once was never looked at again (#919). They have no
review queue, so a file that fails a check is left untagged with one WARNING.

The checks themselves are ``core/match_guards.py``; this module adds the
reading of the archive and the wording.
"""
import os

from core import match_guards


def refusal(file_path, metadata):
    """Why ``metadata`` must not be written into ``file_path``, or None.

    ``metadata`` is the ComicInfo dict about to be written. Refused when the
    filename gives a series that is not the matched one, the folder's, or the
    one most of the folder's files carry; and when the archive holds far more
    pages than the provider says the issue has (a trade among singles).
    """
    folder = os.path.dirname(file_path)
    series = (metadata or {}).get("Series")
    home = match_guards.home_names(folder, [series])
    other = match_guards.foreign_series_name(os.path.basename(file_path), home)
    if other:
        return f"the filename names '{other}', not '{series or os.path.basename(folder)}'"
    try:
        from core import comic_pages
        found = match_guards.page_count_mismatch(
            file_path, metadata, comic_pages.page_count)
    except Exception:
        found = None
    if found:
        return (
            f"the archive has {found[0]} pages and the matched issue {found[1]} "
            "(a collected edition?)"
        )
    return None


def stale_tag_note(file_path, existing):
    """A sentence when a file's own tags name a different issue than its name.

    Asked of a file the tagger is about to skip as "already tagged". The tags
    are left alone, since nothing here can tell which of the two is wrong, but
    the skip is no longer silent. None when they agree or either is unreadable.
    """
    number = str((existing or {}).get("Number") or "").strip()
    if not number:
        return None
    try:
        from helpers.collection import filename_contradicts_issue
        names = [existing.get("Series"), match_guards.folder_series(os.path.dirname(file_path))]
        if filename_contradicts_issue(
                os.path.basename(file_path), number, [n for n in names if n]):
            return (
                f"its ComicInfo says #{number} but the filename names another "
                "issue; left as it is"
            )
    except Exception:
        return None
    return None


def log_stale_tag(logger, file_path, existing):
    """Log ``stale_tag_note`` for a skipped file: WARNING once, DEBUG after.

    A folder-wide run meets the same file on every pass.
    """
    note = stale_tag_note(file_path, existing)
    if not note:
        return
    try:
        from core import app_state
        first = app_state.first_filing_refusal(file_path, "tag-conflict")
    except Exception:
        first = True
    (logger.warning if first else logger.debug)(f"{file_path}: {note}")
