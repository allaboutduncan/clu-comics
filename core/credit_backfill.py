"""Keep Metron-tagged comics in step with the Metron record they came from.

Metron records are routinely completed *after* a comic ships -- credits and
characters get entered hours or days into release week -- so a file tagged the
morning it lands holds whatever was there at that moment. Nothing recovers that
on its own: once ComicInfo carries a ``Notes`` value, every automatic tagging
path treats the file as done and skips it forever (``app.py``,
``models/comicvine.py``, ``routes/metadata.py``).

This sweep is the recovery. The change token is the record's ``modified`` time,
which the Metron mapper writes into every file's ``Notes``. The sweep was
credits-only once and skipped any file that already had one creator, which is
how a comic tagged with 2 of its 11 creators and no characters stayed that way.

Candidates come from two passes, because the two causes leave different traces:

1. **The changed-record pass.** The sweep asks Metron which issues changed
   since it last ran (``metron.list_issues_modified_since``) and joins that
   against ``file_index.ci_metronid``. A file whose ``Notes`` stamp is already
   as new as the feed's ``modified`` is skipped without a request; so is an
   issue the sweep has already looked at in that state
   (``metron_issue_checks``).
2. **The sparse pass**, over recently written Metron files missing a writer, an
   artist or characters. This is the safety net: for a file tagged from a
   *stale cached body*, and for a night the feed call failed. Each file costs
   one conditional request (``If-Modified-Since`` with its own stamp), which
   Metron answers 304 with no body when nothing moved, and a file is asked at
   most once every ``SPARSE_RECHECK_DAYS``.

Both passes share one fetch budget. **Metron wins**: a changed record rewrites
the tags Metron supplies, as a re-tag would, and tags it does not supply are
carried forward. A record edit that changes nothing ComicInfo carries (a
variant cover, a price) writes no bytes and moves no mtime.
"""

import os
import time
from typing import Any, Dict, List, Optional

from core.app_logging import app_logger

_ARTIST_COLUMNS = ("ci_penciller", "ci_inker", "ci_colorist", "ci_coverartist")

# How often the sparse pass asks Metron about one issue. The changed-record
# pass is the exact signal and runs nightly; this one is the safety net, and a
# comic that simply has no characters would otherwise be asked every night.
SPARSE_RECHECK_DAYS = 3

DEFAULT_DAYS = 45
# Metron fetches per run. Paced at ~15 requests/minute, so this is also what
# bounds how long a sweep runs.
DEFAULT_LIMIT = 200
# Files examined per run. Opening an archive is free next to an API call, and
# most candidates turn out not to be Metron-tagged at all -- without the wider
# scan those would fill the query's LIMIT every night and starve the files that
# actually need fetching.
SCAN_MULTIPLIER = 5
MAX_SCAN = 1000

# How far back the changed-record pass will ever look. mokkari follows every
# `next` link inside a single issues_list call and below the shared pacer, so an
# unbounded window is a long blocking burst of requests. A gap wider than this
# is covered by the credit-less pass instead.
MAX_LOOKBACK_DAYS = 30
LAST_RUN_KEY = "credit_backfill_last_run"


def find_sparse_files(
    days: int = DEFAULT_DAYS, limit: int = DEFAULT_LIMIT
) -> List[str]:
    """Recently written Metron CBZs whose indexed metadata looks unfinished.

    Unfinished means no writer, or no artist of any kind, or no characters:
    what a record entered on release morning is usually missing. A comic that
    really has no characters stays on this list for the window, which is why
    the caller's check is a conditional request and is spaced out.

    A row whose provider was never read (``ci_provider IS NULL``) is included;
    ``backfill_file`` decides from the archive.

    Args:
        days: Only consider files modified within this many days.
        limit: Maximum number of paths to return.

    Returns:
        List of file paths, newest first. Empty on any database problem.
    """
    from core.database import db_conn

    cutoff = time.time() - (max(1, int(days)) * 86400)

    def blank(col):
        return f"COALESCE({col}, '') = ''"

    no_artist = " AND ".join(blank(col) for col in _ARTIST_COLUMNS)
    sparse = f"({blank('ci_writer')} OR ({no_artist}) OR {blank('ci_characters')})"

    try:
        with db_conn() as conn:
            if not conn:
                return []
            rows = conn.execute(
                f"""
                SELECT path FROM file_index
                WHERE type = 'file'
                  AND has_comicinfo = 1
                  AND LOWER(path) LIKE '%.cbz'
                  AND COALESCE(ci_provider, 'metron') = 'metron'
                  AND {sparse}
                  AND modified_at >= ?
                ORDER BY modified_at DESC
                LIMIT ?
                """,
                (cutoff, max(1, int(limit))),
            ).fetchall()
            return [row[0] for row in rows]
    except Exception as e:
        app_logger.error(f"Metron refresh could not list candidates: {e}")
        return []


