"""
Usenet download orchestration (PR 2).

Wires the download-client and indexer building blocks into the download
flow: search enabled indexers for a wanted issue, score results with the
existing GetComics scorer, submit the winner to the active download
client, and — once the client reports completion — move the finished
comic file(s) into the WATCH folder so the existing monitor pipeline
imports them.

This module never touches ``api.py``. It reads the WATCH path via
``core.config`` (the same source ``api.py`` uses) and lands files there;
the folder monitor handles convert/rename/import from that point on.
"""
import os
import threading
import time
import uuid

from core.app_logging import app_logger
from core.log_redact import redact_url
from core.version import CLU_USER_AGENT

# Comic/container extensions we hand off to the WATCH pipeline.
_COMIC_EXTS = {".cbz", ".cbr", ".cbt", ".pdf", ".zip", ".rar"}

# How often the completion poller runs while idle (winding down before exit).
_POLL_INTERVAL = 15
# Faster cadence while jobs are active, so cached progress stays fresh without
# hammering the download client (two calls per client per round).
_ACTIVE_POLL_INTERVAL = 5

# In-memory tracking of submitted Usenet jobs, keyed by our download_id.
# Each value: {client_type, client_id, filename, status, error, series, issue,
# percent, stage, bytes_total, bytes_downloaded}. The last four are cached by
# the poller from the client's live queue for the status page.
usenet_downloads: dict = {}
_jobs_lock = threading.Lock()
_poller_thread = None
_poller_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def get_source_priority() -> list:
    """Return the ordered download-source list (default GetComics only).

    Thin wrapper over :func:`models.download_sources.get_source_priority`,
    kept here so existing callers and tests importing it from this module
    keep working.
    """
    from models.download_sources import get_source_priority as _get

    return _get()


def usenet_enabled_and_configured() -> bool:
    """True if Usenet is a source AND a client is active AND an indexer is enabled."""
    if "usenet" not in get_source_priority():
        return False
    try:
        from core.database import get_active_download_client, get_enabled_indexers

        return bool(get_active_download_client()) and bool(get_enabled_indexers())
    except Exception:
        return False


def usenet_precedes_getcomics() -> bool:
    """True if 'usenet' ranks before 'getcomics' in the source priority."""
    from models.download_sources import source_rank

    return source_rank("usenet") < source_rank("getcomics")


def _watch_dir() -> str:
    """Resolve the WATCH staging path the same way api.py does."""
    try:
        from core.config import get_watch_dir

        watch = get_watch_dir()
        if watch:
            return watch
    except Exception:
        pass
    # Unset means the documented default, which is what the settings page shows.
    return "/downloads/temp"


# ---------------------------------------------------------------------------
# Search + scoring
# ---------------------------------------------------------------------------

