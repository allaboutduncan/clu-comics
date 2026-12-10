"""Print the content evidence CLU would use to compare pairs of comics.

Library Health verifies a "likely" duplicate group from what the scan stored
about each copy: the page images' CRCs and the cover's perceptual hash
(``core/library_health.py``, #837). The cover cut-offs
(``COVER_SAME_DISTANCE``, ``COVER_DIFFERENT_DISTANCE``) need calibrating on
real pairs, and this prints the numbers for a list of them with the same
functions the scan uses. Nothing is written anywhere.

    python tools/duplicate_evidence.py pairs.csv > evidence.csv

``pairs.csv`` has one pair per row: two paths to ``.cbz``/``.zip`` files, and
optionally a third column with your own label ("same", "different"...), which
is copied to the output so the distances can be sorted by it.
"""

import csv
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _side(path):
    from core.library_health import _unpack_pages, collect_evidence

    with zipfile.ZipFile(path) as zf:
        evidence = collect_evidence(zf)
    return {
        "pages": _unpack_pages(evidence["page_crcs"]),
        "page_count": evidence["page_count"],
        "covers": [c for c in (evidence["cover_hashes"] or "").split(",") if c],
    }


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    from core.library_health import _pair_evidence

    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow([
        "label", "verdict", "cover_distance", "shared_pages", "pages_a", "pages_b",
        "a", "b", "error",
    ])
    with open(argv[1], newline="", encoding="utf-8-sig") as f:
        for row in csv.reader(f):
            if len(row) < 2 or not row[0].strip():
                continue
            a, b = row[0].strip(), row[1].strip()
            label = row[2].strip() if len(row) > 2 else ""
            try:
                pair = _pair_evidence(_side(a), _side(b))
            except Exception as e:
                out.writerow([label, "", "", "", "", "", a, b, f"{type(e).__name__}: {e}"])
                continue
            out.writerow([
                label, pair["verdict"],
                "" if pair["cover_distance"] is None else pair["cover_distance"],
                "" if pair["shared_pages"] is None else pair["shared_pages"],
                pair["page_counts"][0], pair["page_counts"][1], a, b, "",
            ])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
