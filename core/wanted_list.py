"""The Wanted page's one list: filter, sort and page it.

The page used to render three separate tables (Missing, Upcoming, From
Reading Lists) with every row in the document. This module builds the single
list behind it and answers one page of it at a time.

Two sources feed it, and neither is stored here:

* ``wanted_issues``, the cache of issues missing from mapped series. Each row
  is joined to its series' publisher, which the cache itself does not carry.
* unmatched entries of reading lists opted into the wanted list
  (``core.wanted_reading_lists``). They have no publisher and no store date,
  only a year.

The rows are filtered, sorted and paged in Python, not SQL: the reading-list
half is derived and de-duplicated in Python already, and the two halves have
to be ordered together.
"""

from datetime import date, timedelta

from core.app_logging import app_logger
from core.database import db_conn
from core.wanted_reading_lists import dedupe_key, get_reading_list_wanted_items

STATUS_MISSING = "missing"
STATUS_UPCOMING = "upcoming"
STATUSES = (STATUS_MISSING, STATUS_UPCOMING)

SOURCE_SERIES = "series"
SOURCE_READING_LIST = "reading_list"
SOURCES = (SOURCE_SERIES, SOURCE_READING_LIST)

SORT_KEYS = ("series", "issue", "status", "publisher", "date", "source")

# The date select's choices, in menu order. Typing two full dates is the slow
# way to say "recent", so the common windows are one pick; "custom" shows the
# two date inputs. Each window is (days back from today, days ahead of today),
# None for an open end.
WHEN_CUSTOM = "custom"
DATE_PRESETS = (
    ("30d", "Last 30 days", (30, 0)),
    ("90d", "Last 90 days", (90, 0)),
    ("1y", "Last year", (365, 0)),
    ("older", "Older than a year", (None, -366)),
    ("next30", "Next 30 days", (-1, 30)),
)
WHEN_VALUES = tuple(key for key, _, _ in DATE_PRESETS) + (WHEN_CUSTOM,)


def date_range(when, today=None):
    """``(date_from, date_to)`` for a preset of the date select, as ISO days.

    An open end is ''. Anything that is not a preset ("custom" included) is
    ``('', '')``: the caller's own dates apply.
    """
    for key, _, (back, ahead) in DATE_PRESETS:
        if key == when:
            day = date.fromisoformat(today) if today else date.today()
            start = "" if back is None else (day - timedelta(days=back)).isoformat()
            end = "" if ahead is None else (day + timedelta(days=ahead)).isoformat()
            return start, end
    return "", ""


def _cached_rows():
    """Every cached wanted issue with its series' publisher."""
    try:
        with db_conn() as conn:
            if not conn:
                return []
            cur = conn.cursor()
            cur.execute(
                """
                SELECT w.series_id, w.issue_id, w.issue_number, w.issue_name,
                       w.store_date, w.cover_date, w.series_name, w.series_volume,
                       s.publisher_id, p.name
                FROM wanted_issues w
                LEFT JOIN series s ON s.id = w.series_id
                LEFT JOIN publishers p ON p.id = s.publisher_id
                """
            )
            return cur.fetchall()
    except Exception as e:
        app_logger.error(f"Failed to read the wanted list: {e}")
        return []


def _year_of(value):
    text = str(value or "").strip()
    return int(text[:4]) if text[:4].isdigit() else None


def build_rows(today=None):
    """Every wanted issue, from both sources, as one list of dicts.

    A reading-list entry that a mapped series already lists is left out: the
    series row has the series page, the Metron link and the store date.
    """
    today = today or date.today().isoformat()
    current_year = int(today[:4])
    rows = []
    tracked = set()

    for r in _cached_rows():
        (series_id, issue_id, number, name, store_date, cover_date,
         series_name, series_volume, publisher_id, publisher_name) = tuple(r)
        store_date = str(store_date) if store_date else ""
        cover_date = str(cover_date) if cover_date else ""
        when = store_date or cover_date
        rows.append({
            "source": SOURCE_SERIES,
            "status": STATUS_UPCOMING if store_date and store_date > today else STATUS_MISSING,
            "series_id": series_id,
            "series_name": series_name or "",
            "series_volume": series_volume,
            "issue_id": issue_id,
            "issue_number": "" if number is None else str(number),
            "issue_name": name or "",
            "date": when,
            "year": _year_of(when),
            "publisher_id": publisher_id,
            "publisher_name": publisher_name or "",
            "reading_list_id": None,
            "reading_list_name": "",
        })
        tracked.add(dedupe_key(series_name, number))

    for item in get_reading_list_wanted_items(today=today):
        if dedupe_key(item.get("series"), item.get("issue_number")) in tracked:
            continue
        year = _year_of(item.get("search_year"))
        rows.append({
            "source": SOURCE_READING_LIST,
            # The year is all a reading-list entry has; no year means back
            # catalogue (core.wanted_reading_lists._released).
            "status": STATUS_UPCOMING if year and year > current_year else STATUS_MISSING,
            "series_id": None,
            "series_name": item.get("series") or "",
            "series_volume": None,
            "issue_id": None,
            "issue_number": str(item.get("issue_number") or ""),
            "issue_name": "",
            "date": "",
            "year": year,
            "publisher_id": None,
            "publisher_name": "",
            "reading_list_id": item.get("reading_list_id"),
            "reading_list_name": item.get("reading_list_name") or "",
        })
    return rows


