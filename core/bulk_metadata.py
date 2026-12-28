"""
Bulk metadata processing orchestrator.

Fans a set of folders through provider lookup, auto-accepting only on an
exact (series name + year) match. Anything ambiguous is queued in the
bulk_metadata_review table for end-of-run review. Every metadata write is
recorded in bulk_metadata_audit with the prior ComicInfo.xml bytes so a
user-initiated revert can restore the original state.

Entry point: ``start_bulk_job(scope, paths, library_id, overwrite_existing)``.
The function returns immediately with the job id; the actual work runs in a
daemon thread.
"""
from __future__ import annotations

import json
import os
import re
import time
import traceback
import uuid
import zipfile
from typing import Dict, List, Optional, Tuple

import core.app_state as app_state
from core import match_guards
from core.app_logging import app_logger
from core.comicinfo import find_comicinfo_in_zip
from core.path_access import filter_buckets
from core.series_names import ascii_words
from core.metadata_dates import (
    evaluate as evaluate_issue_date,
    evaluate_series as evaluate_series_year,
    year_is_issue_level,
    MODE_ENFORCE,
)
from core.database import (
    add_review_item,
    complete_bulk_job,
    create_bulk_job,
    get_bulk_job,
    get_files_missing_comicinfo,
    get_library_providers,
    get_provider_credentials,
    get_providers_for_paths,
    log_bulk_audit,
    update_bulk_job_counts,
)
from models.providers import (
    IssueResult,
    ProviderCredentials,
    SearchResult,
    extract_issue_number,
    get_provider_by_name,
    get_provider_class,
)
from routes.metadata import (
    add_comicinfo_to_cbz,
    extract_series_name_from_filename,
    extract_series_name_from_folder,
    extract_year_from_name,
    generate_comicinfo_xml,
)


COMIC_EXTS = (".cbz", ".zip")


def _normalize_series(name: str) -> str:
    """Lowercase + strip punctuation/whitespace so 'The Flash' == 'the flash'.

    Also strips ``(YYYY)`` groups before normalising — Metron sometimes embeds
    the year in the series name (e.g. ``"Avengers Spotlight (1989)"``), and
    without this step the candidate title would normalise to
    ``"avengers spotlight 1989"`` and never match the parsed needle.
    """
    if not name:
        return ""
    return ascii_words(re.sub(r'\s*\(\d{4}\)\s*', ' ', name))


def _read_existing_comicinfo_bytes(cbz_path: str) -> Optional[bytes]:
    """Return the raw ComicInfo.xml bytes from a CBZ if present, else None."""
    try:
        with zipfile.ZipFile(cbz_path, 'r') as z:
            name = find_comicinfo_in_zip(z)
            if not name:
                return None
            return z.read(name)
    except (zipfile.BadZipFile, KeyError, OSError) as e:
        app_logger.debug(f"Could not read existing ComicInfo from {cbz_path}: {e}")
        return None


def _has_existing_comicinfo(cbz_path: str) -> bool:
    try:
        with zipfile.ZipFile(cbz_path, 'r') as z:
            return find_comicinfo_in_zip(z) is not None
    except (zipfile.BadZipFile, OSError):
        return False


def _instantiate_provider(provider_type: str):
    """Build a provider instance using stored credentials, or None if unavailable."""
    try:
        cls = get_provider_class_by_name(provider_type)
        if cls is None:
            return None
        creds_dict = get_provider_credentials(provider_type)
        if cls.requires_auth and not creds_dict:
            app_logger.info(f"Skipping provider {provider_type}: no credentials configured")
            return None
        credentials = ProviderCredentials.from_dict(creds_dict) if creds_dict else None
        return get_provider_by_name(provider_type, credentials)
    except Exception as e:
        app_logger.warning(f"Could not instantiate provider {provider_type}: {e}")
        return None


def get_provider_class_by_name(name: str):
    """Resolve provider class by string name (e.g. 'metron')."""
    from models.providers import ProviderType
    try:
        ptype = ProviderType(name.lower())
    except ValueError:
        return None
    return get_provider_class(ptype)


def _enabled_providers_for_library(library_id: Optional[int]) -> List[str]:
    """Return ordered provider-type names for the library, or empty if none."""
    if not library_id:
        return []
    try:
        rows = get_library_providers(library_id) or []
        return [r["provider_type"] for r in rows if r.get("enabled", True)]
    except Exception as e:
        app_logger.warning(f"Could not load providers for library {library_id}: {e}")
        return []


def _group_files_by_folder(file_paths: List[str]) -> Dict[str, List[str]]:
    """Group selected file paths by their parent directory."""
    buckets: Dict[str, List[str]] = {}
    for p in file_paths:
        parent = os.path.dirname(p)
        buckets.setdefault(parent, []).append(p)
    return buckets


def _enumerate_folder_recursive(root: str, only_missing: bool) -> Dict[str, List[str]]:
    """Walk root recursively and return {folder_path: [cbz_paths...]}.

    When ``only_missing=True`` we use the SQL-backed file_index helper for
    files flagged as missing ComicInfo.xml. Otherwise we os.walk the tree
    (the index may lag, so for "overwrite existing" runs we want ground truth).
    """
    buckets: Dict[str, List[str]] = {}

    if only_missing:
        try:
            rows = get_files_missing_comicinfo(root) or []
            # That lookup is a bare LIKE 'root%' prefix, so /data/X also
            # returned /data/X-Men. Keep it to root's own subtree (compared
            # case-insensitively, as SQLite's LIKE matched).
            norm_root = os.path.normpath(root)
            prefix = (norm_root if norm_root.endswith(os.sep) else norm_root + os.sep).lower()
            for r in rows:
                p = r["path"]
                if not os.path.normpath(p).lower().startswith(prefix):
                    continue
                parent = os.path.dirname(p)
                buckets.setdefault(parent, []).append(p)
            if buckets:
                return buckets
        except Exception as e:
            app_logger.warning(f"missing-XML index lookup failed for {root}: {e}; falling back to walk")

    # Fallback / overwrite path: walk the filesystem.
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.lower().endswith(COMIC_EXTS):
                buckets.setdefault(dirpath, []).append(os.path.join(dirpath, f))
    return buckets


# Publication-type keywords that mark a distinct sibling series at most
# providers (e.g. "Avengers West Coast Annual" is its own Metron/ComicVine
# entry, separate from "Avengers West Coast"). When a filename adds one of
# these to the folder-derived name, the filename version is the right lookup.
_PUBLICATION_SUFFIXES = (
    'annual', 'annuals',
    'special', 'specials',
    'giant-size', 'giant size',
    'one-shot', 'oneshot',
    'holiday special',
    'tpb',
    'quarterly',
    'yearbook',
)