def _resolve_metron_issue(api, file_path: str, existing: Dict[str, Any]):
    """Identify the Metron issue behind an already-tagged file.

    ``<MetronId>`` is written by ``generate_comicinfo_xml``, but files tagged
    before that tag existed only carry the Metron ``Notes`` line, whose resource
    URL is a slug rather than an id -- those fall back to a lookup by the
    folder's cvinfo series id and the file's issue number.

    Returns:
        ``(issue_id, payload)``. ``payload`` is the already-fetched issue data
        when the fallback lookup had to fetch it anyway (it goes through
        ``get_issue_metadata``, so it is live, not cached) and None otherwise.
        ``(None, None)`` when the file wasn't tagged from Metron or the issue
        can't be identified.
    """
    raw = str(existing.get("MetronId") or "").strip()
    if raw:
        try:
            return int(raw), None
        except (TypeError, ValueError):
            pass

    notes = str(existing.get("Notes") or "")
    if "metron" not in notes.lower():
        return None, None

    number = str(existing.get("Number") or "").strip()
    if not number:
        return None, None

    from models import metron
    from models.comicvine import find_cvinfo_in_folder

    cvinfo_path = find_cvinfo_in_folder(os.path.dirname(file_path))
    if not cvinfo_path:
        return None, None
    series_id = metron.parse_cvinfo_for_metron_id(cvinfo_path)
    if not series_id:
        return None, None

    issue_data = metron.get_issue_metadata(api, series_id, number)
    if not issue_data:
        return None, None
    try:
        return int(metron._get_attr(issue_data, "id", None)), issue_data
    except (TypeError, ValueError):
        return None, None


def _is_metron_tagged(existing: Dict[str, Any]) -> bool:
    """True when the file's Notes says Metron wrote its metadata.

    A ``<MetronId>`` alone is not enough: a re-tag from another provider merges
    by default and carries that tag forward, and this sweep overwrites.
    """
    from core.comicinfo import provider_from_notes

    return provider_from_notes(existing.get("Notes")) == "metron"


def _changed_tags(existing: Dict[str, Any], metadata: Dict[str, Any]) -> List[str]:
    """ComicInfo tags the fresh Metron record would change in the file.

    Both sides are read back through the same XML reader, so a value the
    writer normalises does not count as a difference. ``Notes`` is ignored (it
    carries the ``modified`` stamp, which always differs), and a tag Metron
    leaves blank is not a change: the write carries the file's value forward.
    """
    from core.comicinfo import generate_comicinfo_xml, read_comicinfo_xml

    fresh = read_comicinfo_xml(generate_comicinfo_xml(metadata)) or {}
    changed = []
    for tag, value in fresh.items():
        # Only what Metron itself supplied: the writer defaults LanguageISO and
        # Manga, and a default is not a change to the record.
        if tag == "Notes" or metadata.get(tag) in (None, ""):
            continue
        new = str(value if value is not None else "").strip()
        if new and new != str(existing.get(tag) or "").strip():
            changed.append(tag)
    return changed