def search_usenet_for_issue(
    series_name,
    issue_num,
    issue_year=None,
    series_volume=None,
    series_year=None,
    publisher_name=None,
    search_variants=None,
    series_aliases=None,
    limit=100,
    collected_series=None,
):
    """Search enabled indexers for an issue and score the results.

    Returns a dict with ``chosen`` ((result, score) or None), ``tier``,
    ``best_accept``, ``best_fallback`` and ``all_results`` (scored dicts),
    mirroring the GetComics engine's decision shape.
    """
    from core.database import get_enabled_indexers
    from models.getcomics import score_result, accept_result, better_accept, better_fallback
    from models.indexers import IndexerConfig, IndexerType, get_indexer_impl

    queries = _build_queries(series_name, issue_num)

    raw_results = []
    errors = []
    seen = set()
    for idx in get_enabled_indexers():
        name = idx.get("name", "")
        try:
            cfg = IndexerConfig(
                name=name,
                url=idx.get("url", ""),
                api_key=idx.get("api_key"),
                categories=idx.get("categories"),
                enabled=idx.get("enabled", True),
            )
            impl = get_indexer_impl(
                IndexerType(idx.get("indexer_type", "newznab")), cfg
            )
            found_any = False
            for q in queries:
                found = impl.search(q, limit=limit, indexer_id=idx.get("id", 0))
                for r in found:
                    key = r.nzb_url or r.guid or r.title
                    if key in seen:
                        continue
                    seen.add(key)
                    raw_results.append(r)
                    found_any = True
            if not found_any and getattr(impl, "last_error", None):
                errors.append(f"{name}: {redact_url(impl.last_error)}")
        except Exception as e:
            app_logger.error(f"Indexer search failed for {name}: {redact_url(e)}")
            errors.append(f"{name}: {redact_url(e)}")

    app_logger.info(
        f"Usenet search {series_name} #{issue_num}: tried {queries} -> "
        f"{len(raw_results)} unique result(s)"
        + (f"; errors: {errors}" if errors else "")
    )

    accept_pick = None  # (result, score, year_matched), see better_accept
    best_fallback = None
    single_found = False
    scored = []

    for r in raw_results:
        details = score_result(
            r.title, series_name, issue_num, issue_year,
            accept_variants=search_variants,
            series_volume=series_volume,
            volume_year=series_year,
            publisher_name=publisher_name,
            series_aliases=series_aliases,
            collected_series=collected_series,
        )
        score, is_range, series_match, issue_matched = (
            details.score, details.range_contains_target,
            details.series_match, details.issue_matched)
        decision = accept_result(
            score, is_range, series_match, single_issue_found=single_found
        )
        # Usenet releases rarely carry a '#' issue marker, so a wrong single
        # issue can still clear the score threshold on series+year alone. Only
        # auto-accept a direct match when the target issue was positively
        # confirmed; range packs (FALLBACK) legitimately have no single confirm.
        if decision == "ACCEPT" and not issue_matched:
            decision = "REJECT"
        scored.append({
            "title": r.title,
            "nzb_url": r.nzb_url,
            "indexer_id": r.indexer_id,
            "indexer_name": r.indexer_name,
            "size": r.size,
            "score": score,
            "decision": decision,
        })
        if decision == "ACCEPT":
            # A dated release beats an undated one whatever they score: the
            # result set holds every volume's issue of this number (#876).
            accept_pick = better_accept(accept_pick, r, score, details.year_matched)
            single_found = True
        elif decision == "FALLBACK":
            best_fallback = better_fallback(best_fallback, r, score)

    best_accept = accept_pick[:2] if accept_pick else None
    chosen = best_accept or best_fallback
    return {
        "chosen": chosen,
        "tier": "direct match" if best_accept else ("range fallback" if best_fallback else None),
        "best_accept": best_accept,
        "best_fallback": best_fallback,
        "all_results": scored,
        "errors": errors,
    }


def _build_queries(series_name, issue_num) -> list:
    """Build indexer query variants for a series/issue.

    Shared with the DC++ search — see
    :func:`models.download_sources.build_queries`.
    """
    from models.download_sources import build_queries

    return build_queries(series_name, issue_num)


# ---------------------------------------------------------------------------
# Submission + completion tracking
# ---------------------------------------------------------------------------

def _fetch_nzb(url):
    """Download an NZB from ``url``; return bytes if it looks like an NZB, else None."""
    try:
        import requests

        resp = requests.get(url, headers={"User-Agent": CLU_USER_AGENT}, timeout=30)
        if resp.status_code != 200 or not resp.content:
            app_logger.warning(f"Usenet: NZB fetch HTTP {resp.status_code} for {redact_url(url)}")
            return None
        head = resp.content.lstrip()[:256].lower()
        if b"<?xml" in head or b"<nzb" in head:
            return resp.content
        app_logger.warning(
            f"Usenet: fetched URL did not return an NZB (looks like a page): {redact_url(url)}"
        )
        return None
    except Exception as e:
        app_logger.error(f"Usenet: NZB fetch failed for {redact_url(url)}: {redact_url(e)}")
        return None


def _make_filename(series_name, issue_num, chosen_result, tier) -> str:
    """Build the destination filename (range packs keep the release title)."""
    if tier == "range fallback":
        raw = chosen_result.title
    else:
        raw = f"{series_name} {issue_num}"
    return raw.replace("/", "-").replace("\\", "-").replace("#", "").strip() + ".cbz"


def _job_name(filename) -> str:
    """Strip the comic extension off a filename before handing it to the client.

    NZB clients name the job — and therefore the completed *folder* — after the
    name we submit. Submitting "Heavy Metal 5.cbz" makes the client create a
    directory called ``Heavy Metal 5.cbz`` holding the real comic, which the
    WATCH pipeline then treats as a comic file (wrong series folder in TARGET,
    a ".cbz" directory in the library). The job name must stay extension-free.
    """
    base, ext = os.path.splitext(filename or "")
    if base and ext.lower() in _COMIC_EXTS | {".nzb"}:
        return base
    return filename or ""