def _maybe_promote_filename_series(folder_series: str, filename_series: str) -> str:
    """Prefer ``filename_series`` over ``folder_series`` when the filename adds
    a recognised publication-type keyword.

    Conservative on purpose: only promotes for known suffixes (Annual,
    Special, …). For arbitrary additional tokens (e.g. a stray "v1") we keep
    the folder series, which avoids breaking series searches that providers
    index without the volume suffix.
    """
    if not folder_series:
        return filename_series or ''
    if not filename_series:
        return folder_series
    fname_l = filename_series.lower().strip()
    folder_l = folder_series.lower().strip()
    if fname_l == folder_l:
        return folder_series
    if not fname_l.startswith(folder_l + ' '):
        return folder_series
    suffix = fname_l[len(folder_l) + 1:].strip()
    if suffix in _PUBLICATION_SUFFIXES:
        return filename_series
    return folder_series


def _series_year_for_folder(folder_path: str, files: List[str]) -> Tuple[str, Optional[int]]:
    """Parse a folder name + first filename into (series, year).

    Folder year is preferred over file year because folder names like
    ``v2002`` or ``Captain Marvel (2002)`` mark the series' **start** year,
    while filenames like ``Captain Marvel 015 (2003).cbz`` carry the
    **issue's** publication year. Provider series searches need the start
    year — using the issue year here can rank a completely different series
    (e.g. a 2003 Marvel Masterworks volume) above the right one.
    """
    folder_name = os.path.basename(folder_path.rstrip(os.sep))
    folder_series = extract_series_name_from_folder(folder_name)
    filename_series = ''
    if files:
        filename_series = extract_series_name_from_filename(os.path.basename(files[0]))

    series = _maybe_promote_filename_series(folder_series, filename_series)
    if not series:
        series = filename_series or folder_series

    year = extract_year_from_name(folder_name)
    if not year and files:
        year = extract_year_from_name(os.path.basename(files[0]))
    return series, year


def _is_oneshot_folder(folder_path: str) -> bool:
    """True if the folder's base name is in the user's ONESHOT_FOLDERS list.

    Thin wrapper over ``core.config.is_oneshot_folder`` (the single source of
    truth) kept for existing callers. One-shot folders hold unrelated single
    issues, so files are resolved individually and no cvinfo/series.json sidecar
    is written for the folder.
    """
    from core.config import is_oneshot_folder
    return is_oneshot_folder(folder_path)