def backfill_file(
    api,
    file_path: str,
    dry_run: bool = False,
    issue_id: Optional[int] = None,
    feed_modified: Optional[str] = None,
) -> str:
    """Bring one file up to date with its Metron record, if the record moved.

    Args:
        api: Metron client
        file_path: Path to the CBZ
        dry_run: Report what would change without writing
        issue_id: Metron issue id when the caller already knows it (the
            changed-record pass joins on ``ci_metronid``, so it does). The
            archive is still read: the index can be stale.
        feed_modified: The record's ``modified`` as the changed-issues feed
            reported it. Given: the file is fetched only if that is newer than
            its own stamp. Not given (the sparse pass): Metron is asked with a
            conditional request, at most once every ``SPARSE_RECHECK_DAYS``.

    Returns one of ``'updated'``, ``'unchanged'`` (Metron was asked and there
    is nothing to write), ``'skipped'`` (no request made), ``'error'``.
    """
    from core.comicinfo import (
        notes_modified,
        parse_provider_timestamp,
        read_comicinfo_from_zip,
    )
    from core.database import get_metron_issue_checks, record_metron_issue_check

    try:
        if not os.path.isfile(file_path):
            return "skipped"

        existing = read_comicinfo_from_zip(file_path) or {}
        if not existing or not _is_metron_tagged(existing):
            return "skipped"

        stamp = notes_modified(existing.get("Notes"))
        feed_time = parse_provider_timestamp(feed_modified) if feed_modified else None
        if stamp and feed_time and feed_time <= stamp:
            # The file was written from this state of the record, or a newer one.
            return "skipped"

        issue = None
        if not issue_id:
            issue_id, issue = _resolve_metron_issue(api, file_path, existing)
        if not issue_id:
            return "skipped"

        from models import metron

        if issue is None and feed_modified:
            # The feed says it changed; no need to ask whether it did.
            issue = metron.fetch_issue_detail(
                api, issue_id, context="(metadata refresh)"
            )
        elif issue is None:
            _, checked_at = get_metron_issue_checks([issue_id]).get(
                int(issue_id), ("", 0.0)
            )
            if time.time() - checked_at < SPARSE_RECHECK_DAYS * 86400:
                return "skipped"
            issue = metron.fetch_issue_if_modified(
                api, issue_id, since=stamp, context="(metadata refresh)"
            )
            if issue is metron.NOT_MODIFIED:
                if not dry_run:
                    record_metron_issue_check(issue_id, None)
                return "unchanged"
        if issue is None:
            return "error"

        seen = feed_modified or str(metron._get_attr(issue, "modified", "") or "")
        metadata = metron.map_to_comicinfo(issue)
        changed = _changed_tags(existing, metadata)
        if not changed:
            # Leave the file untouched so its mtime stays put. Remember the
            # state looked at, or the feed re-offers it every night.
            if not dry_run:
                record_metron_issue_check(issue_id, seen)
            return "unchanged"

        if dry_run:
            return "updated"

        from core.comicinfo import generate_comicinfo_xml
        from core.database import update_file_index_from_comicinfo
        from models.comicvine import add_comicinfo_to_archive

        xml_content = generate_comicinfo_xml(metadata)
        # merge_existing (the default) matters here: Metron's tags replace the
        # file's, and tags Metron doesn't supply are carried forward.
        if not add_comicinfo_to_archive(file_path, xml_content):
            return "error"

        update_file_index_from_comicinfo(file_path, metadata)
        record_metron_issue_check(issue_id, seen)
        app_logger.info(
            f"Metron refresh: updated {os.path.basename(file_path)} "
            f"(issue {issue_id}: {', '.join(sorted(changed))})"
        )
        return "updated"
    except Exception as e:
        app_logger.error(f"Metron refresh failed for {file_path}: {e}")
        return "error"


def _lookback_start(days: int) -> str:
    """The ``YYYY-MM-DD`` lower bound for the changed-record pass.

    Normally the previous run's start time, so each sweep asks only about what
    happened since. Clamped to ``MAX_LOOKBACK_DAYS`` -- a container that has been
    off for a year must not ask Metron for a year of edits in one paged call.
    """
    from core.database import get_user_preference

    try:
        last_run = float(get_user_preference(LAST_RUN_KEY) or 0)
    except (TypeError, ValueError):
        last_run = 0.0

    now = time.time()
    since = last_run or (now - max(1, int(days)) * 86400)
    since = max(since, now - MAX_LOOKBACK_DAYS * 86400)
    return time.strftime("%Y-%m-%d", time.localtime(since))


def _changed_record_work(api, days: int, summary: Dict[str, Any]):
    """Files whose Metron record has been edited since the last sweep.

    Returns a list of ``(path, issue_id, feed_modified)``. Empty when Metron
    reports nothing, when the library owns none of what changed, when every
    change has already been looked at, or -- right after the migration that
    added the column -- while ``ci_metronid`` is still being backfilled by the
    metadata scanner.
    """
    from core.database import find_files_by_metron_ids, get_metron_issue_checks
    from models import metron

    since_date = _lookback_start(days)
    summary["since"] = since_date

    changed = metron.list_issues_modified_since(
        api, since_date, context="(metadata refresh)"
    )
    summary["changed_issues"] = len(changed)
    if not changed:
        return []

    matches = find_files_by_metron_ids(changed.keys())
    # A record whose edit changed nothing ComicInfo carries keeps its old Notes
    # stamp, so the feed offers it again every night of the window.
    seen = get_metron_issue_checks(matches.keys())
    work = [
        (path, issue_id, changed[issue_id])
        for issue_id, paths in matches.items()
        if not (changed[issue_id] and seen.get(issue_id, ("", 0))[0] == changed[issue_id])
        for path in paths
    ]
    summary["matched_files"] = len(work)
    app_logger.info(
        f"Metron refresh: {len(changed)} issue(s) changed on Metron since "
        f"{since_date}, {len(work)} file(s) in the library to look at"
    )
    return work