def try_download_for_issue(
    series_name,
    issue_num,
    *,
    issue_year=None,
    series_volume=None,
    series_year=None,
    publisher_name=None,
    search_variants=None,
    series_aliases=None,
    dry_run=False,
    collected_series=None,
):
    """Search Usenet for an issue and (unless dry_run) submit the best match.

    Returns a dict describing the outcome: ``status`` (no_results/no_match/
    pack_skipped/match_found/submitted/submit_failed), ``chosen`` (None or a
    summary dict; set for pack_skipped too, naming the pack that was skipped),
    ``all_results`` (scored), and ``download_id`` when submitted.
    """
    res = search_usenet_for_issue(
        series_name, issue_num,
        issue_year=issue_year,
        series_volume=series_volume,
        series_year=series_year,
        publisher_name=publisher_name,
        search_variants=search_variants,
        series_aliases=series_aliases,
        collected_series=collected_series,
    )
    out = {
        "source": "usenet",
        "chosen": None,
        "submitted": False,
        "download_id": None,
        "all_results": res["all_results"],
        "status": "no_results" if not res["all_results"] else "no_match",
    }
    chosen = res["chosen"]
    if not chosen:
        return out

    result, score = chosen
    filename = _make_filename(series_name, issue_num, result, res["tier"])
    out["chosen"] = {
        "title": result.title,
        "nzb_url": result.nzb_url,
        "indexer_name": result.indexer_name,
        "score": score,
        "tier": res["tier"],
        "filename": filename,
    }
    # A range pack stands in for the one issue only with Download Packs on.
    from core.config import is_download_packs_enabled
    if res["tier"] == "range fallback" and not is_download_packs_enabled():
        app_logger.info(
            f"Usenet: skipped pack {result.title} for {series_name} #{issue_num}: "
            "Download Packs is off"
        )
        out["status"] = "pack_skipped"
        return out
    out["status"] = "match_found"
    if dry_run:
        return out

    download_id = grab_nzb(result.nzb_url, filename, series=series_name, issue=issue_num)
    out["submitted"] = bool(download_id)
    out["download_id"] = download_id
    out["status"] = "submitted" if download_id else "submit_failed"
    return out


def grab_nzb(nzb_url, filename, series=None, issue=None):
    """Submit an NZB URL to the active download client and start tracking.

    Returns the tracking ``download_id`` on success, or None on failure.
    """
    from core.database import get_active_download_client
    from models.download_clients import get_download_client_by_name, DownloadClientConfig

    active = get_active_download_client()
    if not active:
        app_logger.warning("Usenet grab requested but no active download client")
        return None

    client_type = active["client_type"]
    cfg = active["config"] or {}
    client = get_download_client_by_name(client_type, DownloadClientConfig.from_dict(cfg))

    # Fetch the NZB ourselves and submit the real content. This is more reliable
    # than handing the client a URL to fetch (some clients/versions fetch poorly,
    # and an indexer <link> can be a details page rather than the NZB). Falls back
    # to the URL if the fetch doesn't yield an NZB.
    payload = _fetch_nzb(nzb_url) or nzb_url

    result = client.add_nzb(payload, _job_name(filename))
    if not result.success:
        app_logger.error(f"Usenet grab failed ({client_type}): {redact_url(result.error)}")
        return None

    download_id = str(uuid.uuid4())
    with _jobs_lock:
        usenet_downloads[download_id] = {
            "client_type": client_type,
            "client_id": result.client_id,
            "filename": filename,
            "status": "downloading",
            "error": None,
            "series": series,
            "issue": issue,
            "percent": 0,
            "stage": "Queued",
            "bytes_total": None,
            "bytes_downloaded": None,
        }
    app_logger.info(
        f"Submitted NZB to {client_type} for {filename} (client_id={result.client_id})"
    )
    _ensure_poller()
    return download_id


def get_usenet_downloads() -> list:
    """Return a snapshot of tracked Usenet downloads (for status display)."""
    with _jobs_lock:
        return [dict(download_id=k, **v) for k, v in usenet_downloads.items()]