def facets(rows):
    """What the toolbar offers, counted over the unfiltered list."""
    publishers = {}
    counts = {key: 0 for key in STATUSES + SOURCES}
    for row in rows:
        counts[row["status"]] += 1
        counts[row["source"]] += 1
        if row["publisher_id"] is not None and row["publisher_name"]:
            publishers[row["publisher_id"]] = row["publisher_name"]
    return {
        "total": len(rows),
        "counts": counts,
        "publishers": [
            {"id": pid, "name": name}
            for pid, name in sorted(publishers.items(), key=lambda kv: kv[1].casefold())
        ],
    }


def _in_range(row, date_from, date_to):
    """Whether the row's date lies in the range. A row with only a year is
    compared by year; a row with neither is outside every range."""
    if row["date"]:
        day = row["date"][:10]
        return (not date_from or day >= date_from) and (not date_to or day <= date_to)
    if row["year"] is None:
        return False
    return ((not date_from or row["year"] >= int(date_from[:4]))
            and (not date_to or row["year"] <= int(date_to[:4])))


def filter_rows(rows, q="", status="", source="", publisher_id=None,
                date_from="", date_to=""):
    """The rows that match every filter given. The search matches each word
    against the series name, the issue title and the reading list's name."""
    words = (q or "").casefold().split()
    out = []
    for row in rows:
        if status and row["status"] != status:
            continue
        if source and row["source"] != source:
            continue
        if publisher_id is not None and row["publisher_id"] != publisher_id:
            continue
        if (date_from or date_to) and not _in_range(row, date_from, date_to):
            continue
        if words:
            hay = " ".join(
                (row["series_name"], row["issue_name"], row["reading_list_name"])
            ).casefold()
            if not all(word in hay for word in words):
                continue
        out.append(row)
    return out


def _issue_key(number):
    """"12", "12.1" and "12.MU" sort together and in that order; a number
    that does not start with digits goes last."""
    head, _, tail = str(number).strip().partition(".")
    if not head.isdigit():
        return (1, 0, 0, 0.0, str(number))
    if tail.isdigit():
        return (0, int(head), 0, float(f"0.{tail}"), "")
    return (0, int(head), 1 if tail else 0, 0.0, tail)


def _date_key(row):
    return row["date"] or (str(row["year"]) if row["year"] is not None else "")


def sort_rows(rows, sort="", descending=False):
    """Order the rows. With no sort it is the page's old order: by date, then
    series, then issue number. A row with no value for the sorted column goes
    last in both directions."""
    def base(row):
        return (row["series_name"].casefold(), _issue_key(row["issue_number"]))

    picks = {
        "series": lambda r: r["series_name"].casefold(),
        "issue": lambda r: _issue_key(r["issue_number"]),
        "status": lambda r: r["status"],
        "publisher": lambda r: r["publisher_name"].casefold(),
        "date": _date_key,
        "source": lambda r: (r["source"], r["reading_list_name"].casefold()),
    }
    pick = picks.get(sort) or _date_key
    empties = {"publisher": "", "date": ""}
    empty = empties.get(sort if sort in picks else "date")

    ordered = sorted(rows, key=base)
    if empty is None:
        return sorted(ordered, key=pick, reverse=descending)
    have = [r for r in ordered if pick(r) != empty]
    lack = [r for r in ordered if pick(r) == empty]
    return sorted(have, key=pick, reverse=descending) + lack


def page_of(rows, page=1, per_page=60):
    """One page of ``rows``; a page past the end becomes the last one."""
    total = len(rows)
    total_pages = max(1, -(-total // per_page))
    page = min(max(1, page), total_pages)
    start = (page - 1) * per_page
    return {
        "rows": rows[start:start + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
    }


def wanted_page(today=None, q="", status="", source="", publisher_id=None,
                date_from="", date_to="", sort="", descending=False,
                page=1, per_page=60, rows=None, when=""):
    """One filtered, sorted page of the wanted list.

    ``when`` is a preset of the date select and wins over ``date_from`` /
    ``date_to``, which are the custom range.
    """
    if rows is None:
        rows = build_rows(today)
    if when and when != WHEN_CUSTOM:
        date_from, date_to = date_range(when, today)
    matching = filter_rows(rows, q, status, source, publisher_id, date_from, date_to)
    return page_of(sort_rows(matching, sort, descending), page, per_page)