def _try_cvinfo(folder_path: str, only_provider: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """Look for an existing cvinfo file and return (provider, series_id) if usable.

    Prefers Metron series_id when present, otherwise the ComicVine volume id.
    Returns None when cvinfo is missing or unparseable.

    ``only_provider`` is a forced re-tag: cvinfo may name a different provider
    than the one the user chose, and honouring it would silently tag the folder
    from the wrong source. Only an id belonging to that provider is returned.
    """
    cvinfo_path = os.path.join(folder_path, 'cvinfo')
    if not os.path.exists(cvinfo_path):
        return None
    try:
        from models import comicvine as cv_mod
        from models import metron as metron_mod
        metron_id = metron_mod.parse_cvinfo_for_metron_id(cvinfo_path)
        if metron_id and only_provider in (None, "metron"):
            return ("metron", str(metron_id))
        # ComicVine API and the local ComicVine DB share one volume id.
        if only_provider in (None, "comicvine", "comicvine_sqlite"):
            cv_id = cv_mod.parse_cvinfo_volume_id(cvinfo_path)
            if cv_id:
                return (only_provider or "comicvine", str(cv_id))
    except Exception as e:
        app_logger.debug(f"cvinfo parse failed for {folder_path}: {e}")
    return None


def retag_options_for_job(job_id: str) -> Dict:
    """The forced-provider options a job was started with (``{}`` if none).

    A review row resolved later has to honour the same re-tag: without this the
    resolve path fell back to "skip files that already have ComicInfo.xml" and
    a re-tag wrote nothing.
    """
    try:
        job = get_bulk_job(job_id)
        payload = json.loads((job or {}).get("scope_payload") or "{}")
    except Exception:
        return {}
    if not isinstance(payload, dict) or not payload.get("provider"):
        return {}
    return {"provider": payload["provider"], "replace": bool(payload.get("replace"))}


def _write_cvinfo(cvinfo_path: str, provider_name: str, series: SearchResult) -> None:
    """Write a provider-correct cvinfo file for a resolved series.

    Mirrors the layout produced by routes/bulk_metadata.py:apply_cvinfo so
    future bulk runs pick the folder up via _try_cvinfo:
      - Metron: ``series_id: <id>`` (read back as the Metron id) + fields.
      - ComicVine: the ``/4050-<id>/`` URL line (read back as the CV volume id);
        deliberately NO ``series_id:`` line, which _try_cvinfo would misread as
        a Metron id.
    """
    series_id = str(getattr(series, 'id', '') or '')
    publisher = getattr(series, 'publisher', None)
    start_year = getattr(series, 'year', None)
    if provider_name == 'metron':
        from models import metron as metron_mod
        metron_mod.create_cvinfo_file(
            cvinfo_path,
            cv_id=None,
            series_id=series_id,
            publisher_name=publisher,
            start_year=start_year,
        )
    else:  # comicvine
        from models import comicvine as cv_mod
        cv_mod.create_cvinfo_file(cvinfo_path, series_id, publisher, start_year)


def _series_to_dict(provider_name: str, series: SearchResult) -> Dict:
    """Map a SearchResult to the keys models/series_json.build_metadata reads.

    The provider id is routed to the right field: Metron's id becomes
    ``metron_id``; ComicVine's becomes ``comicid`` (cv_id). For other providers
    we set neither (name/year/publisher still populate) — setting ``id`` for a
    non-Metron match would record a wrong ``metron_id``.
    """
    d = {
        'name': getattr(series, 'title', None),
        'year_began': getattr(series, 'year', None),
        'publisher_name': getattr(series, 'publisher', None),
        'issue_count': getattr(series, 'issue_count', None),
        'description': getattr(series, 'description', None),
        'image': getattr(series, 'cover_url', None),
    }
    series_id = getattr(series, 'id', None)
    if provider_name == 'metron':
        d['id'] = series_id          # -> metron_id
    elif provider_name in ('comicvine', 'comicvine_sqlite'):
        d['cv_id'] = series_id       # -> comicid
    return d


def ensure_folder_sidecars(folder_path: str, provider_name: str, series: Optional[SearchResult]) -> None:
    """Create cvinfo and series.json for a resolved series, writing only the
    files that don't already exist (never clobber a user's existing sidecar).

    Best-effort: a sidecar failure is logged but never propagated, so it can't
    fail a bulk job. cvinfo is only written for ComicVine/Metron matches (its
    format is id-based for those providers); series.json is written for any
    provider.
    """
    if not series or not folder_path or not os.path.isdir(folder_path):
        return

    # One-shot folders hold unrelated singles — never drop folder-level sidecars.
    if _is_oneshot_folder(folder_path):
        app_logger.debug(f"Skipping folder sidecars in one-shot folder: {folder_path}")
        return

    try:
        cvinfo_path = os.path.join(folder_path, 'cvinfo')
        if provider_name in ('metron', 'comicvine', 'comicvine_sqlite') and not os.path.exists(cvinfo_path):
            _write_cvinfo(cvinfo_path, provider_name, series)
    except Exception as e:
        app_logger.warning(f"sidecar cvinfo write failed for {folder_path}: {e}")

    try:
        from models.series_json import write_series_json, SERIES_JSON_FILENAME
        from core.series_json_builder import with_description_fallback
        if not os.path.exists(os.path.join(folder_path, SERIES_JSON_FILENAME)):
            write_series_json(
                folder_path,
                with_description_fallback(_series_to_dict(provider_name, series), folder_path),
                preserve_existing=False,
            )
    except Exception as e:
        app_logger.warning(f"sidecar series.json write failed for {folder_path}: {e}")


def _candidates_to_json(results: List[SearchResult], max_n: int = 8) -> List[Dict]:
    """Serialise a few top SearchResults for the review queue UI."""
    out = []
    for r in results[:max_n]:
        out.append({
            "provider": r.provider.value if hasattr(r.provider, 'value') else str(r.provider),
            "id": r.id,
            "title": r.title,
            "year": r.year,
            "publisher": r.publisher,
            "issue_count": r.issue_count,
            "cover_url": r.cover_url,
        })
    return out


def _years_match(a, b) -> bool:
    """Tolerant year equality.

    ComicVine's ``start_year`` comes through Simyan as a string (e.g. "1989"),
    whereas the parsed year from a filename is always int — a plain ``==``
    silently returns False. This helper coerces both sides to int before
    comparing and treats either side as missing if it can't be parsed.
    """
    if a is None or b is None:
        return False
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


def _resolve_series_auto(
    providers: List[str],
    series_name: str,
    year: Optional[int],
) -> Tuple[Optional[str], Optional[SearchResult], List[SearchResult]]:
    """Try each provider in priority order looking for an exact name+year match.

    Returns ``(provider_name, accepted_result, all_candidates_seen)``.
    ``accepted_result`` is None when nothing satisfied the auto-accept gate;
    ``all_candidates_seen`` aggregates top hits from each provider for the
    review queue UI.
    """
    if not series_name:
        return None, None, []
    needle = _normalize_series(series_name)

    aggregated: List[SearchResult] = []
    for pname in providers:
        provider = _instantiate_provider(pname)
        if provider is None:
            continue
        try:
            results = provider.search_series(series_name, year) or []
        except Exception as e:
            app_logger.warning(f"{pname}.search_series('{series_name}', {year}) failed: {e}")
            continue

        if not results:
            continue

        aggregated.extend(results)

        # Year required for auto-accept — without it we cannot disambiguate.
        if year is None:
            continue

        exact = [
            r for r in results
            if _normalize_series(r.title) == needle and _years_match(r.year, year)
        ]
        if len(exact) == 1:
            return pname, exact[0], aggregated

    return None, None, aggregated


def _resolve_issue(
    provider_name: str,
    series_id: str,
    issue_number_text: str,
) -> Tuple[Optional[IssueResult], List[IssueResult]]:
    """Find the matching issue in a series. Returns (chosen, all_issues)."""
    provider = _instantiate_provider(provider_name)
    if provider is None:
        return None, []
    try:
        issues = provider.get_issues(str(series_id)) or []
    except Exception as e:
        app_logger.warning(f"{provider_name}.get_issues({series_id}) failed: {e}")
        return None, []

    if not issue_number_text:
        return None, issues

    # Normalise — Metron returns '1' for '001' etc.
    target = issue_number_text.lstrip('0') or '0'
    matches = []
    for i in issues:
        candidate = (i.issue_number or '').lstrip('0') or '0'
        if candidate == target:
            matches.append(i)
    if len(matches) == 1:
        return matches[0], issues
    return None, issues


def _date_conflicted(file_path: str, issue: IssueResult, issue_text: str,
                     series_year=None) -> bool:
    """True when the check is enforcing and this issue's date contradicts the file.

    Under 'log' the conflict is recorded by ``evaluate_issue_date`` and the write
    proceeds unchanged, so only 'enforce' diverts the match to review.

    ``issue_text`` must be the number ``extract_issue_number`` read from
    *this file's* name, not ``issue.issue_number`` (the provider's own,
    normalised form of the same number). The safety argument for discarding a
    year that matches the issue number rests on that number being one the
    caller already committed to reading out of the filename -- passing the
    provider's copy is only equivalent here because both callers select
    ``issue`` via ``issues_by_norm``, keyed on the filename's normalised
    number, and that coupling is invisible at this call site. Passing
    ``issue_text`` directly says what the check actually means.

    ``series_year`` is the matched series' start year. A filename year equal
    to it names the run, not the issue (``Aquaman (2016) #042``), and is
    exempt -- see ``evaluate_issue_date``.
    """
    provider = getattr(issue.provider, "value", issue.provider)
    if not year_is_issue_level(provider):
        # Belt and braces. The exempt providers all leave cover_date as None,
        # so this path is already safe today -- but that is an implicit
        # coupling, and one of them starting to report a series-level date
        # would silently turn every volume into a conflict.
        return False
    mode, conflicted, _ = evaluate_issue_date(
        os.path.basename(file_path), issue.cover_date or issue.store_date,
        issue_text, volume_start_year=series_year,
    )
    return conflicted and mode == MODE_ENFORCE


def _series_year_conflicted(folder_name: str, series: Optional[SearchResult]) -> bool:
    """True when the folder's own year contradicts the matched series' start year.

    ``_date_conflicted`` can only protect a file whose *name* carries a year,
    and the collections this check exists for are usually numbered ``001.cbz``,
    ``002.cbz`` inside a folder that carries the year. This covers that folder.

    The year is read from the folder name directly rather than taken from
    ``_series_year_for_folder``, whose result falls back to the first filename —
    that is an issue year, and comparing it with a series' start year is exactly
    the mistake this function exists to avoid.

    In practice this only ever fires for a series resolved from ``cvinfo``:
    ``_resolve_series_auto`` already requires an exact year match before it will
    auto-accept, so a folder it resolved cannot disagree with itself.
    """
    if series is None:
        return False
    folder_year = extract_year_from_name(folder_name)
    if folder_year is None:
        return False
    mode, conflicted = evaluate_series_year(
        folder_name, folder_year, getattr(series, 'year', None)
    )
    return conflicted and mode == MODE_ENFORCE


class _PageCountMismatch:
    """Falsy marker ``_write_metadata`` returns instead of writing."""

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "PAGE_COUNT_MISMATCH"


PAGE_COUNT_MISMATCH = _PageCountMismatch()

# A collected edition matched to a single issue (#907: 242 pages tagged as a
# 36-page issue). Both must hold, so an ad-free digital copy, a giant-size
# issue and a provider count that is a little off all pass.
PAGE_MISMATCH_RATIO = match_guards.PAGE_OUTLIER_RATIO
PAGE_MISMATCH_MIN_EXTRA = match_guards.PAGE_OUTLIER_MIN_EXTRA


def _page_count_mismatch(file_path: str, comicinfo: Optional[Dict]) -> bool:
    """True when the archive holds far more pages than the matched issue has.

    The rule is ``match_guards.page_count_mismatch``, shared with the
    auto-taggers: only "too many" is judged, and a provider with no page
    count, or an archive that cannot be counted, is never a mismatch.
    """
    from core import comic_pages
    found = match_guards.page_count_mismatch(
        file_path, comicinfo, comic_pages.page_count)
    if found:
        app_logger.info(
            f"[bulk-meta] {os.path.basename(file_path)} has {found[0]} pages, the "
            f"matched issue {found[1]}; sent to review")
    return bool(found)


def _page_outlier(file_path: str, comicinfo: Optional[Dict],
                  page_peers: Optional[Dict]) -> bool:
    """True when the provider gave no page count and the archive is far
    longer than the folder's other comics (#919).

    ComicVine reports no page count, so ``_page_count_mismatch`` can never
    fire for a folder resolved from a ComicVine cvinfo. The folder's own
    comics are the baseline there (``match_guards.page_outlier``).
    ``page_peers`` is ``{"paths": [...], "counts": {}}``, built once per
    folder; without it nothing is compared.
    """
    if not page_peers or match_guards.provider_page_count(comicinfo):
        return False
    from core import comic_pages
    found = match_guards.page_outlier(
        file_path, page_peers.get("paths") or [], comic_pages.page_count,
        page_peers.setdefault("counts", {}),
    )
    if found:
        app_logger.info(
            f"[bulk-meta] {os.path.basename(file_path)} has {found[0]} pages, the "
            f"folder's other comics about {found[1]}; sent to review")
    return bool(found)


def _existing_tag_conflict(file_path: str, series_names_for_file) -> Optional[str]:
    """The ``<Number>`` a file already carries when its filename names another.

    A file with ComicInfo is skipped unless the job overwrites. That skip
    used to compare nothing, so a tag written from a wrong match survived
    every later run even after the file was renamed or moved (#919). Only
    positive disagreement counts (``filename_contradicts_issue``); a file
    that cannot be read, or carries no number, returns None.
    """
    try:
        from core.comicinfo import read_comicinfo_from_zip
        from helpers.collection import filename_contradicts_issue
        existing = read_comicinfo_from_zip(file_path) or {}
        number = str(existing.get("Number") or "").strip()
        if number and filename_contradicts_issue(
                os.path.basename(file_path), number, series_names_for_file):
            return number
    except Exception as e:
        app_logger.debug(
            f"Could not compare the tags of {os.path.basename(file_path)} "
            f"with its name: {type(e).__name__}")
    return None


def _write_metadata(
    job_id: str,
    folder_path: str,
    file_path: str,
    provider_name: str,
    series: Optional[SearchResult],
    issue: IssueResult,
    matched_via: str,
    parsed_year: Optional[int],
    replace: bool = False,
    check_pages: bool = False,
    page_peers: Optional[Dict] = None,
):
    """Generate ComicInfo, write to CBZ, log the audit row.

    ``check_pages`` is for the automatic paths: a file with far more pages than
    the matched issue (``_page_count_mismatch``) is not written, and
    ``PAGE_COUNT_MISMATCH`` is returned for the caller to queue for review.
    With ``page_peers`` (a series folder's comics), a provider that reports no
    page count is replaced by the folder's own baseline (``_page_outlier``).
    That value is falsy and is never returned without the flag, so a caller
    that does not pass it (a match the user chose) still reads a plain bool.

    ``replace`` writes ONLY this provider's data (no carry-forward of tags the
    old XML had). A re-tag exists to make a series uniform, and a merge would
    leave the previous provider's extra tags (MetronId, Genre) behind.

    Returns True on success. On any exception the audit row is skipped and
    the caller should count an error.
    """
    provider = _instantiate_provider(provider_name)
    if provider is None:
        return False

    try:
        comicinfo_dict = provider.to_comicinfo(issue, series)
        if check_pages and (
            _page_count_mismatch(file_path, comicinfo_dict)
            or _page_outlier(file_path, comicinfo_dict, page_peers)
        ):
            return PAGE_COUNT_MISMATCH
        xml_bytes = generate_comicinfo_xml(comicinfo_dict)
        if not xml_bytes:
            return False

        prior = _read_existing_comicinfo_bytes(file_path)
        add_comicinfo_to_cbz(file_path, xml_bytes, merge_existing=not replace)

        # Apply the user's Custom Naming pattern (configured in /config) so
        # files get renamed to match the freshly-applied metadata. Matches
        # the legacy single-file flow at routes/metadata.py:1627. No-op when
        # the user hasn't enabled custom rename or the pattern doesn't change
        # the name. We do this BEFORE the file_index sync so the updated row
        # carries the final path.
        final_path = file_path
        try:
            from cbz_ops.rename import rename_comic_from_metadata
            new_path, was_renamed = rename_comic_from_metadata(file_path, comicinfo_dict)
            if was_renamed:
                app_logger.info(
                    f"[bulk-meta] Renamed {os.path.basename(file_path)} -> "
                    f"{os.path.basename(new_path)}"
                )
                try:
                    from core.database import update_file_index_entry
                    update_file_index_entry(
                        file_path,
                        name=os.path.basename(new_path),
                        new_path=new_path,
                        parent=os.path.dirname(new_path),
                    )
                except Exception as e:
                    app_logger.warning(
                        f"file_index entry update after rename failed for {file_path}: {e}"
                    )
                final_path = new_path
        except Exception as e:
            app_logger.warning(f"Custom rename failed for {file_path}: {e}")

        # Keep file_index in sync: flip has_comicinfo to 1 and populate the
        # ci_* columns so the file drops out of the Missing XML view and shows
        # up in metadata-browser filters immediately. No-op if there's no
        # matching row (e.g., file hasn't been indexed yet).
        try:
            from core.database import update_file_index_from_comicinfo
            update_file_index_from_comicinfo(final_path, comicinfo_dict, authoritative=replace)
        except Exception as e:
            app_logger.warning(
                f"file_index sync failed for {final_path}: {e}"
            )

        log_bulk_audit(
            job_id=job_id,
            file_path=final_path,
            folder_path=folder_path,
            provider=provider_name,
            series_id=(series.id if series else issue.series_id),
            issue_id=issue.id,
            series_name=(series.title if series else None),
            issue_number=issue.issue_number,
            year=parsed_year,
            matched_via=matched_via,
            prior_xml=prior,
            new_xml=xml_bytes,
        )
        return True
    except Exception as e:
        app_logger.error(f"Failed to write metadata for {file_path}: {e}")
        app_logger.debug(traceback.format_exc())
        return False


# ----------------------------------------------------------------------------
# Folder worker
# ----------------------------------------------------------------------------


def _process_folder(
    job_id: str,
    op_id: str,
    folder_path: str,
    files: List[str],
    providers: List[str],
    overwrite_existing: bool,
    progress: Dict[str, int],
    options: Optional[Dict] = None,
) -> None:
    """Process a single folder bucket. Updates job counts and progress in place.

    ``options`` carries a forced re-tag: ``provider`` (the only provider asked)
    and ``replace`` (write that provider's data alone).
    """
    options = options or {}
    forced_provider = options.get("provider")
    replace = bool(options.get("replace"))
    folder_name = os.path.basename(folder_path.rstrip(os.sep)) or folder_path

    # Oneshots folders hold unrelated single issues — resolve each file on its
    # own from its filename, and never write a folder-level series sidecar.
    if _is_oneshot_folder(folder_path):
        _process_oneshot_folder(
            job_id=job_id,
            op_id=op_id,
            folder_path=folder_path,
            files=files,
            providers=providers,
            overwrite_existing=overwrite_existing,
            progress=progress,
            options=options,
        )
        return

    # Resolve series — cvinfo first, then provider search with the auto-accept gate.
    cvinfo = _try_cvinfo(folder_path, only_provider=forced_provider)
    parsed_series, parsed_year = _series_year_for_folder(folder_path, files)
    matched_via = None
    chosen_provider: Optional[str] = None
    chosen_series: Optional[SearchResult] = None

    if cvinfo:
        chosen_provider, series_id = cvinfo
        matched_via = 'cvinfo'
        try:
            provider = _instantiate_provider(chosen_provider)
            chosen_series = provider.get_series(series_id) if provider else None
        except Exception as e:
            app_logger.warning(f"cvinfo get_series failed for {folder_path}: {e}")
            chosen_series = None
        if chosen_series is None:
            # cvinfo points at a series the provider can't resolve. Queue it.
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=None,
                parsed_series=parsed_series,
                parsed_issue=None,
                parsed_year=parsed_year,
                reason='series_no_match',
                candidates=[],
            )
            update_bulk_job_counts(job_id, needs_review=1)
            for fp in files:
                progress["done"] += 1
                app_state.update_operation(op_id, current=progress["done"], detail=os.path.basename(fp))
            return
    else:
        all_candidates: List[SearchResult] = []
        # A series CLU has mapped to this folder is the user's own answer.
        # Nothing below may overrule it: a trade usually reuses its #1 cover,
        # so the covers name the singles series (#907).
        mapped, chosen_provider, chosen_series = _mapped_series(folder_path, providers)
        if mapped:
            if chosen_series is not None:
                matched_via = 'mapping'
        else:
            # The covers name the series outright; the name search can only guess.
            chosen_series = _folder_cover_series(providers, files)
            if chosen_series is not None:
                chosen_provider = 'metron'
                matched_via = 'cover'
            else:
                chosen_provider, chosen_series, all_candidates = _resolve_series_auto(
                    providers, parsed_series, parsed_year
                )
        if chosen_series is None:
            reason = 'series_ambiguous' if all_candidates else 'series_no_match'
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=None,
                parsed_series=parsed_series,
                parsed_issue=None,
                parsed_year=parsed_year,
                reason=reason,
                candidates=_candidates_to_json(all_candidates),
            )
            update_bulk_job_counts(job_id, needs_review=1)
            # Files still count toward progress so the bar reaches 100%.
            for fp in files:
                progress["done"] += 1
                app_state.update_operation(op_id, current=progress["done"], detail=os.path.basename(fp))
            return
        matched_via = matched_via or 'exact_name_year'

    # A folder year that contradicts the matched series' start year means the
    # *series* is wrong, so nothing in the folder should be written. Checked
    # before the sidecars are written: recording cvinfo/series.json here would
    # persist the bad match and exempt the folder from ever being re-resolved.
    if _series_year_conflicted(folder_name, chosen_series):
        add_review_item(
            job_id=job_id,
            folder_path=folder_path,
            file_path=None,
            parsed_series=parsed_series,
            parsed_issue=None,
            parsed_year=parsed_year,
            reason='date_conflict',
            candidates=_candidates_to_json([chosen_series]),
        )
        update_bulk_job_counts(job_id, needs_review=1)
        # Files still count toward progress so the bar reaches 100%.
        for fp in files:
            progress["done"] += 1
            app_state.update_operation(op_id, current=progress["done"], detail=os.path.basename(fp))
        return

    # Record the resolved series as folder sidecars (cvinfo + series.json) when
    # they're missing, so future runs and external tools can reuse the match.
    # A series guessed from a cover or a name is recorded only once a file has
    # been written from it, or at the end if no file contradicted it: a cvinfo
    # persists the guess and exempts the folder from being resolved again.
    sidecars_pending = matched_via in ('cover', 'exact_name_year')
    page_mismatches = 0
    if not sidecars_pending:
        ensure_folder_sidecars(folder_path, chosen_provider, chosen_series)

    # Cache the issue list once per folder (one network round-trip per provider call).
    provider = _instantiate_provider(chosen_provider)
    try:
        all_issues = provider.get_issues(str(chosen_series.id)) if provider else []
    except Exception as e:
        app_logger.warning(f"get_issues failed for {folder_path}: {e}")
        all_issues = []

    issues_by_norm: Dict[str, List[IssueResult]] = {}
    for i in all_issues:
        key = (i.issue_number or '').lstrip('0') or '0'
        issues_by_norm.setdefault(key, []).append(i)

    # What a file in this folder may be called, and the folder's comics as a
    # page-count baseline. Both are second opinions on "the folder's series
    # plus the number in the filename" (#919).
    try:
        folder_comics = sorted(
            f for f in os.listdir(folder_path)
            if f.lower().endswith(match_guards.COMIC_EXTENSIONS)
        )
    except OSError:
        folder_comics = [os.path.basename(f) for f in files]
    home = match_guards.home_names(folder_path, [chosen_series.title], folder_comics)
    page_peers = {
        "paths": [
            os.path.join(folder_path, f) for f in folder_comics
            if f.lower().endswith(COMIC_EXTS)
        ],
        "counts": {},
    }
    try:
        from helpers.collection import is_collected_series
        collected = is_collected_series(
            chosen_series.title, [{"name": i.title} for i in all_issues])
    except Exception:
        collected = False

    for file_path in files:
        progress["done"] += 1
        app_state.update_operation(op_id, current=progress["done"], detail=os.path.basename(file_path))

        issue_text = extract_issue_number(os.path.basename(file_path))
        named_issues = (
            issues_by_norm.get(issue_text.lstrip('0') or '0', []) if issue_text else []
        )

        # Skip files that already have metadata (unless caller asked to
        # overwrite), but not one whose tags name a different issue than its
        # filename: one of the two is wrong, and skipping kept it that way.
        # Not asked of a collected series, where a trade is tagged <Number>1
        # of its own volume.
        if not overwrite_existing and _has_existing_comicinfo(file_path):
            if not collected and _existing_tag_conflict(file_path, home):
                _queue_issue_review(
                    job_id, folder_path, file_path, parsed_series, issue_text,
                    parsed_year, 'existing_tag_conflict', chosen_provider,
                    named_issues if len(named_issues) == 1 else [],
                )
            else:
                update_bulk_job_counts(job_id, skipped=1)
            continue

        # A file whose name gives another series was dropped in the wrong
        # folder; its number says nothing about this series' issues.
        other_series = match_guards.foreign_series_name(
            os.path.basename(file_path), home)
        if other_series:
            app_logger.debug(
                f"[bulk-meta] {os.path.basename(file_path)} names '{other_series}', "
                f"not '{chosen_series.title}'; sent to review")
            _queue_issue_review(
                job_id, folder_path, file_path, other_series, issue_text,
                parsed_year, 'series_mismatch', chosen_provider,
                named_issues if len(named_issues) == 1 else [],
            )
            continue

        if not issue_text:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=parsed_series,
                parsed_issue=None,
                parsed_year=parsed_year,
                reason='issue_no_match',
                candidates=_candidates_to_json([], 0),
            )
            update_bulk_job_counts(job_id, needs_review=1)
            continue

        norm = issue_text.lstrip('0') or '0'
        matches = issues_by_norm.get(norm, [])
        if len(matches) == 1 and _date_conflicted(
                file_path, matches[0], issue_text, chosen_series.year):
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=parsed_series,
                parsed_issue=issue_text,
                parsed_year=parsed_year,
                reason='date_conflict',
                candidates=[
                    {
                        "provider": chosen_provider,
                        "id": matches[0].id,
                        "issue_number": matches[0].issue_number,
                        "title": matches[0].title,
                        "cover_date": matches[0].cover_date,
                        "cover_url": matches[0].cover_url,
                        "series_id": matches[0].series_id,
                    }
                ],
            )
            update_bulk_job_counts(job_id, needs_review=1)
        elif len(matches) == 1:
            ok = _write_metadata(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                provider_name=chosen_provider,
                series=chosen_series,
                issue=matches[0],
                matched_via=matched_via,
                parsed_year=parsed_year,
                replace=replace,
                check_pages=True,
                page_peers=page_peers,
            )
            if ok is PAGE_COUNT_MISMATCH:
                page_mismatches += 1
                _queue_page_mismatch(
                    job_id, folder_path, file_path, parsed_series, issue_text,
                    parsed_year, chosen_provider, matches[0],
                )
            elif ok:
                update_bulk_job_counts(job_id, auto_accepted=1)
                if sidecars_pending:
                    ensure_folder_sidecars(folder_path, chosen_provider, chosen_series)
                    sidecars_pending = False
            else:
                update_bulk_job_counts(job_id, errors=1)
        elif len(matches) > 1:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=parsed_series,
                parsed_issue=issue_text,
                parsed_year=parsed_year,
                reason='issue_ambiguous',
                candidates=[
                    {
                        "provider": chosen_provider,
                        "id": m.id,
                        "issue_number": m.issue_number,
                        "title": m.title,
                        "cover_date": m.cover_date,
                        "cover_url": m.cover_url,
                        "series_id": m.series_id,
                    }
                    for m in matches[:8]
                ],
            )
            update_bulk_job_counts(job_id, needs_review=1)
        else:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=parsed_series,
                parsed_issue=issue_text,
                parsed_year=parsed_year,
                reason='issue_no_match',
                candidates=[],
            )
            update_bulk_job_counts(job_id, needs_review=1)

    if sidecars_pending and not page_mismatches:
        ensure_folder_sidecars(folder_path, chosen_provider, chosen_series)
    elif sidecars_pending:
        app_logger.info(
            f"[bulk-meta] No cvinfo written for {folder_path}: {page_mismatches} "
            f"file(s) have far more pages than the matched issues"
        )


