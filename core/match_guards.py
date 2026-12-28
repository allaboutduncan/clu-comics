"""Second opinions asked before a file is taken for an issue (#919).

Bulk metadata, the auto-taggers and the library scan's filename tier all
decide "which issue is this file" from the folder's series and the number in
the filename. A file filed in the wrong folder, or a trade among singles, was
tagged as the issue its number named, renamed to match, and from then on its
own ComicInfo confirmed the mistake.

Every answer here is positive evidence only. "Cannot tell" lets the file
through: a held-back file is a comic the user must handle by hand (bulk) or
one that reads as missing and is downloaded again (the scan), so a doubt is
never enough.

Import-light on purpose (no settings, no database, no logging), so
``helpers/collection.py`` and the taggers can both use it.
"""
import os
import re
from collections import Counter
from statistics import median

from core import filename_parse, series_names

COMIC_EXTENSIONS = (".cbz", ".cbr", ".zip", ".rar")

# Words that come and go between two spellings of one series.
_DROPPED_WORDS = frozenset({"the", "a", "an", "and", "of"})

_GROUPS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
# "v3", "vol 2", "volume 1": which run of a series, not part of its name.
_VOLUME_WORD = re.compile(r"\b(?:v|vol|volume)\s*\d+\b")


def _words(name):
    text = series_names.ascii_words(_GROUPS.sub(" ", name or ""))
    return _VOLUME_WORD.sub(" ", text).split()


def series_label(name):
    """The name squashed to its letters and digits, for a loose comparison.

    "Spider-Man" and "Spiderman" are one label. Groups ("(2016)"), volume
    markers and connective words are dropped; a name made only of those keeps
    its words.
    """
    words = _words(name)
    kept = [w for w in words if w not in _DROPPED_WORDS]
    return "".join(kept or words)


def _initials(name):
    return "".join(w[0] for w in _words(name) if w not in _DROPPED_WORDS)


def same_series_loosely(name, other):
    """False only when the two names plainly name different series.

    One label inside the other is the same series ("X-Men" and "Uncanny
    X-Men", "Batman" and "Batman - Knightfall"), and so is an initialism
    ("ASM" for "Amazing Spider-Man"). This is the scan's loose test, not the
    filing rule: it exists to catch "Amazing Spider-Man Annual" sitting in
    "Spectacular Spider-Man Annual", and a tighter test would report comics
    the user owns as missing. An empty name is no evidence and passes.
    """
    a, b = series_label(name), series_label(other)
    if not a or not b:
        return True
    if a in b or b in a:
        return True
    if len(a) >= 2 and a == _initials(other):
        return True
    if len(b) >= 2 and b == _initials(name):
        return True
    return False


def filename_series(filename):
    """The series ``filename`` names, or '' when it names none ("001.cbz")."""
    name = filename_parse.series_name_in_filename(os.path.basename(filename or ""))
    return name if re.search(r"[A-Za-z]", name) else ""


def folder_series(folder_path):
    """The series a folder's own name gives: "(2016) Batman v3" -> "Batman"."""
    name = os.path.basename((folder_path or "").rstrip("/\\"))
    name = _GROUPS.sub(" ", name)
    name = re.sub(r"\s*-\s*complete.*$", "", name, flags=re.IGNORECASE)
    return " ".join(name.split())


def home_names(folder_path, names, filenames=None):
    """Every name a file in ``folder_path`` may go by.

    ``names`` are the series' known names (provider title, aliases). The
    folder's own name is added, and so is the name most of the folder's files
    carry: a library that spells a series its own way ("Legion" for "Legion
    of Super-Heroes") must not have every file called foreign. That majority
    name counts only when it is shared by two files, or is the only name in
    the folder; one stray file is not a convention.
    """
    home = [n for n in (names or []) if n]
    folder = folder_series(folder_path)
    if folder:
        home.append(folder)
    if filenames is None:
        try:
            filenames = [
                f for f in os.listdir(folder_path)
                if f.lower().endswith(COMIC_EXTENSIONS)
            ]
        except OSError:
            filenames = []
    by_label = {}
    counts = Counter()
    for filename in filenames:
        name = filename_series(filename)
        label = series_label(name)
        if label:
            counts[label] += 1
            by_label.setdefault(label, name)
    if counts:
        top = max(counts.values())
        if top >= 2 or len(counts) == 1:
            home.extend(by_label[label] for label, n in counts.items() if n == top)
    return home


def foreign_series_name(filename, home):
    """The series ``filename`` names when it is none of ``home``, else None.

    None also when the filename names no series or ``home`` is empty.
    """
    if not home:
        return None
    name = filename_series(filename)
    if not name:
        return None
    if any(same_series_loosely(name, known) for known in home):
        return None
    return name


# A collected edition among single issues: the same figures bulk metadata
# uses against a provider's page count (#907). Both must hold, so a giant-size
# issue and an annual pass.
PAGE_OUTLIER_RATIO = 2.5
PAGE_OUTLIER_MIN_EXTRA = 50
# Fewer other comics than this is no baseline.
PAGE_OUTLIER_MIN_PEERS = 3
# Counting is one archive-directory read each; a long run is sampled.
PAGE_OUTLIER_MAX_PEERS = 25


def provider_page_count(comicinfo):
    """The page count a provider reported in ``comicinfo``, or 0."""
    try:
        return max(int(float((comicinfo or {}).get("PageCount") or 0)), 0)
    except (TypeError, ValueError):
        return 0


def page_count_mismatch(file_path, comicinfo, count_pages):
    """``(pages, expected)`` when the archive holds far more pages than the
    matched issue has, else None.

    Only "too many" is judged: a short file is a preview or a damaged copy,
    not a different publication. A provider with no page count (ComicVine
    usually), or an archive that cannot be counted, is never a mismatch.
    """
    expected = provider_page_count(comicinfo)
    if not expected:
        return None
    try:
        actual = int(count_pages(file_path))
    except Exception:
        return None
    if (
        actual > expected * PAGE_OUTLIER_RATIO
        and actual - expected >= PAGE_OUTLIER_MIN_EXTRA
    ):
        return actual, expected
    return None


def page_outlier(file_path, peer_paths, count_pages, cache=None):
    """``(pages, typical)`` when the file is far longer than its folder's comics.

    For a provider that reports no page count (ComicVine): the folder's other
    comics are the baseline, so a digest or a magazine whose every issue is
    long is not flagged. ``count_pages(path)`` returns a count or raises;
    ``cache`` (path -> count or None) lets a caller count a folder once.
    Returns None when there is nothing to compare or the file fits.
    """
    cache = cache if cache is not None else {}

    def pages(path):
        if path not in cache:
            try:
                cache[path] = int(count_pages(path)) or None
            except Exception:
                cache[path] = None
        return cache[path]

    actual = pages(file_path)
    if not actual:
        return None
    peers = sorted(p for p in peer_paths if p != file_path)
    if len(peers) > PAGE_OUTLIER_MAX_PEERS:
        step = len(peers) / PAGE_OUTLIER_MAX_PEERS
        peers = [peers[int(i * step)] for i in range(PAGE_OUTLIER_MAX_PEERS)]
    counts = [n for n in (pages(p) for p in peers) if n]
    if len(counts) < PAGE_OUTLIER_MIN_PEERS:
        return None
    typical = median(counts)
    if (
        actual > typical * PAGE_OUTLIER_RATIO
        and actual - typical >= PAGE_OUTLIER_MIN_EXTRA
    ):
        return actual, int(typical)
    return None