def run_credit_backfill(
    days: int = DEFAULT_DAYS,
    limit: int = DEFAULT_LIMIT,
    dry_run: bool = False,
    app=None,
    on_progress=None,
) -> Dict[str, Any]:
    """Refresh Metron-tagged files whose Metron record has moved on.

    Runs the two passes described in the module docstring -- issues Metron has
    edited since the last sweep, then recently written files that look
    unfinished -- over one shared fetch budget.

    Args:
        days: Window for the sparse pass, and the first run's lookback.
        limit: Maximum number of files to fetch from Metron in one run.
        dry_run: Report what would change without writing anything. Also leaves
            the last-run marker alone, so the live run that follows covers the
            same ground.
        app: Flask app to read Metron credentials from (defaults to
            ``current_app``, so a scheduled caller should pass it explicitly).
        on_progress: Optional ``(current, total, filename)`` callback, invoked
            once per file. Metron pacing means a full run takes minutes, so the
            manual trigger needs something to report while it works.

    Returns:
        Summary counts plus ``stopped_early`` when the run hit its fetch budget
        or Metron's daily quota before reaching the end of the candidate list.
    """
    from models import metron

    started_at = time.time()
    summary = {
        "checked": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "errors": 0,
        "changed_issues": 0,
        "matched_files": 0,
        "stopped_early": False,
        "dry_run": bool(dry_run),
    }

    api = metron.get_flask_api(app)
    if not api:
        app_logger.info("Metron refresh skipped: Metron API not configured")
        summary["skipped_reason"] = "metron-unavailable"
        return summary

    # Pass 1: what Metron says changed.
    work = _changed_record_work(api, days, summary)

    # Pass 2: recently written files that look unfinished. Catches the
    # stale-cache case, where our copy of the record was out of date when the
    # file was tagged, and a night the feed call failed.
    seen = {path for path, _, _ in work}
    scan_limit = min(MAX_SCAN, max(1, int(limit)) * SCAN_MULTIPLIER)
    work += [
        (path, None, None)
        for path in find_sparse_files(days=days, limit=scan_limit)
        if path not in seen
    ]

    if not work:
        app_logger.info("Metron refresh: nothing to check")
        _mark_run_complete(started_at, dry_run, summary)
        return summary

    app_logger.info(
        f"Metron refresh: examining {len(work)} file(s)"
        + (" (dry run)" if dry_run else "")
    )

    for file_path, issue_id, feed_modified in work:
        # Only files we actually fetch for count against the budget; a file
        # skipped without touching Metron costs nothing but a zip open.
        fetched = summary["updated"] + summary["unchanged"] + summary["errors"]
        if fetched >= limit:
            summary["stopped_early"] = True
            app_logger.info(f"Metron refresh stopped early: reached {limit} fetches")
            break

        # A spent daily quota makes every remaining fetch a no-op; stop rather
        # than churn through hundreds of files that cannot succeed.
        if metron.daily_limit_reached():
            summary["stopped_early"] = True
            app_logger.info("Metron refresh stopped early: Metron daily limit reached")
            break

        # Same reasoning for rejected credentials, only more so: those fetches
        # would not merely fail, they would be the requests that get the user
        # blocked by Metron.
        if metron.auth_blocked():
            summary["stopped_early"] = True
            app_logger.info(
                "Metron refresh stopped early: Metron authentication is blocked"
            )
            break

        summary["checked"] += 1
        if on_progress is not None:
            try:
                on_progress(summary["checked"], len(work), os.path.basename(file_path))
            except Exception:
                pass
        outcome = backfill_file(
            api,
            file_path,
            dry_run=dry_run,
            issue_id=issue_id,
            feed_modified=feed_modified,
        )
        if outcome == "updated":
            summary["updated"] += 1
        elif outcome == "unchanged":
            summary["unchanged"] += 1
        elif outcome == "error":
            summary["errors"] += 1
        else:
            summary["skipped"] += 1

    _mark_run_complete(started_at, dry_run, summary)

    app_logger.info(
        f"Metron refresh complete: {summary['checked']} checked, "
        f"{summary['updated']} updated, {summary['unchanged']} unchanged on "
        f"Metron, {summary['skipped']} skipped, {summary['errors']} errors"
        + (" (dry run)" if dry_run else "")
    )
    return summary


def _mark_run_complete(started_at: float, dry_run: bool, summary: Dict[str, Any]) -> None:
    """Move the changed-record cursor forward, if this run earned it.

    Not after a dry run, and not after one that stopped on its budget: the
    window has to be re-listed next time or the changes it didn't reach would
    never be looked at again.

    The marker is set a day behind the run's own start. The filter is
    date-granular, so that is one extra page in exchange for covering a run
    whose list call failed -- which is indistinguishable from a run where
    nothing had changed.
    """
    if dry_run or summary.get("stopped_early"):
        return
    try:
        from core.database import set_user_preference

        set_user_preference(LAST_RUN_KEY, started_at - 86400, category="metadata")
    except Exception as e:
        app_logger.warning(f"Could not record metadata refresh run time: {e}")