def _queue_page_mismatch(job_id, folder_path, file_path, parsed_series, issue_text,
                         parsed_year, provider_name, issue: IssueResult) -> None:
    """Send a file whose page count contradicts its matched issue to review."""
    _queue_issue_review(
        job_id, folder_path, file_path, parsed_series, issue_text, parsed_year,
        'page_count_mismatch', provider_name, [issue],
    )


def _queue_issue_review(job_id, folder_path, file_path, parsed_series, issue_text,
                        parsed_year, reason, provider_name, issues) -> None:
    """Send one file to review, offering ``issues`` as its candidates.

    The candidate is the issue the automatic path would have written. It is
    the user's to accept: a match chosen in review is written without the
    checks that sent it here.
    """
    add_review_item(
        job_id=job_id,
        folder_path=folder_path,
        file_path=file_path,
        parsed_series=parsed_series,
        parsed_issue=issue_text,
        parsed_year=parsed_year,
        reason=reason,
        candidates=[
            {
                "provider": provider_name,
                "id": issue.id,
                "issue_number": issue.issue_number,
                "title": issue.title,
                "cover_date": issue.cover_date,
                "cover_url": issue.cover_url,
                "series_id": issue.series_id,
            }
            for issue in issues
        ],
    )
    update_bulk_job_counts(job_id, needs_review=1)