def clear_usenet_jobs(statuses) -> int:
    """Drop tracked jobs whose status is in ``statuses``. Returns the count.

    Nothing else ever removes a Usenet job: ``_set_status`` only relabels, so
    a finished row -- ``complete`` as much as ``complete_no_move`` -- sat on
    the status page until the container restarted. There is no ledger here (a
    Usenet job is re-derived from the client's own queue on restart), so this
    is purely an in-memory forget.
    """
    wanted = frozenset(statuses)
    with _jobs_lock:
        doomed = [k for k, v in usenet_downloads.items()
                  if v.get("status") in wanted]
        for k in doomed:
            usenet_downloads.pop(k, None)
    return len(doomed)


def _ensure_poller():
    """Start the completion poller thread if it isn't already running."""
    global _poller_thread
    with _poller_lock:
        if _poller_thread is not None and _poller_thread.is_alive():
            return
        _poller_thread = threading.Thread(
            target=_poll_loop, name="usenet-poller", daemon=True
        )
        _poller_thread.start()


def _pending_jobs():
    with _jobs_lock:
        return {k: dict(v) for k, v in usenet_downloads.items()
                if v["status"] == "downloading"}


def _poll_loop():
    """Poll the active client until all jobs reach a terminal state.

    Each round fetches the client's queue (live progress) and history
    (terminal state) once per client type, caches live percent/stage/bytes on
    active jobs for the status page, and imports completed downloads.
    """
    idle_rounds = 0
    while True:
        pending = _pending_jobs()
        if not pending:
            idle_rounds += 1
            if idle_rounds >= 2:
                return
            time.sleep(_POLL_INTERVAL)
            continue
        idle_rounds = 0

        # Group pending jobs by client type; fetch each client's queue+history once.
        statuses = {}
        for job in pending.values():
            ct = job["client_type"]
            if ct not in statuses:
                statuses[ct] = _statuses_for(ct)

        for download_id, job in pending.items():
            status = (statuses.get(job["client_type"]) or {}).get(str(job["client_id"]))
            if status is None:
                continue  # not yet visible in queue or history
            if status.status == "complete":
                imported = _import_completed(status.storage_path, job["filename"])
                _set_status(download_id, "complete" if imported else "complete_no_move",
                            percent=100)
            elif status.status == "failed":
                _set_status(download_id, "failed", error="Download failed at client")
            else:
                # Still active — cache live progress for the status page.
                _update_progress(download_id, status)

        time.sleep(_ACTIVE_POLL_INTERVAL)


def _statuses_for(client_type):
    """Return a merged {client_id: DownloadStatus} for a client type, or {}.

    Combines the live queue (active items with progress/stage/bytes) with
    history (terminal state); history wins so a completed/failed item is not
    masked by a stale queue entry.
    """
    try:
        from core.database import get_download_client_config
        from models.download_clients import (
            get_download_client_by_name, DownloadClientConfig,
        )

        cfg = get_download_client_config(client_type)
        if not cfg:
            return {}
        client = get_download_client_by_name(
            client_type, DownloadClientConfig.from_dict(cfg)
        )
        merged = {}
        for q in client.get_queue():
            merged[q.client_id] = q
        for h in client.get_history():
            merged[h.client_id] = h
        return merged
    except Exception as e:
        app_logger.error(f"Usenet status fetch failed for {client_type}: {redact_url(e)}")
        return {}


def _update_progress(download_id, status):
    """Cache live percent/stage/bytes from a DownloadStatus onto a job."""
    with _jobs_lock:
        job = usenet_downloads.get(download_id)
        if job is None:
            return
        job["percent"] = status.percent
        job["stage"] = status.stage
        job["bytes_total"] = status.bytes_total
        job["bytes_downloaded"] = status.bytes_downloaded


def _set_status(download_id, status, error=None, percent=None):
    with _jobs_lock:
        job = usenet_downloads.get(download_id)
        if job is not None:
            job["status"] = status
            job["error"] = error
            if percent is not None:
                job["percent"] = percent
        filename = job.get("filename") if job is not None else None

    # Outside the lock: a notification must never be sent while holding it.
    # _set_status is only ever called with a terminal status, so this fires
    # exactly once per job.
    _notify_terminal_status(status, filename, error, "Usenet")
    _record_run_outcome(download_id, status, error)
    _request_wanted_sweep(status, "Usenet")


