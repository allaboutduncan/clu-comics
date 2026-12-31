"""
Downloads Blueprint

Provides routes for:
- GetComics search and download
- GetComics auto-download schedule
- Series sync schedule
- Weekly packs configuration, history, and status
"""

import os
import uuid
import threading
import time
from datetime import datetime, timedelta, date
from flask import Blueprint, request, jsonify, render_template
import core.app_state as app_state
from core.app_logging import app_logger
from core.database import (
    get_all_mapped_series,
    get_issues_for_series,
    get_manual_status_for_series,
    get_series_by_id,
)
from models.getcomics import (
    search_getcomics_for_issue,
    search_failure_detail,
    get_result_parts,
    select_parts_for_issue,
    is_pack_download,
    download_filename,
    score_getcomics_result,
    accept_result,
    better_fallback,
    rank_fallbacks,
    get_series_alias_list,
    select_download_url,
    PROVIDER_LABELS,
)
from helpers.collection import is_collected_series, match_issues_to_collection
from models.issue import IssueObj, SeriesObj
from core.settings import get_setting, get_list

downloads_bp = Blueprint('downloads', __name__)


# =============================================================================
# Pages
# =============================================================================

@downloads_bp.route('/weekly-packs')
def weekly_packs():
    """
    Weekly Packs page - configure automated weekly pack downloads from GetComics.
    """
    from core.database import get_weekly_packs_config

    config = get_weekly_packs_config()
    history = _weekly_pack_history_with_live_status(limit=20)

    # The stored pack time is UTC, like every other schedule time, so this page
    # needs the offset holder to convert its time input the same way.
    from core.database import get_user_preference
    from core.user_time import user_offset_label

    return render_template('weekly_packs.html',
                         config=config,
                         history=history,
                         timezone=get_user_preference("timezone", default="UTC"),
                         timezone_label=user_offset_label())


def _weekly_pack_history_with_live_status(limit=20):
    """Weekly pack history, trued up against live download progress.

    The stored status is only a mirror of api.download_progress, so it can be
    frozen at 'queued'/'downloading' (restart, cancellation, cleared entry).
    Reconcile first — which heals the rows in the DB — then overlay the live
    percentage for downloads that are genuinely in flight.
    """
    from core.database import get_weekly_packs_history
    from core.download_utils import (
        apply_live_weekly_pack_status,
        reconcile_weekly_pack_history,
    )

    try:
        reconcile_weekly_pack_history()
    except Exception as e:
        app_logger.error(f"Weekly pack reconciliation failed: {e}")

    return apply_live_weekly_pack_status(get_weekly_packs_history(limit))


# =============================================================================
# GetComics Search & Download
# =============================================================================

def _query_mentions_series(query, series_name, aliases):
    """True when ``query`` still refers to ``series_name`` (or one of its aliases).

    The modal seeds the query box from the clicked row but leaves the user free
    to retype it. If they search a different series, the page-level
    series/issue context goes stale — scoring against it would REJECT every
    result and collapse the whole list, which is worse than not scoring at all.
    So scoring is gated on the query and the context still agreeing.

    Aliases matter here: series.html seeds the query with the first configured
    alias rather than the canonical name, so a canonical "2000 AD" is not a
    substring of the alias-seeded query "2000AD 100 2024".
    """
    from models.getcomics import normalize_series_for_compare

    haystack = normalize_series_for_compare(query)
    if not haystack:
        return False
    for name in [series_name] + list(aliases or []):
        needle = normalize_series_for_compare(name or "")
        if needle and needle in haystack:
            return True
    return False