def _mapped_series(
    folder_path: str, providers: List[str]
) -> Tuple[bool, Optional[str], Optional[SearchResult]]:
    """The series CLU has mapped to this folder, as ``(mapped, provider, series)``.

    ``mapped`` is False when no series is mapped here and the caller resolves
    the folder as before. When it is True the caller must not fall back to the
    covers or the name search, even with ``series`` None (the mapping is
    ambiguous, or none of the job's providers has that series): the folder
    goes to review instead.

    Metron is asked first when it is one of the job's providers, by its own id
    or by the mapped ComicVine volume id, then ComicVine by that volume id.
    """
    try:
        from core.series_json_builder import mapped_folder_ids
        ids = mapped_folder_ids(folder_path)
    except Exception as e:
        app_logger.debug(f"Mapped series lookup failed for {folder_path}: {e}")
        return False, None, None
    if not ids:
        return False, None, None
    if ids.get("ambiguous"):
        app_logger.info(
            f"[bulk-meta] {folder_path} is mapped to more than one series; sent to review")
        return True, None, None

    metron_id, cv_id = ids.get("metron_id"), ids.get("cv_id")
    for pname in providers:
        if pname not in ('metron', 'comicvine', 'comicvine_sqlite'):
            continue
        provider = _instantiate_provider(pname)
        if provider is None:
            continue
        try:
            if pname == 'metron':
                series_id = metron_id
                if not series_id and cv_id:
                    from models import metron as metron_mod
                    series_id = metron_mod.get_series_id_by_comicvine_id(
                        provider._get_api(), cv_id)
            else:
                series_id = cv_id
            series = provider.get_series(str(series_id)) if series_id else None
        except Exception as e:
            app_logger.warning(f"Mapped series lookup on {pname} failed for {folder_path}: {e}")
            series = None
        if series is not None:
            app_logger.info(
                f"[bulk-meta] Using the series mapped to {folder_path}: "
                f"{pname} {series.id}")
            return True, pname, series
    app_logger.info(
        f"[bulk-meta] {folder_path} is mapped to a series none of the job's "
        f"providers could return; sent to review")
    return True, None, None