def _request_wanted_sweep(status, source):
    """Ask for the TARGET wanted scan once WATCH has drained (#863).

    Nothing else does: the scan's only other automatic trigger is api.py's
    in-process download path, so a file landed by this poller sat in TARGET,
    still Wanted, until the user scanned by hand. ``complete_no_move`` asks
    too -- that is the layout where the client completes straight into a
    monitored folder, and the file still needs filing. Never raises.
    """
    if status not in ("complete", "complete_no_move"):
        return
    try:
        from core import wanted_sweep_trigger

        wanted_sweep_trigger.request_sweep_after_watch_drains(source)
    except Exception as e:
        app_logger.error(f"{source}: could not request the wanted scan: {e}")


def _record_run_outcome(download_id, status, error):
    """Write the outcome onto the run report's item (core/download_runs).

    Never raises; a no-op for a job no automatic run queued.
    """
    from core.download_runs import set_download_outcome

    set_download_outcome(download_id, status, detail=error if error else None)


def _notify_terminal_status(status, filename, error, source):
    """Thin wrapper over the shared notifier (see core.notifications).

    Imported lazily so this module keeps no import-time dependency on the
    notification stack.
    """
    from core.notifications import notify_download_terminal

    notify_download_terminal(status, filename, error=error, source=source)


def _import_completed(storage_path, filename, source="Usenet") -> bool:
    """Move completed comic file(s) from the client's storage into WATCH.

    Returns True if the file(s) are (or already are) in the pipeline. Returns
    False when the completed path is not accessible to CLU — in that case the
    client must be configured to complete directly into a monitored folder.

    Shared with the DC++ poller (``models/dcpp.py``); ``source`` only labels
    the log lines, since landing a finished file is protocol-agnostic.
    """
    watch = _watch_dir()
    if not watch or not os.path.isdir(watch):
        app_logger.error(f"{source} import: WATCH folder is not configured/accessible")
        return False
    if not storage_path:
        app_logger.warning(
            f"{source} import: no storage path for {filename}; relying on the client's "
            f"completed folder being a monitored path"
        )
        return False

    watch_abs = os.path.abspath(watch)
    src_abs = os.path.abspath(storage_path)

    if not os.path.exists(src_abs):
        app_logger.warning(
            f"{source} import: completed path {storage_path} is not accessible from CLU "
            f"(is it on a shared volume?) — relying on the monitored folder"
        )
        return False

    # Already inside WATCH -> the folder monitor will pick it up.
    if src_abs == watch_abs or src_abs.startswith(watch_abs + os.sep):
        return True

    moved = 0
    if os.path.isfile(src_abs):
        if os.path.splitext(src_abs)[1].lower() in _COMIC_EXTS:
            moved += _move_into_watch(src_abs, watch)
    else:
        for root, _dirs, files in os.walk(src_abs):
            for f in files:
                if os.path.splitext(f)[1].lower() in _COMIC_EXTS:
                    moved += _move_into_watch(os.path.join(root, f), watch)

    if moved:
        app_logger.info(f"{source} import: moved {moved} file(s) into WATCH for {filename}")
        return True
    app_logger.warning(f"{source} import: no comic files found under {storage_path}")
    return False


def _move_into_watch(src_file, watch) -> int:
    """Move a single file into WATCH with a unique name; return 1/0."""
    try:
        dest = _unique_path(os.path.join(watch, os.path.basename(src_file)))
        # move_file, not shutil.move: the client's completed folder is often
        # another mount, and shutil.move's copy2 reports a complete copy as a
        # failure when WATCH refuses utime/chmod (#582) -- leaving the copy in
        # WATCH and the import marked failed. move_file also copies to a hidden
        # sibling first, so the monitor never sees a half-written comic.
        from helpers import move_file
        move_file(src_file, dest)
        try:
            from helpers import match_parent_permissions
            match_parent_permissions(dest)
        except Exception:
            pass
        return 1
    except Exception as e:
        app_logger.error(f"Usenet import: failed to move {src_file}: {e}")
        return 0


def _unique_path(path) -> str:
    """Return ``path`` or a ' (n)'-suffixed variant that does not exist."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 1
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"