@downloads_bp.route('/api/getcomics/search')
def api_getcomics_search():
    """Search getcomics.org for comics, scored against the wanted issue.

    GetComics returns raw page hits in site order, which puts spin-offs above
    the series being searched for ("TMNT - Nightwatcher #3" before "TMNT #3").
    When the caller supplies the issue context, every result is run through the
    same scorer the auto-download uses so the modal ranks them the way the
    scheduler would, and the response mirrors /api/usenet/search: each result
    carries ``score`` and ``decision``, best first.

    Without that context (a bare ``q``, or a query the user retyped to a
    different series) the response keeps its original unscored shape, flagged
    by ``scored: false``.
    """
    from models.getcomics import search_getcomics
    from models.download_sources import as_year

    query = request.args.get('q', '')
    if not query:
        return jsonify({"success": False, "error": "Query required"}), 400

    series_name = (request.args.get('series') or '').strip()
    issue_num = str(request.args.get('issue') or '').strip()
    issue_year = as_year(request.args.get('issue_year'))
    series_volume = request.args.get('series_volume') or None

    try:
        results = search_getcomics(query)
        if not results and getattr(results, "failed", False):
            # Not an empty result list: the search could not be asked (#914).
            return jsonify({
                "success": False,
                "error": "GetComics search could not be completed"
                         + (" (rate limited, try again in a few minutes)"
                            if getattr(results, "rate_limited", False) else ""),
            }), 503

        series_aliases = get_series_alias_list(series_name) if series_name else []
        if not (series_name and _query_mentions_series(query, series_name, series_aliases)):
            return jsonify({"success": True, "scored": False, "results": results})

        search_variants = [v.lower() for v in get_list("VARIANT_TYPES")]

        scored = []
        for result in results:
            score, is_range, series_match = score_getcomics_result(
                result.get("title", ""), series_name, issue_num, issue_year,
                accept_variants=search_variants,
                series_volume=series_volume,
                series_aliases=series_aliases,
            )
            scored.append({
                "title": result.get("title", ""),
                "link": result.get("link", ""),
                "image": result.get("image", ""),
                "score": score,
                "range_contains_target": is_range,
                "series_match": series_match,
            })

        # Sort before deciding, unlike models/usenet.py which decides in scrape
        # order. `accept_result` threads `single_issue_found` so a range pack
        # only falls back once a single issue has been accepted — deciding in
        # scrape order would make that depend on how the site happened to
        # order its hits. For a list a human picks from, determinism wins.
        scored.sort(key=lambda r: r["score"], reverse=True)

        single_found = False
        for r in scored:
            r["decision"] = accept_result(
                r["score"], r["range_contains_target"], r["series_match"],
                single_issue_found=single_found,
            )
            if r["decision"] == "ACCEPT":
                single_found = True

        return jsonify({"success": True, "scored": True, "results": scored})
    except Exception as e:
        app_logger.error(f"Error searching getcomics: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/getcomics/download', methods=['POST'])
def api_getcomics_download():
    """Get the download links from a getcomics page and queue the downloads.

    A post split into several downloads (a range per part, #542) queues one
    download per part, each named after its part. When the caller names the
    ``issue`` it is after, only the part holding that issue is queued, as the
    sweep does -- someone missing #15 does not want the other 65 issues -- and
    nothing when no part holds it. ``download_id`` is the first of
    ``download_ids``.
    """
    # Imported lazily so tests can patch models.getcomics.get_download_parts.
    from models.getcomics import get_download_parts
    from api import download_queue, download_progress

    data = request.get_json() or {}
    page_url = data.get('url')
    filename = data.get('filename', 'comic.cbz')
    issue_num = str(data.get('issue') or '').strip()
    series_name = (data.get('series') or '').strip()

    if not page_url:
        return jsonify({"success": False, "error": "URL required"}), 400

    try:
        parts = get_download_parts(page_url)
        split = len(parts) > 1
        if issue_num and split:
            parts = select_parts_for_issue(parts, issue_num, series_name)
            if not parts:
                return jsonify({
                    "success": False,
                    "error": f"No part of this post is labelled with #{issue_num}. "
                             "Open the post to pick one.",
                }), 404

        # Get provider priority from config
        priority_str = get_setting("DOWNLOAD_PROVIDER_PRIORITY")

        download_ids = []
        for part in parts:
            (primary_provider, download_url), fallback_urls = select_download_url(
                part["links"], priority_str)
            if not download_url:
                if part["label"]:
                    app_logger.info(
                        f"No configured download provider for part: {part['label']}")
                continue
            part_filename = download_filename(part["label"]) if part["label"] else filename

            # Queue download using existing system
            download_id = str(uuid.uuid4())
            download_progress[download_id] = {
                'url': download_url,
                'progress': 0,
                'bytes_total': 0,
                'bytes_downloaded': 0,
                'status': 'queued',
                'filename': part_filename,
                'error': None,
                'provider': PROVIDER_LABELS.get(primary_provider),
                'manual_url': None,
            }
            task = {
                'download_id': download_id,
                'url': download_url,
                'dest_filename': part_filename,
                'internal': True,
                'fallback_urls': fallback_urls,
                # The provider priority already chose this link, so pass the key
                # through rather than letting api.py re-derive it from the resolved
                # URL — getcomics wraps every provider's button in an
                # indistinguishable /dls/ redirector.
                'provider': primary_provider,
                # Surfaced as the manual-download link if every mirror is
                # Cloudflare-protected — the post page lets the browser establish
                # the session/referrer the mirrors require.
                'page_url': page_url,
            }
            download_queue.put(task)
            download_ids.append(download_id)

        if not download_ids:
            return jsonify({"success": False, "error": "No download link found"}), 404

        return jsonify({"success": True, "download_id": download_ids[0],
                        "download_ids": download_ids, "split": split})
    except Exception as e:
        app_logger.error(f"Error downloading from getcomics: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/getcomics/download-status/<download_id>', methods=['GET'])
def api_getcomics_download_status(download_id):
    """Report the status of a queued getcomics download so the UI can poll it.

    When a download fails on a Cloudflare-protected mirror, `manual_url` holds
    the direct link the user can open in their browser to download manually.
    """
    from api import download_progress

    progress = download_progress.get(download_id)
    if progress is None:
        return jsonify({"success": False, "error": "Unknown download"}), 404

    return jsonify({
        "success": True,
        "download_id": download_id,
        "status": progress.get("status"),
        "progress": progress.get("progress"),
        "error": progress.get("error"),
        "manual_url": progress.get("manual_url"),
        "filename": progress.get("filename"),
        "provider": progress.get("provider"),
    })


def _run_wanted_simulation(limit, target_series_id, target_series_name):
    """Inline simulation logic — avoids importing app.py which has @app.template_filter."""
    simulation_results = []
    start_time = time.time()
    today = date.today().isoformat()

    mapped_series = get_all_mapped_series()

    # External source wiring (mirrors scheduled_getcomics_download). Only the
    # pre-GetComics sources matter here: the simulation never submits, so the
    # fallback sources have nothing to show.
    from models.download_sources import split_around_getcomics
    _pre_sources, _ = split_around_getcomics()

    # Download Packs (off by default) decides whether a pack may stand in for
    # one missing issue, as in the sweep.
    from core.config import is_download_packs_enabled
    packs_allowed = is_download_packs_enabled()

    # If target_series_id is set, filter to just that series
    if target_series_id:
        mapped_series = [s for s in mapped_series if s["id"] == target_series_id]

    # Bound the work: `limit` is the endpoint's safety cap on how many series to
    # simulate. Without it, a no-target run does a live GetComics search + page
    # scrape for every wanted issue of every mapped series, synchronously in the
    # request thread (multi-minute hangs). Count only series we actually simulate.
    from core.download_utils import issue_number_to_int, issue_release_date
    simulated_series = 0
    # Ranges the simulation would download, keyed by series id (two series can
    # share a name) — used to skip subsequent issues a range pack covers,
    # mirroring scheduled_getcomics_download.
    downloaded_ranges = {}
    for series in mapped_series:
        sid = series["id"]
        series_name = series.get("name", "")
        series_year = series.get("volume_year") or series.get("year_began")
        series_volume = series.get("volume")
        mapped_path = series.get("mapped_path")
        publisher_name = series.get("publisher_name")

        # Skip series the user isn't monitoring (NULL on legacy rows => on).
        if series.get("monitored") == 0:
            continue

        if not mapped_path:
            continue

        # GetComics search aliases for this series (e.g. "2000AD" for "2000 AD"),
        # loaded once and reused for each issue's search and scoring. Mirrors the
        # auto-download path in scheduled_getcomics_download.
        series_aliases = get_series_alias_list(series_name)

        issues = get_issues_for_series(sid)
        if not issues:
            continue

        # Stop once we've simulated `limit` eligible series (unless a specific
        # series was requested, in which case we always show all its issues).
        if not target_series_id:
            if simulated_series >= limit:
                break
            simulated_series += 1

        issue_objs = [IssueObj(i) for i in issues]
        series_obj = SeriesObj(series)
        # Mirrors scheduled_getcomics_download: a trade/hardcover series is
        # only satisfied by a collected edition (#730).
        collected_series = is_collected_series(series_name, issues)
        issue_status = match_issues_to_collection(mapped_path, issue_objs, series_obj)
        manual_status = get_manual_status_for_series(sid)

        for issue in issues:
            issue_num = str(issue.get("number", ""))
            status = issue_status.get(issue_num, {})
            # Mirrors scheduled_getcomics_download: store date, else cover
            # date; an issue with neither is not searched (#910).
            release_date = issue_release_date(issue)

            if status.get("found"):
                continue
            if issue_num in manual_status:
                continue
            if not release_date or release_date > today:
                continue

            # Skip issues covered by a range pack the simulation would download,
            # so the preview matches the real auto-download (which grabs the range
            # once and skips the rest) instead of re-searching every issue.
            issue_int = issue_number_to_int(issue_num)
            if issue_int is not None and any(
                rs <= issue_int <= re_ for rs, re_ in downloaded_ranges.get(sid, [])
            ):
                continue

            issue_year = int(release_date[:4])

            search_variants = [v.lower() for v in get_list("VARIANT_TYPES")]

            ctx_parts = [f"{series_name} #{issue_num}"]
            if series_volume:
                ctx_parts.insert(1, f"Vol {series_volume}")
            if issue_year:
                ctx_parts.append(str(issue_year))
            search_context = "[" + ", ".join(ctx_parts) + "]"

            # Higher-priority sources first (simulation): mirror the
            # auto-download preference — if a source ranked above GetComics
            # finds a match, show it and skip the GetComics search for this
            # issue.
            handled_by_pre_source = False
            for src_name, _src_label, src_try in _pre_sources:
                u = src_try(
                    series_name, issue_num,
                    issue_year=issue_year, series_volume=series_volume,
                    series_year=series_year, publisher_name=publisher_name,
                    search_variants=search_variants, series_aliases=series_aliases,
                    dry_run=True, collected_series=collected_series,
                )
                if u.get("status") == "match_found":
                    simulation_results.append({
                        "series": series_name, "issue": issue_num, "issue_year": issue_year,
                        "series_volume": series_volume, "search_context": search_context,
                        "source": src_name,
                        "best_accept": u.get("chosen"), "best_fallback": None,
                        "all_results": u.get("all_results", []), "status": "match_found",
                    })
                    handled_by_pre_source = True
                    break
            if handled_by_pre_source:
                continue

            results = search_getcomics_for_issue(
                publisher_name=publisher_name, include_unresolved_packs=packs_allowed,
                series_name=series_name,
                issue_num=issue_num,
                issue_year=issue_year,
                series_volume=series_volume,
                series_year=series_year,
                search_variants=search_variants,
                series_aliases=series_aliases,
                collected_series=collected_series,
            )
            # Same rule as the sweep: a search that could not be completed is
            # not "no results" (#914).
            search_failure = search_failure_detail(results)

            if not results:
                simulation_results.append({
                    "series": series_name, "issue": issue_num, "issue_year": issue_year,
                    "series_volume": series_volume, "search_context": search_context,
                    "search_params": {
                        "series_name": series_name, "issue_num": issue_num,
                        "issue_year": issue_year, "series_volume": series_volume,
                        "series_year": series_year, "search_variants": search_variants,
                    },
                    "best_accept": None, "best_fallback": None,
                    "all_results": [],
                    "status": "search_failed" if search_failure else "no_results",
                    "search_failure": search_failure,
                })
                continue

            best_accept = None
            best_fallback = None
            fallbacks = []
            single_found = False
            scored_results = []

            for result in results:
                score, is_range, series_match = score_getcomics_result(
                    result["title"], series_name, issue_num, issue_year,
                    accept_variants=search_variants,
                    series_volume=series_volume,
                    volume_year=series_year,
                    publisher_name=publisher_name,
                    series_aliases=series_aliases,
                    collected_series=collected_series,
                )
                decision = accept_result(score, is_range, series_match, single_issue_found=single_found)
                scored_results.append({
                    "title": result.get("title", ""),
                    "link": result.get("link", ""),
                    "download_url": result.get("download_url", ""),
                    "score": score, "decision": decision,
                    "range_contains_target": is_range, "series_match": series_match,
                })
                if decision == "ACCEPT":
                    if best_accept is None or score > best_accept[1]:
                        best_accept = (result, score)
                    single_found = True
                elif decision == "FALLBACK":
                    best_fallback = better_fallback(best_fallback, result, score)
                    fallbacks.append((result, score))

            candidates = [best_accept] if best_accept else rank_fallbacks(fallbacks)
            if candidates:
                tier = "direct match" if best_accept else "range fallback"
                priority_str = get_setting("DOWNLOAD_PROVIDER_PRIORITY")
                first_attempt = None
                for best_result, best_score in candidates:
                    # Only the part of a split post that holds this issue would be
                    # downloaded, and an unusable fallback gives way to the next
                    # (mirrors scheduled_getcomics_download). The sweep's hold on
                    # a recently queued pack is not applied, like its issue stamps.
                    parts = select_parts_for_issue(
                        get_result_parts(best_result), issue_num, series_name)
                    pack_skipped = not packs_allowed and any(
                        is_pack_download(p, tier) for p in parts)
                    download_url = None
                    for part in parts:
                        (_primary_provider, download_url), _fallback_urls = select_download_url(
                            part["links"], priority_str)
                        if download_url:
                            break
                    if download_url and not pack_skipped:
                        break
                    if first_attempt is None:
                        first_attempt = (best_result, best_score, parts,
                                         pack_skipped, download_url)
                else:
                    (best_result, best_score, parts,
                     pack_skipped, download_url) = first_attempt
                if not best_accept:
                    best_fallback = (best_result, best_score)
                if pack_skipped:
                    simulation_results.append({
                        "series": series_name, "issue": issue_num, "issue_year": issue_year,
                        "series_volume": series_volume, "search_context": search_context,
                        "search_params": {
                            "series_name": series_name, "issue_num": issue_num,
                            "issue_year": issue_year, "series_volume": series_volume,
                            "series_year": series_year, "search_variants": search_variants,
                        },
                        "best_accept": None, "best_fallback": None,
                        "skipped_pack": {
                            "title": best_result.get("title", ""),
                            "link": best_result.get("link", ""),
                            "score": best_score, "tier": tier,
                        },
                        "all_results": scored_results, "status": "pack_skipped",
                    })
                    continue
                if not parts:
                    # A split post with no part labelled with this issue: the
                    # sweep downloads nothing rather than a neighbouring part.
                    simulation_results.append({
                        "series": series_name, "issue": issue_num, "issue_year": issue_year,
                        "series_volume": series_volume, "search_context": search_context,
                        "search_params": {
                            "series_name": series_name, "issue_num": issue_num,
                            "issue_year": issue_year, "series_volume": series_volume,
                            "series_year": series_year, "search_variants": search_variants,
                        },
                        "best_accept": None, "best_fallback": None,
                        "unmatched_post": {
                            "title": best_result.get("title", ""),
                            "link": best_result.get("link", ""),
                            "score": best_score, "tier": tier,
                        },
                        "all_results": scored_results, "status": "no_part_matched",
                    })
                    continue
                # Record the range the sim would download so later issues it
                # covers are skipped. Of a split post only the chosen parts' own
                # ranges would be downloaded -- its title range is the whole post.
                if any(p["label"] is not None for p in parts):
                    downloaded_ranges.setdefault(sid, []).extend(
                        p["issue_range"] for p in parts if p.get("issue_range"))
                elif tier == "range fallback":
                    import re
                    rmatch = re.search(r'#(\d+)\s*[-–]\s*(\d+)', best_result.get("title", ""))
                    if rmatch:
                        downloaded_ranges.setdefault(sid, []).append(
                            (int(rmatch.group(1)), int(rmatch.group(2)))
                        )

                if best_accept:
                    best_accept_data = {
                        "result": {
                            "title": best_result.get("title", ""),
                            "link": best_result.get("link", ""),
                            "download_url": download_url,
                        },
                        "score": best_score, "tier": "direct match",
                    }
                else:
                    best_accept_data = None
                best_fallback_data = None
                if best_fallback:
                    best_fallback_data = {
                        "result": {
                            "title": best_fallback[0].get("title", ""),
                            "link": best_fallback[0].get("link", ""),
                            "download_url": None,
                        },
                        "score": best_fallback[1], "tier": "range fallback",
                    }
                simulation_results.append({
                    "series": series_name, "issue": issue_num, "issue_year": issue_year,
                    "series_volume": series_volume, "search_context": search_context,
                    "search_params": {
                        "series_name": series_name, "issue_num": issue_num,
                        "issue_year": issue_year, "series_volume": series_volume,
                        "series_year": series_year, "search_variants": search_variants,
                    },
                    "best_accept": best_accept_data, "best_fallback": best_fallback_data,
                    "all_results": scored_results, "status": "match_found",
                })
            else:
                simulation_results.append({
                    "series": series_name, "issue": issue_num, "issue_year": issue_year,
                    "series_volume": series_volume, "search_context": search_context,
                    "search_params": {
                        "series_name": series_name, "issue_num": issue_num,
                        "issue_year": issue_year, "series_volume": series_volume,
                        "series_year": series_year, "search_variants": search_variants,
                    },
                    "best_accept": None, "best_fallback": None,
                    "all_results": scored_results,
                    "status": "search_failed" if search_failure else "no_match",
                    "search_failure": search_failure,
                })

    return simulation_results


# =============================================================================
# Simulation
# =============================================================================

@downloads_bp.route('/api/getcomics/simulate', methods=['POST'])
def api_getcomics_simulate():
    """
    Run a dry-run simulation of GetComics wanted-issues search.

    Executes the full search/scoring flow across all tracked series' wanted
    issues, but skips actual downloads. Returns structured JSON showing:
    - What search parameters were used for each issue
    - What GetComics returned
    - How each result was scored
    - What the best match was and why

    Optionally filter to specific series or limit the number of series simulated.
    """
    data = request.get_json() or {}
    series_id = data.get('series_id')  # optional: simulate single series
    limit = data.get('limit', 10)      # max series to simulate (safety limit)

    try:
        # If series_id specified, verify it exists and get the series name
        target_series_name = None
        if series_id:
            series = get_series_by_id(series_id)
            if series:
                target_series_name = series.get("name")
            else:
                return jsonify({"success": False, "error": "Series not found"}), 404

        # Run the simulation inline (avoids importing app.py which has @app.template_filter
        # that can't be registered after first request)
        all_results = _run_wanted_simulation(limit, series_id, target_series_name)

        if all_results is None:
            return jsonify({"success": False, "error": "Simulation failed"}), 500

        # Filter to target series if specified
        if target_series_name:
            all_results = [r for r in all_results if r['series'] == target_series_name]

        # Apply limit (only if not filtering by specific series)
        if series_id:
            # When targeting a specific series, show all its issues
            limited_results = all_results
        else:
            limited_results = all_results[:limit]

        # Compute summary stats from full results (not limited)
        total_series = len(all_results)
        total_issues = len(all_results)
        accept_count = sum(1 for r in all_results if r.get('best_accept'))
        fallback_count = sum(1 for r in all_results if r.get('best_fallback') and not r.get('best_accept'))
        no_match_count = sum(1 for r in all_results if not r.get('best_accept') and not r.get('best_fallback'))
        no_results_count = sum(1 for r in all_results if r.get('status') == 'no_results')
        # Counted in no_match too: with Download Packs off, nothing is downloaded.
        pack_skipped_count = sum(1 for r in all_results if r.get('status') == 'pack_skipped')
        # Counted in no_match too (nothing would be downloaded), but not a miss.
        search_failed_count = sum(1 for r in all_results if r.get('status') == 'search_failed')

        return jsonify({
            "success": True,
            "simulation": limited_results,
            "summary": {
                "total_series_searched": total_series,
                "total_issues_searched": total_issues,
                "accept_count": accept_count,
                "fallback_count": fallback_count,
                "no_match_count": no_match_count,
                "no_results_count": no_results_count,
                "pack_skipped_count": pack_skipped_count,
                "search_failed_count": search_failed_count,
                "shown_in_response": len(limited_results),
                "target_series": target_series_name,
            }
        })
    except Exception as e:
        import traceback
        app_logger.error(f"Simulation error: {e}")
        app_logger.error(f"Simulation traceback: {traceback.format_exc()}")
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# Sync Schedule
# =============================================================================

@downloads_bp.route('/api/get-sync-schedule', methods=['GET'])
def api_get_sync_schedule():
    """Get the current series sync schedule configuration."""
    try:
        from core.database import get_sync_schedule

        schedule = get_sync_schedule()
        if not schedule:
            return jsonify({
                "success": True,
                "schedule": {
                    "frequency": "disabled",
                    "time": "03:00",
                    "weekday": 0
                },
                "next_run": "Not scheduled",
                "last_sync": None
            })

        from app import get_next_run_for_job
        from core.user_time import format_user_time

        return jsonify({
            "success": True,
            "schedule": {
                "frequency": schedule['frequency'],
                "time": schedule['time'],
                "weekday": schedule['weekday']
            },
            # next_run is already in the user's offset. last_sync is a raw UTC
            # CURRENT_TIMESTAMP and the page prints it in the same sentence, so
            # it goes through the same offset or the line quotes two clocks.
            "next_run": get_next_run_for_job('series_sync'),
            "last_sync": format_user_time(schedule.get('last_sync'))
        })
    except Exception as e:
        app_logger.error(f"Failed to get sync schedule: {e}")
        return jsonify({"success": False, "error": str(e)}), 500

@downloads_bp.route('/api/save-sync-schedule', methods=['POST'])
def api_save_sync_schedule():
    """Save the series sync schedule configuration."""
    try:
        from core.database import save_sync_schedule as db_save_sync_schedule
        from app import configure_sync_schedule

        data = request.get_json()
        frequency = data.get('frequency', 'disabled')
        time_str = data.get('time', '03:00')
        weekday = int(data.get('weekday', 0))

        # Validate inputs
        if frequency not in ['disabled', 'daily', 'weekly']:
            return jsonify({"success": False, "error": "Invalid frequency"}), 400

        # Save to database
        if not db_save_sync_schedule(frequency, time_str, weekday):
            return jsonify({"success": False, "error": "Failed to save schedule to database"}), 500

        # Reconfigure the scheduler
        configure_sync_schedule()

        app_logger.info(f"Sync schedule saved: {frequency} at {time_str}")

        return jsonify({
            "success": True,
            "message": f"Sync schedule saved successfully: {frequency} at {time_str}"
        })
    except Exception as e:
        app_logger.error(f"Failed to save sync schedule: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# GetComics Schedule
# =============================================================================

@downloads_bp.route('/api/get-getcomics-schedule', methods=['GET'])
def api_get_getcomics_schedule():
    """Get the current GetComics auto-download schedule configuration."""
    try:
        from core.database import get_getcomics_schedule

        schedule = get_getcomics_schedule()
        if not schedule:
            return jsonify({
                "success": True,
                "schedule": {
                    "frequency": "disabled",
                    "time": "03:00",
                    "weekday": 0
                },
                "next_run": "Not scheduled",
                "last_run": None
            })

        from app import get_next_run_for_job
        from core.user_time import format_user_time

        return jsonify({
            "success": True,
            "schedule": {
                "frequency": schedule['frequency'],
                "time": schedule['time'],
                "weekday": schedule['weekday']
            },
            "next_run": get_next_run_for_job('getcomics_download'),
            "last_run": format_user_time(schedule.get('last_run'))
        })
    except Exception as e:
        app_logger.error(f"Failed to get getcomics schedule: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/save-getcomics-schedule', methods=['POST'])
def api_save_getcomics_schedule():
    """Save the GetComics auto-download schedule configuration."""
    try:
        from core.database import save_getcomics_schedule
        from app import configure_getcomics_schedule

        data = request.get_json()
        frequency = data.get('frequency', 'disabled')
        time_str = data.get('time', '03:00')
        weekday = int(data.get('weekday', 0))

        # Validate frequency
        if frequency not in ['disabled', 'daily', 'weekly']:
            return jsonify({"success": False, "error": "Invalid frequency"}), 400

        # Validate time format
        try:
            parts = time_str.split(':')
            if len(parts) != 2 or not (0 <= int(parts[0]) <= 23) or not (0 <= int(parts[1]) <= 59):
                raise ValueError("Invalid time format")
        except Exception:
            return jsonify({"success": False, "error": "Invalid time format. Use HH:MM"}), 400

        # Save to database
        if not save_getcomics_schedule(frequency, time_str, weekday):
            return jsonify({"success": False, "error": "Failed to save schedule to database"}), 500

        # Reconfigure the scheduler
        configure_getcomics_schedule()

        app_logger.info(f"GetComics schedule saved: {frequency} at {time_str}")

        return jsonify({
            "success": True,
            "message": f"Schedule saved: {frequency} at {time_str}"
        })
    except Exception as e:
        app_logger.error(f"Failed to save getcomics schedule: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/run-getcomics-now', methods=['POST'])
def api_run_getcomics_now():
    """Manually trigger GetComics auto-download immediately.

    The sweep itself refuses to run two full passes at once, so a second click
    is harmless -- but it would look like it worked. Answering here means the
    button can say so, and the returned ``op_id`` lets the page follow the run
    that is actually in flight.
    """
    try:
        if app_state.getcomics_sweep_running():
            return jsonify({
                "success": False,
                "error": "A GetComics auto-download is already running",
            }), 409

        from app import scheduled_getcomics_download

        op_id = app_state.register_operation("search", "GetComics Auto-Download")

        # Run in a background thread to not block the request
        threading.Thread(
            target=scheduled_getcomics_download,
            kwargs={"op_id": op_id, "trigger": "manual"},
            daemon=True,
        ).start()
        return jsonify({
            "success": True,
            "op_id": op_id,
            "message": "GetComics auto-download started in background"
        })
    except Exception as e:
        app_logger.error(f"Failed to start getcomics download: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/series/<int:series_id>/check-missing', methods=['POST'])
def api_check_series_missing(series_id):
    """Search the configured sources for one series' missing issues.

    The same search/score/queue pass the scheduled sweep runs
    (``app.scheduled_getcomics_download``), narrowed to a single series -- the
    "Check for Missing Issues" button on that series' page. It runs on a
    background thread because a series with a dozen wanted issues makes a dozen
    networked searches and would outlive gunicorn's request timeout, and it
    reports through the operations registry so the header indicator (and the
    caller, via ``op_id``) can follow it.
    """
    try:
        from app import scheduled_getcomics_download

        series = get_series_by_id(series_id)
        if not series:
            return jsonify({"success": False, "error": "Series not found"}), 404

        mapped_path = (series.get("mapped_path") or "").strip()
        if not mapped_path:
            return jsonify({
                "success": False,
                "error": "Map this series to a collection folder first",
            }), 400
        # The sweep skips a series whose folder is gone, which would look like a
        # run that found nothing. Say so instead.
        if not os.path.isdir(mapped_path):
            return jsonify({
                "success": False,
                "error": f"Mapped folder not found: {mapped_path}",
            }), 400

        # A second check of the same series would search and queue everything
        # the first one is still working through. A full sweep does NOT block
        # this: clicking the button is an explicit request about one series, and
        # the nightly run can have hours left to go.
        if app_state.getcomics_sweep_running(only_series_id=series_id):
            return jsonify({
                "success": False,
                "error": "This series is already being checked",
            }), 409

        series_name = series.get("name") or f"Series {series_id}"
        op_id = app_state.register_operation("search", f"Checking {series_name}")

        threading.Thread(
            target=scheduled_getcomics_download,
            kwargs={"only_series_id": series_id, "op_id": op_id},
            daemon=True,
        ).start()

        app_logger.info(f"Missing-issue check started for {series_name} ({series_id})")
        return jsonify({
            "success": True,
            "op_id": op_id,
            "message": f"Searching for missing issues in {series_name}",
        })
    except Exception as e:
        app_logger.error(f"Failed to check missing issues for series {series_id}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/operation/<op_id>', methods=['GET'])
def api_operation_status(op_id):
    """Status of a single background operation.

    Deliberately separate from ``/api/operations`` (app.py): that endpoint
    *clears* queued notifications as a side effect, so it can only be polled by
    the one poller in base.html -- a second poller would swallow toasts meant
    for the header. Pages that follow an operation they started poll this one.

    A completed operation is pruned from the registry after a short TTL, so an
    absent operation means finished, not failed.
    """
    try:
        from flask import g
        from core.auth import is_login_required

        user = getattr(g, "current_user", None)
        if not is_login_required() or (user and user.get("role") == "owner"):
            ops = app_state.get_active_operations()
        else:
            ops = app_state.get_active_operations(
                viewer_id=user["id"] if user else None
            )

        op = next((o for o in ops if o.get("id") == op_id), None)
        return jsonify({"success": True, "operation": op})
    except Exception as e:
        app_logger.error(f"Failed to read operation {op_id}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# Weekly Packs
# =============================================================================

@downloads_bp.route('/api/get-weekly-packs-config', methods=['GET'])
def api_get_weekly_packs_config():
    """Get the current Weekly Packs configuration."""
    try:
        from core.database import get_weekly_packs_config

        config = get_weekly_packs_config()
        if not config:
            return jsonify({
                "success": True,
                "config": {
                    "enabled": False,
                    "format": "JPG",
                    "publishers": [],
                    "weekday": 2,
                    "time": "10:00",
                    "retry_enabled": True,
                    "start_date": None
                },
                "next_run": "Not scheduled",
                "last_run": None,
                "last_successful_pack": None,
                "start_date": None
            })

        from app import get_next_run_for_job
        from core.user_time import format_user_time

        next_run = get_next_run_for_job('weekly_packs_download')

        return jsonify({
            "success": True,
            "config": {
                "enabled": config['enabled'],
                "format": config['format'],
                "publishers": config['publishers'],
                "weekday": config['weekday'],
                "time": config['time'],
                "retry_enabled": config['retry_enabled'],
                "start_date": config.get('start_date')
            },
            "next_run": next_run,
            "last_run": format_user_time(config.get('last_run')),
            # last_successful_pack is a pack *date*, not a timestamp -- shifting
            # it by an offset would name a different week.
            "last_successful_pack": config.get('last_successful_pack'),
            "start_date": config.get('start_date')
        })
    except Exception as e:
        app_logger.error(f"Failed to get weekly packs config: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/save-weekly-packs-config', methods=['POST'])
def api_save_weekly_packs_config():
    """Save the Weekly Packs configuration."""
    try:
        from core.database import save_weekly_packs_config
        from app import configure_weekly_packs_schedule

        data = request.get_json()
        enabled = bool(data.get('enabled', False))
        format_pref = data.get('format', 'JPG')
        publishers = data.get('publishers', [])
        weekday = int(data.get('weekday', 2))
        time_str = data.get('time', '10:00')
        retry_enabled = bool(data.get('retry_enabled', True))
        start_date = data.get('start_date')  # Optional YYYY-MM-DD format

        # Validate start_date if provided
        if start_date:
            try:
                parsed_date = datetime.strptime(start_date, '%Y-%m-%d')
                # Validate it's within 6 months back to current
                now = datetime.now()
                six_months_ago = now - timedelta(days=180)
                if parsed_date < six_months_ago or parsed_date > now:
                    return jsonify({"success": False, "error": "Start date must be within the last 6 months"}), 400
            except ValueError:
                return jsonify({"success": False, "error": "Invalid start_date format. Use YYYY-MM-DD"}), 400

        # Validate format
        if format_pref not in ['JPG', 'WEBP']:
            return jsonify({"success": False, "error": "Invalid format. Use JPG or WEBP"}), 400

        # Validate publishers
        valid_publishers = ['DC', 'Marvel', 'Image', 'INDIE']
        if not all(p in valid_publishers for p in publishers):
            return jsonify({"success": False, "error": f"Invalid publisher. Use: {valid_publishers}"}), 400

        # Validate time format
        try:
            parts = time_str.split(':')
            if len(parts) != 2 or not (0 <= int(parts[0]) <= 23) or not (0 <= int(parts[1]) <= 59):
                raise ValueError("Invalid time format")
        except Exception:
            return jsonify({"success": False, "error": "Invalid time format. Use HH:MM"}), 400

        # Validate weekday
        if not (0 <= weekday <= 6):
            return jsonify({"success": False, "error": "Invalid weekday. Use 0-6 (Mon-Sun)"}), 400

        # Save to database
        if not save_weekly_packs_config(enabled, format_pref, publishers, weekday, time_str, retry_enabled, start_date):
            return jsonify({"success": False, "error": "Failed to save config to database"}), 500

        # Reconfigure the scheduler
        configure_weekly_packs_schedule()

        days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        app_logger.info(f"Weekly packs config saved: enabled={enabled}, {format_pref}, {publishers}, {days[weekday]} at {time_str}")

        return jsonify({
            "success": True,
            "message": f"Weekly packs config saved"
        })
    except Exception as e:
        app_logger.error(f"Failed to save weekly packs config: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/run-weekly-packs-now', methods=['POST'])
def api_run_weekly_packs_now():
    """Manually trigger Weekly Packs download immediately."""
    try:
        from app import scheduled_weekly_packs_download

        # Run in a background thread to not block the request
        threading.Thread(
            target=scheduled_weekly_packs_download,
            kwargs={"trigger": "manual"},
            daemon=True,
        ).start()
        return jsonify({
            "success": True,
            "message": "Weekly packs download check started in background"
        })
    except Exception as e:
        app_logger.error(f"Failed to start weekly packs download: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/weekly-packs-history', methods=['GET'])
def api_weekly_packs_history():
    """Get recent weekly pack download history, trued up against live downloads."""
    try:
        limit = request.args.get('limit', 20, type=int)
        history = _weekly_pack_history_with_live_status(limit)

        return jsonify({
            "success": True,
            "history": history
        })
    except Exception as e:
        app_logger.error(f"Failed to get weekly packs history: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/check-weekly-pack-status', methods=['GET'])
def api_check_weekly_pack_status():
    """
    Check weekly pack status.

    When a start_date is configured, report on the FIRST (oldest) pack on/after
    that date that hasn't been downloaded yet — mirroring what the scheduler
    will actually process next. Without a start_date, fall back to reporting the
    latest pack from the GetComics homepage.
    """
    try:
        from core.database import get_weekly_packs_config, is_weekly_pack_downloaded
        from models.getcomics import (
            find_latest_weekly_pack_url,
            check_weekly_pack_availability,
            find_first_actionable_weekly_pack,
        )

        config = get_weekly_packs_config() or {}
        start_date = config.get("start_date")

        # Start_date mode: find the oldest not-yet-downloaded pack in range.
        if start_date:
            publishers = config.get("publishers") or []
            format_pref = config.get("format") or "JPG"

            result = find_first_actionable_weekly_pack(
                start_date, publishers, format_pref, is_weekly_pack_downloaded
            )

            if not result:
                return jsonify({
                    "success": True,
                    "found": False,
                    "start_date": start_date,
                    "message": f"All packs on/after {start_date} already downloaded"
                })

            status = result["status"]
            available = status == "available"
            if available:
                message = "Links available"
            elif status == "error":
                message = "Could not reach pack page (try again later)"
            else:
                message = "Links not ready yet"

            return jsonify({
                "success": True,
                "found": True,
                "pack_date": result["pack_date"],
                "pack_url": result["pack_url"],
                "links_available": available,
                "start_date": start_date,
                "message": message
            })

        # No start_date: report the latest pack from the homepage.
        pack_url, pack_date = find_latest_weekly_pack_url()
        if not pack_url:
            return jsonify({
                "success": True,
                "found": False,
                "message": "Could not find weekly pack on homepage"
            })

        available = check_weekly_pack_availability(pack_url)

        return jsonify({
            "success": True,
            "found": True,
            "pack_date": pack_date,
            "pack_url": pack_url,
            "links_available": available,
            "message": "Links available" if available else "Links not ready yet"
        })
    except Exception as e:
        app_logger.error(f"Failed to check weekly pack status: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@downloads_bp.route('/api/config/flaresolverr/test', methods=['POST'])
def test_flaresolverr():
    """Start the bundled FlareSolverr (if needed) and report whether it answers.

    Under /api/config/, so owner-only (core/auth.py). It can take up to a
    minute on a cold start -- Chromium is launched once to check the install --
    which is inside gunicorn's 120s budget.
    """
    from core import flaresolverr
    try:
        ok, message = flaresolverr.test_solver()
    except Exception as e:
        app_logger.warning(f"FlareSolverr test failed: {e}")
        ok, message = False, str(e)
    return jsonify({"success": ok, "message": message}), 200