def _folder_cover_series(providers: List[str], files: List[str]) -> Optional[SearchResult]:
    """A series folder's Metron series, read from the covers of its first files.

    Asked before the name search for a folder with no cvinfo: Metron's name
    search is a substring match, and its top hit for "Crimson" can be "Batman:
    Crimson Mist". Only when Metron is one of the job's providers, so a re-tag
    forced to another provider never takes a Metron series. None means "match
    by name as before".
    """
    if 'metron' not in providers:
        return None
    provider = _instantiate_provider('metron')
    if provider is None:
        return None
    try:
        from models import metron
        from models.providers import ProviderType
        from routes.metadata import cover_series_samples

        hit = metron.resolve_series_by_cover(provider._get_api(), cover_series_samples(files))
        if not hit:
            return None
        series = provider.get_series(str(hit["series_id"]))
        if series is not None:
            if not series.title:
                series.title = hit["series_name"]
            return series
        return SearchResult(
            provider=ProviderType.METRON,
            id=str(hit["series_id"]),
            title=hit["series_name"],
            year=hit["series_year"],
        )
    except Exception as e:
        app_logger.warning(f"Cover series lookup failed for {os.path.dirname(files[0]) if files else ''}: {e}")
        return None


def _oneshot_cover_match(
    providers: List[str],
    file_path: str,
    file_series: str,
    issue_text: str,
    file_year: Optional[int],
) -> Optional[Tuple[SearchResult, IssueResult]]:
    """Identify a one-shot file from its cover, through Metron.

    A one-shot folder has no cvinfo and every file is its own series, so the
    filename is all the name search has. ``metron.match_issue_by_cover`` asks
    Metron which issue carries this cover and accepts only an answer the
    filename agrees with. Returns ``(series, issue)`` or None, in which case
    the caller resolves the series by name as before.
    """
    if 'metron' not in providers:
        return None
    provider = _instantiate_provider('metron')
    if provider is None:
        return None
    try:
        from models import metron
        from models.providers import ProviderType

        hit = metron.match_issue_by_cover(
            provider._get_api(), file_path, file_series, issue_text, file_year
        )
        if not hit:
            return None
        issue = provider.get_issue(str(hit["id"]))
        if issue is None:
            return None
        series = SearchResult(
            provider=ProviderType.METRON,
            id=str(hit["series_id"]),
            title=hit["series_name"],
            year=hit["series_year"],
        )
        return series, issue
    except Exception as e:
        app_logger.warning(f"Cover match failed for {file_path}: {e}")
        return None


def _process_oneshot_folder(
    job_id: str,
    op_id: str,
    folder_path: str,
    files: List[str],
    providers: List[str],
    overwrite_existing: bool,
    progress: Dict[str, int],
    options: Optional[Dict] = None,
) -> None:
    """Process a folder of unrelated single issues (a "oneshots" folder).

    Unlike _process_folder, there is no single folder series: each file is
    resolved independently from its own filename (series name + year), matched
    to an issue, and written. No cvinfo/series.json sidecar is written. A file
    with no parseable issue number is treated as issue ``#1`` (one-shots are a
    single issue). Anything that can't be auto-resolved is queued for file-level
    review.
    """
    # Small per-folder cache so repeated series in the same folder don't refetch.
    series_cache: Dict[Tuple[str, Optional[int]], Tuple[Optional[str], Optional[SearchResult], Dict[str, List[IssueResult]]]] = {}

    for file_path in files:
        progress["done"] += 1
        app_state.update_operation(op_id, current=progress["done"], detail=os.path.basename(file_path))

        # Skip files that already have metadata (unless caller asked to overwrite).
        if not overwrite_existing and _has_existing_comicinfo(file_path):
            update_bulk_job_counts(job_id, skipped=1)
            continue

        base = os.path.basename(file_path)
        file_series = extract_series_name_from_filename(base)
        file_year = extract_year_from_name(base)
        # One-shots are a single issue; default a missing issue number to #1.
        issue_text = extract_issue_number(base) or "1"

        # The cover first: it names the issue directly, where the filename can
        # only name a series to guess from. A per-file answer, so it never
        # touches series_cache.
        covered = _oneshot_cover_match(
            providers, file_path, file_series, issue_text, file_year
        )
        if covered and not _date_conflicted(
                file_path, covered[1], issue_text, covered[0].year):
            ok = _write_metadata(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                provider_name='metron',
                series=covered[0],
                issue=covered[1],
                matched_via='oneshot_cover',
                parsed_year=file_year,
                replace=bool((options or {}).get("replace")),
                check_pages=True,
            )
            if ok is PAGE_COUNT_MISMATCH:
                _queue_page_mismatch(
                    job_id, folder_path, file_path, file_series, issue_text,
                    file_year, 'metron', covered[1],
                )
            else:
                update_bulk_job_counts(job_id, **({"auto_accepted": 1} if ok else {"errors": 1}))
            continue

        cache_key = (file_series, file_year)
        if cache_key in series_cache:
            prov_name, series, issues_by_norm = series_cache[cache_key]
        else:
            prov_name, series, all_candidates = _resolve_series_auto(
                providers, file_series, file_year
            )
            if series is None:
                reason = 'series_ambiguous' if all_candidates else 'series_no_match'
                add_review_item(
                    job_id=job_id,
                    folder_path=folder_path,
                    file_path=file_path,
                    parsed_series=file_series,
                    parsed_issue=issue_text,
                    parsed_year=file_year,
                    reason=reason,
                    candidates=_candidates_to_json(all_candidates),
                )
                update_bulk_job_counts(job_id, needs_review=1)
                series_cache[cache_key] = (None, None, {})
                continue

            provider = _instantiate_provider(prov_name)
            try:
                all_issues = provider.get_issues(str(series.id)) if provider else []
            except Exception as e:
                app_logger.warning(f"get_issues failed for {file_path}: {e}")
                all_issues = []
            issues_by_norm = {}
            for i in all_issues:
                key = (i.issue_number or '').lstrip('0') or '0'
                issues_by_norm.setdefault(key, []).append(i)
            series_cache[cache_key] = (prov_name, series, issues_by_norm)

        # A cached miss (unresolved series) still queues this file for review.
        if series is None:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=file_series,
                parsed_issue=issue_text,
                parsed_year=file_year,
                reason='series_no_match',
                candidates=[],
            )
            update_bulk_job_counts(job_id, needs_review=1)
            continue

        norm = issue_text.lstrip('0') or '0'
        matches = issues_by_norm.get(norm, [])
        if len(matches) == 1 and _date_conflicted(
                file_path, matches[0], issue_text, series.year):
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=file_series,
                parsed_issue=issue_text,
                parsed_year=file_year,
                reason='date_conflict',
                candidates=[
                    {
                        "provider": prov_name,
                        "id": matches[0].id,
                        "issue_number": matches[0].issue_number,
                        "title": matches[0].title,
                        "cover_date": matches[0].cover_date,
                        "cover_url": matches[0].cover_url,
                        "series_id": matches[0].series_id,
                    }
                ],
            )
            update_bulk_job_counts(job_id, needs_review=1)
        elif len(matches) == 1:
            ok = _write_metadata(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                provider_name=prov_name,
                series=series,
                issue=matches[0],
                matched_via='oneshot_filename',
                parsed_year=file_year,
                replace=bool((options or {}).get("replace")),
                check_pages=True,
            )
            if ok is PAGE_COUNT_MISMATCH:
                _queue_page_mismatch(
                    job_id, folder_path, file_path, file_series, issue_text,
                    file_year, prov_name, matches[0],
                )
            elif ok:
                update_bulk_job_counts(job_id, auto_accepted=1)
            else:
                update_bulk_job_counts(job_id, errors=1)
        elif len(matches) > 1:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=file_series,
                parsed_issue=issue_text,
                parsed_year=file_year,
                reason='issue_ambiguous',
                candidates=[
                    {
                        "provider": prov_name,
                        "id": m.id,
                        "issue_number": m.issue_number,
                        "title": m.title,
                        "cover_date": m.cover_date,
                        "cover_url": m.cover_url,
                        "series_id": m.series_id,
                    }
                    for m in matches[:8]
                ],
            )
            update_bulk_job_counts(job_id, needs_review=1)
        else:
            add_review_item(
                job_id=job_id,
                folder_path=folder_path,
                file_path=file_path,
                parsed_series=file_series,
                parsed_issue=issue_text,
                parsed_year=file_year,
                reason='issue_no_match',
                candidates=[],
            )
            update_bulk_job_counts(job_id, needs_review=1)


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------


def _expand_scope(scope: str, paths: List[str], overwrite_existing: bool) -> Dict[str, List[str]]:
    if scope == 'files':
        return _group_files_by_folder(paths)
    if scope == 'folder':
        merged: Dict[str, List[str]] = {}
        for root in paths:
            for folder, files in _enumerate_folder_recursive(root, only_missing=not overwrite_existing).items():
                merged.setdefault(folder, []).extend(files)
        # Dedupe.
        for k, v in merged.items():
            merged[k] = sorted(set(v))
        return merged
    raise ValueError(f"Unknown scope: {scope}")


UNTAGGED = "untagged"


def _provider_of_file(file_path: str, stored: Optional[str]) -> str:
    """The provider that tagged ``file_path`` ('' when none), using the index
    value when it has been read and the archive itself when it has not."""
    if stored is not None:
        return stored
    try:
        from core.comicinfo import read_comicinfo_from_zip, provider_from_notes
        return provider_from_notes(read_comicinfo_from_zip(file_path).get("Notes")) or ""
    except Exception:
        return ""


def _filter_by_provider(
    buckets: Dict[str, List[str]],
    only_from: Optional[List[str]],
    skip_provider: Optional[str],
) -> Dict[str, List[str]]:
    """Narrow a scope to the files a re-tag should touch.

    ``only_from`` keeps files currently tagged by one of those providers
    (``UNTAGGED`` also takes files with no recognisable provider or no XML);
    ``skip_provider`` drops files already tagged by the target, which would be
    a pointless rewrite and API call.
    """
    if not only_from and not skip_provider:
        return buckets
    all_paths = [f for files in buckets.values() for f in files]
    stored = get_providers_for_paths(all_paths) or {}
    wanted = set(only_from or [])
    out: Dict[str, List[str]] = {}
    for folder, files in buckets.items():
        keep = []
        for f in files:
            prov = _provider_of_file(f, stored.get(f))
            if skip_provider and prov == skip_provider:
                continue
            if wanted and (prov or UNTAGGED) not in wanted:
                continue
            keep.append(f)
        if keep:
            out[folder] = keep
    return out


def start_bulk_job(
    scope: str,
    paths: List[str],
    library_id: Optional[int] = None,
    overwrite_existing: bool = False,
    provider: Optional[str] = None,
    replace: bool = False,
    only_from: Optional[List[str]] = None,
    allowed=None,
) -> str:
    """Kick off a bulk metadata job in the background.

    ``allowed`` is the requester's write scope captured in the request
    (``core.path_access.capture_write_scope``; None = unrestricted). The scope
    expansion runs here, before the job is queued, and is narrowed to it: a
    folder outside the grants is dropped with its files, so the runner -- which
    has no request user -- only ever sees paths the request was authorised for.

    ``provider`` forces a re-tag from that single provider (the library's
    order is ignored and there is no fallback to another source -- a miss goes
    to review). It implies ``overwrite_existing``. ``replace`` writes only that
    provider's data. ``only_from`` limits the job to files currently tagged by
    those providers (or ``"untagged"``); files already tagged by ``provider``
    are always skipped.

    Returns the job_id immediately. Progress is exposed via app_state
    operations (id == job_id) and via the bulk_metadata_job table.
    """
    job_id = uuid.uuid4().hex

    if not library_id and paths:
        from helpers.library import resolve_provider_library_id
        library_id = resolve_provider_library_id(None, paths[0])

    if provider:
        overwrite_existing = True
    buckets = _expand_scope(scope, paths, overwrite_existing)
    buckets, dropped = filter_buckets(buckets, allowed)
    if dropped:
        app_logger.info(
            f"Bulk metadata job {job_id}: {dropped} file(s) outside the "
            f"requester's folder grants left out")
    if provider:
        buckets = _filter_by_provider(buckets, only_from, provider)
    total_folders = len(buckets)
    total_files = sum(len(v) for v in buckets.values())

    create_bulk_job(
        job_id=job_id,
        scope_type=('folder_recursive' if scope == 'folder' else 'files'),
        scope_payload={'paths': paths, 'provider': provider, 'replace': replace,
                       'only_from': only_from},
        library_id=library_id,
        overwrite_existing=overwrite_existing,
    )
    update_bulk_job_counts(job_id, total_folders=total_folders, total_files=total_files)

    providers = [provider] if provider else _enabled_providers_for_library(library_id)
    if not providers:
        # No library_id, or library has no providers configured. Fall back to a
        # sensible default order — Metron first since it's the most reliable.
        providers = ['metron', 'comicvine', 'gcd', 'gcd_api']

    def _runner(op_id):
        progress = {"done": 0}
        try:
            for folder_path, files in buckets.items():
                _process_folder(
                    job_id=job_id,
                    op_id=op_id,
                    folder_path=folder_path,
                    files=sorted(files),
                    providers=providers,
                    overwrite_existing=overwrite_existing,
                    progress=progress,
                    options={'provider': provider, 'replace': replace},
                )
            complete_bulk_job(job_id, 'completed')
            app_state.update_operation(op_id, current=total_files, detail='Done')
            app_state.complete_operation(op_id, error=False)
        except Exception as e:
            app_logger.error(f"Bulk metadata job {job_id} failed: {e}")
            app_logger.debug(traceback.format_exc())
            complete_bulk_job(job_id, 'error')
            app_state.complete_operation(op_id, error=True)

    # Every file is a provider lookup plus a full CBZ rewrite, so the job runs on
    # the shared one-worker FIFO (core/job_queue.py) instead of a thread of its
    # own: two bulk jobs, or one beside a post-move tagging batch, used to hit
    # the providers and rewrite archives side by side. A job waiting its turn
    # shows as "queued" in the ops indicator and in /progress.
    from core.job_queue import file_jobs
    op_id = file_jobs.submit(
        'bulk_metadata',
        f"Bulk metadata: {total_files} files across {total_folders} folder(s)",
        total_files,
        _runner,
    )
    # The UI tracks job_id; app_state has its own id for the op.
    _OP_ID_MAP[job_id] = op_id
    return job_id


# Maps bulk_metadata_job.id → app_state operation id. Both are uuid-like
# strings; this layer exists so we can keep the public job_id stable across
# app_state's TTL-driven pruning.
_OP_ID_MAP: Dict[str, str] = {}


def get_op_id_for_job(job_id: str) -> Optional[str]:
    return _OP_ID_MAP.get(job_id)
