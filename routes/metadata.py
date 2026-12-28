"""
Metadata Blueprint

Provides routes for:
- CBZ metadata extraction and ComicInfo.xml management
- GCD (Grand Comics Database) metadata search
- ComicVine metadata search
- Batch metadata processing
- Provider management (credentials, testing, library config)
- XML field updates
"""

import os
import re
import json
import time
import shutil
import zipfile
import zlib
import threading
import traceback
import sqlite3
from datetime import datetime
from flask import (Blueprint, request, jsonify, Response,
                   stream_with_context, current_app)
import core.app_state as app_state
from core.app_logging import app_logger
from core.auth import require_role
from core.series_names import ascii_words
from core.filename_parse import (
    SIGN_CLASS,
    TRAILING_ISSUE,
    ends_with_issue_number,
    prefix_before_first_group,
)
from helpers.library import is_valid_library_path, resolve_provider_library_id
from models import gcd, inducks, metron, comicvine, comicvine_sqlite
from models.gcd import STOPWORDS

metadata_bp = Blueprint('metadata', __name__)


# Hard wall-clock budget (seconds) for a single ComicVine attempt in the
# search-metadata cascade. Slightly above the Simyan per-request httpx timeout
# (COMICVINE_TIMEOUT, default 20s) so a slow-but-completing response isn't
# killed, while a true hang (rate-limiter / SQLite-lock blocking that happens
# before the HTTP call) is bounded so the cascade can fail over to the next
# provider. Overridable via COMICVINE_TIMEOUT (+5s headroom).
try:
    CV_ATTEMPT_TIMEOUT = int(os.environ.get("COMICVINE_TIMEOUT", "20")) + 5
except (ValueError, TypeError):
    CV_ATTEMPT_TIMEOUT = 25


# =============================================================================
# Helper Functions (used by multiple routes)
# =============================================================================

# The ComicInfo serializer and its text normalizer live in core.comicinfo --
# there used to be a second, drifting copy in models/comicvine.py. Re-exported
# here because callers and tests import them from this module.
from core.comicinfo import generate_comicinfo_xml, _as_text  # noqa: F401


from core.metadata_dates import (
    evaluate as evaluate_issue_date,
    issue_year_from_filename,
    year_is_issue_level,
    MODE_ENFORCE as DATE_MODE_ENFORCE,
    issue_year_fits,
    year_of,
)


def extract_year_from_name(name):
    """Extract year from a filename or folder name in (YYYY) or vYYYY format.

    Module-level so the bulk-metadata orchestrator can reuse the same parsing.
    """
    if not name:
        return None
    match = re.search(r'\((\d{4})\)', name)
    if match:
        return int(match.group(1))
    match = re.search(r'v(\d{4})', name)
    if match:
        return int(match.group(1))
    return None


def _issue_date_of(metadata, provider=None):
    """The matched issue's *own* date from a ComicInfo dict, or None.

    Returns 'YYYY' or 'YYYY-MM'. Providers agree on the ComicInfo field names
    but not on how much of the date they fill in, so take the year and add the
    month only when it is there.

    None when the provider's ``Year`` is the year the series began rather than
    this issue's: the dict has no field distinguishing the two, so the caller
    must say which provider produced it. Keeping that decision here means there
    is one place that answers "is there a real issue date in here", rather than
    a guard at each call site that can drift.
    """
    if not metadata or not year_is_issue_level(provider):
        return None
    year = metadata.get('Year')
    if not year:
        return None
    month = metadata.get('Month')
    try:
        if month:
            return f"{int(year):04d}-{int(month):02d}"
        return f"{int(year):04d}"
    except (TypeError, ValueError):
        return None


def _volume_year_of(metadata, fallback=None):
    """The start year of the volume a ComicInfo dict was matched from, or
    ``fallback``.

    Metron, ComicVine and the GCD API all write the series start year into
    ``Volume``; GCD's own volume *numbers* ("3") are not years and are
    discarded by ``year_of``. Fed to the date check so a filename's series
    year is not mistaken for the issue's cover year.
    """
    if metadata:
        found = year_of(metadata.get('Volume'))
        if found:
            return found
    return year_of(fallback)


def comicvine_search_term(series_name):
    """A series name as ComicVine's volume search wants it: the punctuation
    that splits or breaks a query becomes a space. The single-file route, the
    cascade and the local-dump lookup each pasted this."""
    term = re.sub(r'[:\-\u2013\u2014\'\"\.\,\!\?]', ' ', series_name or '')
    return re.sub(r'\s+', ' ', term).strip()


def _same_title(a, b):
    """Exact title equality for "is this the one result we may take without
    asking": case and outer whitespace only. Deliberately strict -- a looser
    comparison here auto-selects a series the user never saw."""
    return (a or '').lower().strip() == (b or '').lower().strip()


def extract_series_name_from_folder(folder_name):
    """Strip year/volume/'- complete' suffixes from a folder name to get the series."""
    if not folder_name:
        return ""
    s = folder_name
    s = re.sub(r'\s*\(\d{4}\).*$', '', s)
    s = re.sub(r'\s*v\d+.*$', '', s)
    s = re.sub(r'\s*-\s*complete.*$', '', s, flags=re.IGNORECASE)
    return s.strip()


def extract_series_name_from_filename(filename):
    """Best-effort series name extraction from a CBZ filename.

    The one copy for the metadata-lookup paths (single-file, batch and bulk),
    built on the anchor rule in core/filename_parse.py: in
    "Series 001 (2014) - Title" the name ends where the issue number starts,
    and the title after the year is not part of it.
    """
    if not filename:
        return ""
    s = os.path.splitext(filename)[0]
    prefix, has_group = prefix_before_first_group(s)
    if has_group and ends_with_issue_number(prefix):
        s = prefix
    else:
        s = re.sub(r'\s*\(\d{4}\)', '', s)
    # "Issue 3" / "Issue -1" first: the trailing-number strip below would take
    # the digits and leave the word.
    s = re.sub(rf'\s+Issue\s+{SIGN_CLASS}?\d+(?:\.\w+)?', '', s, flags=re.IGNORECASE)
    # An explicit "#NNN" marks the issue wherever it sits; what follows it is
    # an issue title ("Nightwing #117 - Absolute Power").
    s = re.sub(rf'\s*#{SIGN_CLASS}?\d.*$', '', s)
    # Exactly ONE trailing number is the issue. A signed or point issue
    # ("-001", "001.5", "001 of 5") goes as one token; a second strip would
    # take the "2099" out of "Spider-Man 2099 001". The glued form
    # ("Comic-001") is tried only when the spaced one found nothing.
    stripped, found = TRAILING_ISSUE.subn('', s)
    if not found:
        stripped = re.sub(r'\d{1,4}\s*$', '', s)
    # Drop the separator a "Series - 003" style leaves behind. A name that is
    # nothing but a number ("300 (1998)") keeps it.
    stripped = re.sub(r'[\s\-_:;,]+$', '', stripped)
    return (stripped or s).strip()


def cover_series_samples(files):
    """The first files of a folder, parsed for ``metron.resolve_series_by_cover``.

    ``[(path, series, issue, year), ...]`` in name order, which is issue order
    for a series folder. The issue is left as ``None`` when the name has none:
    defaulting it to "1" would let the cover check agree on a number the
    filename never gave.
    """
    samples = []
    for path in sorted(files, key=lambda p: os.path.basename(p).lower()):
        name = os.path.basename(path)
        samples.append((
            path,
            extract_series_name_from_filename(name),
            comicvine.extract_issue_number(name),
            extract_year_from_name(name),
        ))
        if len(samples) >= metron.COVER_SERIES_MAX_FILES:
            break
    return samples


def series_issue_year_from_filename(filename):
    """``(series, issue, year)`` for a provider lookup, from a filename alone.

    Never returns an empty series or issue: a name with no issue number is a
    one-shot or graphic novel and is looked up as issue "1", and a name that
    strips to nothing is searched as it stands. ``year`` is the first
    "(YYYY)" group, or None.
    """
    stem = os.path.splitext(filename or "")[0]
    series = extract_series_name_from_filename(filename) or stem.strip()
    issue = comicvine.extract_issue_number(filename or "") or "1"
    year_match = re.search(r'\((\d{4})\)', stem)
    return series, issue, int(year_match.group(1)) if year_match else None


class DamagedArchiveError(Exception):
    """A page in the archive will not decompress, so ComicInfo.xml was not
    written. The message is written for the user: every caller of
    add_comicinfo_to_cbz reports ``str(e)``."""


def add_comicinfo_to_cbz(file_path, comicinfo_xml_bytes, merge_existing=True):
    """
    Writes ComicInfo.xml at the ROOT of the CBZ.
    - Removes any existing ComicInfo.xml (case-insensitive)
    - Uses UTF-8 bytes for content
    - Rebuilds the entire ZIP by extracting and recompressing (matches single_file.py approach)
    - Handles RAR files incorrectly named as CBZ

    With merge_existing (the default), tags the archive already had that the new
    metadata does not supply are carried forward instead of being destroyed --
    no provider covers every ComicInfo field, so a plain rebuild loses data on
    every re-tag. Pass merge_existing=False for a true replace.
    """
    from cbz_ops.single_file import convert_single_rar_file
    from cbz_ops.salvage import read_entry_lenient
    from core.comicinfo import merge_comicinfo_bytes
    from helpers.archive_paths import safe_member_path

    # Safety: ensure bytes
    if isinstance(comicinfo_xml_bytes, str):
        comicinfo_xml_bytes = comicinfo_xml_bytes.encode("utf-8")

    # Create temp directory and file in the same directory as the source file
    file_dir = os.path.dirname(file_path) or '.'
    base_name = os.path.splitext(os.path.basename(file_path))[0]

    # Create temporary extraction directory (sequential writes are fine on the
    # data volume, so extract in place next to the source file).
    temp_extract_dir = os.path.join(file_dir, f".tmp_extract_{base_name}_{os.getpid()}")

    from helpers import describe_archive_error, open_zip_for_write

    try:
        # Step 1: Extract all files to temporary directory
        os.makedirs(temp_extract_dir, exist_ok=True)
        corrupted_files = []

        with zipfile.ZipFile(file_path, 'r') as src:
            for filename in src.namelist():
                # Skip any existing ComicInfo.xml -- but read it first so the
                # tags the new metadata omits can be carried forward.
                if os.path.basename(filename).lower() == "comicinfo.xml":
                    if merge_existing:
                        try:
                            comicinfo_xml_bytes = merge_comicinfo_bytes(
                                comicinfo_xml_bytes, src.read(filename)
                            )
                        except Exception as merge_error:
                            app_logger.warning(
                                f"Could not merge existing ComicInfo.xml in {file_path}: {merge_error}"
                            )
                    continue
                try:
                    src.extract(filename, temp_extract_dir)
                except (zlib.error, EOFError) as stream_error:
                    # The compressed stream itself is broken. Unlike a bad CRC
                    # below, there are no bytes to copy, and writing the
                    # archive without the page would drop it silently. Nothing
                    # has been written yet, so the file is left as it was.
                    # This used to escape as a bare "Error -3 while
                    # decompressing data", shown under a "No Metadata" toast,
                    # with nothing on Library Health.
                    app_logger.error(
                        f"Cannot write ComicInfo.xml to {file_path}: {filename} "
                        f"will not decompress ({describe_archive_error(stream_error)})"
                    )
                    # record_problem refuses a staging path, so only promise
                    # the Library Health row when it was written.
                    listed = False
                    try:
                        from core.problem_files import (
                            SOURCE_METADATA_WRITE,
                            record_problem,
                        )

                        listed = record_problem(
                            file_path, SOURCE_METADATA_WRITE, exc=stream_error
                        ) is True
                    except Exception:
                        pass
                    raise DamagedArchiveError(
                        f"This file is damaged: {os.path.basename(filename)} cannot "
                        "be read, so metadata was not written and the file is "
                        "unchanged. Replace the file"
                        + (" (it is listed on Library Health)." if listed else ".")
                    ) from stream_error
                except zipfile.BadZipFile as crc_error:
                    # Handle corrupted files with bad CRC
                    app_logger.warning(f"Corrupted file in archive (bad CRC): {filename} - attempting raw copy")
                    corrupted_files.append(filename)
                    try:
                        # Never join the raw member name onto the folder:
                        # extract() sanitises it and this fallback did not, so
                        # a "../" entry with a wrong CRC was written outside
                        # the extraction folder (GHSA-6p2x-pmgg-9qjj).
                        target_path = safe_member_path(temp_extract_dir, filename)
                        # Only the checksum is waived, so the whole entry is
                        # kept. The old chunked read lost the final chunk when
                        # the CRC check fired, leaving the page short or empty.
                        data, _crc_ok = read_entry_lenient(src, src.getinfo(filename))
                        os.makedirs(os.path.dirname(target_path), exist_ok=True)
                        with open(target_path, 'wb') as out:
                            out.write(data)
                    except Exception as copy_error:
                        app_logger.error(f"Failed to copy corrupted file {filename}: {copy_error}")
                        # Skip this file entirely
                        continue

        if corrupted_files:
            app_logger.warning(f"Archive had {len(corrupted_files)} corrupted file(s), processed with best effort")
            # This list used to be assembled here and then dropped on the
            # floor. It is the most precise damage report in the codebase --
            # it names the exact entries -- and it is a *degraded success*:
            # the rewrite completes, but those pages were copied without CRC
            # verification and may now be blank. Recording it lets the Problem
            # Files page say so instead of the user finding out mid-read.
            try:
                from core.problem_files import (
                    CLASS_CORRUPT_ENTRIES,
                    SOURCE_METADATA_WRITE,
                    record_problem,
                )

                shown = ", ".join(os.path.basename(f) for f in corrupted_files[:3])
                if len(corrupted_files) > 3:
                    shown += f" and {len(corrupted_files) - 3} more"
                record_problem(
                    file_path,
                    SOURCE_METADATA_WRITE,
                    error_class=CLASS_CORRUPT_ENTRIES,
                    error_message=(
                        f"{len(corrupted_files)} archive entr"
                        f"{'y' if len(corrupted_files) == 1 else 'ies'} failed "
                        f"CRC and {'was' if len(corrupted_files) == 1 else 'were'} "
                        f"copied unverified: {shown}"
                    ),
                )
            except Exception:
                pass

        # Step 2: Write ComicInfo.xml to temp directory
        comicinfo_path = os.path.join(temp_extract_dir, "ComicInfo.xml")
        with open(comicinfo_path, 'wb') as f:
            f.write(comicinfo_xml_bytes)

        # Step 3: Recompress everything into new CBZ (sorted for consistency).
        # open_zip_for_write assembles on a local volume and moves the finished
        # archive onto file_path, so we never seek the data mount (which can
        # raise "OSError: [Errno 29] Illegal seek" on mergerfs/network/FUSE).
        with open_zip_for_write(file_path) as dst:
            # Get all files and sort them
            all_files = []
            for root_dir, dirs, files in os.walk(temp_extract_dir):
                for file in files:
                    file_path_full = os.path.join(root_dir, file)
                    arcname = os.path.relpath(file_path_full, temp_extract_dir)
                    all_files.append((file_path_full, arcname))

            # Sort by arcname for consistent ordering
            all_files.sort(key=lambda x: x[1])

            # Write all files
            for file_path_full, arcname in all_files:
                dst.write(file_path_full, arcname)

        if not corrupted_files:
            # Every entry was read and rewritten cleanly, so an earlier
            # metadata-write row for this path (a damaged file the user has
            # since replaced) no longer describes it.
            try:
                from core.problem_files import SOURCE_METADATA_WRITE, clear_problem

                clear_problem(file_path, SOURCE_METADATA_WRITE)
            except Exception:
                pass

    except zipfile.BadZipFile as e:
        # Handle the case where a .cbz file is actually a RAR file
        if "File is not a zip file" in str(e) or "BadZipFile" in str(e):
            app_logger.warning(f"Detected that {os.path.basename(file_path)} is not a valid ZIP file. Attempting to convert from RAR...")

            # Clean up any partial extraction
            if os.path.exists(temp_extract_dir):
                shutil.rmtree(temp_extract_dir, ignore_errors=True)

            # Rename to .rar for conversion
            rar_file = os.path.join(file_dir, base_name + ".rar")
            shutil.move(file_path, rar_file)

            # Convert RAR to CBZ
            app_logger.info(f"Converting {base_name}.rar to CBZ format...")
            temp_conversion_dir = os.path.join(file_dir, f".temp_{base_name}")
            success = convert_single_rar_file(rar_file, file_path, temp_conversion_dir)

            if success:
                # Delete the RAR file
                if os.path.exists(rar_file):
                    os.remove(rar_file)
                # Clean up temp directory
                if os.path.exists(temp_conversion_dir):
                    shutil.rmtree(temp_conversion_dir, ignore_errors=True)

                app_logger.info(f"Successfully converted RAR to CBZ. Now adding ComicInfo.xml...")

                # Now recursively call this function to add ComicInfo.xml to the newly converted CBZ
                add_comicinfo_to_cbz(file_path, comicinfo_xml_bytes, merge_existing)
            else:
                app_logger.error(f"Failed to convert {base_name}.rar to CBZ")
                # Move the RAR file back to original CBZ name
                if os.path.exists(rar_file):
                    shutil.move(rar_file, file_path)
                raise Exception(f"File is actually a RAR archive and conversion failed")
        else:
            raise

    finally:
        # Clean up temp directory (open_zip_for_write cleans up its own temp).
        if os.path.exists(temp_extract_dir):
            shutil.rmtree(temp_extract_dir, ignore_errors=True)


# =============================================================================
# CBZ Metadata
# =============================================================================

# Interior pages sampled for the resolution figure. The cover is reported on
# its own: it is often a different size (a wraparound, a scan from another
# source), so averaging it in would misdescribe the pages.
_RESOLUTION_SAMPLE_PAGES = 5


def _page_order_key(name):
    """Natural sort, as the reader orders pages (/api/read/.../page/N)."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"([0-9]+)", name)]


def _image_size(zf, name):
    """(width, height) of one entry, read from its header only; None if unreadable."""
    from PIL import Image
    try:
        with zf.open(name) as fp, Image.open(fp) as img:
            return img.size
    except Exception:
        return None


def _sample_page_dimensions(zf, image_files):
    """Cover size plus the median size of a few evenly spaced interior pages.

    Header-only reads, so this stays cheap on a large archive. Returns
    ``{"cover": [w, h] | None, "pages": [w, h] | None, "sampled": n}``.
    """
    pages = sorted(
        (n for n in image_files
         if not n.startswith("__MACOSX") and not os.path.basename(n).startswith(".")),
        key=_page_order_key,
    )
    result = {"cover": None, "pages": None, "sampled": 0}
    if not pages:
        return result

    cover = _image_size(zf, pages[0])
    result["cover"] = list(cover) if cover else None

    interior = pages[1:]
    if interior:
        count = min(_RESOLUTION_SAMPLE_PAGES, len(interior))
        step = len(interior) / count
        picks = sorted({int(i * step + step / 2) for i in range(count)})
        sizes = [s for s in (_image_size(zf, interior[i]) for i in picks) if s]
        if sizes:
            sizes.sort(key=lambda s: s[0] * s[1])
            result["pages"] = list(sizes[len(sizes) // 2])
            result["sampled"] = len(sizes)
    return result


@metadata_bp.route('/cbz-metadata', methods=['GET'])
def cbz_metadata():
    """Extract metadata from a CBZ file.

    ``dimensions=1`` also samples page image sizes (``image_dimensions``);
    it is opt-in because only the duplicate compare needs it.
    """
    from core.path_access import (resolve_served_path, STAGING_TARGET,
                                  STAGING_WATCH)

    requested = request.args.get('path')
    if not requested:
        return jsonify({"error": "Invalid file path"}), 400

    # The CBZ Info modal opens from library pages and from the File Manager,
    # which also browses WATCH and TARGET (Clerks only). Library files need a
    # full folder grant, checked before anything is opened.
    served, refusal = resolve_served_path(
        requested, staging=(STAGING_TARGET, STAGING_WATCH), mode='full')
    if refusal:
        return jsonify({"error": refusal[0]}), refusal[1]
    file_path = served.path

    if not os.path.isfile(file_path):
        return jsonify({"error": "Invalid file path"}), 400

    if not (requested.lower().endswith(('.cbz', '.zip'))
            and file_path.lower().endswith(('.cbz', '.zip'))):
        return jsonify({"error": "File is not a CBZ"}), 400

    try:
        from core.comicinfo import read_comicinfo_xml

        metadata = {
            "file_size": os.path.getsize(file_path),
            # Changes whenever the archive is rewritten. The info modal puts
            # it on its page-image URLs: a browser reuses an image it already
            # loaded from the same URL, whatever the response headers say.
            "modified": int(os.path.getmtime(file_path) * 1000),
            "total_files": 0,
            "image_files": 0,
            "comicinfo": None,
            "file_list": []
        }

        # Open the CBZ file
        with zipfile.ZipFile(file_path, 'r') as zf:
            file_list = zf.namelist()
            metadata["total_files"] = len(file_list)

            # Count image files
            image_extensions = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'}
            image_files = []

            for file_name in file_list:
                ext = os.path.splitext(file_name.lower())[1]
                if ext in image_extensions:
                    image_files.append(file_name)

            metadata["image_files"] = len(image_files)

            if request.args.get('dimensions') == '1':
                metadata["image_dimensions"] = _sample_page_dimensions(zf, image_files)

            # Look for ComicInfo.xml
            from core.comicinfo import find_comicinfo_in_zip
            comicinfo_match = find_comicinfo_in_zip(zf)

            if comicinfo_match:
                try:
                    with zf.open(comicinfo_match) as xml_file:
                        xml_data = xml_file.read()
                        app_logger.info(f"Found ComicInfo.xml in {file_path}, size: {len(xml_data)} bytes")
                        comicinfo = read_comicinfo_xml(xml_data)
                        if comicinfo:
                            app_logger.info(f"Successfully parsed ComicInfo.xml with {len(comicinfo)} fields")
                            metadata["comicinfo"] = comicinfo
                        else:
                            app_logger.warning(f"ComicInfo.xml parsed but returned empty data")
                except Exception as e:
                    from helpers import describe_archive_error
                    app_logger.warning(
                        f"Error reading ComicInfo.xml from {file_path}: "
                        f"{describe_archive_error(e)}"
                    )
            else:
                app_logger.info(f"No ComicInfo.xml found in {file_path}")

            # Get first few files for preview
            metadata["file_list"] = sorted(file_list)[:10]  # First 10 files

        return jsonify(metadata)

    except Exception as e:
        app_logger.error(f"Error reading CBZ metadata {file_path}: {e}")
        return jsonify({"error": str(e)}), 500


def _remove_comicinfo_from_cbz(file_path):
    """Remove ComicInfo.xml from a single CBZ file.

    Returns dict with 'success' key (True/False) and optional 'error' message.
    """
    if not file_path or not os.path.exists(file_path):
        return {"success": False, "error": "File not found"}

    if not file_path.lower().endswith('.cbz'):
        return {"success": False, "error": "File is not a CBZ"}

    try:
        from helpers import open_zip_for_write

        # Bail out before rewriting if there's nothing to remove.
        with zipfile.ZipFile(file_path, 'r') as z:
            comicinfo_found = any(
                os.path.basename(n).lower() == "comicinfo.xml" for n in z.namelist()
            )
        if not comicinfo_found:
            return {"success": False, "error": "ComicInfo.xml not found in CBZ"}

        # open_zip_for_write assembles locally and moves the result into place,
        # so the source archive is fully read and closed before the move.
        with open_zip_for_write(file_path) as new_zip:
            with zipfile.ZipFile(file_path, 'r') as old_zip:
                for item in old_zip.infolist():
                    if os.path.basename(item.filename).lower() == "comicinfo.xml":
                        continue
                    new_zip.writestr(item, old_zip.read(item.filename))

        from core.database import set_has_comicinfo
        set_has_comicinfo(file_path, 0)

        app_logger.info(f"Successfully removed ComicInfo.xml from {file_path}")
        return {"success": True}

    except Exception as e:
        app_logger.error(f"Error removing ComicInfo.xml from {file_path}: {e}")
        return {"success": False, "error": str(e)}


def _staging_for(*which):
    from core.path_access import STAGING_TARGET, STAGING_WATCH
    names = {'watch': STAGING_WATCH, 'target': STAGING_TARGET}
    return tuple(names[w] for w in which)


# The File Manager browses WATCH and TARGET as well as the libraries, and the
# metadata actions it offers (CBZ Info, Fetch Metadata, Remove XML...) run on
# whatever it is showing. Staging folders are served to Clerks and up only.
FILE_MANAGER_STAGING = ('watch', 'target')


def metadata_write_refusal(*paths, staging=FILE_MANAGER_STAGING):
    """A JSON refusal if the current user may not write metadata to every one
    of ``paths``, else None.

    Containment in a library root (or the named staging folders) on the
    realpath, then a ``'full'`` folder grant for library paths
    (core.path_access.write_paths_refusal). Checked before anything is opened,
    written or queued, so a denied path reads the same as a missing one.
    Owners and single-user installs skip the grant step.
    """
    from core.path_access import write_paths_refusal

    refusal = write_paths_refusal(paths, staging=_staging_for(*staging))
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]
    return None


def resolve_metadata_write_path(path, staging=FILE_MANAGER_STAGING):
    """:func:`metadata_write_refusal` for one path, returning what was checked.

    ``(ServedPath, None)`` when the path may be written -- ``ServedPath.path``
    is the path re-expressed under ``ServedPath.root``, the configured root
    that really contains it -- or ``(None, json_refusal)``.
    """
    from core.path_access import resolve_served_path

    served, refusal = resolve_served_path(path, staging=_staging_for(*staging), mode='full')
    if refusal:
        return None, (jsonify({"success": False, "error": refusal[0]}), refusal[1])
    return served, None


@metadata_bp.route('/cbz-clear-comicinfo', methods=['POST'])
def cbz_clear_comicinfo():
    """Delete ComicInfo.xml from a CBZ file"""
    data = request.get_json(silent=True) or {}
    file_path = data.get('path')

    denied = metadata_write_refusal(file_path)
    if denied:
        return denied

    result = _remove_comicinfo_from_cbz(file_path)

    if not result["success"]:
        error = result["error"]
        if "not found in CBZ" in error:
            return jsonify(result), 404
        return jsonify(result), 400

    return jsonify(result)


# Tags the CBZ Info modal lets a user hand-edit (static/js/clu-cbz-info.js
# _fieldGroups, plus Translator). An allowlist so the route cannot be used to
# write arbitrary elements -- <Pages> in particular -- into ComicInfo.xml.
EDITABLE_COMICINFO_FIELDS = frozenset({
    'Title', 'Series', 'Number', 'Count', 'Volume',
    'AlternateSeries', 'AlternateNumber', 'AlternateCount',
    'Year', 'Month', 'Day', 'Publisher', 'Imprint', 'Format', 'PageCount',
    'LanguageISO', 'MetronId',
    'Writer', 'Penciller', 'Inker', 'Colorist', 'Letterer', 'CoverArtist',
    'Editor', 'Translator',
    'Genre', 'Characters', 'Teams', 'Locations', 'StoryArc', 'SeriesGroup',
    'MainCharacterOrTeam', 'AgeRating',
    'Summary', 'Notes', 'Web', 'ScanInformation', 'Review', 'CommunityRating',
    'BlackAndWhite', 'Manga',
})


@metadata_bp.route('/cbz-update-comicinfo', methods=['POST'])
def cbz_update_comicinfo():
    """Hand-edit ComicInfo.xml tags in one CBZ (the CBZ Info modal).

    Body: {"path": "...", "updates": {"Year": "1986", "Summary": ""}}

    A blank value removes the tag. A file with no ComicInfo.xml gets one. All
    staged edits land in a single archive rebuild. If the file ends up with no
    Notes, a manual-edit stamp is added (core.comicinfo.manual_edit_notes).
    """
    from core.comicinfo import (
        update_comicinfo_in_zip, find_comicinfo_in_zip, read_comicinfo_xml,
        manual_edit_notes,
    )
    from core.database import set_has_comicinfo

    data = request.get_json(silent=True) or {}
    file_path = data.get('path')
    updates = data.get('updates')

    if not isinstance(file_path, str) or not file_path:
        return jsonify({"success": False, "error": "File not found"}), 400
    # Library paths, or files staged under TARGET (as /api/update-xml allows).
    served, denied = resolve_metadata_write_path(file_path, staging=('target',))
    if denied:
        return denied
    # Every filesystem call below uses ``archive``: the realpath of the checked
    # path, re-asserted to lie under the root the check placed it in. Database
    # rows keep the byte-exact ``file_path`` they are keyed on.
    real_root = os.path.realpath(served.root)
    archive = os.path.realpath(served.path)
    if not archive.startswith(real_root + os.sep):
        return jsonify({"success": False, "error": "Access denied"}), 403
    if not os.path.isfile(archive):
        return jsonify({"success": False, "error": "File not found"}), 400
    if not (file_path.lower().endswith(('.cbz', '.zip'))
            and archive.lower().endswith(('.cbz', '.zip'))):
        return jsonify({"success": False, "error": "File is not a CBZ"}), 400
    if not isinstance(updates, dict) or not updates:
        return jsonify({"success": False, "error": "No updates provided"}), 400

    bad = sorted(k for k in updates if k not in EDITABLE_COMICINFO_FIELDS)
    if bad:
        return jsonify({"success": False, "error": f"Invalid field: {', '.join(bad)}"}), 400

    clean = {
        key: ('' if value is None else str(value).strip())
        for key, value in updates.items()
    }

    # Stamp Notes when the file would otherwise have none, so the auto-tag
    # sweeps (which read Notes as "already tagged") don't overwrite a
    # hand-tagged one-off. A Notes value the user sets -- or clears -- in this
    # save is theirs and is left exactly as given.
    if 'Notes' not in clean:
        existing_notes = ''
        try:
            with zipfile.ZipFile(archive, 'r') as zf:
                match = find_comicinfo_in_zip(zf)
                if match:
                    existing_notes =(read_comicinfo_xml(zf.read(match)) or {}).get('Notes') or ''
        except Exception as e:
            app_logger.warning(f"Could not read existing Notes from {file_path}: {e}")
        if not existing_notes.strip():
            clean['Notes'] = manual_edit_notes()

    try:
        update_comicinfo_in_zip(archive, clean, drop_empty=True)
    except Exception as e:
        app_logger.error(f"Error updating ComicInfo.xml in {file_path}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500

    app_logger.info(
        f"Updated ComicInfo.xml in {file_path}: {', '.join(sorted(clean))}"
    )

    comicinfo = {}
    try:
        with zipfile.ZipFile(archive, 'r') as zf:
            match = find_comicinfo_in_zip(zf)
            if match:
                comicinfo = read_comicinfo_xml(zf.read(match)) or {}
    except Exception as e:
        app_logger.warning(f"Could not re-read ComicInfo.xml from {file_path}: {e}")

    try:
        set_has_comicinfo(file_path, 1 if comicinfo else 0)
    except Exception as e:
        app_logger.warning(f"has_comicinfo sync failed for {file_path}: {e}")

    from routes.source_wall import XML_TO_CI_FIELD
    from core.database import update_file_index_ci_field
    for tag, value in clean.items():
        ci_field = XML_TO_CI_FIELD.get(tag)
        if not ci_field:
            continue
        try:
            update_file_index_ci_field(file_path, ci_field, value)
        except Exception as e:
            app_logger.warning(f"Failed to sync file_index {ci_field} for {file_path}: {e}")

    return jsonify({"success": True, "comicinfo": comicinfo})


@metadata_bp.route('/cbz-bulk-clear-comicinfo', methods=['POST'])
def cbz_bulk_clear_comicinfo():
    """Remove ComicInfo.xml from multiple CBZ files in bulk."""
    data = request.get_json(silent=True) or {}
    paths = data.get('paths', [])
    directory = data.get('directory')

    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        return jsonify({"success": False, "error": "paths must be a list"}), 400

    # Every named path (or the directory) is checked before anything is listed
    # or queued; one refusal refuses the whole batch. The queued job then acts
    # only on these files -- a directory is expanded here, one level deep, so
    # every file it yields sits inside the folder just authorised.
    denied = metadata_write_refusal(*([directory] if directory else paths))
    if denied:
        return denied

    if directory:
        if not os.path.isdir(directory):
            return jsonify({"success": False, "error": "Directory not found"}), 400
        paths = [
            os.path.join(directory, f)
            for f in os.listdir(directory)
            if f.lower().endswith('.cbz')
        ]
        # A symlinked entry is judged by where it really points.
        from core.path_access import keep_writable
        paths = keep_writable(directory, paths)

    # Filter to valid existing CBZ files
    cbz_files = [
        p for p in paths
        if p.lower().endswith('.cbz') and os.path.isfile(p)
    ]

    if not cbz_files:
        return jsonify({"success": False, "error": "No CBZ files found"}), 400

    total = len(cbz_files)
    label = os.path.basename(directory) if directory else f"{total} files"

    # Every file is a full CBZ rewrite, so this runs on the shared one-worker
    # FIFO (core/job_queue.py) rather than a thread of its own -- two of these
    # beside a tagging batch used to rewrite archives three at a time.
    from core.job_queue import file_jobs
    op_id = file_jobs.submit("metadata", f"Remove XML: {label}", total,
                             lambda job_op: _remove_comicinfo_batch(job_op, cbz_files))
    op = app_state.get_operation(op_id)
    queued = bool(op and op["status"] == "queued")

    return jsonify({"success": True, "op_id": op_id, "total": total, "queued": queued})


def _remove_comicinfo_batch(op_id, cbz_files):
    """Queued job: strip ComicInfo.xml from each file, one at a time.

    A file that has no ComicInfo.xml is skipped, not failed. Only a real
    failure marks the op as errored, and one never stops the rest of the batch.
    """
    removed = skipped = 0
    failed = []
    for i, file_path in enumerate(cbz_files):
        app_state.update_operation(op_id, current=i, detail=os.path.basename(file_path))
        try:
            result = _remove_comicinfo_from_cbz(file_path)
        except Exception as e:
            result = {"success": False, "error": str(e)}
        if result.get("success"):
            removed += 1
        elif "not found in CBZ" in (result.get("error") or ""):
            skipped += 1
        else:
            failed.append(os.path.basename(file_path))

    detail = f"Removed from {removed} file(s)"
    if skipped:
        detail += f", {skipped} had none"
    if failed:
        detail += f", {len(failed)} failed: {failed[0]}"
    app_state.update_operation(op_id, current=len(cbz_files), detail=detail)
    app_state.complete_operation(op_id, error=bool(failed))
    app_logger.info(f"Remove XML batch: {detail}")


@metadata_bp.route('/api/metadata/rescan-missing-xml', methods=['POST'])
def api_rescan_missing_xml():
    """
    Force re-scan of every file currently flagged has_comicinfo=0.

    Picks up files where ComicInfo.xml was added externally without bumping
    mtime — the normal incremental scan query skips those.
    """
    from core.metadata_scanner import queue_missing_xml_for_rescan
    queued = queue_missing_xml_for_rescan()
    return jsonify({"success": True, "queued": queued})


# =============================================================================
# Save CVInfo
# =============================================================================

@metadata_bp.route('/api/save-cvinfo', methods=['POST'])
def save_cvinfo():
    """Save a cvinfo file in the specified directory."""
    data = request.get_json(silent=True) or {}
    directory = data.get('directory')
    content = data.get('content') or data.get('url')  # Support both content and legacy url

    if not directory or not content:
        return jsonify({"error": "Missing directory or content parameter"}), 400

    # A library folder (with a full grant) or a folder under TARGET.
    denied = metadata_write_refusal(directory, staging=('target',))
    if denied:
        return denied

    if not os.path.exists(directory) or not os.path.isdir(directory):
        return jsonify({"error": "Directory not found"}), 404

    try:
        cvinfo_path = os.path.join(directory, 'cvinfo')
        with open(cvinfo_path, 'w', encoding='utf-8') as f:
            f.write(content.strip())

        from helpers import match_parent_permissions
        match_parent_permissions(cvinfo_path)

        app_logger.info(f"Saved cvinfo to {cvinfo_path}")
        return jsonify({"success": True, "path": cvinfo_path})
    except Exception as e:
        app_logger.error(f"Error saving cvinfo to {directory}: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Provider Management API
# =============================================================================

def _provider_lockout(provider_type):
    """The provider's ``AuthLockout``, or None if it has nothing to reject.

    Lockouts register when their module is imported, so import every module
    that owns one before asking the registry.
    """
    from core.provider_client import lockout_for
    import models.metron  # noqa: F401
    import models.gcd_api  # noqa: F401
    import models.comicvine  # noqa: F401

    return lockout_for(provider_type)


def _reset_provider_client(provider_type):
    """Drop a provider's shared client after its credentials changed."""
    if provider_type == 'gcd_api':
        try:
            from models.gcd_api import invalidate_gcd_client_cache
            invalidate_gcd_client_cache()
        except Exception:
            pass


@metadata_bp.route('/api/providers', methods=['GET'])
def list_providers():
    """List all available metadata providers with their configuration."""
    try:
        from models.providers import get_available_providers
        from core.database import get_all_provider_credentials_status, get_provider_credentials_masked

        providers = get_available_providers()
        credentials_status = {s['provider_type']: s for s in get_all_provider_credentials_status()}

        # Enrich providers with credential status and masked credentials
        for p in providers:
            status = credentials_status.get(p['type'], {})
            p['has_credentials'] = p['type'] in credentials_status
            p['is_valid'] = status.get('is_valid', 0) == 1
            p['last_tested'] = status.get('last_tested')
            # Include masked credentials if available
            if p['has_credentials']:
                p['credentials_masked'] = get_provider_credentials_masked(p['type'])
            else:
                p['credentials_masked'] = None
            # Only providers with credentials to reject latch themselves off,
            # but every card reports the field so the UI never has to
            # distinguish "not blocked" from "does not say".
            lockout = _provider_lockout(p['type'])
            state = lockout.state() if lockout is not None else {}
            p['auth_blocked'] = bool(state.get('blocked'))
            p['auth_error'] = state.get('error')
            p['auth_blocked_at'] = state.get('blocked_at')

        return jsonify({"success": True, "providers": providers})
    except Exception as e:
        app_logger.error(f"Error listing providers: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/providers/<provider_type>/credentials', methods=['GET'])
def get_provider_creds(provider_type):
    """Get masked credentials for a provider (safe for display)."""
    try:
        from core.database import get_provider_credentials_masked

        masked = get_provider_credentials_masked(provider_type)
        if not masked:
            return jsonify({"success": True, "has_credentials": False, "credentials": {}})

        return jsonify({
            "success": True,
            "has_credentials": True,
            "credentials": masked
        })
    except Exception as e:
        app_logger.error(f"Error getting provider credentials: {e}")
        return jsonify({"error": str(e)}), 500


def _validate_saved_credentials(provider_type):
    """Test the credentials that were just saved.

    Returns ``(is_valid, error)``. Persists the verdict so the settings page
    badge and the saved ``is_valid`` column agree with what the user just saw.
    """
    try:
        from core.database import (
            get_provider_credentials,
            update_provider_validity,
        )
        from models.providers import (
            ProviderCredentials,
            get_provider_by_name,
        )

        creds_dict = get_provider_credentials(provider_type)
        provider = get_provider_by_name(
            provider_type,
            ProviderCredentials.from_dict(creds_dict) if creds_dict else None,
        )
        is_valid = provider.test_connection()
        update_provider_validity(provider_type, is_valid)
        if is_valid:
            return True, None
        return False, getattr(provider, "last_error", None) or "Connection test failed"
    except Exception as e:
        # A validation that itself blows up must not fail the save.
        app_logger.error(f"Error validating {provider_type} credentials: {e}")
        return False, str(e)


def _should_suggest_folder_monitor():
    """True when the settings page should offer to switch Folder Monitoring on.

    Metron credentials enable subscriptions, which download new issues
    unattended; Folder Monitoring is off by default, so the user is asked
    rather than having it switched on behind their back. A read failure says
    "don't ask" -- a prompt on every save is worse than a missed one.
    """
    try:
        from core.settings import peek_setting
        return peek_setting("MONITOR_ENABLED") is False
    except Exception:
        return False


def _apply_auth_mode(provider_class, data):
    """Drop the fields of the auth modes the user did not choose, in place.

    A provider offering several auth methods posts which one the user chose.
    The stored blob is replaced wholesale, and blank inputs never reach us, so
    without this a switch from one method to another would leave the old
    method's secret behind. Fields the provider has retired (Metron's
    username/password) are dropped whatever was posted.
    Returns an error message, or None.
    """
    auth_mode = data.pop("auth_mode", None)
    retired = getattr(provider_class, "retired_auth_fields", None) or []
    if retired:
        for field in retired:
            data.pop(field, None)
        if not any(v not in (None, "") for v in data.values()):
            fields = getattr(provider_class, "auth_fields", None) or []
            label = " and ".join(f.replace("_", " ") for f in fields) or "credentials"
            return f"Enter your {label}"
    auth_modes = getattr(provider_class, "auth_modes", None) or []
    if auth_mode and auth_modes:
        chosen = next((m for m in auth_modes if m.get("id") == auth_mode), None)
        if chosen is None:
            return f"Unknown auth mode: {auth_mode}"
        keep = set(chosen.get("fields") or [])
        for mode in auth_modes:
            for field in mode.get("fields") or []:
                if field not in keep:
                    data.pop(field, None)
        if not any(data.get(field) for field in keep):
            return f"Enter your {chosen.get('label', auth_mode)} details"
    return None


@metadata_bp.route('/api/providers/<provider_type>/credentials', methods=['POST'])
def save_provider_creds(provider_type):
    """Save credentials for a provider."""
    try:
        from core.database import save_provider_credentials
        from models.providers import ProviderType, get_provider_class

        # Validate provider type
        try:
            ProviderType(provider_type)
        except ValueError:
            return jsonify({"error": f"Unknown provider type: {provider_type}"}), 400

        data = request.get_json()
        if not data:
            return jsonify({"error": "No credentials provided"}), 400

        provider_class = get_provider_class(ProviderType(provider_type))
        error = _apply_auth_mode(provider_class, data)
        if error:
            return jsonify({"error": error}), 400

        # Save credentials
        success = save_provider_credentials(provider_type, data)
        if success:
            # Refresh Flask app.config with new DB credentials
            try:
                from core.config import load_flask_config
                load_flask_config(current_app)
            except Exception:
                pass
            # GCD credentials may now point at a different MySQL dump with a
            # different table set — drop the cached table list.
            if provider_type == 'gcd':
                try:
                    from models.gcd import invalidate_gcd_table_cache
                    invalidate_gcd_table_cache()
                except Exception:
                    pass
            # New credentials are a fresh chance: lift the lockout so the
            # validation below (or the next call) decides on its own evidence.
            _reset_provider_client(provider_type)
            try:
                lockout = _provider_lockout(provider_type)
                if lockout is not None:
                    lockout.clear()
            except Exception:
                pass

            result = {"success": True, "message": f"Credentials saved for {provider_type}"}

            # Verify while the user is still looking at the form. The
            # credentials are kept either way -- refusing the save would strand
            # anyone whose provider happens to be down.
            if getattr(provider_class, "validate_on_save", False):
                valid, error = _validate_saved_credentials(provider_type)
                result["valid"] = valid
                if not valid:
                    result["error"] = error
                    result["message"] = (
                        f"Credentials saved, but {provider_type} rejected them"
                    )
            if provider_type == 'metron':
                result["suggest_enable_monitor"] = _should_suggest_folder_monitor()
            return jsonify(result)
        else:
            return jsonify({"error": "Failed to save credentials"}), 500
    except Exception as e:
        app_logger.error(f"Error saving provider credentials: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/providers/<provider_type>/credentials', methods=['DELETE'])
def delete_provider_creds(provider_type):
    """Delete credentials for a provider."""
    try:
        from core.database import delete_provider_credentials

        success = delete_provider_credentials(provider_type)
        if success:
            _reset_provider_client(provider_type)
            if provider_type == 'gcd':
                try:
                    from models.gcd import invalidate_gcd_table_cache
                    invalidate_gcd_table_cache()
                except Exception:
                    pass
            return jsonify({"success": True, "message": f"Credentials deleted for {provider_type}"})
        else:
            return jsonify({"error": "Failed to delete credentials"}), 500
    except Exception as e:
        app_logger.error(f"Error deleting provider credentials: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/providers/<provider_type>/reset-auth', methods=['POST'])
def reset_provider_auth_block(provider_type):
    """Lift a provider's latched authentication block.

    Any provider that registers a ``core.provider_client.AuthLockout`` is
    covered (Metron, ComicVine and the GCD API). There is deliberately no timed
    auto-retry: a rejected credential does not heal on its own, and retrying it
    is what got a user's IP banned by Metron, so clearing it takes a human
    saying so.
    """
    try:
        from models.providers import ProviderType

        try:
            ProviderType(provider_type)
        except ValueError:
            return jsonify({"error": f"Unknown provider type: {provider_type}"}), 400

        lockout = _provider_lockout(provider_type)
        if lockout is None:
            return jsonify({
                "error": f"{provider_type} does not use an authentication block"
            }), 400

        lockout.clear()
        return jsonify({"success": True, "message": f"{lockout.display_name} re-enabled"})
    except Exception as e:
        app_logger.error(f"Error resetting auth block for {provider_type}: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/providers/gcd/stats', methods=['GET'])
def get_gcd_stats():
    """Get GCD database statistics."""
    try:
        from models import gcd as gcd_module
        stats = gcd_module.get_database_stats()
        if stats is None:
            return jsonify({"success": False, "error": "Could not connect to GCD database"}), 503
        return jsonify({"success": True, "stats": stats})
    except Exception as e:
        app_logger.error(f"Error fetching GCD stats: {e}")
        return jsonify({"error": str(e)}), 500


# ---------------------------------------------------------------------------
# Local ComicVine DB auto-update
#
# Owner-only with no decorator: core/auth.py gates the whole /api/providers
# prefix in _OWNER_PREFIXES. These deliberately do NOT go through the generic
# /api/preferences/<key> route, whose path is not on that list (it gates each
# key itself, against core.settings.PREFERENCE_WRITE_ROLES): a Clerk must not
# be able to switch on a site-wide 541 MB download, and a setting with its own
# route stays off that allow-list.
#
# The URL is never in a response body. The page describes the cadence only.
# ---------------------------------------------------------------------------

@metadata_bp.route('/api/providers/comicvine_sqlite/update-status', methods=['GET'])
def comicvine_sqlite_update_status():
    """Everything the provider card's auto-update block renders."""
    try:
        from core.comicvine_db_update import get_status
        return jsonify({"success": True, "status": get_status()})
    except Exception as e:
        app_logger.error(f"Error reading ComicVine DB update status: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@metadata_bp.route('/api/providers/comicvine_sqlite/auto-update', methods=['POST'])
def comicvine_sqlite_set_auto_update():
    """Turn the 2-weekly update on or off. Off by default."""
    try:
        from core.comicvine_db_update import set_auto_update_enabled

        data = request.get_json(silent=True) or {}
        if "enabled" not in data:
            return jsonify({"success": False, "error": "No value provided"}), 400
        enabled = set_auto_update_enabled(data.get("enabled"))
        return jsonify({"success": True, "enabled": enabled})
    except Exception as e:
        app_logger.error(f"Error saving ComicVine DB auto-update setting: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@metadata_bp.route('/api/providers/comicvine_sqlite/update', methods=['POST'])
def comicvine_sqlite_run_update():
    """Start a download now. Reports through the operations registry.

    Off-request on a daemon thread: a 541 MB download and a multi-gigabyte
    unpack far outlast gunicorn's 120s timeout. The page follows it by polling
    ``/api/operation/<op_id>`` -- never ``/api/operations``, which clears the
    pending notification queue as a side effect.
    """
    try:
        from core.comicvine_db_update import is_running, run_update

        if is_running():
            return jsonify({
                "success": False,
                "error": "A ComicVine database update is already running.",
            }), 409

        force = bool((request.get_json(silent=True) or {}).get("force"))
        op_id = app_state.register_operation(
            "comicvine_db_update", "ComicVine Local DB", total=0
        )

        def _progress(detail, current=None, total=None):
            app_state.update_operation(
                op_id, current=current, total=total, detail=detail
            )

        def _runner():
            try:
                result = run_update(progress=_progress, force=force)
                _stash_cv_update_result(op_id, result)
                app_state.update_operation(
                    op_id,
                    detail=result.get("message") or result.get("error") or "",
                )
                app_state.complete_operation(
                    op_id, error=not result.get("success", False)
                )
            except Exception as e:
                app_logger.error(
                    f"ComicVine database update failed: {e}", exc_info=True
                )
                _stash_cv_update_result(op_id, {"success": False, "error": str(e)})
                app_state.complete_operation(op_id, error=True)

        threading.Thread(
            target=_runner, name="comicvine_db_update", daemon=True
        ).start()
        return jsonify({"success": True, "op_id": op_id})
    except Exception as e:
        app_logger.error(f"Error starting ComicVine DB update: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


# Results outlive the operations registry, which prunes completed entries on a
# short TTL -- the user would otherwise lose the outcome while still reading it.
_cv_update_results = {}
_cv_update_results_lock = threading.Lock()


def _stash_cv_update_result(op_id, result):
    with _cv_update_results_lock:
        _cv_update_results[op_id] = result
        if len(_cv_update_results) > 20:
            for stale in list(_cv_update_results)[:-20]:
                del _cv_update_results[stale]


def get_cv_update_result(op_id):
    with _cv_update_results_lock:
        return _cv_update_results.get(op_id)


@metadata_bp.route('/api/providers/<provider_type>/test', methods=['POST'])
def test_provider_connection(provider_type):
    """Test connection to a provider.

    With no body this tests the saved credentials and records the verdict.
    A JSON body of credential fields (plus an optional ``auth_mode``) is tested
    *instead*, without saving it: the Guided Setup tests before it saves. That
    probe records nothing -- neither ``is_valid`` nor the Metron lockout, which
    describe the saved credentials, not the ones being tried.
    """
    try:
        from core.database import get_provider_credentials, update_provider_validity, register_provider_configured
        from models.providers import get_provider_by_name, get_provider_class, ProviderCredentials

        # Validate provider type
        from models.providers import ProviderType
        try:
            ptype = ProviderType(provider_type)
        except ValueError:
            return jsonify({"error": f"Unknown provider type: {provider_type}"}), 400

        # Check if provider requires authentication
        provider_class = get_provider_class(ptype)
        requires_auth = provider_class.requires_auth if provider_class else True

        body = request.get_json(silent=True)
        probe = isinstance(body, dict) and bool(body)
        if probe:
            error = _apply_auth_mode(provider_class, body)
            if error:
                return jsonify({"success": False, "error": error}), 400
            creds_dict = {k: v for k, v in body.items() if v not in (None, "")}
        else:
            creds_dict = get_provider_credentials(provider_type)
        if not creds_dict and requires_auth:
            return jsonify({"success": False, "error": "No credentials configured"}), 400

        # Create provider instance with credentials (or None for public APIs)
        credentials = ProviderCredentials.from_dict(creds_dict) if creds_dict else None
        provider = get_provider_by_name(provider_type, credentials)
        provider.probe_only = probe

        # Test connection
        is_valid = provider.test_connection()

        # Update validity in database
        # For auth-free providers, register them as configured when test succeeds
        if probe:
            pass  # an unsaved probe records nothing
        elif not requires_auth:
            register_provider_configured(provider_type, is_valid)
        else:
            update_provider_validity(provider_type, is_valid)

        if is_valid:
            return jsonify({"success": True, "valid": True, "message": f"Connection to {provider_type} successful"})
        else:
            # Providers that know why they failed say so; the generic message is
            # a fallback, not the norm.
            reason = getattr(provider, "last_error", None)
            return jsonify({
                "success": True,
                "valid": False,
                "error": reason or f"Connection to {provider_type} failed",
            })
    except Exception as e:
        app_logger.error(f"Error testing provider connection: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/libraries/<int:library_id>/providers', methods=['GET'])
def get_library_provider_config(library_id):
    """Get provider configuration for a library."""
    try:
        from core.database import get_library_providers, get_library_by_id

        # Verify library exists
        library = get_library_by_id(library_id)
        if not library:
            return jsonify({"error": "Library not found"}), 404

        providers = get_library_providers(library_id)

        return jsonify({
            "success": True,
            "library_id": library_id,
            "library_name": library.get('name'),
            "providers": providers
        })
    except Exception as e:
        app_logger.error(f"Error getting library providers: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/libraries/<int:library_id>/providers', methods=['PUT'])
def set_library_provider_config(library_id):
    """Set provider configuration for a library."""
    try:
        from core.database import set_library_providers, get_library_by_id

        # Verify library exists
        library = get_library_by_id(library_id)
        if not library:
            return jsonify({"error": "Library not found"}), 404

        data = request.get_json()
        if not data or 'providers' not in data:
            return jsonify({"error": "Missing providers list"}), 400

        providers = data['providers']

        # Validate provider types
        from models.providers import ProviderType
        for p in providers:
            try:
                ProviderType(p.get('provider_type', ''))
            except ValueError:
                return jsonify({"error": f"Unknown provider type: {p.get('provider_type')}"}), 400

        success = set_library_providers(library_id, providers)
        if success:
            return jsonify({"success": True, "message": f"Provider configuration saved for library {library_id}"})
        else:
            return jsonify({"error": "Failed to save provider configuration"}), 500
    except Exception as e:
        app_logger.error(f"Error setting library providers: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/libraries/<int:library_id>/providers/<provider_type>', methods=['POST'])
def add_library_provider(library_id, provider_type):
    """Add a provider to a library."""
    try:
        from core.database import add_library_provider as db_add_library_provider, get_library_by_id

        # Verify library exists
        library = get_library_by_id(library_id)
        if not library:
            return jsonify({"error": "Library not found"}), 404

        # Validate provider type
        from models.providers import ProviderType
        try:
            ProviderType(provider_type)
        except ValueError:
            return jsonify({"error": f"Unknown provider type: {provider_type}"}), 400

        data = request.get_json() or {}
        priority = data.get('priority', 0)
        enabled = data.get('enabled', True)

        success = db_add_library_provider(library_id, provider_type, priority, enabled)
        if success:
            return jsonify({"success": True, "message": f"Added {provider_type} to library {library_id}"})
        else:
            return jsonify({"error": "Failed to add provider to library"}), 500
    except Exception as e:
        app_logger.error(f"Error adding library provider: {e}")
        return jsonify({"error": str(e)}), 500


@metadata_bp.route('/api/libraries/<int:library_id>/providers/<provider_type>', methods=['DELETE'])
def remove_library_provider(library_id, provider_type):
    """Remove a provider from a library."""
    try:
        from core.database import remove_library_provider as db_remove_library_provider, get_library_by_id

        # Verify library exists
        library = get_library_by_id(library_id)
        if not library:
            return jsonify({"error": "Library not found"}), 404

        success = db_remove_library_provider(library_id, provider_type)
        if success:
            return jsonify({"success": True, "message": f"Removed {provider_type} from library {library_id}"})
        else:
            return jsonify({"error": "Failed to remove provider from library"}), 500
    except Exception as e:
        app_logger.error(f"Error removing library provider: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Update XML
# =============================================================================

def _sync_file_index_after_xml_update(directory, xml_field, value, result):
    """Sync file_index ci_ columns after a successful XML update."""
    from routes.source_wall import XML_TO_CI_FIELD
    from core.database import update_file_index_ci_field

    ci_field = XML_TO_CI_FIELD.get(xml_field)
    if not ci_field:
        return  # e.g. SeriesGroup has no ci_ column

    for detail in result.get('details', []):
        if detail.get('status') == 'updated':
            file_path = os.path.join(directory, detail['file'])
            try:
                update_file_index_ci_field(file_path, ci_field, value)
            except Exception as e:
                app_logger.warning(
                    f"Failed to sync file_index for {file_path}: {e}"
                )


@metadata_bp.route('/api/update-xml', methods=['POST'])
def update_xml():
    """Update a field in ComicInfo.xml for all CBZ files in a directory."""
    from models.update_xml import update_field_in_cbz_files

    try:
        data = request.get_json(silent=True) or {}
        directory = data.get('directory')
        field = data.get('field')
        value = data.get('value')

        if not directory or not field or not value:
            return jsonify({"error": "Missing required parameters"}), 400

        # A library folder (with a full grant) or a folder under TARGET.
        denied = metadata_write_refusal(directory, staging=('target',))
        if denied:
            return denied

        if not os.path.exists(directory) or not os.path.isdir(directory):
            return jsonify({"error": "Directory not found"}), 404

        result = update_field_in_cbz_files(directory, field, value)

        # Sync file_index for successfully updated files
        _sync_file_index_after_xml_update(directory, field, value, result)

        return jsonify(result)

    except Exception as e:
        app_logger.error(f"Error in update_xml: {e}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# Validate GCD Issue
# =============================================================================

@metadata_bp.route('/validate-gcd-issue', methods=['POST'])
def validate_gcd_issue():
    """Validate that a specific issue number exists in the given series"""
    data = request.get_json()
    series_id = data.get('series_id')
    issue_number = data.get('issue_number')

    app_logger.debug(f"DEBUG: validate_gcd_issue called - series_id={series_id}, issue={issue_number}")

    # Note: issue_number can be 0, so check for None explicitly
    if series_id is None or issue_number is None:
        app_logger.error(f"ERROR: Missing parameters in validate_gcd_issue - series_id={series_id}, issue_number={issue_number}")
        return jsonify({
            "success": False,
            "error": "Missing required parameters"
        }), 400

    result = gcd.validate_issue(series_id, str(issue_number))

    # Transform response to match expected format
    if result.get('success') and result.get('valid'):
        issue_data = result.get('issue', {})
        return jsonify({
            "success": True,
            "issue_id": issue_data.get('id'),
            "issue_number": issue_data.get('number'),
            "issue_title": issue_data.get('title')
        })
    elif result.get('success') and not result.get('valid'):
        return jsonify({
            "success": False,
            "error": f"Issue #{issue_number} not found in series"
        })
    else:
        return jsonify({
            "success": False,
            "error": result.get('error', 'Validation error')
        }), 500


# =============================================================================
# Batch Metadata
# =============================================================================

_MAPPING_UNREAD = object()


def _metron_series_for_folder(metron_api, directory, comic_files, series_name, file_year,
                              mapping=_MAPPING_UNREAD):
    """Which Metron series a folder with no cvinfo holds.

    Strongest evidence first: the series CLU has mapped to the folder, an id
    the folder's series.json already records, then the covers of its first
    files, then the name search. The name search used to run alone and took
    the first substring hit, so a "Crimson" folder of 24 issues became the
    one-issue "Batman: Crimson Mist". Returns the dict
    ``search_series_by_name`` returns, or None.

    A mapped folder never reaches the covers or the name search (#907): a
    trade usually reuses its #1 cover, so the covers name the singles series.
    ``mapping`` is ``mapped_folder_ids(directory)`` when the caller has already
    read it. A mapping Metron cannot answer returns None, and the caller's
    ComicVine step takes the mapped volume id.
    """
    def from_id(series_id, fallback_name="", fallback_year=None):
        details = metron.get_series_details(metron_api, series_id) or {}
        return {
            "id": series_id,
            "name": fallback_name,
            "cv_id": details.get("cv_id"),
            "publisher_name": details.get("publisher_name"),
            "year_began": details.get("year_began") or fallback_year,
        }

    if mapping is _MAPPING_UNREAD:
        from core.series_json_builder import mapped_folder_ids
        mapping = mapped_folder_ids(directory)
    if mapping:
        series_id = mapping.get("metron_id")
        if not series_id and mapping.get("cv_id"):
            series_id = metron.get_series_id_by_comicvine_id(metron_api, mapping["cv_id"])
        if series_id:
            app_logger.info(f"Using Metron series_id {series_id} from the folder's mapped series")
            return from_id(series_id)
        app_logger.info(
            f"{directory} is mapped to a series Metron does not have; "
            f"not matching it by cover or name")
        return None

    try:
        from core.series_json_builder import folder_ids
        recorded = folder_ids(directory)
    except Exception as e:
        app_logger.debug(f"Could not read series.json ids in {directory}: {e}")
        recorded = {}
    if recorded.get("metron_id"):
        app_logger.info(f"Using Metron series_id {recorded['metron_id']} from series.json")
        return from_id(recorded["metron_id"])
    if recorded.get("cv_id"):
        series_id = metron.get_series_id_by_comicvine_id(metron_api, recorded["cv_id"])
        if series_id:
            app_logger.info(f"Using ComicVine id {recorded['cv_id']} from series.json")
            return from_id(series_id)

    hit = metron.resolve_series_by_cover(metron_api, cover_series_samples(comic_files))
    if hit:
        return from_id(hit["series_id"], hit["series_name"], hit["series_year"])

    # The folder's year is the series' start year; a file's is its issue's.
    series_year = extract_year_from_name(os.path.basename(directory)) or file_year
    return metron.search_series_by_name(
        metron_api, series_name, series_year, file_count=len(comic_files))


@metadata_bp.route('/api/batch-metadata', methods=['POST'])
def batch_metadata():
    """
    Batch fetch metadata for all comics in a folder.
    Returns Server-Sent Events (SSE) for real-time progress updates.

    Process order:
    1. Check for cvinfo in folder
    2. If no cvinfo, create via ComicVine search (using folder name as series)
    3. Add Metron series ID to cvinfo if not present
    4. Read/fetch start_year for Volume field from cvinfo
    5. For each CBZ/CBR without ComicInfo.xml:
       - Try Metron first, then ComicVine, then GCD
    """
    from core.comicinfo import read_comicinfo_from_zip, has_trusted_notes

    try:
        from core.database import get_library_providers

        data = request.get_json()
        directory = data.get('directory')
        selected_volume_id = data.get('volume_id')  # Optional: pre-selected ComicVine volume ID
        library_id = data.get('library_id')  # Optional: library ID for provider lookup
        # Providers the user skipped via "Skip to next provider" on the batch
        # ComicVine modal — excluded from both cvinfo creation and the per-file loop.
        skip_providers = data.get('skip_providers') or []

        if not directory:
            return jsonify({"error": "Missing directory parameter"}), 400

        # A library folder (with a full grant) or a folder under TARGET,
        # checked before any provider is asked or anything is written.
        denied = metadata_write_refusal(directory, staging=('target',))
        if denied:
            return denied

        library_id = resolve_provider_library_id(library_id, directory)

        if not os.path.exists(directory) or not os.path.isdir(directory):
            return jsonify({"error": "Directory not found"}), 404

        # Always load API credentials (needed for provider initialization)
        comicvine_api_key = current_app.config.get('COMICVINE_API_KEY', '')

        # Determine provider availability
        # If library_id is provided, use library-specific providers
        # Otherwise fall back to global configuration
        if library_id:
            library_providers = get_library_providers(library_id)
            enabled_providers = [p['provider_type'] for p in library_providers if p.get('enabled', True)]
            comicvine_available = 'comicvine' in enabled_providers
            comicvine_sqlite_available = 'comicvine_sqlite' in enabled_providers
            metron_available = 'metron' in enabled_providers
            gcd_available = 'gcd' in enabled_providers
            inducks_available = 'inducks' in enabled_providers
            anilist_available = 'anilist' in enabled_providers
            bedetheque_available = 'bedetheque' in enabled_providers
            mangadex_available = 'mangadex' in enabled_providers
            mangaupdates_available = 'mangaupdates' in enabled_providers
            app_logger.info(f"Library {library_id} providers: {enabled_providers}")
        else:
            # Fallback to global API credential availability checks
            comicvine_available = bool(comicvine_api_key and comicvine_api_key.strip())
            comicvine_sqlite_available = comicvine_sqlite.check_database_status().get('cv_sqlite_available', False)
            metron_available = metron.is_metron_configured()
            gcd_available = gcd.check_database_status().get('gcd_available', False)
            inducks_available = inducks.check_database_status().get('inducks_available', False)
            anilist_available = False
            bedetheque_available = False
            mangadex_available = False
            mangaupdates_available = False

        app_logger.info(f"Batch metadata: CV={comicvine_available}, Metron={metron_available}, GCD={gcd_available}, INDUCKS={inducks_available}, AniList={anilist_available}, MangaDex={mangadex_available}, MU={mangaupdates_available}")

        # Resolved provider order (used by the frontend skip button to know what
        # comes after the current provider). Library order when available,
        # otherwise a sensible default of the available providers.
        if library_id:
            provider_order = list(enabled_providers)
        else:
            provider_order = [p for p, avail in (
                ('metron', metron_available),
                ('comicvine_sqlite', comicvine_sqlite_available),
                ('comicvine', comicvine_available),
                ('gcd', gcd_available),
                ('gcd_api', True),  # gcd_api has no availability flag; gated per-file
                ('inducks', inducks_available),
            ) if avail]

        # Honor user-skipped providers: drop them from availability so neither
        # cvinfo creation nor the per-file loop consults them.
        if skip_providers:
            app_logger.info(f"Batch metadata: skipping providers {skip_providers}")
            if 'metron' in skip_providers:
                metron_available = False
            if 'comicvine' in skip_providers:
                comicvine_available = False
            if 'comicvine_sqlite' in skip_providers:
                comicvine_sqlite_available = False
            if 'gcd' in skip_providers:
                gcd_available = False
            if 'inducks' in skip_providers:
                inducks_available = False
            if 'anilist' in skip_providers:
                anilist_available = False
            if 'mangadex' in skip_providers:
                mangadex_available = False
            if 'mangaupdates' in skip_providers:
                mangaupdates_available = False

        # Initialize Metron API early (needed for cvinfo creation)
        metron_api = metron.get_flask_api() if metron_available else None

        # Step 1: Get list of comic files (needed for year extraction)
        comic_files = []
        for item in os.listdir(directory):
            item_path = os.path.join(directory, item)
            if os.path.isfile(item_path) and item.lower().endswith(('.cbz', '.cbr')):
                comic_files.append(item_path)
        # Decided here, in the request: the streamed loop below writes only
        # these files, so a symlinked entry into an ungranted folder is dropped.
        from core.path_access import keep_writable
        comic_files = keep_writable(directory, comic_files)

        app_logger.info(f"Found {len(comic_files)} comic files to process")

        # Extract year - try first filename, then folder name. Uses the
        # module-level extract_year_from_name; this used to shadow it with a
        # byte-identical nested copy.
        extracted_year = None
        if comic_files:
            extracted_year = extract_year_from_name(os.path.basename(comic_files[0]))
        if not extracted_year:
            extracted_year = extract_year_from_name(os.path.basename(directory))

        app_logger.info(f"Extracted year from filename/folder: {extracted_year}")

        # Step 2: Check for cvinfo
        cvinfo_path = os.path.join(directory, 'cvinfo')
        cv_volume_id = None
        series_id = None
        cvinfo_created = False
        metron_id_added = False
        cvinfo_start_year = None
        cvinfo_publisher_name = None
        cv_id_missing_warning = False  # Track if CV ID is missing from Metron

        # One-shot folders (oneshots/specials/...) hold unrelated single issues,
        # so a folder-level cvinfo must never be read or created here — it would
        # match every file to the same series. Each file is resolved from its own
        # filename in the per-file loop below.
        is_oneshot = _is_oneshot_folder_safe(directory)

        # Determine if manga providers have higher priority than comic providers
        manga_providers_set = {'mangadex', 'mangaupdates', 'anilist'}
        comic_providers_set = {'metron', 'comicvine', 'comicvine_sqlite'}
        skip_comic_cvinfo = False
        if library_id and library_providers:
            for p in library_providers:
                if p.get('enabled', True):
                    ptype = p['provider_type']
                    if ptype in manga_providers_set:
                        skip_comic_cvinfo = True
                        break
                    elif ptype in comic_providers_set:
                        break

        if is_oneshot:
            app_logger.info("Batch metadata: one-shot folder — skipping folder-level cvinfo (per-file matching)")
        elif not os.path.exists(cvinfo_path):
            # Extract series name from folder first
            series_name = extract_series_name_from_folder(os.path.basename(directory))

            # If folder name didn't yield a series name, try extracting from first filename
            if not series_name and comic_files:
                series_name = extract_series_name_from_filename(
                    os.path.basename(comic_files[0])
                )
                app_logger.info(f"Extracted series name from filename: '{series_name}'")

            app_logger.info(f"No cvinfo found, searching for series: '{series_name}' (year: {extracted_year})")

            # The series CLU has mapped to this folder outranks every search
            # below (#907). An ambiguous mapping answers nothing, and still
            # keeps the folder away from the cover and name searches.
            from core.series_json_builder import mapped_folder_ids
            folder_mapping = mapped_folder_ids(directory)
            if folder_mapping and folder_mapping.get("cv_id") and not selected_volume_id:
                selected_volume_id = folder_mapping["cv_id"]
                app_logger.info(
                    f"Using ComicVine volume {selected_volume_id} from the folder's mapped series")
            mapping_blocks_search = bool(folder_mapping) and not selected_volume_id

            # Try Metron first if available (skip when manga providers have priority)
            if metron_api and not skip_comic_cvinfo:
                app_logger.info("Trying Metron first for cvinfo creation...")
                try:
                    metron_series = _metron_series_for_folder(
                        metron_api, directory, comic_files, series_name, extracted_year,
                        mapping=folder_mapping)
                    if metron_series:
                        # Create cvinfo with all Metron data
                        metron.create_cvinfo_file(
                            cvinfo_path,
                            cv_id=metron_series.get('cv_id'),
                            series_id=metron_series['id'],
                            publisher_name=metron_series.get('publisher_name'),
                            start_year=metron_series.get('year_began')
                        )
                        cv_volume_id = metron_series.get('cv_id')
                        series_id = metron_series['id']
                        cvinfo_start_year = metron_series.get('year_began')
                        cvinfo_publisher_name = metron_series.get('publisher_name')
                        cvinfo_created = True
                        metron_id_added = True
                        app_logger.info(f"Created cvinfo via Metron: series_id={series_id}, cv_id={cv_volume_id}")
                except Exception as e:
                    if metron.is_connection_error(e):
                        app_logger.warning(f"Metron unavailable during series search: {e}")
                    else:
                        app_logger.error(f"Error searching Metron for series: {e}")

            # Fallback to ComicVine if Metron didn't find it (skip when manga providers have priority)
            if (not cvinfo_created and comicvine_available and not skip_comic_cvinfo
                    and not mapping_blocks_search):
                app_logger.info("Trying ComicVine for cvinfo creation...")
                try:
                    # If user already selected a volume, use it directly
                    if selected_volume_id:
                        cv_volume_id = selected_volume_id
                        app_logger.info(f"Using pre-selected volume ID: {cv_volume_id}")
                    else:
                        # Search for volumes
                        volumes = comicvine.search_volumes(comicvine_api_key, series_name, extracted_year)
                        if volumes:
                            # If multiple volumes found, return them for user selection
                            if len(volumes) > 1:
                                app_logger.info(f"Found {len(volumes)} volumes - returning for user selection")
                                return jsonify({
                                    "requires_selection": True,
                                    "provider": "comicvine",
                                    "provider_order": provider_order,
                                    "directory": directory,
                                    "parsed_filename": {
                                        "series_name": series_name,
                                        "issue_number": str(len(comic_files)),
                                        "year": extracted_year
                                    },
                                    "possible_matches": volumes
                                })
                            cv_volume_id = volumes[0]['id']

                    # Create cvinfo with the selected/found volume
                    if cv_volume_id:
                        url = f"https://comicvine.gamespot.com/volume/4050-{cv_volume_id}/"
                        with open(cvinfo_path, 'w', encoding='utf-8') as f:
                            f.write(url)
                        from helpers import match_parent_permissions
                        match_parent_permissions(cvinfo_path)
                        cvinfo_created = True
                        app_logger.info(f"Created cvinfo with ComicVine volume ID: {cv_volume_id}")

                        # Fetch and save volume details
                        volume_details = comicvine.get_volume_details(comicvine_api_key, cv_volume_id)
                        if volume_details:
                            comicvine.write_cvinfo_fields(cvinfo_path,
                                volume_details.get('publisher_name'),
                                volume_details.get('start_year'))
                            cvinfo_start_year = volume_details.get('start_year')
                            cvinfo_publisher_name = volume_details.get('publisher_name')
                except Exception as e:
                    app_logger.error(f"Error searching ComicVine: {e}")
        else:
            # Parse existing cvinfo
            cv_volume_id = comicvine.parse_cvinfo_volume_id(cvinfo_path)
            series_id = metron.parse_cvinfo_for_metron_id(cvinfo_path)
            app_logger.info(f"Found existing cvinfo with volume ID: {cv_volume_id}, series_id: {series_id}")

            # If cvinfo has series_id but no CV URL, look up cv_id from Metron and add it
            if not cv_volume_id and series_id and metron_api:
                cv_id_from_metron = metron.get_series_cv_id(metron_api, series_id)
                if cv_id_from_metron:
                    metron.add_cvinfo_url(cvinfo_path, cv_id_from_metron)
                    cv_volume_id = cv_id_from_metron
                    app_logger.info(f"Added CV URL to existing cvinfo: cv_id={cv_id_from_metron}")
                else:
                    # Metron doesn't have a CV ID for this series
                    # cvinfo already exists with series_id, just set warning flag
                    cv_id_missing_warning = True
                    app_logger.warning(f"Series in Metron but no ComicVine ID available for series_id={series_id}")

        # Step 3: Add Metron series ID and details if not present in existing cvinfo
        if metron_api and not is_oneshot and os.path.exists(cvinfo_path) and not series_id:
            cv_id = metron.parse_cvinfo_for_comicvine_id(cvinfo_path)
            if cv_id:
                series_id = metron.get_series_id_by_comicvine_id(metron_api, cv_id)
                if series_id:
                    # Get full series details from Metron
                    series_details = metron.get_series_details(metron_api, series_id)
                    if series_details:
                        # Update cvinfo with series_id
                        metron.update_cvinfo_with_metron_id(cvinfo_path, series_id)
                        # Also add publisher_name and start_year if available
                        if series_details.get('publisher_name') or series_details.get('year_began'):
                            metron.write_cvinfo_fields(cvinfo_path,
                                series_details.get('publisher_name'),
                                series_details.get('year_began'))
                            cvinfo_start_year = series_details.get('year_began')
                            cvinfo_publisher_name = series_details.get('publisher_name')
                        metron_id_added = True
                        app_logger.info(f"Added Metron data to cvinfo: series_id={series_id}, publisher={series_details.get('publisher_name')}, year={series_details.get('year_began')}")

        # Step 4: Read start_year + publisher_name from cvinfo for ComicVine calls
        # (Volume and Publisher fields in ComicInfo.xml)
        if (not cvinfo_start_year or not cvinfo_publisher_name) and not is_oneshot and os.path.exists(cvinfo_path):
            cvinfo_fields = comicvine.read_cvinfo_fields(cvinfo_path)
            if not cvinfo_start_year:
                cvinfo_start_year = cvinfo_fields.get('start_year')
            if not cvinfo_publisher_name:
                cvinfo_publisher_name = cvinfo_fields.get('publisher_name')
            # If still missing but we have a volume_id, fetch and save
            if (not cvinfo_start_year or not cvinfo_publisher_name) and cv_volume_id and comicvine_available:
                volume_details = comicvine.get_volume_details(comicvine_api_key, cv_volume_id)
                if volume_details.get('start_year') or volume_details.get('publisher_name'):
                    if not cvinfo_start_year:
                        cvinfo_start_year = volume_details.get('start_year')
                    if not cvinfo_publisher_name:
                        cvinfo_publisher_name = volume_details.get('publisher_name')
                    comicvine.write_cvinfo_fields(cvinfo_path, volume_details.get('publisher_name'), volume_details.get('start_year'))

        # Store year for GCD lookups
        gcd_year = extracted_year or cvinfo_start_year

        # One INDUCKS title lookup per distinct name across the whole job. The
        # folder-derived names repeat for every file in the directory, and the
        # search scans the publication table, so without this it would be run
        # once per file for the same answer.
        _inducks_searched = {}

        def generate():
            """Generator for SSE streaming."""
            result = {
                'cvinfo_created': cvinfo_created,
                'metron_id_added': metron_id_added,
                'cv_id_missing_warning': cv_id_missing_warning,
                'processed': 0,
                'renamed': 0,
                'skipped': 0,
                'errors': 0,
                'details': [],
                # Files whose series/volume we identified (usually from cvinfo)
                # but whose issue number didn't resolve. The client walks these
                # after the run and offers an issue picker for each, rather than
                # us special-casing every odd numbering scheme ("003 [23]").
                'unmatched': []
            }

            total_files = len(comic_files)
            op_id = app_state.register_operation("metadata", os.path.basename(directory), total=total_files)
            client_connected = True

            # Emit initial progress
            try:
                yield f"data: {json.dumps({'type': 'progress', 'current': 0, 'total': total_files, 'file': 'Starting...'})}\n\n"
            except GeneratorExit:
                client_connected = False
                app_logger.info("Client disconnected during batch metadata, continuing processing")

            # Step 4: Process each comic file
            for i, file_path in enumerate(comic_files):
                filename = os.path.basename(file_path)

                # Emit progress event
                app_state.update_operation(op_id, current=i + 1, detail=filename)
                if client_connected:
                    try:
                        yield f"data: {json.dumps({'type': 'progress', 'current': i + 1, 'total': total_files, 'file': filename})}\n\n"
                    except GeneratorExit:
                        client_connected = False
                        app_logger.info("Client disconnected during batch metadata, continuing processing")

                try:
                    # Check if already has ComicInfo.xml
                    if file_path.lower().endswith('.cbz'):
                        existing = read_comicinfo_from_zip(file_path)

                        # Skip if already tagged by a real provider -- Notes from
                        # the scrapers in UNTRUSTED_NOTES_MARKERS don't count.
                        if has_trusted_notes(existing.get('Notes') if existing else None):
                            app_logger.debug(f"Skipping {filename} - already has metadata")
                            result['skipped'] += 1
                            result['details'].append({'file': filename, 'status': 'skipped', 'reason': 'has metadata'})
                            continue
                    elif file_path.lower().endswith('.cbr'):
                        # Skip CBR files - we can't check or modify them without conversion
                        app_logger.debug(f"Skipping {filename} - CBR format not supported for metadata")
                        result['skipped'] += 1
                        result['details'].append({'file': filename, 'status': 'skipped', 'reason': 'CBR format'})
                        continue

                    # Extract issue/volume number from filename
                    issue_number = comicvine.extract_issue_number(filename)

                    # For manga, also try to extract volume number (v01, v02, etc.)
                    volume_number = None
                    volume_match = re.search(r'\bv(\d+)', filename, re.IGNORECASE)
                    if volume_match:
                        volume_number = volume_match.group(1).lstrip('0') or '1'

                    # Use volume number for manga providers (AniList, MangaDex), issue number for comics
                    if (anilist_available or mangadex_available or mangaupdates_available) and volume_number:
                        issue_number = volume_number
                        app_logger.info(f"Using volume number {volume_number} for manga: {filename}")
                    elif not issue_number:
                        # One-shot folders (a single comic) fall back to issue #1
                        # so an un-numbered one-shot still matches; multi-file
                        # folders error out rather than map every file to #1.
                        if len(comic_files) == 1:
                            issue_number = "1"
                            app_logger.info(f"No issue number in {filename}; defaulting to #1 (one-shot)")
                        else:
                            app_logger.warning(f"Could not extract issue number from {filename}")
                            result['errors'] += 1
                            result['details'].append({'file': filename, 'status': 'error', 'reason': 'no issue number'})
                            continue

                    app_logger.info(f"Processing {filename} (issue/vol #{issue_number})")

                    # Send keepalive so the SSE stream doesn't go silent during API calls
                    if client_connected:
                        try:
                            yield f"data: {json.dumps({'type': 'keepalive', 'file': filename})}\n\n"
                        except GeneratorExit:
                            client_connected = False
                            app_logger.info("Client disconnected during batch metadata, continuing processing")

                    # Try sources based on volume year
                    metadata = None
                    source = None
                    # First provider that knew which series/volume this is but
                    # couldn't find the issue — offered to the user afterwards.
                    near_miss = None
                    date_conflicted = False

                    def note_near_miss(provider, series_display, selected_match):
                        nonlocal near_miss
                        if near_miss is None:
                            near_miss = {
                                'provider': provider,
                                'series_name': series_display,
                                'selected_match': selected_match,
                            }

                    # Helper function for GCD lookup
                    def try_gcd():
                        nonlocal metadata, source
                        if not gcd_available:
                            return False
                        try:
                            # Get series name from directory
                            gcd_series_name = extract_series_name_from_folder(os.path.basename(directory))

                            # Use gcd_year (from filename/folder or cvinfo)
                            gcd_series = gcd.search_series(gcd_series_name, gcd_year)
                            if gcd_series:
                                metadata = gcd.get_issue_metadata(gcd_series['id'], issue_number)
                                if metadata:
                                    source = 'GCD'
                                    app_logger.info(f"Found metadata from GCD for {filename}")
                                    return True
                                note_near_miss('gcd', gcd_series.get('name') or gcd_series_name,
                                               {'provider': 'gcd', 'series_id': gcd_series['id']})
                        except Exception as e:
                            app_logger.warning(f"GCD lookup failed for {filename}: {e}")
                        return False

                    # Helper function for ComicVine lookup
                    def try_comicvine():
                        nonlocal metadata, source
                        if not (comicvine_available and cv_volume_id):
                            return False
                        try:
                            metadata = comicvine.get_metadata_by_volume_id(
                                comicvine_api_key,
                                cv_volume_id,
                                issue_number,
                                start_year=cvinfo_start_year,
                                publisher_name=cvinfo_publisher_name,
                            )
                            if metadata:
                                source = 'ComicVine'
                                app_logger.info(f"Found metadata from ComicVine for {filename}")
                                return True
                            note_near_miss('comicvine', os.path.basename(directory),
                                           {'provider': 'comicvine', 'volume_id': cv_volume_id,
                                            'publisher_name': cvinfo_publisher_name})
                        except Exception as e:
                            app_logger.warning(f"ComicVine lookup failed for {filename}: {e}")
                        return False

                    # Helper function for local ComicVine SQLite lookup
                    def try_comicvine_sqlite():
                        nonlocal metadata, source
                        if not (comicvine_sqlite_available and cv_volume_id):
                            return False
                        try:
                            metadata = comicvine_sqlite.get_issue_metadata(
                                cv_volume_id,
                                issue_number,
                                start_year=cvinfo_start_year,
                            )
                            if metadata:
                                source = 'ComicVine (Local DB)'
                                app_logger.info(f"Found metadata from ComicVine SQLite for {filename}")
                                return True
                            note_near_miss('comicvine_sqlite', os.path.basename(directory),
                                           {'provider': 'comicvine_sqlite', 'volume_id': cv_volume_id,
                                            'publisher_name': cvinfo_publisher_name})
                        except Exception as e:
                            app_logger.warning(f"ComicVine SQLite lookup failed for {filename}: {e}")
                        return False

                    # Helper function for Metron lookup
                    def try_metron():
                        nonlocal metadata, source
                        if not (metron_available and metron_api):
                            return False
                        try:
                            if not series_id:
                                # No series for the folder (a one-shot folder,
                                # or no cvinfo and no name match): the cover
                                # can still name this file's issue.
                                issue_data = _metron_issue_by_cover(
                                    metron_api, file_path,
                                    extract_series_name_from_filename(filename),
                                    issue_number, extract_year_from_name(filename),
                                )
                                if issue_data:
                                    metadata = metron.map_to_comicinfo(issue_data)
                                    source = 'Metron'
                                    app_logger.info(f"Found metadata from Metron for {filename} (cover match)")
                                    return True
                                return False
                            issue_data = metron.get_issue_metadata(metron_api, series_id, issue_number)
                            if issue_data:
                                metadata = metron.map_to_comicinfo(issue_data)
                                source = 'Metron'
                                app_logger.info(f"Found metadata from Metron for {filename}")
                                return True
                            note_near_miss('metron', os.path.basename(directory),
                                           {'provider': 'metron', 'series_id': series_id})
                        except Exception as e:
                            app_logger.warning(f"Metron lookup failed for {filename}: {e}")
                        return False

                    # Helper function for AniList lookup (manga)
                    def try_anilist():
                        nonlocal metadata, source
                        if not anilist_available:
                            return False
                        try:
                            from models.providers.anilist_provider import AniListProvider
                            anilist = AniListProvider()

                            # Get series name from directory
                            series_name = extract_series_name_from_folder(os.path.basename(directory))

                            # Search for the manga
                            results = anilist.search_series(series_name, gcd_year)
                            if results:
                                series = results[0]  # Take first/best match
                                metadata = anilist.get_issue_metadata(series.id, issue_number)
                                if metadata:
                                    source = 'AniList'
                                    app_logger.info(f"Found metadata from AniList for {filename}")
                                    return True
                        except Exception as e:
                            app_logger.warning(f"AniList lookup failed for {filename}: {e}")
                        return False

                    # Helper function for MangaDex lookup (manga)
                    def try_mangadex():
                        nonlocal metadata, source
                        if not mangadex_available:
                            return False
                        try:
                            from models.providers.mangadex_provider import MangaDexProvider
                            mangadex = MangaDexProvider()

                            # Check cvinfo cache for MangaDex series
                            cached = comicvine.read_cvinfo_manga_fields(cvinfo_path)
                            cached_id = cached.get('mangadex_id')
                            cached_title = cached.get('mangadex_title')
                            cached_alt_title = cached.get('mangadex_alt_title')

                            if cached_id:
                                app_logger.info(f"Using cached MangaDex ID: {cached_id}")
                                metadata = mangadex.get_issue_metadata(cached_id, issue_number,
                                    preferred_title=cached_title, alternate_title=cached_alt_title)
                                if metadata:
                                    source = 'MangaDex'
                                    app_logger.info(f"Found metadata from MangaDex (cached) for {filename}")
                                    return True
                                return False

                            # Get series name from directory
                            series_name = extract_series_name_from_folder(os.path.basename(directory))

                            # Search for the manga
                            results = mangadex.search_series(series_name, gcd_year)
                            if results:
                                # Prefer exact title match
                                match = None
                                for r in results:
                                    if _same_title(r.title, series_name):
                                        match = r
                                        break
                                if not match and len(results) == 1:
                                    match = results[0]
                                if not match:
                                    app_logger.info(f"MangaDex: no confident match for '{series_name}', skipping batch")

                                if match:
                                    # Cache the match in cvinfo
                                    comicvine.write_cvinfo_manga_fields(cvinfo_path, {
                                        'mangadex_id': match.id,
                                        'mangadex_title': match.title,
                                        'mangadex_alt_title': getattr(match, 'alternate_title', None) or '',
                                    })
                                    metadata = mangadex.get_issue_metadata(match.id, issue_number,
                                        preferred_title=match.title, alternate_title=match.alternate_title)
                                    if metadata:
                                        source = 'MangaDex'
                                        app_logger.info(f"Found metadata from MangaDex for {filename}")
                                        return True
                        except Exception as e:
                            app_logger.warning(f"MangaDex lookup failed for {filename}: {e}")
                        return False

                    # Helper function for MangaUpdates lookup (manga)
                    def try_mangaupdates():
                        nonlocal metadata, source
                        if not mangaupdates_available:
                            return False
                        try:
                            from models.providers.mangaupdates_provider import MangaUpdatesProvider
                            mu = MangaUpdatesProvider()

                            # Check cvinfo cache for MangaUpdates series
                            cached = comicvine.read_cvinfo_manga_fields(cvinfo_path)
                            cached_id = cached.get('mangaupdates_id')
                            cached_title = cached.get('mangaupdates_title')
                            cached_alt_title = cached.get('mangaupdates_alt_title')

                            if cached_id:
                                app_logger.info(f"Using cached MangaUpdates ID: {cached_id}")
                                metadata = mu.get_issue_metadata(cached_id, issue_number,
                                    preferred_title=cached_title, alternate_title=cached_alt_title)
                                if metadata:
                                    source = 'MangaUpdates'
                                    app_logger.info(f"Found metadata from MangaUpdates (cached) for {filename}")
                                    return True
                                return False

                            series_name = extract_series_name_from_folder(os.path.basename(directory))
                            results = mu.search_series(series_name, gcd_year)
                            if results:
                                # Prefer exact title match
                                match = None
                                for r in results:
                                    if _same_title(r.title, series_name):
                                        match = r
                                        break
                                if not match and len(results) == 1:
                                    match = results[0]
                                if not match:
                                    app_logger.info(f"MangaUpdates: no confident match for '{series_name}', skipping batch")

                                if match:
                                    # Cache the match in cvinfo
                                    comicvine.write_cvinfo_manga_fields(cvinfo_path, {
                                        'mangaupdates_id': str(match.id),
                                        'mangaupdates_title': match.title,
                                        'mangaupdates_alt_title': getattr(match, 'alternate_title', None) or '',
                                    })
                                    metadata = mu.get_issue_metadata(match.id, issue_number,
                                        preferred_title=match.title, alternate_title=match.alternate_title)
                                    if metadata:
                                        source = 'MangaUpdates'
                                        app_logger.info(f"Found metadata from MangaUpdates for {filename}")
                                        return True
                        except Exception as e:
                            app_logger.warning(f"MangaUpdates lookup failed for {filename}: {e}")
                        return False

                    # Helper function for GCD API lookup
                    def try_gcd_api():
                        nonlocal metadata, source
                        try:
                            from models.providers.gcd_api_provider import GCDApiProvider
                            gcd_api_prov = GCDApiProvider()
                            gcd_api_client = gcd_api_prov._get_client()
                            if not gcd_api_client:
                                return False

                            gcd_api_series_name = extract_series_name_from_folder(os.path.basename(directory))

                            # If directory name was just "v2004", series name is empty — use parent
                            if not gcd_api_series_name:
                                parent_dir = os.path.dirname(directory)
                                gcd_api_series_name = extract_series_name_from_folder(os.path.basename(parent_dir))

                            if not gcd_api_series_name:
                                return False

                            # Resolve start year from folder context
                            start_yr = _resolve_gcd_api_start_year(file_path, gcd_api_series_name) if file_path else None

                            # Search with start year if available, else without
                            results = None
                            if start_yr:
                                results = gcd_api_prov.search_series(gcd_api_series_name, start_yr)
                            if not results:
                                results = gcd_api_prov.search_series(gcd_api_series_name)
                            if not results:
                                return False

                            # For batch, require a single exact title match
                            exact = [r for r in results if _same_title(r.title, gcd_api_series_name)]
                            if len(exact) == 1:
                                match = exact[0]
                            elif len(results) == 1:
                                match = results[0]
                            else:
                                app_logger.info(f"GCD API: {len(results)} results for '{gcd_api_series_name}', skipping batch auto-select")
                                return False

                            metadata = gcd_api_prov.get_issue_metadata(match.id, issue_number)
                            if metadata:
                                metadata.pop('_cover_url', None)
                                source = 'GCD API'
                                app_logger.info(f"Found metadata from GCD API for {filename}")
                                return True
                            note_near_miss('gcd_api', match.title,
                                           {'provider': 'gcd_api', 'series_id': match.id})
                        except Exception as e:
                            app_logger.warning(f"GCD API lookup failed for {filename}: {e}")
                        return False

                    # Helper function for INDUCKS lookup (Disney material)
                    def try_inducks():
                        """Resolve a Disney album against INDUCKS.

                        Harder than the other providers for two reasons that
                        pull in opposite directions. A Disney title names
                        several runs at once -- eleven Italian publications
                        reduce to the name "Topolino" -- so the title alone can
                        never identify one. And these folders are filed by year
                        rather than by publication ("Topolino anno 1975", "Anno
                        1986 vol 1571-1622"), so the folder name often does not
                        contain the title at all.

                        So: try progressively looser names until one produces
                        candidates, then let the issue number and the filename
                        year choose between them. The loosening is safe because
                        the narrowing is evidence, not preference -- of those
                        eleven publications only one has an issue 1500.
                        """
                        nonlocal metadata, source
                        if not inducks_available:
                            return False
                        try:
                            folder_name = os.path.basename(directory)
                            folder_name = re.sub(r'\s*\(\d{4}\).*$', '', folder_name).strip()

                            names = [folder_name, inducks.strip_run_marker(folder_name)]
                            # CLU's own filename parser, not a second one: the
                            # folder is frequently a year rather than a series.
                            try:
                                from cbz_ops.rename import extract_comic_values
                                parsed = (extract_comic_values(filename, width=0)
                                          .get('series_name') or '').strip()
                                if parsed:
                                    names.append(parsed)
                            except Exception:
                                pass

                            candidates = []
                            for name in names:
                                if not name:
                                    continue
                                if name not in _inducks_searched:
                                    _inducks_searched[name] = inducks.search_series(name, gcd_year)
                                candidates = _inducks_searched[name]
                                if candidates:
                                    break

                            if not candidates:
                                return False

                            narrowed = inducks.narrow_to_issue(
                                candidates, issue_number,
                                issue_year_from_filename(filename, issue_number),
                            )

                            if len(narrowed) != 1:
                                app_logger.info(
                                    f"INDUCKS: '{names[0]}' #{issue_number} matches "
                                    f"{len(narrowed)} of {len(candidates)} publications, "
                                    f"skipping batch auto-select"
                                )
                                if len(candidates) == 1:
                                    note_near_miss('inducks', candidates[0].get('name') or names[0],
                                                   {'provider': 'inducks',
                                                    'series_id': candidates[0]['id']})
                                return False

                            publication = narrowed[0]
                            metadata = inducks.get_issue_metadata(publication['id'], issue_number)
                            if metadata:
                                source = 'INDUCKS'
                                app_logger.info(f"Found metadata from INDUCKS for {filename}")
                                return True
                            note_near_miss('inducks', publication.get('name') or names[0],
                                           {'provider': 'inducks', 'series_id': publication['id']})
                        except Exception as e:
                            app_logger.warning(f"INDUCKS lookup failed for {filename}: {e}")
                        return False

                    def accept_match(try_fn):
                        """Run a provider lookup and validate what it returned.

                        A date conflict means this provider matched the wrong
                        series, so the match is dropped and the next provider
                        gets its turn rather than the file being abandoned.

                        Not recorded as a near miss: that means "right series,
                        wrong issue" and carries the provider slug and series id
                        the issue picker needs. Here the series itself is
                        suspect and we have neither.
                        """
                        nonlocal metadata, source, date_conflicted
                        if not try_fn():
                            return False
                        _mode, _conflict, _year = evaluate_issue_date(
                            filename, _issue_date_of(metadata, source), issue_number,
                            volume_start_year=_volume_year_of(metadata, cvinfo_start_year),
                        )
                        if _conflict and _mode == DATE_MODE_ENFORCE:
                            app_logger.info(
                                f"Rejected {source} match for {filename}: issue date "
                                f"contradicts the filename year {_year}"
                            )
                            date_conflicted = True
                            metadata = None
                            source = None
                            return False
                        return True

                    # Use providers in library-configured priority order
                    provider_try_fns = {
                        'metron': try_metron,
                        'comicvine_sqlite': try_comicvine_sqlite,
                        'comicvine': try_comicvine,
                        'gcd': try_gcd,
                        'gcd_api': try_gcd_api,
                        'inducks': try_inducks,
                        'anilist': try_anilist,
                        'mangadex': try_mangadex,
                        'mangaupdates': try_mangaupdates,
                    }

                    if library_id and library_providers:
                        # Use library-configured priority order
                        for provider_config in library_providers:
                            ptype = provider_config['provider_type']
                            if ptype in skip_providers:
                                continue
                            if provider_config.get('enabled', True):
                                try_fn = provider_try_fns.get(ptype)
                                if try_fn and accept_match(try_fn):
                                    break
                    else:
                        # Fallback for no library_id: try all available providers
                        for name, try_fn in provider_try_fns.items():
                            if name in skip_providers:
                                continue
                            if accept_match(try_fn):
                                break

                    if metadata:
                        # Generate and add ComicInfo.xml
                        xml_bytes = generate_comicinfo_xml(metadata)
                        add_comicinfo_to_cbz(file_path, xml_bytes)

                        # Auto-rename FIRST (before index update). Skipped in
                        # one-shot folders so a guessed match doesn't silently
                        # rename the file — the user reviews/renames it.
                        from cbz_ops.rename import rename_comic_from_metadata
                        old_filename = filename
                        old_path = file_path
                        if is_oneshot:
                            new_path, was_renamed = file_path, False
                        else:
                            new_path, was_renamed = rename_comic_from_metadata(file_path, metadata)
                        if was_renamed:
                            file_path = new_path
                            filename = os.path.basename(new_path)
                            # Update path/name in DB directly (no DATA_DIR validation)
                            from core.database import update_file_index_entry
                            update_file_index_entry(old_path, name=filename, new_path=new_path,
                                                    parent=os.path.dirname(new_path))
                            result['renamed'] += 1
                            if client_connected:
                                try:
                                    yield f"data: {json.dumps({'type': 'renamed', 'old_file': old_filename, 'new_file': filename})}\n\n"
                                except GeneratorExit:
                                    client_connected = False
                                    app_logger.info("Client disconnected during batch metadata, continuing processing")

                        # Update ci_ fields using the FINAL path (after rename)
                        from core.database import update_file_index_from_comicinfo
                        update_file_index_from_comicinfo(file_path, metadata)

                        result['processed'] += 1
                        result['details'].append({
                            'file': filename,
                            'status': 'success',
                            'source': source,
                            **(({'renamed_to': filename} if was_renamed else {}))
                        })
                        app_logger.info(f"Added metadata to {filename} from {source}")
                    else:
                        result['errors'] += 1
                        detail = {'file': filename, 'status': 'error', 'reason': 'not found'}
                        if date_conflicted:
                            detail['reason'] = 'date conflict'
                            detail['date_conflict'] = True
                        # A near miss from a *different* provider is still
                        # actionable, and an opt-in check must not take away an
                        # affordance the user had before it was enabled. Its
                        # picker wins; the date_conflict flag above is kept so
                        # the rejection is not lost.
                        if near_miss:
                            # We know the series — the issue number is what didn't
                            # land. Hand it to the client so the user can pick the
                            # right issue from the volume.
                            detail['reason'] = 'issue not found'
                            detail['can_select_issue'] = True
                            result['unmatched'].append({
                                'file': filename,
                                'file_path': file_path,
                                'issue_number': issue_number,
                                **near_miss,
                            })
                            app_logger.info(
                                f"No issue #{issue_number} in {near_miss['provider']} "
                                f"series for {filename} — queued for issue selection"
                            )
                        else:
                            app_logger.warning(f"No metadata found for {filename}")
                        result['details'].append(detail)

                    # Rate limiting - Metron makes 2 API calls per file, needs longer delay
                    if source == 'Metron':
                        time.sleep(2)
                    else:
                        time.sleep(0.5)

                except Exception as e:
                    app_logger.error(f"Error processing {filename}: {e}")
                    result['errors'] += 1
                    result['details'].append({'file': filename, 'status': 'error', 'reason': str(e)})

            # Emit final complete event
            app_state.complete_operation(op_id)
            if client_connected:
                yield f"data: {json.dumps({'type': 'complete', 'result': result})}\n\n"
            else:
                app_logger.info(f"Batch metadata complete (client disconnected): {result['processed']} processed, {result['errors']} errors, {result['skipped']} skipped")

        return Response(stream_with_context(generate()), mimetype='text/event-stream')

    except Exception as e:
        if 'op_id' in locals():
            app_state.complete_operation(op_id, error=True)
        if metron.is_connection_error(e):
            app_logger.warning(f"Metron unavailable during batch metadata: {e}")
            return jsonify({"error": "Metron is currently unavailable. Please try again later."}), 503
        app_logger.error(f"Error in batch_metadata: {e}")
        app_logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({"error": str(e)}), 500


# =============================================================================
# GCD Metadata Search
# =============================================================================

@metadata_bp.route('/search-gcd-metadata', methods=['POST'])
def search_gcd_metadata():
    """Search GCD database for comic metadata and add to CBZ file"""
    try:

        app_logger.info(f"🔍 GCD search started")
        data = request.get_json()
        app_logger.info(f"GCD Request data: {data}")
        file_path = data.get('file_path')
        file_name = data.get('file_name')
        is_directory_search = data.get('is_directory_search', False)
        directory_path = data.get('directory_path')
        directory_name = data.get('directory_name')
        total_files = data.get('total_files', 1)
        parent_series_name = data.get('parent_series_name')  # For nested volume processing
        volume_year = data.get('volume_year')  # For volume year parsing
        app_logger.debug(f"DEBUG: file_path={file_path}, file_name={file_name}, is_directory_search={is_directory_search}")
        app_logger.debug(f"DEBUG: directory_path={directory_path}, directory_name={directory_name}")
        app_logger.debug(f"DEBUG: parent_series_name={parent_series_name}, volume_year={volume_year}")

        if not file_path or not file_name:
            return jsonify({
                "success": False,
                "error": "Missing file_path or file_name"
            }), 400

        denied = metadata_write_refusal(file_path)
        if denied:
            return denied

        # For directory search, prefer directory name parsing, fallback to file name
        if is_directory_search and directory_name:
            name_without_ext = directory_name
            app_logger.debug(f"DEBUG: Using directory name for parsing: {name_without_ext}")
        else:
            # Parse series name and issue from filename
            name_without_ext = file_name
            for ext in ('.cbz', '.cbr', '.zip'):
                name_without_ext = name_without_ext.replace(ext, '')

            app_logger.debug(f"DEBUG: Using file name for parsing: {name_without_ext}")

        # Try to parse series and issue from common formats
        series_name = None
        issue_number = None
        year = None
        issue_number_was_defaulted = False  # Track if we defaulted the issue number

        if is_directory_search:
            # Check if this is a volume directory (e.g., v2015) that needs parent series name
            volume_directory_match = re.match(r'^v(\d{4})$', name_without_ext, re.IGNORECASE)

            if volume_directory_match and parent_series_name:
                # Approach 2: Volume directory getting series name from parent
                series_name = parent_series_name
                year = int(volume_directory_match.group(1))
                app_logger.debug(f"DEBUG: Volume directory detected - using parent series '{series_name}' with year {year}")
            elif parent_series_name and volume_year:
                # Approach 1: Nested volume processing with explicit parent name and year
                series_name = parent_series_name
                year = int(volume_year)
                app_logger.debug(f"DEBUG: Nested volume processing - series='{series_name}', year={year}")
            else:
                # Standard directory processing
                directory_patterns = [
                    r'^(.+?)\s+\((\d{4})\)',  # "Series Name (2020)"
                    r'^(.+?)\s+(\d{4})',      # "Series Name 2020"
                    r'^(.+?)\s+v\d+\s+\((\d{4})\)', # "Series v1 (2020)"
                ]

                for pattern in directory_patterns:
                    match = re.match(pattern, name_without_ext, re.IGNORECASE)
                    if match:
                        series_name = match.group(1).strip()
                        year = int(match.group(2)) if len(match.groups()) >= 2 else None
                        app_logger.debug(f"DEBUG: Directory parsed - series_name={series_name}, year={year}")
                        break

                # If no year pattern matched, just use the whole directory name as series
                if not series_name:
                    series_name = name_without_ext.strip()
                    app_logger.debug(f"DEBUG: Directory fallback - series_name={series_name}")

            # For directory search, parse issue number from the first file name
            file_name_without_ext = file_name
            for ext in ('.cbz', '.cbr', '.zip'):
                file_name_without_ext = file_name_without_ext.replace(ext, '')
            app_logger.debug(f"DEBUG: Parsing issue number from first file: {file_name_without_ext}")

            # The shared parser, so a directory search reads the same number
            # as every other lookup path: this branch carried five patterns
            # of its own and int()'d the result, which turned "001.5" into 1
            # and could not see a negative issue at all. A string is fine
            # below -- the query str()s it -- and "000" still comes back "0".
            issue_number = comicvine.extract_issue_number(file_name)
            if issue_number is None:
                # "Series No. 123" is the one shape only this branch knew.
                no_match = re.search(r'\bno\.?\s*(\d{1,4})\b', file_name_without_ext, re.IGNORECASE)
                if no_match:
                    issue_number = str(int(no_match.group(1)))
            app_logger.debug(f"DEBUG: Extracted issue number {issue_number} from first file")

            if issue_number is None:
                issue_number = 1  # Ultimate fallback
                app_logger.debug(f"DEBUG: Could not parse issue number from filename, defaulting to 1")
        else:
            # Use consolidated parser for comic filename formats
            from cbz_ops.rename import parse_comic_filename
            custom_pattern = current_app.config.get("CUSTOM_RENAME_PATTERN", "")
            parsed = parse_comic_filename(file_name, custom_pattern=custom_pattern or None)
            series_name = parsed['series_name'] or None
            year = parsed['year']
            if parsed['issue_number']:
                # Preserve any decimal/alpha suffix ("700.1"/"1.MU") so provider
                # lookups can find point issues; parse_comic_filename already
                # stripped leading zeros. Fall back to None only if unparseable.
                raw_issue = str(parsed['issue_number']).strip()
                issue_number = raw_issue if raw_issue else None
                app_logger.debug(f"DEBUG: File parsed - series_name={series_name}, issue_number={issue_number}, year={year}")
            else:
                issue_number = None

            # If no series_name, use the entire filename as series name
            if not series_name:
                series_name = name_without_ext.strip()
                issue_number = 1  # Default to issue 1
                issue_number_was_defaulted = True
                app_logger.debug(f"DEBUG: Fallback parsing - using entire filename as series_name={series_name}, issue_number={issue_number} (defaulted)")
            elif issue_number is None:
                issue_number = 1
                issue_number_was_defaulted = True
                app_logger.debug(f"DEBUG: No issue number found, defaulting to 1")

        if not series_name or (not is_directory_search and issue_number is None):
            app_logger.debug(f"DEBUG: Failed to parse: {name_without_ext}")
            return jsonify({
                "success": False,
                "error": f"Could not parse series name from: {name_without_ext}"
            }), 400

        app_logger.debug(f"DEBUG: About to connect to database...")
        # Connect to the GCD SQLite database
        try:
            connection = gcd.get_connection()
            if not connection:
                return jsonify({
                    "success": False,
                    "error": "GCD database not configured or file not found. Set the database path in Config or GCD_DATABASE_PATH."
                }), 500

            app_logger.debug(f"DEBUG: Database connection successful!")
            cursor = connection.cursor()

            # Detect which GCD tables this dump actually contains so we can
            # skip credit/character/story-type joins when their tables are absent
            # (the public comics.org dump periodically excludes them).
            from models.gcd import get_available_gcd_tables
            gcd_tables = get_available_gcd_tables(conn=connection)

            # Helper: build safe IN (...) placeholder list + params
            def build_in_clause(codes):
                codes = list(codes or [])
                if not codes:
                    return 'NULL', []            # produces "IN (NULL)" -> matches nothing
                return ','.join(['?'] * len(codes)), codes

            # Progressive search strategy for GCD database
            app_logger.debug(f"DEBUG: Starting progressive search for series: '{series_name}' with year: {year}")

            # Generate search variations
            search_variations = gcd.generate_search_variations(series_name, year)
            app_logger.debug(f"DEBUG: Generated {len(search_variations)} search variations")
            app_logger.debug(f"DEBUG: Checkpoint 1 - About to initialize variables")

            series_results = []
            search_success_method = None
            app_logger.debug(f"DEBUG: Checkpoint 2 - Variables initialized")

            # Language filter — shared with the automatic path so the two
            # cannot drift apart again.
            languages = gcd.get_configured_languages()
            app_logger.debug(f"DEBUG: Checkpoint 3 - languages set")
            app_logger.debug(f"DEBUG: Building IN clause for language filter with codes: {languages}")
            in_clause, in_params = build_in_clause(languages)
            app_logger.debug(f"DEBUG: IN clause built: {in_clause}, params: {in_params}")

            # Base queries for LIKE and REGEXP matching
            # in_clause contains only ? placeholders from build_in_clause()
            base_select = (
                'SELECT s.id, s.name, s.year_began, s.year_ended, s.publisher_id,'
                ' l.code AS language, p.name AS publisher_name,'
                ' (SELECT COUNT(*) FROM gcd_issue i WHERE i.series_id = s.id) AS issue_count'
                ' FROM gcd_series s'
                ' JOIN stddata_language l ON s.language_id = l.id'
                ' LEFT JOIN gcd_publisher p ON s.publisher_id = p.id'
            )
            lang_filter = ' AND l.code IN (' + in_clause + ')'
            order_suffix = ' ORDER BY s.year_began DESC'

            like_query = (base_select
                          + ' WHERE s.name LIKE ?'
                          + lang_filter + order_suffix)

            like_query_with_year = (base_select
                                    + ' WHERE s.name LIKE ?'
                                    + ' AND s.year_began <= ?'
                                    + ' AND (s.year_ended IS NULL OR s.year_ended >= ?)'
                                    + lang_filter + order_suffix)

            regexp_query = (base_select
                            + ' WHERE LOWER(s.name) REGEXP ?'
                            + lang_filter + order_suffix)

            # `tokenized` is not year-filtered (it is the tier that still
            # matches when the filename year falls outside the series' run),
            # but when a year was parsed its ties are broken by proximity to
            # that year rather than by recency. COALESCE keeps a NULL
            # year_began sorting last rather than first.
            regexp_query_by_year_proximity = (
                base_select
                + ' WHERE LOWER(s.name) REGEXP ?'
                + lang_filter
                + ' ORDER BY ABS(COALESCE(s.year_began, 9999) - ?) ASC, s.year_began DESC'
            )

            # Try each search variation progressively
            app_logger.debug(f"DEBUG: Starting search loop with {len(search_variations)} variations")
            for search_type, search_pattern in search_variations:
                app_logger.debug(f"DEBUG: Trying {search_type} search with pattern: {search_pattern}")

                try:
                    # Same guard the automatic path applies: a one-token
                    # substring like '%le%' matches 18,526 series, and this
                    # query has no LIMIT, so without it the whole slice is
                    # ranked by year and shipped to the selection modal.
                    if search_type in gcd.MAIN_WORD_VARIATIONS and gcd.main_word_token_too_broad(
                        cursor, search_pattern, languages
                    ):
                        app_logger.debug(
                            f"DEBUG: Skipping {search_type} -- '{search_pattern}' matches "
                            f"more than {gcd.MAIN_WORD_MAX_CANDIDATES} series, too broad to rank"
                        )
                        continue

                    if search_type == "tokenized":
                        # Use REGEXP for tokenized search (pattern should be lowercase for LOWER(s.name))
                        if year:
                            cursor.execute(regexp_query_by_year_proximity,
                                           (search_pattern.lower(), *in_params, year))
                        else:
                            cursor.execute(regexp_query, (search_pattern.lower(), *in_params))

                    elif year and search_type in gcd.YEAR_CONSTRAINED_VARIATIONS:
                        # Year-constrained search when year is available.
                        # `main_with_year` is in that set: it used to be missing
                        # from a literal list here, so the variation named for a
                        # year never applied one.
                        cursor.execute(like_query_with_year, (search_pattern, year, year, *in_params))

                    else:
                        # Regular LIKE search
                        cursor.execute(like_query, (search_pattern, *in_params))

                    current_results = cursor.fetchall()
                    app_logger.debug(f"DEBUG: {search_type} search found {len(current_results)} results")

                    if current_results:
                        # Same policy as the automatic path: order the window by
                        # how well each candidate matches, not by how recent it
                        # is. This loop has no LIMIT, so there is no window to
                        # widen here -- but it feeds the selection modal, and
                        # the user should be offered the best candidate first.
                        series_results = sorted(
                            current_results,
                            key=lambda r: gcd.rank_key(series_name, year, r),
                        )
                        search_success_method = search_type
                        app_logger.debug(f"DEBUG: Success with {search_type} search method!")
                        break

                except Exception as e:
                    app_logger.debug(f"DEBUG: Error in {search_type} search: {str(e)}")
                    continue

            # If we still have no results, collect all partial matches for user selection
            if not series_results:
                app_logger.debug(f"DEBUG: No matches found with any search method, collecting partial matches...")
                alternative_matches = []

                # Try broader word-based search as final fallback
                words = series_name.split()
                for word in words:
                    if len(word) > 3 and word.lower() not in STOPWORDS:
                        try:
                            alt_search = f"%{word}%"
                            app_logger.debug(f"DEBUG: Trying fallback word search: {alt_search}")
                            cursor.execute(like_query, (alt_search, *in_params))
                            alt_results = cursor.fetchall()
                            if alt_results:
                                alternative_matches.extend(alt_results)
                        except Exception as e:
                            app_logger.debug(f"DEBUG: Error in fallback search for '{word}': {str(e)}")

                # Remove duplicates and sort
                seen_ids = set()
                unique_matches = []
                for match in alternative_matches:
                    if match['id'] not in seen_ids:
                        unique_matches.append(match)
                        seen_ids.add(match['id'])

                unique_matches.sort(key=lambda x: x['year_began'] or 0, reverse=True)

                if unique_matches:
                    app_logger.debug(f"DEBUG: Found {len(unique_matches)} fallback matches")
                    response_data = {
                        "success": False,
                        "requires_selection": True,
                        "parsed_filename": {
                            "series_name": series_name,
                            "issue_number": issue_number,
                            "year": year
                        },
                        "possible_matches": unique_matches,
                        "message": "Multiple series found. Please select the correct one."
                    }

                    if is_directory_search:
                        response_data["is_directory_search"] = True
                        response_data["directory_path"] = directory_path
                        response_data["directory_name"] = directory_name
                        response_data["total_files"] = total_files

                    return jsonify(response_data), 200

                return jsonify({
                    "success": False,
                    "error": f"No series found matching '{series_name}' in GCD database"
                }), 404

            # Analyze the search results and decide whether to auto-select or prompt user
            app_logger.debug(f"DEBUG: Analyzing {len(series_results)} series results for matching...")
            app_logger.debug(f"DEBUG: Search successful using method: {search_success_method}")

            if len(series_results) == 1:
                # Only one series found - auto-select it
                best_series = series_results[0]
                app_logger.debug(f"DEBUG: Single series match found: {best_series['name']} (ID: {best_series['id']}) using {search_success_method} search")
            elif len(series_results) > 1:
                # Multiple series found - always prompt user to select
                app_logger.debug(f"DEBUG: Multiple series found, showing options for user selection")
                response_data = {
                    "success": False,
                    "requires_selection": True,
                    "parsed_filename": {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    },
                    "possible_matches": series_results,
                    "search_method": search_success_method,
                    "message": f"Multiple series found for '{series_name}' using {search_success_method} search. Please select the correct one."
                }

                # Add directory info for directory searches
                if is_directory_search:
                    response_data["is_directory_search"] = True
                    response_data["directory_path"] = directory_path
                    response_data["directory_name"] = directory_name
                    response_data["total_files"] = total_files

                return jsonify(response_data), 200
            else:
                # This shouldn't happen since we already checked for no results above
                app_logger.debug(f"DEBUG: No series results found (unexpected)")
                return jsonify({
                    "success": False,
                    "error": f"No series found matching '{series_name}' in GCD database"
                }), 404

            # OPTIMIZED: Split into 3 smaller queries for better performance
            app_logger.debug(f"DEBUG: Searching for issue #{issue_number} in series ID {best_series['id']}...")

            # Query 1: Basic issue information (fast, no subqueries)
            # When issue_number_was_defaulted, also check for [nn] which GCD uses for one-shot comics
            # Note: issue_number can be 0, which is valid and used for variants/special editions
            if issue_number_was_defaulted:
                app_logger.debug(f"DEBUG: Issue number was defaulted, also searching for [nn] (one-shot comics)")
                basic_issue_query = """
                    SELECT
                        i.id,
                        i.title,
                        i.number,
                        i.volume,
                        i.rating AS AgeRating,
                        i.page_count,
                        i.page_count_uncertain,
                        i.key_date,
                        i.on_sale_date,
                        sr.id AS series_id,
                        sr.name AS Series,
                        l.code AS language,
                        COALESCE(ip.name, p.name) AS Publisher,
                        (SELECT COUNT(*) FROM gcd_issue i2 WHERE i2.series_id = i.series_id AND i2.deleted = 0) AS Count
                    FROM gcd_issue i
                    JOIN gcd_series sr ON sr.id = i.series_id
                    JOIN stddata_language l ON l.id = sr.language_id
                    LEFT JOIN gcd_publisher p ON p.id = sr.publisher_id
                    LEFT JOIN gcd_indicia_publisher ip ON ip.id = i.indicia_publisher_id
                    WHERE i.series_id = ? AND (i.number = ? OR i.number = '[' || ? || ']' OR i.number LIKE ? || ' (%' OR i.number = '[nn]')
                    LIMIT 1
                """
            else:
                basic_issue_query = """
                    SELECT
                        i.id,
                        i.title,
                        i.number,
                        i.volume,
                        i.rating AS AgeRating,
                        i.page_count,
                        i.page_count_uncertain,
                        i.key_date,
                        i.on_sale_date,
                        sr.id AS series_id,
                        sr.name AS Series,
                        l.code AS language,
                        COALESCE(ip.name, p.name) AS Publisher,
                        (SELECT COUNT(*) FROM gcd_issue i2 WHERE i2.series_id = i.series_id AND i2.deleted = 0) AS Count
                    FROM gcd_issue i
                    JOIN gcd_series sr ON sr.id = i.series_id
                    JOIN stddata_language l ON l.id = sr.language_id
                    LEFT JOIN gcd_publisher p ON p.id = sr.publisher_id
                    LEFT JOIN gcd_indicia_publisher ip ON ip.id = i.indicia_publisher_id
                    WHERE i.series_id = ? AND (i.number = ? OR i.number = '[' || ? || ']' OR i.number LIKE ? || ' (%')
                    LIMIT 1
                """

            # Convert issue_number to string for SQL query (handles 0 correctly)
            issue_number_str = str(issue_number)
            app_logger.debug(f"DEBUG: Querying for issue_number_str='{issue_number_str}' (includes checks for '{issue_number_str}', '[{issue_number_str}]', '{issue_number_str} (%')")
            cursor.execute(basic_issue_query, (best_series['id'], issue_number_str, issue_number_str, issue_number_str))
            issue_basic = cursor.fetchone()

            if not issue_basic:
                app_logger.debug(f"DEBUG: Issue #{issue_number} not found in series")

                # If the issue number was defaulted and we have exactly one series match,
                # check if this is a single-issue series and get the only issue
                if issue_number_was_defaulted and len(series_results) == 1:
                    app_logger.debug(f"DEBUG: Checking if this is a single-issue series...")

                    # Count total issues in this series
                    count_query = "SELECT COUNT(*) as total FROM gcd_issue WHERE series_id = ? AND deleted = 0"
                    cursor.execute(count_query, (best_series['id'],))
                    count_result = cursor.fetchone()
                    total_issues = count_result['total'] if count_result else 0

                    app_logger.debug(f"DEBUG: Series has {total_issues} total issue(s)")

                    if total_issues == 1:
                        # This is a single-issue series, get the only issue regardless of its number
                        app_logger.debug(f"DEBUG: Single-issue series detected, fetching the only issue...")

                        single_issue_query = """
                            SELECT
                                i.id,
                                i.title,
                                i.number,
                                i.volume,
                                i.rating AS AgeRating,
                                i.page_count,
                                i.page_count_uncertain,
                                i.key_date,
                                i.on_sale_date,
                                sr.id AS series_id,
                                sr.name AS Series,
                                l.code AS language,
                                COALESCE(ip.name, p.name) AS Publisher,
                                (SELECT COUNT(*) FROM gcd_issue i2 WHERE i2.series_id = i.series_id AND i2.deleted = 0) AS Count
                            FROM gcd_issue i
                            JOIN gcd_series sr ON sr.id = i.series_id
                            JOIN stddata_language l ON l.id = sr.language_id
                            LEFT JOIN gcd_publisher p ON p.id = sr.publisher_id
                            LEFT JOIN gcd_indicia_publisher ip ON ip.id = i.indicia_publisher_id
                            WHERE i.series_id = ? AND i.deleted = 0
                            LIMIT 1
                        """

                        cursor.execute(single_issue_query, (best_series['id'],))
                        issue_basic = cursor.fetchone()

                        if issue_basic:
                            app_logger.debug(f"DEBUG: Found single issue with number: {issue_basic['number']}")
                            # Continue with normal processing using this issue
                        else:
                            app_logger.debug(f"DEBUG: Failed to fetch the single issue")
                            issue_result = None
                    else:
                        issue_result = None
                # For directory searches, if the specific issue isn't found, return series info
                # so that other files in the directory can be processed
                elif is_directory_search:
                    app_logger.debug(f"DEBUG: Directory search - issue #{issue_number} not found, but returning series info for continued processing")
                    return jsonify({
                        "success": True,
                        "issue_not_found": True,
                        "series_found": True,
                        "series_id": best_series['id'],
                        "series_name": best_series['name'],
                        "is_directory_search": True,
                        "directory_path": directory_path,
                        "directory_name": directory_name,
                        "total_files": total_files,
                        "message": f"Issue #{issue_number} not found, but series '{best_series['name']}' found. Continuing with other files."
                    }), 200
                else:
                    issue_result = None

            # Process the issue if we found it (either by exact match or single-issue fallback)
            if issue_basic:
                app_logger.debug(f"DEBUG: Basic issue info retrieved for issue #{issue_number}")
                issue_id = issue_basic['id']

                # Query 2: Get all credits in a single query (much faster than multiple subqueries).
                # Compose the UNION from whichever halves the dump actually has — some
                # comics.org dumps exclude gcd_story_credit, gcd_issue_credit, or gcd_creator.
                STORY_CREDIT_HALF = """
                    SELECT
                        ct.name AS credit_type,
                        TRIM(COALESCE(NULLIF(sc.credited_as,''), NULLIF(sc.credit_name,''), c.gcd_official_name)) AS creator_name,
                        s.sequence_number
                    FROM gcd_story s
                    JOIN gcd_story_credit sc ON sc.story_id = s.id
                    JOIN gcd_credit_type ct ON ct.id = sc.credit_type_id
                    LEFT JOIN gcd_creator c ON c.id = sc.creator_id
                    WHERE s.issue_id = ?
                        AND (sc.deleted = 0 OR sc.deleted IS NULL)
                        AND NULLIF(TRIM(COALESCE(NULLIF(sc.credited_as,''), NULLIF(sc.credit_name,''), c.gcd_official_name)), '') IS NOT NULL
                """
                ISSUE_CREDIT_HALF = """
                    SELECT
                        ct.name AS credit_type,
                        TRIM(COALESCE(NULLIF(ic.credited_as,''), NULLIF(ic.credit_name,''), c.gcd_official_name)) AS creator_name,
                        NULL AS sequence_number
                    FROM gcd_issue_credit ic
                    JOIN gcd_credit_type ct ON ct.id = ic.credit_type_id
                    LEFT JOIN gcd_creator c ON c.id = ic.creator_id
                    WHERE ic.issue_id = ?
                        AND (ic.deleted = 0 OR ic.deleted IS NULL)
                        AND NULLIF(TRIM(COALESCE(NULLIF(ic.credited_as,''), NULLIF(ic.credit_name,''), c.gcd_official_name)), '') IS NOT NULL
                """

                story_credit_ok = {'gcd_story', 'gcd_story_credit', 'gcd_credit_type', 'gcd_creator'}.issubset(gcd_tables)
                issue_credit_ok = {'gcd_issue_credit', 'gcd_credit_type', 'gcd_creator'}.issubset(gcd_tables)

                if story_credit_ok and issue_credit_ok:
                    cursor.execute(STORY_CREDIT_HALF + "\nUNION\n" + ISSUE_CREDIT_HALF, (issue_id, issue_id))
                    credits = cursor.fetchall()
                elif story_credit_ok:
                    cursor.execute(STORY_CREDIT_HALF, (issue_id,))
                    credits = cursor.fetchall()
                elif issue_credit_ok:
                    cursor.execute(ISSUE_CREDIT_HALF, (issue_id,))
                    credits = cursor.fetchall()
                else:
                    credits = []

                # Query 3: Story details (title, summary, genre, characters, page count).
                # Drop the gcd_story_type join when that table is absent.
                if 'gcd_story' not in gcd_tables:
                    stories = []
                else:
                    if 'gcd_story_type' in gcd_tables:
                        story_query = """
                            SELECT
                                NULLIF(TRIM(s.title), '') AS title,
                                NULLIF(TRIM(s.synopsis), '') AS synopsis,
                                NULLIF(TRIM(s.notes), '') AS notes,
                                NULLIF(TRIM(s.genre), '') AS genre,
                                NULLIF(TRIM(s.characters), '') AS characters,
                                s.page_count,
                                s.sequence_number,
                                st.name AS story_type
                            FROM gcd_story s
                            LEFT JOIN gcd_story_type st ON st.id = s.type_id
                            WHERE s.issue_id = ?
                            ORDER BY
                                CASE WHEN s.sequence_number = 0 THEN 1 ELSE 0 END,
                                CASE
                                    WHEN LOWER(st.name) IN ('comic story','story') THEN 0
                                    WHEN LOWER(st.name) IN ('text story','text') THEN 1
                                    ELSE 3
                                END,
                                s.sequence_number
                        """
                    else:
                        story_query = """
                            SELECT
                                NULLIF(TRIM(s.title), '') AS title,
                                NULLIF(TRIM(s.synopsis), '') AS synopsis,
                                NULLIF(TRIM(s.notes), '') AS notes,
                                NULLIF(TRIM(s.genre), '') AS genre,
                                NULLIF(TRIM(s.characters), '') AS characters,
                                s.page_count,
                                s.sequence_number,
                                NULL AS story_type
                            FROM gcd_story s
                            WHERE s.issue_id = ?
                            ORDER BY CASE WHEN s.sequence_number = 0 THEN 1 ELSE 0 END, s.sequence_number
                        """
                    cursor.execute(story_query, (issue_id,))
                    stories = cursor.fetchall()

                # Query 4: Character names from character table — skip entirely
                # if either join table is missing from the dump.
                if {'gcd_story', 'gcd_story_character', 'gcd_character'}.issubset(gcd_tables):
                    characters_query = """
                        SELECT DISTINCT c.name
                        FROM gcd_story s
                        LEFT JOIN gcd_story_character sc ON sc.story_id = s.id
                        LEFT JOIN gcd_character c ON c.id = sc.character_id
                        WHERE s.issue_id = ? AND c.name IS NOT NULL
                    """
                    cursor.execute(characters_query, (issue_id,))
                    character_results = cursor.fetchall()
                else:
                    character_results = []

                # Process credits in Python (faster than 6 separate subqueries)
                credits_dict = {
                    'Writer': set(),
                    'Penciller': set(),
                    'Inker': set(),
                    'Colorist': set(),
                    'Letterer': set(),
                    'CoverArtist': set()
                }

                for credit in credits:
                    ct_lower = credit['credit_type'].lower()
                    seq_num = credit['sequence_number']
                    name = credit['creator_name']

                    # Cover Artist — sequence 0 pencil/ink/art credits are cover artists
                    if 'cover' in ct_lower or (seq_num == 0 and any(x in ct_lower for x in ['pencil', 'penc', 'ink', 'art', 'illustrat'])):
                        credits_dict['CoverArtist'].add(name)
                    # Writer
                    if any(x in ct_lower for x in ['script', 'writer', 'plot']):
                        credits_dict['Writer'].add(name)
                    # Penciller
                    if 'pencil' in ct_lower or 'penc' in ct_lower or 'illustrat' in ct_lower:
                        credits_dict['Penciller'].add(name)
                    # Inker
                    if 'ink' in ct_lower:
                        credits_dict['Inker'].add(name)
                    # Colorist
                    if 'color' in ct_lower or 'colour' in ct_lower or 'paint' in ct_lower:
                        credits_dict['Colorist'].add(name)
                    # Letterer
                    if 'letter' in ct_lower:
                        credits_dict['Letterer'].add(name)

                # Convert sets to sorted comma-separated strings
                for key in credits_dict:
                    credits_dict[key] = ', '.join(sorted(credits_dict[key])) if credits_dict[key] else None

                # Process story details
                title = issue_basic['title']
                summary = None
                genres = set()
                characters_text = set()
                page_count_sum = 0

                for story in stories:
                    # Get title from first non-zero sequence story if issue title is empty
                    if not title and story['title'] and (story['sequence_number'] is None or story['sequence_number'] != 0):
                        title = story['title']

                    # Get summary (prefer synopsis > notes > title)
                    if not summary and (story['sequence_number'] is None or story['sequence_number'] != 0):
                        summary = story['synopsis'] or story['notes'] or story['title']

                    # Collect genres
                    if story['genre']:
                        for g in story['genre'].replace(';', ',').split(','):
                            g = g.strip()
                            if g:
                                genres.add(g)

                    # Collect characters
                    if story['characters']:
                        for ch in story['characters'].replace(';', ',').split(','):
                            ch = ch.strip()
                            if ch:
                                characters_text.add(ch)

                    # Sum page counts
                    if story['page_count']:
                        page_count_sum += float(story['page_count'])

                # Add character names from character table
                for char_row in character_results:
                    if char_row['name']:
                        characters_text.add(char_row['name'])

                # Calculate dates
                date_str = issue_basic['key_date'] or issue_basic['on_sale_date']
                year = None
                month = None
                if date_str and len(date_str) >= 4:
                    year = int(date_str[0:4])
                    if len(date_str) >= 7:
                        month = int(date_str[5:7])

                # Calculate page count
                page_count = None
                if issue_basic['page_count'] and issue_basic['page_count'] > 0 and not issue_basic['page_count_uncertain']:
                    page_count = issue_basic['page_count']
                elif page_count_sum > 0:
                    page_count = round(page_count_sum)

                # Build final result dictionary matching the original structure
                issue_result = {
                    'id': issue_id,
                    'Title': title,
                    'Series': issue_basic['Series'],
                    'Number': issue_basic['number'],
                    'Count': issue_basic['Count'],
                    'Volume': issue_basic['volume'],
                    'Summary': summary,
                    'Year': year,
                    'Month': month,
                    'Writer': credits_dict['Writer'],
                    'Penciller': credits_dict['Penciller'],
                    'Inker': credits_dict['Inker'],
                    'Colorist': credits_dict['Colorist'],
                    'Letterer': credits_dict['Letterer'],
                    'CoverArtist': credits_dict['CoverArtist'],
                    'Publisher': issue_basic['Publisher'],
                    'Genre': ', '.join(sorted(genres)) if genres else None,
                    'Characters': ', '.join(sorted(characters_text)) if characters_text else None,
                    'AgeRating': issue_basic['AgeRating'],
                    'LanguageISO': issue_basic['language'],
                    'PageCount': page_count
                }
                # Provenance. Every other provider's mapper sets Notes itself;
                # these two GCD-SQLite builders are the only dicts that don't, so
                # the serializer has no fallback to invent one (it would mislabel
                # other providers, and Notes doubles as the already-tagged flag).
                issue_result['Notes'] = (
                    f"Metadata from Grand Comic Database (GCD). Issue ID: {issue_result['id']} — retrieved {datetime.now():%Y-%m-%d}."
                )
            else:
                # If we still don't have issue_basic after all attempts, set issue_result to None
                issue_result = None

            app_logger.debug(f"DEBUG: Issue search result: {'Found' if issue_result else 'Not found'}")
            if issue_result:
                #print(f"DEBUG: Issue result keys: {list(issue_result.keys())}")
                #print(f"DEBUG: Issue result values: {dict(issue_result)}")
                #print(f"DEBUG: Writer value: '{issue_result.get('Writer')}'")
                app_logger.debug(f"DEBUG: Summary value: '{issue_result.get('Summary')}'")
                #print(f"DEBUG: Characters value: '{issue_result.get('Characters')}'")

            matches_found = len(series_results)

            if issue_result:
                app_logger.debug(f"DEBUG: Issue found! Title: {issue_result.get('title', 'N/A')}")

                # Check if ComicInfo.xml already exists and has Notes data
                try:
                    from core.comicinfo import read_comicinfo_from_zip, has_trusted_notes
                    existing_comicinfo = read_comicinfo_from_zip(file_path)
                    existing_notes = existing_comicinfo.get('Notes', '').strip()

                    # Skip if already tagged by a real provider -- Notes from the
                    # scrapers in UNTRUSTED_NOTES_MARKERS don't count.
                    if has_trusted_notes(existing_notes):
                        app_logger.info(f"Skipping ComicInfo.xml generation - file already has Notes data: {existing_notes[:50]}...")

                        # For directory searches, return series_id so processing can continue with other files
                        if is_directory_search:
                            response_data = {
                                "success": True,
                                "skipped": True,
                                "message": "ComicInfo.xml already exists with Notes data",
                                "existing_notes": existing_notes,
                                "series_id": best_series['id'],
                                "is_directory_search": True,
                                "directory_path": directory_path,
                                "directory_name": directory_name,
                                "total_files": total_files
                            }
                            return jsonify(response_data), 200
                        else:
                            return jsonify({
                                "success": True,
                                "skipped": True,
                                "message": "ComicInfo.xml already exists with Notes data",
                                "existing_notes": existing_notes
                            }), 200
                except Exception as check_error:
                    app_logger.debug(f"DEBUG: Error checking existing ComicInfo.xml (will proceed with generation): {str(check_error)}")

                # Generate ComicInfo.xml content
                app_logger.debug(f"DEBUG: Generating ComicInfo.xml...")
                try:
                    comicinfo_xml = generate_comicinfo_xml(issue_result)
                    app_logger.debug(f"DEBUG: ComicInfo.xml generated successfully (length: {len(comicinfo_xml)} chars)")
                except Exception as xml_error:
                    app_logger.debug(f"DEBUG: Error generating ComicInfo.xml: {str(xml_error)}")
                    app_logger.debug(f"DEBUG: XML Error Traceback: {traceback.format_exc()}")
                    return jsonify({
                        "success": False,
                        "error": f"Failed to generate metadata: {str(xml_error)}"
                    }), 500

                # Add ComicInfo.xml to the CBZ file
                app_logger.debug(f"DEBUG: Adding ComicInfo.xml to CBZ file: {file_path}")
                try:
                    add_comicinfo_to_cbz(file_path, comicinfo_xml)
                    from core.database import set_has_comicinfo
                    set_has_comicinfo(file_path)
                    app_logger.debug(f"DEBUG: Successfully added ComicInfo.xml!")
                except Exception as cbz_error:
                    app_logger.debug(f"DEBUG: Error adding ComicInfo.xml: {str(cbz_error)}")
                    app_logger.debug(f"DEBUG: CBZ Error Traceback: {traceback.format_exc()}")
                    return jsonify({
                        "success": False,
                        "error": f"Failed to add metadata to CBZ file: {str(cbz_error)}"
                    }), 500

                app_logger.debug(f"DEBUG: Returning success response...")
                response_data = {
                    "success": True,
                    "metadata": {
                        "series": issue_result['Series'],
                        "issue": issue_result['Number'],
                        "title": issue_result['Title'],
                        "publisher": issue_result['Publisher'],
                        "year": issue_result['Year'],
                        "month": issue_result['Month'],
                        "page_count": issue_result['PageCount'],
                        "writer": issue_result.get('Writer'),
                        "artist": issue_result.get('Penciller'),
                        "genre": issue_result.get('Genre'),
                        "characters": issue_result.get('Characters')
                    },
                    "matches_found": matches_found
                }

                # Add series_id for directory searches to enable bulk processing
                if is_directory_search:
                    response_data["series_id"] = best_series['id']
                    response_data["is_directory_search"] = True
                    response_data["directory_path"] = directory_path
                    response_data["directory_name"] = directory_name
                    response_data["total_files"] = total_files

                return jsonify(response_data)
            else:
                app_logger.debug(f"DEBUG: Issue #{issue_number} not found for series '{best_series['name']}'")
                app_logger.debug(f"DEBUG: Returning 404 response...")
                return jsonify({
                    "success": False,
                    "error": f"Issue #{issue_number} not found for series '{best_series['name']}' in GCD database",
                    "series_found": best_series['name'],
                    "matches_found": matches_found
                }), 404

        except sqlite3.Error as db_error:
            app_logger.debug(f"GCD database error: {str(db_error)}")
            app_logger.debug(f"GCD database error traceback: {traceback.format_exc()}")
            return jsonify({
                "success": False,
                "error": f"Database connection error: {str(db_error)}"
            }), 500
        finally:
            if 'connection' in locals() and connection is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
                connection.close()

    except Exception as e:
        error_msg = str(e)
        error_traceback = traceback.format_exc()
        app_logger.error(f"ERROR in search_gcd_metadata: {error_msg}")
        app_logger.debug(f"Full Traceback:\n{error_traceback}")
        return jsonify({
            "success": False,
            "error": f"Server error: {error_msg}"
        }), 500



# =============================================================================
# GCD Metadata With Selection
# =============================================================================

@metadata_bp.route('/search-gcd-metadata-with-selection', methods=['POST'])
def search_gcd_metadata_with_selection():
    """Search GCD database for comic metadata using user-selected series"""
    try:

        data = request.get_json()
        file_path = data.get('file_path')
        file_name = data.get('file_name')
        series_id = data.get('series_id')
        issue_number = data.get('issue_number')

        app_logger.debug(f"DEBUG: search_gcd_metadata_with_selection called - file={file_name}, series_id={series_id}, issue={issue_number}")

        # Note: issue_number can be 0, so check for None explicitly
        if not file_path or not file_name or series_id is None or issue_number is None:
            app_logger.error(f"ERROR: Missing required parameters - file_path={file_path}, file_name={file_name}, series_id={series_id}, issue_number={issue_number}")
            return jsonify({
                "success": False,
                "error": "Missing required parameters"
            }), 400

        denied = metadata_write_refusal(file_path)
        if denied:
            return denied

        # Connect to the GCD SQLite database
        try:
            connection = gcd.get_connection()
            if not connection:
                return jsonify({
                    "success": False,
                    "error": "GCD database not configured or file not found"
                }), 500

            cursor = connection.cursor()

            # Detect available GCD tables so we can compose the credits / genre /
            # characters subqueries against whatever tables this dump contains.
            from models.gcd import get_available_gcd_tables
            gcd_tables = get_available_gcd_tables(conn=connection)

            # Get series information
            series_query = """
                SELECT s.id, s.name, s.year_began, s.year_ended, s.publisher_id,
                       p.name as publisher_name
                FROM gcd_series s
                LEFT JOIN gcd_publisher p ON s.publisher_id = p.id
                WHERE s.id = ?
            """
            cursor.execute(series_query, (series_id,))
            series_result = cursor.fetchone()

            if not series_result:
                return jsonify({
                    "success": False,
                    "error": f"Series with ID {series_id} not found"
                }), 404

            # Compose credit-role subqueries (Writer/Penciller/Inker/Colorist/
            # Letterer/CoverArtist) from whichever halves the dump supports.
            story_credit_ok = {'gcd_story', 'gcd_story_credit', 'gcd_credit_type', 'gcd_creator'}.issubset(gcd_tables)
            issue_credit_ok = {'gcd_issue_credit', 'gcd_credit_type', 'gcd_creator'}.issubset(gcd_tables)

            def _role_subq(story_where_extra: str, type_clause: str, issue_type_clause: str = None) -> str:
                """
                Build the (SELECT GROUP_CONCAT ... FROM (STORY_HALF UNION ISSUE_HALF) ...)
                expression for one ComicInfo role. Returns the literal "NULL" when
                neither credit table is available.

                story_where_extra : extra WHERE fragment for the story half (e.g. sequence filter)
                type_clause       : credit-type LIKE clause for the story half
                issue_type_clause : credit-type LIKE clause for the issue half (defaults to type_clause)
                """
                if issue_type_clause is None:
                    issue_type_clause = type_clause
                halves = []
                if story_credit_ok:
                    halves.append(f"""
                      SELECT TRIM(COALESCE(NULLIF(sc.credited_as,''), NULLIF(sc.credit_name,''), c.gcd_official_name)) AS name
                      FROM gcd_story s
                      JOIN gcd_story_credit sc ON sc.story_id = s.id
                      JOIN gcd_credit_type ct   ON ct.id = sc.credit_type_id
                      LEFT JOIN gcd_creator c   ON c.id = sc.creator_id
                      WHERE s.issue_id = i.id
                        AND {story_where_extra}
                        AND {type_clause}
                        AND (sc.deleted = 0 OR sc.deleted IS NULL)
                    """)
                if issue_credit_ok:
                    halves.append(f"""
                      SELECT TRIM(COALESCE(NULLIF(ic.credited_as,''), NULLIF(ic.credit_name,''), c.gcd_official_name)) AS name
                      FROM gcd_issue_credit ic
                      JOIN gcd_credit_type ct ON ct.id = ic.credit_type_id
                      LEFT JOIN gcd_creator c ON c.id = ic.creator_id
                      WHERE ic.issue_id = i.id
                        AND {issue_type_clause}
                        AND (ic.deleted = 0 OR ic.deleted IS NULL)
                    """)
                if not halves:
                    return "NULL"
                inner = "\nUNION\n".join(halves)
                # SQLite cannot combine GROUP_CONCAT(DISTINCT ...) with a custom
                # separator or ORDER BY, so dedupe/sort in a subquery first.
                return f"""(
                    SELECT group_concat(name, ', ')
                    FROM (
                        SELECT DISTINCT name
                        FROM ({inner}) x
                        WHERE NULLIF(name,'') IS NOT NULL
                        ORDER BY name
                    )
                )"""

            non_zero_seq = "(s.sequence_number IS NULL OR s.sequence_number <> 0)"

            writer_expr      = _role_subq(non_zero_seq, "(ct.name LIKE 'script%' OR ct.name LIKE 'writer%' OR ct.name LIKE 'plot%')")
            penciller_expr   = _role_subq(non_zero_seq, "(ct.name LIKE 'pencil%' OR ct.name LIKE 'penc%' OR ct.name LIKE 'illustrat%')")
            inker_expr       = _role_subq(non_zero_seq, "(ct.name LIKE 'ink%')")
            colorist_expr    = _role_subq(non_zero_seq, "(ct.name LIKE 'color%' OR ct.name LIKE 'colour%')")
            letterer_expr    = _role_subq(non_zero_seq, "(ct.name LIKE 'letter%')")
            cover_expr       = _role_subq(
                "(s.sequence_number = 0 OR ct.name LIKE 'cover%')",
                "(ct.name LIKE 'pencil%' OR ct.name LIKE 'penc%' OR ct.name LIKE 'ink%' OR ct.name LIKE 'art%' OR ct.name LIKE 'cover%' OR ct.name LIKE 'illustrat%')",
                issue_type_clause="(ct.name LIKE 'cover%')",
            )

            # Genre uses only gcd_story.genre text column.
            if 'gcd_story' in gcd_tables:
                genre_expr = """(
                    SELECT REPLACE(group_concat(g, ', '), ';', ',')
                    FROM (
                        SELECT DISTINCT NULLIF(TRIM(s.genre), '') AS g
                        FROM gcd_story s
                        WHERE s.issue_id = i.id AND NULLIF(TRIM(s.genre), '') IS NOT NULL
                    )
                )"""
            else:
                genre_expr = "NULL"

            # Characters: prefer normalized story_character/character join; fall
            # back to the text column on gcd_story; emit NULL if neither path works.
            story_char_ok = {'gcd_story', 'gcd_story_character', 'gcd_character'}.issubset(gcd_tables)
            story_text_ok = 'gcd_story' in gcd_tables
            if story_char_ok and story_text_ok:
                characters_expr = """COALESCE(
                    (
                      SELECT NULLIF(group_concat(nm, ', '), '')
                      FROM (
                        SELECT DISTINCT c.name AS nm
                        FROM gcd_story s
                        LEFT JOIN gcd_story_character sc ON sc.story_id = s.id
                        LEFT JOIN gcd_character c ON c.id = sc.character_id
                        WHERE s.issue_id = i.id AND c.name IS NOT NULL
                      )
                    ),
                    (
                      SELECT REPLACE(group_concat(g, ', '), ';', ',')
                      FROM (
                        SELECT DISTINCT NULLIF(TRIM(s.characters), '') AS g
                        FROM gcd_story s
                        WHERE s.issue_id = i.id AND NULLIF(TRIM(s.characters), '') IS NOT NULL
                      )
                    )
                )"""
            elif story_text_ok:
                characters_expr = """(
                    SELECT REPLACE(group_concat(g, ', '), ';', ',')
                    FROM (
                        SELECT DISTINCT NULLIF(TRIM(s.characters), '') AS g
                        FROM gcd_story s
                        WHERE s.issue_id = i.id AND NULLIF(TRIM(s.characters), '') IS NOT NULL
                    )
                )"""
            else:
                characters_expr = "NULL"

            # Title fallback and Summary subqueries depend on gcd_story.
            if 'gcd_story' in gcd_tables:
                title_fallback_expr = """COALESCE(
                    NULLIF(TRIM(i.title), ''),
                    (
                      SELECT NULLIF(TRIM(s.title), '')
                      FROM gcd_story s
                      WHERE s.issue_id = i.id AND (s.sequence_number IS NULL OR s.sequence_number <> 0)
                      ORDER BY s.sequence_number
                      LIMIT 1
                    )
                )"""
                summary_expr = """(
                    SELECT COALESCE(
                      NULLIF(TRIM(s.synopsis), ''),
                      NULLIF(TRIM(s.notes), ''),
                      NULLIF(TRIM(s.title), '')
                    )
                    FROM gcd_story s
                    WHERE s.issue_id = i.id
                      AND COALESCE(
                        NULLIF(TRIM(s.synopsis), ''),
                        NULLIF(TRIM(s.notes), ''),
                        NULLIF(TRIM(s.title), '')
                      ) IS NOT NULL
                    ORDER BY
                      CASE WHEN s.sequence_number = 0 THEN 1 ELSE 0 END,
                      CASE WHEN NULLIF(TRIM(s.synopsis), '') IS NOT NULL THEN 0 ELSE 1 END,
                      CASE WHEN NULLIF(TRIM(s.notes), '') IS NOT NULL THEN 0 ELSE 1 END,
                      s.sequence_number
                    LIMIT 1
                )"""
            else:
                title_fallback_expr = "NULLIF(TRIM(i.title), '')"
                summary_expr = "NULL"

            # Search for the specific issue using comprehensive query
            issue_query = f"""
                SELECT
                  i.id,
                  {title_fallback_expr}                                AS Title,
                  sr.name                                             AS Series,
                  i.number                                            AS Number,
                  (
                    SELECT COUNT(*)
                    FROM gcd_issue i2
                    WHERE i2.series_id = i.series_id AND i2.deleted = 0
                  )                                                   AS "Count",
                  i.volume                                            AS Volume,
                  {summary_expr}                                       AS Summary,
                  CASE
                    WHEN COALESCE(i.key_date, i.on_sale_date) IS NOT NULL
                         AND LENGTH(COALESCE(i.key_date, i.on_sale_date)) >= 4
                      THEN CAST(substr(COALESCE(i.key_date, i.on_sale_date), 1, 4) AS INTEGER)
                  END AS "Year",
                  CASE
                    WHEN COALESCE(i.key_date, i.on_sale_date) IS NOT NULL
                         AND LENGTH(COALESCE(i.key_date, i.on_sale_date)) >= 7
                      THEN CAST(substr(COALESCE(i.key_date, i.on_sale_date), 6, 2) AS INTEGER)
                  END AS "Month",
                  {writer_expr}                                        AS Writer,
                  {penciller_expr}                                     AS Penciller,
                  {inker_expr}                                         AS Inker,
                  {colorist_expr}                                      AS Colorist,
                  {letterer_expr}                                      AS Letterer,
                  {cover_expr}                                         AS CoverArtist,
                  COALESCE(ip.name, p.name)                           AS Publisher,
                  {genre_expr}                                         AS Genre,
                  {characters_expr}                                    AS Characters,
                  i.rating                                            AS AgeRating,
                  l.code                                              AS LanguageISO,
                  i.page_count                                        AS PageCount
                FROM gcd_issue i
                JOIN gcd_series sr                 ON sr.id = i.series_id
                JOIN stddata_language l            ON sr.language_id = l.id
                LEFT JOIN gcd_publisher p          ON p.id = sr.publisher_id
                LEFT JOIN gcd_indicia_publisher ip ON ip.id = i.indicia_publisher_id
                WHERE i.series_id = ? AND (i.number = ? OR i.number = '[' || ? || ']' OR i.number LIKE ? || ' (%')
                LIMIT 1
            """

            app_logger.debug(f"DEBUG: Executing issue query for series {series_id}, issue {issue_number}")
            cursor.execute(issue_query, (series_id, str(issue_number), str(issue_number), str(issue_number)))
            issue_result = cursor.fetchone()

            app_logger.debug(f"DEBUG: Issue search result for series {series_id}, issue {issue_number}: {'Found' if issue_result else 'Not found'}")
            if issue_result:
                app_logger.debug(f"DEBUG: Issue result keys: {list(issue_result.keys())}")
                app_logger.debug(f"DEBUG: Issue title: {issue_result.get('Title', 'N/A')}")
                # Provenance -- see the sibling GCD builder above for why the
                # serializer no longer invents this.
                issue_result['Notes'] = (
                    f"Metadata from Grand Comic Database (GCD). Issue ID: {issue_result['id']} — retrieved {datetime.now():%Y-%m-%d}."
                )

            if issue_result:
                # Check if ComicInfo.xml already exists and has Notes data
                try:
                    from core.comicinfo import read_comicinfo_from_zip, has_trusted_notes
                    existing_comicinfo = read_comicinfo_from_zip(file_path)
                    existing_notes = existing_comicinfo.get('Notes', '').strip()

                    # Skip if already tagged by a real provider -- Notes from the
                    # scrapers in UNTRUSTED_NOTES_MARKERS don't count.
                    if has_trusted_notes(existing_notes):
                        app_logger.info(f"Skipping ComicInfo.xml generation - file already has Notes data: {existing_notes[:50]}...")
                        return jsonify({
                            "success": True,
                            "skipped": True,
                            "message": "ComicInfo.xml already exists with Notes data",
                            "existing_notes": existing_notes,
                            "metadata": {
                                "issue": issue_result['Number']
                            }
                        }), 200
                except Exception as check_error:
                    app_logger.debug(f"DEBUG: Error checking existing ComicInfo.xml (will proceed with generation): {str(check_error)}")

                # Generate ComicInfo.xml content
                comicinfo_xml = generate_comicinfo_xml(issue_result)

                # Add ComicInfo.xml to the CBZ file
                add_comicinfo_to_cbz(file_path, comicinfo_xml)
                from core.database import set_has_comicinfo
                set_has_comicinfo(file_path)

                return jsonify({
                    "success": True,
                    "metadata": {
                        "series": issue_result['Series'],
                        "issue": issue_result['Number'],
                        "title": issue_result['Title'],
                        "publisher": issue_result['Publisher'],
                        "year": issue_result['Year'],
                        "writer": issue_result['Writer'],
                        "penciller": issue_result['Penciller'],
                        "inker": issue_result['Inker'],
                        "colorist": issue_result['Colorist'],
                        "letterer": issue_result['Letterer'],
                        "cover_artist": issue_result['CoverArtist'],
                        "genre": issue_result['Genre'],
                        "characters": issue_result['Characters'],
                        "summary": issue_result['Summary'],
                        "age_rating": issue_result['AgeRating']
                    }
                })
            else:
                return jsonify({
                    "success": False,
                    "error": f"Issue #{issue_number} not found for series '{series_result['name']}'"
                }), 404

        except sqlite3.Error as db_error:
            app_logger.error(f"GCD database error in search_gcd_metadata_with_selection: {str(db_error)}")
            app_logger.debug(f"GCD database error traceback:\n{traceback.format_exc()}")
            return jsonify({
                "success": False,
                "error": f"Database connection error: {str(db_error)}"
            }), 500
        finally:
            if 'connection' in locals() and connection is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
                connection.close()

    except Exception as e:
        app_logger.error(f"ERROR in search_gcd_metadata_with_selection: {str(e)}")
        app_logger.debug(f"Full Traceback:\n{traceback.format_exc()}")
        return jsonify({
            "success": False,
            "error": f"Server error: {str(e)}"
        }), 500


# =============================================================================
# Unified Metadata Search (Provider Priority Cascade)
# =============================================================================

def _issue_sort_key(issue):
    """Sort issues numerically where possible ("2" before "10"), else by string."""
    raw = str(issue.get('issue_number') or '')
    match = re.match(r'\s*(\d+(?:\.\d+)?)', raw)
    if match:
        try:
            return (0, float(match.group(1)), raw.lower())
        except ValueError:
            pass
    return (1, 0.0, raw.lower())


def _issue_options_for(provider, series_id):
    """Every issue in a volume/series, normalized for the issue-picker modal.

    Returns [{id, issue_number, title, cover_date, cover_url}, ...] sorted by
    issue number, or [] when the provider can't supply a list. Never raises —
    the picker is a fallback, so a provider outage must not turn a clean "not
    found" into a 500.
    """
    if not provider or series_id in (None, ''):
        return []

    try:
        options = []

        if provider in ('comicvine', 'comicvine_sqlite'):
            # comicvine_source paginates (comicvine.get_all_issues_for_volume)
            # and prefers the local DB over the API, unlike
            # ComicVineProvider.get_issues which caps at a single 100-issue page.
            from models import comicvine_source
            for issue in comicvine_source.get_all_issues_for_volume(int(series_id)) or []:
                options.append({
                    "id": issue.get('cv_id') or issue.get('id'),
                    "issue_number": str(issue.get('number') or ''),
                    "title": issue.get('name'),
                    "cover_date": issue.get('cover_date') or issue.get('store_date'),
                    "cover_url": issue.get('image'),
                })
        else:
            from core.bulk_metadata import _instantiate_provider
            prov = _instantiate_provider(provider)
            if prov is None:
                return []
            for issue in prov.get_issues(str(series_id)) or []:
                record = issue.to_dict()
                options.append({
                    "id": record.get('id'),
                    "issue_number": str(record.get('issue_number') or ''),
                    "title": record.get('title'),
                    "cover_date": record.get('cover_date') or record.get('store_date'),
                    "cover_url": record.get('cover_url'),
                })

        options = [o for o in options if o['issue_number']]
        options.sort(key=_issue_sort_key)
        app_logger.info(
            f"[search-metadata] {provider} returned {len(options)} issues for series {series_id}"
        )
        return options
    except Exception as e:
        app_logger.warning(
            f"[search-metadata] Could not list issues for {provider} series {series_id}: {e}"
        )
        return []


def _issue_selection_response(provider, selected_match, issues, series_name,
                              parsed_filename, provider_order=None):
    """Payload asking the user to pick the right issue from a known volume."""
    payload = {
        "success": False,
        "requires_issue_selection": True,
        "provider": provider,
        "selected_match": selected_match,
        "series_name": series_name,
        "possible_issues": issues,
        "parsed_filename": parsed_filename,
        "error": (
            f"Issue #{parsed_filename.get('issue_number')} not found in the selected volume"
        ),
    }
    if provider_order is not None:
        payload["provider_order"] = provider_order
    return payload


def _record_near_miss(near_misses, provider, series_name, selected_match):
    """Remember a volume we identified but couldn't find the issue in.

    Used to offer the issue picker once the whole cascade comes up empty.
    """
    if near_misses is None:
        return
    near_misses.append({
        "provider": provider,
        "series_name": series_name,
        "selected_match": selected_match,
    })


# How many name-matching volumes each ComicVine source may try before giving
# up. The API costs two requests per volume and runs under
# CV_ATTEMPT_TIMEOUT; the local dump costs nothing.
CV_API_VOLUME_ATTEMPTS = 2
CV_SQLITE_VOLUME_ATTEMPTS = 5


def _issue_fits_file_year(provider, issue_date, year, volume_start_year):
    """``issue_year_fits`` for one provider result, logging a miss.

    A miss is not a rejection: the caller keeps the match in reserve while it
    looks for one that fits.
    """
    if issue_year_fits(year, issue_date, volume_start_year):
        return True
    app_logger.info(
        f"[search-metadata] {provider}: issue dated {issue_date} does not fit "
        f"file year {year} (volume start {volume_start_year}) -- looking for a closer match"
    )
    return False


def _pick_comicvine_volume_issue(provider, volumes, normalized_series, issue_number,
                                 year, collected, fetch_issue, max_attempts,
                                 near_misses):
    """Choose a volume and its issue from a ComicVine volume search.

    Shared by the API and local-dump cascade steps so they cannot drift.
    Returns ``(volume, issue_data, None)`` on a match, ``(None, None,
    selection_data)`` when the user has to choose, or ``(None, None, None)``.

    Candidates come from ``comicvine.rank_volume_candidates`` and are tried
    in turn. A volume without the issue is a near miss. A volume whose issue
    was published too far from the file's year is held in reserve while the
    next one is asked -- that is what separates two volumes with the same
    name, the 2005 "Giant Monster" mini-series and the 2007 trade that
    collects it. If no volume fits, the first one that had the issue is
    returned, exactly as before: a filename can carry a re-release year
    (#549's 2025 file for a 2019 issue), and the cascade decides from there.
    """
    ranked = comicvine.rank_volume_candidates(
        normalized_series, volumes, year, collected=collected
    )
    if not ranked:
        if len(volumes) > 1:
            return None, None, {
                "requires_selection": True,
                "provider": provider,
                "possible_matches": volumes,
            }
        # One result is taken as-is, as it always has been.
        ranked = volumes[:1]

    reserve = None
    for volume in ranked[:max_attempts]:
        issue_data = fetch_issue(volume['id'])
        if not issue_data:
            _record_near_miss(
                near_misses, provider, volume.get('name'),
                {"provider": provider, "volume_id": volume['id'],
                 "publisher_name": volume.get('publisher_name')}
            )
            continue
        issue_date = issue_data.get('cover_date') or issue_data.get('year')
        if _issue_fits_file_year(provider, issue_date, year, volume.get('start_year')):
            return volume, issue_data, None
        if reserve is None:
            reserve = (volume, issue_data)
    if reserve:
        return reserve[0], reserve[1], None
    return None, None, None


def _metron_issue_by_cover(metron_api, file_path, series_name, issue_number, year):
    """Full Metron issue data for a file identified by its cover, or None.

    Shared by the single-file and batch paths. The id comes from
    ``metron.match_issue_by_cover``; the body is fetched live, like every
    issue that is about to be written into a file.
    """
    hit = metron.match_issue_by_cover(
        metron_api, file_path, series_name, issue_number, year
    )
    if not hit:
        return None
    issue = metron.fetch_issue_detail(metron_api, hit["id"], context="(cover match)")
    return metron._to_dict(issue) if issue is not None else None


def _metron_image_url(issue_data):
    image = issue_data.get('image') if isinstance(issue_data, dict) else None
    if not image:
        return None
    return str(image) if not isinstance(image, str) else image


def _try_metron_single(cvinfo_path, series_name, issue_number, year, near_misses=None,
                       file_path=None):
    """Try Metron provider for a single file.
    Returns (metadata_dict, image_url, None) on success,
    or (None, None, selection_data) when user selection is needed,
    or (None, None, None) when nothing found.
    """
    try:
        metron_api = metron.get_flask_api()
        if not metron_api:
            return None, None, None

        series_id = None
        matched_name = series_name

        # Try cvinfo first for a direct series ID
        if cvinfo_path:
            series_id = metron.parse_cvinfo_for_metron_id(cvinfo_path)

        # No series id: ask Metron which issue has this cover before guessing
        # the series from the filename. A miss falls through to the name search.
        if not series_id and file_path:
            issue_data = _metron_issue_by_cover(
                metron_api, file_path, series_name, issue_number, year
            )
            if issue_data:
                return metron.map_to_comicinfo(issue_data), _metron_image_url(issue_data), None

        # Fall back to searching by series name. When more than one candidate
        # matches and none is a confident (exact) title match, pause for the
        # user to pick rather than silently auto-tagging the wrong series.
        if not series_id and series_name:
            candidates = metron.search_series_list(metron_api, series_name, year)
            if not candidates:
                return None, None, None

            # The words IN ORDER. This compared word sets, so "Superman/Batman"
            # was a confident match for "Batman/Superman" and was tagged
            # without asking -- two different series.
            search_words = ascii_words(series_name)
            confident = next(
                (c for c in candidates
                 if ascii_words(c.get('name')) == search_words),
                None
            )
            if confident:
                series_id = confident.get("id")
                matched_name = confident.get("name") or series_name
            elif len(candidates) > 1:
                return None, None, {
                    "requires_selection": True,
                    "provider": "metron",
                    "possible_matches": candidates,
                }
            else:
                series_id = candidates[0].get("id")
                matched_name = candidates[0].get("name") or series_name

        if not series_id:
            return None, None, None

        issue_data = metron.get_issue_metadata(metron_api, series_id, issue_number)
        if not issue_data:
            # Series is right, issue isn't there — remember it so the cascade
            # can offer an issue picker if nothing else matches.
            _record_near_miss(near_misses, 'metron', matched_name,
                              {"provider": "metron", "series_id": series_id})
            return None, None, None

        metadata = metron.map_to_comicinfo(issue_data)
        return metadata, _metron_image_url(issue_data), None
    except Exception as e:
        app_logger.warning(f"[search-metadata] Metron lookup failed: {e}")
        return None, None, None


def _try_comicvine_single(cvinfo_path, series_name, issue_number, year, near_misses=None,
                          collected=False):
    """Try ComicVine provider for a single file, bounded by a wall-clock guard.

    Runs the actual lookup in a worker thread and gives up after
    CV_ATTEMPT_TIMEOUT seconds so a hung ComicVine request (rate-limiter or
    SQLite-lock blocking that the httpx timeout doesn't cover) can't stall the
    request. On timeout or any error it returns (None, None, None, None), which
    the search-metadata cascade treats as "no result → try next provider"
    (e.g. gcd_api).
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    # current_app is request-bound; capture the real app so the worker thread
    # (which has no request/app context of its own) can push one.
    app = current_app._get_current_object()

    # The worker gets its own list: on timeout we abandon the thread, and a
    # late append from it must not leak into the caller's near misses.
    worker_near_misses = []

    def _run():
        with app.app_context():
            return _try_comicvine_single_impl(
                cvinfo_path, series_name, issue_number, year,
                near_misses=worker_near_misses, collected=collected
            )

    # Don't use ThreadPoolExecutor as a context manager: its __exit__ calls
    # shutdown(wait=True), which would block on a hung worker and defeat the
    # timeout. shutdown(wait=False) lets the request return immediately; the
    # orphaned worker unwinds on its own once the Simyan per-request timeout
    # (CV_REQUEST_TIMEOUT) fires.
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        result = ex.submit(_run).result(timeout=CV_ATTEMPT_TIMEOUT)
        if near_misses is not None:
            near_misses.extend(worker_near_misses)
        return result
    except FutureTimeout:
        app_logger.warning(
            f"[search-metadata] ComicVine timed out after {CV_ATTEMPT_TIMEOUT}s "
            "— failing over to next provider"
        )
        return None, None, None, None
    except Exception as e:
        app_logger.warning(f"[search-metadata] ComicVine lookup failed: {e}")
        return None, None, None, None
    finally:
        ex.shutdown(wait=False)


def _try_comicvine_single_impl(cvinfo_path, series_name, issue_number, year, near_misses=None,
                               collected=False):
    """Try ComicVine provider for a single file.
    Returns (metadata_dict, image_url, volume_data, None) on success,
    or (None, None, None, selection_data) when user selection is needed,
    or (None, None, None, None) when nothing found.
    """
    try:
        api_key = current_app.config.get("COMICVINE_API_KEY", "").strip()
        if not api_key or not comicvine.is_simyan_available():
            return None, None, None, None

        # If cvinfo exists with volume_id, use it directly
        if cvinfo_path:
            cv_volume_id = comicvine.parse_cvinfo_volume_id(cvinfo_path)
            if cv_volume_id:
                issue_data = comicvine.get_issue_by_number(api_key, cv_volume_id, issue_number, year)
                if issue_data:
                    volume_data = {
                        'id': cv_volume_id,
                        'name': issue_data.get('volume_name', ''),
                        # _issue_to_dict emits 'publisher', never 'publisher_name'
                        'start_year': issue_data.get('year'),
                        'publisher_name': issue_data.get('publisher', '')
                    }
                    # Read start_year from cvinfo for Volume field
                    cvinfo_fields = comicvine.read_cvinfo_fields(cvinfo_path)
                    start_year = cvinfo_fields.get('start_year')
                    metadata = comicvine.map_to_comicinfo(issue_data, volume_data, start_year=start_year)
                    img_url = issue_data.get('image_url')
                    if img_url and not isinstance(img_url, str):
                        img_url = str(img_url)
                    return metadata, img_url, volume_data, None
                # cvinfo pins the volume but the issue isn't in it: a strong
                # near miss. The search-by-name fallback below still runs.
                _record_near_miss(
                    near_misses, 'comicvine', series_name,
                    {"provider": "comicvine", "volume_id": cv_volume_id}
                )

        # No cvinfo or no volume_id - search by series name
        if not series_name:
            return None, None, None, None

        # Normalize series name for searching
        normalized_series = comicvine_search_term(series_name)

        volumes = comicvine.search_volumes(api_key, normalized_series, year)
        if not volumes:
            return None, None, None, None

        selected_volume, issue_data, selection_data = _pick_comicvine_volume_issue(
            'comicvine', volumes, normalized_series, issue_number, year, collected,
            lambda volume_id: comicvine.get_issue_by_number(
                api_key, volume_id, issue_number, year),
            CV_API_VOLUME_ATTEMPTS, near_misses,
        )
        if selection_data:
            return None, None, None, selection_data
        if not issue_data:
            return None, None, None, None

        metadata = comicvine.map_to_comicinfo(issue_data, selected_volume)
        img_url = issue_data.get('image_url')
        if img_url and not isinstance(img_url, str):
            img_url = str(img_url)
        return metadata, img_url, selected_volume, None

    except Exception as e:
        app_logger.warning(f"[search-metadata] ComicVine lookup failed: {e}")
        return None, None, None, None


def _try_comicvine_sqlite_single(cvinfo_path, series_name, issue_number, year, near_misses=None,
                                 collected=False):
    """Try the local ComicVine SQLite provider for a single file.
    Returns (metadata_dict, image_url, volume_data, None) on success,
    or (None, None, None, selection_data) when user selection is needed,
    or (None, None, None, None) when nothing found (cascade tries next provider,
    e.g. the ComicVine API).

    No thread/timeout wrapper is needed here — this reads a local SQLite file.
    """
    try:
        if not comicvine_sqlite.check_database_status().get('cv_sqlite_available', False):
            return None, None, None, None

        # If a cvinfo sidecar pins a ComicVine volume id, use it directly.
        if cvinfo_path:
            cv_volume_id = comicvine.parse_cvinfo_volume_id(cvinfo_path)
            if cv_volume_id:
                issue_data = comicvine_sqlite.get_issue_by_number(cv_volume_id, issue_number, year)
                if issue_data:
                    volume_data = {
                        'id': cv_volume_id,
                        'name': issue_data.get('volume_name', ''),
                        'start_year': issue_data.get('volume_start_year') or issue_data.get('year'),
                        'publisher_name': issue_data.get('publisher', '')
                    }
                    cvinfo_fields = comicvine.read_cvinfo_fields(cvinfo_path)
                    start_year = cvinfo_fields.get('start_year')
                    metadata = comicvine.map_to_comicinfo(
                        issue_data, volume_data, start_year=start_year,
                        source_label=comicvine_sqlite.SOURCE_LABEL)
                    return metadata, issue_data.get('image_url'), volume_data, None
                # Volume pinned by cvinfo, issue absent — remember it in case
                # the whole cascade comes up empty.
                _record_near_miss(
                    near_misses, 'comicvine_sqlite', series_name,
                    {"provider": "comicvine_sqlite", "volume_id": cv_volume_id}
                )

        # No cvinfo or no volume_id - search by series name
        if not series_name:
            return None, None, None, None

        normalized_series = comicvine_search_term(series_name)

        volumes = comicvine_sqlite.search_volumes(normalized_series, year)
        if not volumes:
            return None, None, None, None

        selected_volume, issue_data, selection_data = _pick_comicvine_volume_issue(
            'comicvine_sqlite', volumes, normalized_series, issue_number, year, collected,
            lambda volume_id: comicvine_sqlite.get_issue_by_number(
                volume_id, issue_number, year),
            CV_SQLITE_VOLUME_ATTEMPTS, near_misses,
        )
        if selection_data:
            return None, None, None, selection_data
        if not issue_data:
            return None, None, None, None

        metadata = comicvine.map_to_comicinfo(
            issue_data, selected_volume, source_label=comicvine_sqlite.SOURCE_LABEL)
        return metadata, issue_data.get('image_url'), selected_volume, None

    except Exception as e:
        app_logger.warning(f"[search-metadata] ComicVine SQLite lookup failed: {e}")
        return None, None, None, None


def _try_gcd_single(series_name, issue_number, year):
    """Try GCD provider for a single file.
    Returns (metadata_dict, None, None) on success,
    or (None, None, selection_data) when user selection is needed,
    or (None, None, None) when nothing found.
    """
    try:
        if not gcd.check_database_status().get('gcd_available', False):
            return None, None, None

        if not series_name:
            return None, None, None

        gcd_series = gcd.search_series(series_name, year)
        if not gcd_series:
            return None, None, None

        metadata = gcd.get_issue_metadata(gcd_series['id'], issue_number)
        if metadata:
            return metadata, None, None

        return None, None, None
    except Exception as e:
        app_logger.warning(f"[search-metadata] GCD lookup failed: {e}")
        return None, None, None


def _try_inducks_single(series_name, issue_number, year, file_name, near_misses=None):
    """Try INDUCKS provider for a single file (Disney anthology material).

    Mirrors the batch path's ``try_inducks`` (the only place this used to run
    -- see the near-miss dead-end this closes): a Disney title can name
    several runs at once, so candidates are narrowed by the issue number and,
    where the filename claims one, the filename year, before fetching. When
    exactly one series candidate exists but the issue can't be narrowed or
    fetched from it, that's recorded into ``near_misses`` instead of just
    failing, so the generic issue-picker fallback at the end of the cascade
    can still resolve it.

    Returns (metadata_dict, None, None) on success, or (None, None, None)
    when nothing found or the series itself is ambiguous.
    """
    try:
        if not inducks.check_database_status().get('inducks_available', False):
            return None, None, None
        if not series_name:
            return None, None, None

        candidates = inducks.search_series(series_name, year)
        if not candidates:
            return None, None, None

        narrowed = inducks.narrow_to_issue(
            candidates, issue_number,
            issue_year_from_filename(file_name, issue_number),
        )
        if len(narrowed) != 1:
            if len(candidates) == 1:
                _record_near_miss(
                    near_misses, 'inducks', candidates[0].get('name') or series_name,
                    {'provider': 'inducks', 'series_id': candidates[0]['id']},
                )
            return None, None, None

        publication = narrowed[0]
        metadata = inducks.get_issue_metadata(publication['id'], issue_number)
        if metadata:
            return metadata, None, None

        _record_near_miss(
            near_misses, 'inducks', publication.get('name') or series_name,
            {'provider': 'inducks', 'series_id': publication['id']},
        )
        return None, None, None
    except Exception as e:
        app_logger.warning(f"[search-metadata] INDUCKS lookup failed: {e}")
        return None, None, None


def _resolve_gcd_api_start_year(file_path, series_name):
    """Try to find the series start year from folder name or sibling ComicInfo.xml.

    The GCD API year filter matches the year the series *started*, which is
    different from the issue publication year that typically appears in filenames.

    Resolution order:
    1. Parent folder name patterns: "v2025", "Batman (2025)", "(2025)"
    2. Volume field in a sibling CBZ's ComicInfo.xml (Volume = series start year)
    """
    import glob

    folder_path = os.path.dirname(file_path) if file_path else None
    if not folder_path:
        return None

    # 1. Check parent folder name for year patterns
    folder_name = os.path.basename(folder_path)
    # Match "v2025", "Batman (2025)", etc.
    folder_year_match = re.search(r'\bv(\d{4})\b', folder_name, re.IGNORECASE)
    if not folder_year_match:
        folder_year_match = re.search(r'\((\d{4})\)', folder_name)
    if folder_year_match:
        candidate = int(folder_year_match.group(1))
        if 1900 <= candidate <= 2100:
            app_logger.info(f"[gcd-api] Resolved start year {candidate} from folder '{folder_name}'")
            return candidate

    # 2. Check sibling CBZ files for Volume field in ComicInfo.xml
    #    Skip this in WATCH/TARGET directories — those are temp locations
    #    where siblings are unrelated files from different series.
    try:
        from flask import current_app
        watch_dir = os.path.realpath(current_app.config.get("WATCH", ""))
        target_dir = os.path.realpath(current_app.config.get("TARGET", ""))
        real_folder = os.path.realpath(folder_path)
        if real_folder == watch_dir or real_folder == target_dir or \
           real_folder.startswith(watch_dir + os.sep) or real_folder.startswith(target_dir + os.sep):
            app_logger.debug(f"[gcd-api] Skipping sibling check in temp directory: {folder_path}")
            return None
    except RuntimeError:
        pass  # Outside app context

    try:
        from core.comicinfo import read_comicinfo_from_zip
        sibling_cbzs = glob.glob(os.path.join(folder_path, '*.cbz'))
        for sibling in sibling_cbzs[:5]:  # Check up to 5 siblings
            if os.path.realpath(sibling) == os.path.realpath(file_path):
                continue
            try:
                info = read_comicinfo_from_zip(sibling)
                volume = info.get('Volume')
                if volume:
                    vol_int = int(volume)
                    if 1900 <= vol_int <= 2100:
                        app_logger.info(f"[gcd-api] Resolved start year {vol_int} from sibling '{os.path.basename(sibling)}' Volume field")
                        return vol_int
            except Exception:
                continue
    except Exception as e:
        app_logger.debug(f"[gcd-api] Error checking siblings for start year: {e}")

    return None


def _try_gcd_api_single(series_name, issue_number, year, file_path=None, user_start_year=None):
    """Try GCD REST API provider for a single file.
    Returns (metadata_dict, img_url, None) on success,
    or (None, None, selection_data) when user selection is needed,
    or (None, None, None) when nothing found.

    The GCD API year filter matches the series start year, not the issue
    publication year. This function resolves the start year from folder names
    and sibling ComicInfo.xml before falling back to searching without year.

    Args:
        user_start_year: Optional user-provided series start year (from prompt).
    """
    try:
        from models.providers.gcd_api_provider import GCDApiProvider
        provider = GCDApiProvider()
        client = provider._get_client()
        if not client:
            return None, None, None

        if not series_name:
            return None, None, None

        # Use user-provided start year first, then try to resolve from context
        start_year = user_start_year
        if not start_year:
            start_year = _resolve_gcd_api_start_year(file_path, series_name)
        if start_year:
            app_logger.info(f"[gcd-api] Using start year: {start_year}")

        # Search strategy:
        # 1. Try with resolved start year (if found)
        # 2. Try without year filter
        # 3. If no results at all, give up
        # Use the client directly to get raw API data (country, language fields)
        from models.providers.gcd_api_provider import _extract_id_from_url
        raw_results = None
        if start_year:
            raw_results = client.search_series(series_name, start_year)

        if not raw_results:
            # Search without year filter
            raw_results = client.search_series(series_name)

        if not raw_results:
            # No results at all — prompt user for start year
            return None, None, {
                "requires_selection": True,
                "requires_start_year": True,
                "provider": "gcd_api",
                "possible_matches": [],
                "message": f"No series found for '{series_name}'. Try providing the series start year.",
            }

        # Check for confident match: only auto-accept when there is exactly
        # ONE exact title match with start_year known (from folder/user).
        # Without a year, multiple series may share the same name across
        # different years (e.g. "Sherlock Holmes" 1955 vs 1976).
        exact_matches = [r for r in raw_results if _same_title(r.get('name'), series_name)]

        if len(exact_matches) == 1 and start_year:
            match_id = _extract_id_from_url(exact_matches[0].get('api_url'))
            if match_id:
                metadata = provider.get_issue_metadata(match_id, issue_number)
                if metadata:
                    img_url = metadata.pop('_cover_url', None)
                    return metadata, img_url, None

        if len(raw_results) == 1 and start_year:
            match_id = _extract_id_from_url(raw_results[0].get('api_url'))
            if match_id:
                metadata = provider.get_issue_metadata(match_id, issue_number)
                if metadata:
                    img_url = metadata.pop('_cover_url', None)
                    return metadata, img_url, None

        # Multiple results or no year confidence — prompt user to select
        possible_matches = []
        for r in raw_results:
            possible_matches.append({
                "id": _extract_id_from_url(r.get('api_url')) or '',
                "name": r.get('name', ''),
                "start_year": r.get('year_began'),
                "publisher_name": r.get('publisher_name', ''),
                "image_url": None,
                "description": r.get('notes', ''),
                "count_of_issues": r.get('issue_count'),
                "country": r.get('country', ''),
                "language": r.get('language', ''),
            })
        selection_data = {
            "requires_selection": True,
            "provider": "gcd_api",
            "possible_matches": possible_matches,
        }
        return None, None, selection_data
        if metadata:
            img_url = metadata.pop('_cover_url', None)
            return metadata, img_url, None

        return None, None, None
    except Exception as e:
        app_logger.warning(f"[search-metadata] GCD API lookup failed: {e}")
        return None, None, None


@metadata_bp.route('/api/gcd-api/cover', methods=['GET'])
def gcd_api_cover():
    """Lazily resolve a GCD (comics.org) cover image for a series + issue.

    GCD series search results carry no cover; the image only exists on the
    issue detail endpoint. The selection modals call this per result card as
    it scrolls into view to fill the thumbnail without a full metadata fetch.
    """
    series_id = (request.args.get('series_id') or '').strip()
    issue = (request.args.get('issue') or '').strip() or '1'
    if not series_id:
        return jsonify({"success": False, "error": "series_id required"}), 400
    try:
        from models.providers.gcd_api_provider import GCDApiProvider
        prov = GCDApiProvider()
        if not prov._get_client():
            return jsonify({"success": False, "error": "GCD API not configured"})
        cover_url = prov.get_cover_url(series_id, issue)
        return jsonify({"success": bool(cover_url), "cover_url": cover_url})
    except Exception as e:
        app_logger.warning(f"[gcd-api-cover] lookup failed for series {series_id} #{issue}: {e}")
        return jsonify({"success": False, "error": str(e)})


@metadata_bp.route('/api/series-json/refresh', methods=['POST'])
def refresh_series_json_route():
    """Create or update a folder's series.json from a chosen provider (#618).

    Body: ``{path, provider?: auto|metron|comicvine, force?: bool, library_id?}``.
    Synchronous: it is one to three provider requests for a single folder, far
    inside gunicorn's timeout, unlike the bulk jobs that use the registry.
    """
    from core.auth import file_op_refusal
    from core.series_json_builder import PROVIDER_CHOICES, refresh_series_json

    data = request.get_json(silent=True) or {}
    path = data.get('path')
    provider = (data.get('provider') or 'auto').lower()
    if not path or not isinstance(path, str):
        return jsonify({"success": False, "error": "path is required"}), 400
    if provider not in PROVIDER_CHOICES:
        return jsonify({"success": False, "error": "Unknown provider"}), 400

    refusal = file_op_refusal(path)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]
    if not is_valid_library_path(path):
        return jsonify({"success": False, "error": "Path is not inside a library"}), 400
    # The same checks on the realpath: a symlinked folder is judged by where
    # it really points, library-only (series.json is never written in staging).
    denied = metadata_write_refusal(path, staging=())
    if denied:
        return denied
    if not os.path.isdir(path):
        return jsonify({"success": False, "error": "Folder not found"}), 404
    if _is_oneshot_folder_safe(path):
        return jsonify({"success": False,
                        "error": "One-shot folders hold unrelated issues and get no series.json"}), 400

    library_id = resolve_provider_library_id(data.get('library_id'), path)
    result = refresh_series_json(path, library_id=library_id, provider=provider,
                                 force=bool(data.get('force')))
    status = 200 if result.get("success") else 422
    return jsonify(result), status


SIDECAR_VIEW_NAMES = ('cvinfo', 'series.json')
SIDECAR_VIEW_MAX_BYTES = 256 * 1024


@metadata_bp.route('/api/folder-sidecars', methods=['GET'])
def get_folder_sidecars():
    """Return the text of a folder's ``cvinfo`` and ``series.json``.

    Read-only, for the File Manager's "view" modal. The names are a fixed
    allowlist joined onto a validated folder, so no caller-supplied filename
    ever reaches ``open``. A missing file is ``exists: False``, not an error.
    """
    from core.auth import file_op_refusal
    from core.path_access import resolve_served_path

    path = request.args.get('path', '')
    if not path:
        return jsonify({"success": False, "error": "path is required"}), 400

    refusal = file_op_refusal(path)
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]
    if not is_valid_library_path(path):
        return jsonify({"success": False, "error": "Path is not inside a library"}), 400
    # The same on the realpath, grants included: a symlinked folder is judged
    # by where it points.
    _served, refusal = resolve_served_path(path, mode="full")
    if refusal:
        return jsonify({"success": False, "error": refusal[0]}), refusal[1]
    if not os.path.isdir(path):
        return jsonify({"success": False, "error": "Folder not found"}), 404

    files = {}
    for name in SIDECAR_VIEW_NAMES:
        full = os.path.join(path, name)
        if not os.path.isfile(full):
            files[name] = {"exists": False, "content": ""}
            continue
        # A sidecar that is a symlink out of the library is not served.
        if not is_valid_library_path(full):
            files[name] = {"exists": True, "content": "", "error": "Could not read file"}
            continue
        try:
            with open(full, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read(SIDECAR_VIEW_MAX_BYTES + 1)
            truncated = len(content) > SIDECAR_VIEW_MAX_BYTES
            files[name] = {"exists": True, "content": content[:SIDECAR_VIEW_MAX_BYTES],
                           "truncated": truncated}
        except OSError as e:
            app_logger.warning(f"Could not read {full}: {e}")
            files[name] = {"exists": True, "content": "", "error": "Could not read file"}
    return jsonify({"success": True, "path": path, "files": files})


def _is_oneshot_folder_safe(folder_path):
    """True when ``folder_path`` is a one-shot folder (oneshots/specials/...).

    One-shot folders hold unrelated single issues, so a folder-level cvinfo must
    not be applied across them and auto-rename should wait for confirmation.
    """
    try:
        from core.bulk_metadata import _is_oneshot_folder
        return bool(folder_path) and _is_oneshot_folder(folder_path)
    except Exception:
        return False


def _filename_cleanup_for_client():
    """The user's filename cleanup (character map + spaces), for the client.

    A single-file metadata fetch renames on the *client* (CLU.buildRenamedName),
    so the character map has to travel with the rename config -- otherwise that
    path sanitizes to its own hardcoded rules and a file disagrees with the
    folder ``sanitize_path_segment`` built from the same series (#588). Falls
    back to "remove hostile characters, leave spaces alone", which is what
    ``load_filename_cleanup_config`` itself returns on error.
    """
    try:
        from cbz_ops.rename import load_filename_cleanup_config

        cfg = load_filename_cleanup_config()
        return {
            "char_map": cfg.get("char_map") or {},
            "spaces_enabled": bool(cfg.get("spaces_enabled")),
            "spaces_mode": cfg.get("spaces_mode") or "replace",
            "spaces_replacement": cfg.get("spaces_replacement") or "",
        }
    except Exception as e:
        app_logger.warning(f"Failed to build filename cleanup for client: {e}")
        return {
            "char_map": {},
            "spaces_enabled": False,
            "spaces_mode": "replace",
            "spaces_replacement": "",
        }


def _rename_config_for(folder_path):
    """Build the response's rename_config, suppressing auto-rename in one-shot
    folders so a fetched match is applied but the rename waits for the user to
    confirm (guards against a wrong one-shot guess silently renaming the file)."""
    from cbz_ops.rename import normalise_rename_pattern

    auto = current_app.config.get("ENABLE_AUTO_RENAME", False)
    if _is_oneshot_folder_safe(folder_path):
        auto = False
    return {
        "enabled": current_app.config.get("ENABLE_CUSTOM_RENAME", False),
        # Normalised here too: app.config is copied before app.py's {year}
        # migration runs, and the client has no {year} token of its own.
        "pattern": normalise_rename_pattern(
            current_app.config.get("CUSTOM_RENAME_PATTERN", "")
        ),
        "auto_rename": auto,
        # The client renames on this path, so it needs the same cleanup the
        # server-side renamer applies. See _filename_cleanup_for_client.
        "cleanup": _filename_cleanup_for_client(),
    }


def _run_backfill_job(op_id, flask_app, days, limit, dry_run):
    """Background worker for the manual Metron metadata refresh.

    Metron's pacer allows ~15 requests a minute, so a full sweep runs for
    minutes -- well past gunicorn's request timeout. It reports through
    app_state instead, the same way the other long jobs do.
    """
    from core.credit_backfill import run_credit_backfill

    try:
        summary = run_credit_backfill(
            days=days,
            limit=limit,
            dry_run=dry_run,
            app=flask_app,
            on_progress=lambda current, total, name: app_state.update_operation(
                op_id, current=current, total=total, detail=name
            ),
        )
        app_state.update_operation(
            op_id,
            detail=f"{summary['updated']} of {summary['checked']} file(s) updated",
        )
        app_state.complete_operation(op_id)
        return summary
    except Exception as e:
        app_logger.error(f"[backfill-credits] Sweep failed: {e}")
        app_state.complete_operation(op_id, error=True)
        return None


@metadata_bp.route('/api/metadata/backfill-credits', methods=['POST'])
@require_role("owner")
def backfill_credits():
    """Refresh Metron-tagged files whose Metron record has changed.

    Metron records are often completed after a comic ships, so a file tagged on
    release morning can be written with few creators and no characters -- and
    once ComicInfo carries Notes, no automatic path ever re-tags it. This is
    the manual trigger for the same sweep the daily series sync runs
    (core.credit_backfill), for when the user wants those files updated now.
    The route keeps its old name; the sweep was credits-only once.

    Input: {days, limit, dry_run} -- all optional.
    Returns an op_id immediately; progress lands in Active Operations.
    """
    from core.credit_backfill import DEFAULT_DAYS, DEFAULT_LIMIT

    try:
        data = request.get_json(silent=True) or {}

        try:
            days = int(data.get('days', DEFAULT_DAYS))
            limit = int(data.get('limit', DEFAULT_LIMIT))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "days and limit must be numbers"}), 400
        if days < 1 or limit < 1:
            return jsonify({"success": False, "error": "days and limit must be positive"}), 400

        dry_run = bool(data.get('dry_run'))
        op_id = app_state.register_operation(
            "credit_backfill", "Refreshing metadata from Metron"
        )
        # An explicit request runs regardless of the credit_backfill_enabled
        # preference -- that switch only governs the scheduled sweep.
        threading.Thread(
            target=_run_backfill_job,
            args=(op_id, current_app._get_current_object(), days, limit, dry_run),
            daemon=True,
        ).start()

        return jsonify({
            "success": True,
            "op_id": op_id,
            "message": "Metron refresh started — progress shows in Active Operations",
        }), 202
    except Exception as e:
        app_logger.error(f"[backfill-credits] Error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@metadata_bp.route('/api/provider-issues', methods=['POST'])
def provider_issues():
    """List every issue in a provider's series/volume.

    Backs the issue picker for the folder batch, where the run already knows
    which series each file belongs to (usually from cvinfo) and only the issue
    number failed to resolve. Fetching the list once per volume beats making
    each file rediscover it.

    Input: {provider, series_id}
    """
    try:
        data = request.get_json() or {}
        provider = data.get('provider')
        series_id = data.get('series_id')

        if not provider or series_id in (None, ''):
            return jsonify({"success": False, "error": "Missing provider or series_id"}), 400

        issues = _issue_options_for(provider, series_id)
        return jsonify({"success": True, "provider": provider,
                        "series_id": series_id, "issues": issues})
    except Exception as e:
        app_logger.error(f"[provider-issues] Error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


FORCE_MATCH_PROVIDERS = ('metron', 'comicvine', 'gcd')
FORCE_MATCH_LABELS = {'metron': 'Metron', 'comicvine': 'ComicVine', 'gcd': 'GCD'}


def _parse_forced_issue_id(provider, raw):
    """Turn what the user pasted into a numeric issue id, or None.

    Accepts a bare id, ComicVine's ``4000-<id>`` form, or a full issue URL
    (``comics.org/issue/<id>/`` for GCD).
    ComicVine ids are read from the ``4000-`` marker wherever it sits, so a
    URL with a slug in front of it works. Metron's own issue pages are
    addressed by slug, so a Metron URL only works if it ends in the number.
    """
    text = str(raw or '').strip()
    if not text:
        return None
    if provider == 'comicvine':
        m = re.search(r'4000-(\d+)', text)
        if m:
            return int(m.group(1))
    if text.isdigit():
        return int(text)
    m = re.search(r'/(\d+)/?(?:[?#].*)?$', text)
    if m:
        return int(m.group(1))
    return None


def _fetch_forced_comicvine_issue(issue_id):
    """(metadata, img_url, volume_data) for a ComicVine issue id, or Nones.

    Local dump first, API fallback -- the same precedence as
    models.comicvine_source. A dump that lacks the issue falls through.
    """
    if comicvine_sqlite.check_database_status().get('cv_sqlite_available', False):
        issue_data = comicvine_sqlite.get_issue_by_id(issue_id)
        if issue_data:
            volume_data = comicvine_sqlite._volume_data_from_issue(issue_data)
            metadata = comicvine.map_to_comicinfo(
                issue_data, volume_data, source_label=comicvine_sqlite.SOURCE_LABEL)
            return metadata, issue_data.get('image_url'), volume_data

    api_key = current_app.config.get("COMICVINE_API_KEY", "").strip()
    if not api_key:
        return None, None, None
    issue_data = comicvine.get_issue_by_id(api_key, issue_id)
    if not issue_data:
        return None, None, None
    # An issue carries only a thin volume reference; the start year (the
    # Volume field) and the publisher come from the volume record.
    volume_id = issue_data.get('volume_id')
    details = {}
    if volume_id:
        from models import comicvine_source
        details = comicvine_source.get_volume_details(int(volume_id)) or {}
    volume_data = {
        'id': volume_id,
        'name': details.get('name') or issue_data.get('volume_name', ''),
        'start_year': details.get('start_year') or issue_data.get('year'),
        'publisher_name': details.get('publisher_name') or issue_data.get('publisher', ''),
    }
    metadata = comicvine.map_to_comicinfo(issue_data, volume_data)
    img_url = issue_data.get('image_url')
    return metadata, (str(img_url) if img_url else None), volume_data


def _gcd_api_configured():
    try:
        from core.database import get_provider_credentials
        creds = get_provider_credentials('gcd_api')
        return bool(creds and creds.get('username') and creds.get('password'))
    except Exception:
        return False


def _fetch_forced_gcd_issue(issue_id):
    """(metadata, img_url) for a GCD issue id, or Nones.

    Local GCD dump first, comics.org REST API fallback -- the dump costs no
    requests, and an issue it lacks falls through.
    """
    if gcd.check_database_status().get('gcd_available', False):
        metadata = gcd.get_issue_metadata_by_id(issue_id)
        if metadata:
            return metadata, None

    if not _gcd_api_configured():
        return None, None
    from models.providers.gcd_api_provider import GCDApiProvider
    metadata = GCDApiProvider().get_issue_metadata_by_id(issue_id)
    if not metadata:
        return None, None
    return metadata, metadata.pop('_cover_url', None)


@metadata_bp.route('/api/force-metadata-match', methods=['POST'])
def force_metadata_match():
    """Tag one file with a specific Metron or ComicVine issue, by id.

    Input: {file_path, file_name, provider: 'metron'|'comicvine'|'gcd', issue_id}.
    The response has the same shape as a /api/search-metadata success, so the
    client runs its usual post-fetch handling (rename, refresh, badge).
    """
    from app import log_file_if_in_data, invalidate_cache_for_path, update_index_on_move
    from core.comicinfo import is_zip_container
    from core.database import update_file_index_from_comicinfo

    data = request.get_json(silent=True) or {}
    file_path = data.get('file_path')
    file_name = data.get('file_name') or (
        os.path.basename(file_path) if isinstance(file_path, str) else '')
    provider = (data.get('provider') or '').strip().lower()

    if not file_path:
        return jsonify({"success": False, "error": "Missing file_path"}), 400
    if provider not in FORCE_MATCH_PROVIDERS:
        return jsonify({"success": False, "error": "Provider must be Metron, ComicVine or GCD"}), 400
    denied = metadata_write_refusal(file_path)
    if denied:
        return denied
    if not os.path.isfile(file_path):
        return jsonify({"success": False, "error": "File not found"}), 404
    if not is_zip_container(file_path):
        return jsonify({"success": False,
                        "error": "Only CBZ files can hold ComicInfo.xml. Convert this file to CBZ first."}), 400

    issue_id = _parse_forced_issue_id(provider, data.get('issue_id'))
    if issue_id is None:
        hint = {
            'comicvine': "Enter the numeric issue ID, e.g. 12345 or 4000-12345.",
            'gcd': "Enter the numeric issue ID, e.g. 554991 or comics.org/issue/554991/.",
        }.get(provider, "Enter the numeric Metron issue ID, e.g. 12345.")
        return jsonify({"success": False, "error": f"Invalid issue ID. {hint}"}), 400

    label = FORCE_MATCH_LABELS[provider]
    app_logger.info(f"[force-match] {file_name}: {label} issue {issue_id}")

    metadata = None
    img_url = None
    volume_data = None
    try:
        if provider == 'metron':
            if not metron.is_metron_configured():
                return jsonify({"success": False, "error": "Metron is not configured"}), 400
            metron_api = metron.get_flask_api()
            if not metron_api:
                return jsonify({"success": False, "error": "Could not connect to Metron"}), 502
            issue = metron.fetch_issue_detail(metron_api, issue_id, context="force match")
            if issue is not None:
                metadata = metron.map_to_comicinfo(issue)
                image = metron._to_dict(issue).get('image')
                img_url = str(image) if image else None
        elif provider == 'gcd':
            if not (gcd.check_database_status().get('gcd_available', False) or _gcd_api_configured()):
                return jsonify({"success": False, "error": "GCD is not configured"}), 400
            metadata, img_url = _fetch_forced_gcd_issue(issue_id)
        else:
            if not (comicvine_sqlite.check_database_status().get('cv_sqlite_available', False)
                    or current_app.config.get("COMICVINE_API_KEY", "").strip()):
                return jsonify({"success": False, "error": "ComicVine is not configured"}), 400
            metadata, img_url, volume_data = _fetch_forced_comicvine_issue(issue_id)
    except Exception as e:
        app_logger.error(f"[force-match] {label} issue {issue_id} lookup failed: {e}")
        return jsonify({"success": False, "error": f"{label} lookup failed: {e}"}), 502

    if not metadata:
        return jsonify({"success": False, "error": f"{label} issue {issue_id} not found"}), 404

    try:
        comicinfo_xml = generate_comicinfo_xml(metadata)
        add_comicinfo_to_cbz(file_path, comicinfo_xml)
        update_file_index_from_comicinfo(file_path, metadata)
    except Exception as e:
        app_logger.error(f"[force-match] Writing ComicInfo.xml to {file_path} failed: {e}")
        return jsonify({"success": False, "error": f"Failed to write metadata: {e}"}), 500

    new_file_path = None
    if volume_data:
        try:
            new_file_path = comicvine.auto_move_file(file_path, volume_data, current_app.config)
        except Exception as move_error:
            app_logger.error(f"[force-match] Auto-move failed: {move_error}")

    rename_config = _rename_config_for(os.path.dirname(file_path))
    response_data = {
        "success": True,
        "source": provider,
        "metadata": metadata,
        "image_url": img_url,
        "rename_config": rename_config,
    }
    if new_file_path:
        response_data["moved"] = True
        response_data["new_file_path"] = new_file_path
        log_file_if_in_data(new_file_path)
        invalidate_cache_for_path(os.path.dirname(file_path))
        invalidate_cache_for_path(os.path.dirname(new_file_path))
        update_index_on_move(file_path, new_file_path)

    # Auto-Rename is applied here rather than left to the page. The client
    # path only renames when custom patterns are also on, and skips one-shot
    # folders because a *searched* match there is a guess. A forced match is
    # the user's own answer, so neither gate applies: with Auto-Rename on the
    # file is renamed -- to the custom pattern when one is enabled, otherwise
    # to the default "Series 001" name.
    if current_app.config.get("ENABLE_AUTO_RENAME", False):
        from cbz_ops.rename import (rename_comic_from_metadata,
                                    DEFAULT_METADATA_RENAME_PATTERN)
        current_path = new_file_path or file_path
        renamed_path, was_renamed = rename_comic_from_metadata(
            current_path, metadata, fallback_pattern=DEFAULT_METADATA_RENAME_PATTERN)
        if was_renamed:
            response_data["renamed"] = True
            response_data["new_file_path"] = renamed_path
            invalidate_cache_for_path(os.path.dirname(renamed_path))
            update_index_on_move(current_path, renamed_path)
        # The server has made the rename decision; the page must not repeat it.
        rename_config["auto_rename"] = False

    return jsonify(response_data)


@metadata_bp.route('/api/search-metadata', methods=['POST'])
def search_metadata():
    """
    Unified metadata search endpoint that respects library provider priorities.

    Input: {file_path, file_name, library_id}
    Or for selection follow-up: {file_path, file_name, library_id, selected_match: {provider, volume_id, ...}}
    """
    from app import log_file_if_in_data, invalidate_cache_for_path, update_index_on_move
    from core.database import get_library_providers, set_has_comicinfo

    try:
        data = request.get_json()
        file_path = data.get('file_path')
        file_name = data.get('file_name')
        library_id = data.get('library_id')
        selected_match = data.get('selected_match')
        search_term_override = data.get('search_term')
        search_year_override = data.get('search_year')  # User-provided series start year (manual search)
        gcd_api_start_year = data.get('gcd_api_start_year')  # User-provided series start year for GCD API (legacy)
        # Providers the user has already skipped (via "Skip to next provider").
        skip_providers = data.get('skip_providers') or []
        # Restrict the cascade to a single provider (used by per-provider inline
        # refine so refining inside the Metron modal re-searches Metron only).
        only_provider = data.get('only_provider')

        if not file_path or not file_name:
            return jsonify({"success": False, "error": "Missing file_path or file_name"}), 400

        # Checked before any provider is asked: the cascade writes ComicInfo.xml
        # (and may rename or move the file) as soon as it finds a match.
        denied = metadata_write_refusal(file_path)
        if denied:
            return denied

        # Callers outside the File Manager send no library_id; without this the
        # cascade below ignored the library's provider priority and enabled flags.
        library_id = resolve_provider_library_id(library_id, file_path)

        app_logger.info(f"[search-metadata] Starting search for {file_name}")

        # Parse filename - extract series name, issue number, year
        from cbz_ops.rename import parse_comic_filename
        custom_pattern = current_app.config.get("CUSTOM_RENAME_PATTERN", "")
        parsed = parse_comic_filename(file_name, custom_pattern=custom_pattern or None)
        series_name = parsed['series_name'] or None
        issue_number = parsed['issue_number'] or None
        issue_from_pattern = bool(issue_number)
        year = parsed['year']
        # A TPB/HC/Omnibus marker, or no issue number at all, points at a
        # collected edition or one-shot; the ComicVine ranking prefers those.
        collected = bool(parsed.get('collected'))

        if not issue_number:
            issue_number = "1"

        # Also extract issue number via the provider base utility
        # Only use fallback when no pattern matched an issue number (avoid
        # overriding a valid match, e.g. "Spider-Man 2099 001" where 001 is correct)
        if not issue_from_pattern:
            extracted = comicvine.extract_issue_number(file_name)
            if extracted:
                issue_number = extracted
            else:
                collected = True

        # A custom rename pattern without a year token drops "(2026)"; recover it.
        if not year:
            ym = re.search(r'\((\d{4})\)', os.path.splitext(file_name)[0])
            if ym:
                year = int(ym.group(1))

        app_logger.info(f"[search-metadata] Parsed: series='{series_name}', issue=#{issue_number}, year={year}")

        if search_term_override:
            series_name = search_term_override.strip()
            app_logger.info(f"[search-metadata] Using manual search term override: '{series_name}'")

        # When the caller passes an explicit year (manual search from the
        # bulk review modal), it overrides the year parsed from the filename.
        # File year tracks the issue's publication date and is often a year
        # or two ahead of the series start — Metron/ComicVine search_series
        # rank results by year proximity, so the parsed file year picks the
        # wrong volume when the series ran across multiple years.
        if search_year_override is not None and search_year_override != '':
            try:
                year = int(search_year_override)
                app_logger.info(f"[search-metadata] Using manual search year override: {year}")
            except (TypeError, ValueError):
                app_logger.warning(
                    f"[search-metadata] Ignoring invalid search_year override: {search_year_override!r}"
                )

        # Check for cvinfo file in parent folder. When the caller passes an
        # explicit search_term override (manual search from the bulk review
        # modal), bypass cvinfo so a stale series_id from a prior failed
        # attempt doesn't short-circuit and search the wrong series. Provider
        # helpers fall back to a fresh search-by-name when cvinfo is absent.
        folder_path = os.path.dirname(file_path)
        if search_term_override:
            cvinfo_path = None
            app_logger.info("[search-metadata] Bypassing cvinfo (search_term override is set)")
        elif _is_oneshot_folder_safe(folder_path):
            # One-shot folders hold unrelated singles — a shared folder cvinfo
            # would wrongly match every file to the same series. Search by the
            # file's own parsed name instead.
            cvinfo_path = None
            app_logger.info("[search-metadata] Bypassing cvinfo (one-shot folder)")
        else:
            cvinfo_path = comicvine.find_cvinfo_in_folder(folder_path)

        # Handle selection follow-up (user picked from a selection modal)
        if selected_match:
            provider = selected_match.get('provider')
            app_logger.info(f"[search-metadata] Selection follow-up for provider: {provider}")

            # The user may have picked an exact issue from the issue-picker
            # modal. That number came from the provider's own issue list, so it
            # overrides whatever we parsed out of the filename. Clearing the
            # year matters for the ComicVine API path, whose issue lookup drops
            # results whose cover year doesn't match.
            chosen_issue = selected_match.get('issue_number')
            if chosen_issue not in (None, ''):
                issue_number = str(chosen_issue)
                year = None
                app_logger.info(f"[search-metadata] Using user-selected issue #{issue_number}")

            metadata = None
            img_url = None
            volume_data = None

            if provider == 'metron':
                series_id = selected_match.get('series_id')
                metron_api = metron.get_flask_api()
                if series_id and metron_api:
                    issue_data = metron.get_issue_metadata(metron_api, series_id, issue_number)
                    if issue_data:
                        metadata = metron.map_to_comicinfo(issue_data)
                        if isinstance(issue_data, dict):
                            image = issue_data.get('image')
                            if image:
                                img_url = str(image) if not isinstance(image, str) else image

            elif provider == 'comicvine':
                volume_id = selected_match.get('volume_id')
                api_key = current_app.config.get("COMICVINE_API_KEY", "").strip()
                if volume_id and api_key:
                    issue_data = comicvine.get_issue_by_number(api_key, volume_id, issue_number, year)
                    if issue_data:
                        volume_data = {
                            'id': volume_id,
                            'name': issue_data.get('volume_name', ''),
                            'start_year': issue_data.get('year'),
                            'publisher_name': selected_match.get('publisher_name', '')
                        }
                        metadata = comicvine.map_to_comicinfo(issue_data, volume_data)
                        img_url = issue_data.get('image_url')
                        if img_url and not isinstance(img_url, str):
                            img_url = str(img_url)

            elif provider == 'comicvine_sqlite':
                volume_id = selected_match.get('volume_id')
                if volume_id is not None:
                    issue_data = comicvine_sqlite.get_issue_by_number(volume_id, issue_number, year)
                    if issue_data:
                        volume_data = {
                            'id': volume_id,
                            'name': issue_data.get('volume_name', ''),
                            'start_year': issue_data.get('volume_start_year') or issue_data.get('year'),
                            'publisher_name': selected_match.get('publisher_name') or issue_data.get('publisher', '')
                        }
                        metadata = comicvine.map_to_comicinfo(
                            issue_data, volume_data, source_label=comicvine_sqlite.SOURCE_LABEL)
                        img_url = issue_data.get('image_url')

            elif provider == 'gcd':
                series_id = selected_match.get('series_id')
                if series_id:
                    metadata = gcd.get_issue_metadata(series_id, issue_number)

            elif provider == 'gcd_api':
                series_id = selected_match.get('series_id')
                if series_id:
                    from models.providers.gcd_api_provider import GCDApiProvider
                    gcd_api_prov = GCDApiProvider()
                    api_metadata = gcd_api_prov.get_issue_metadata(series_id, issue_number)
                    if api_metadata:
                        img_url = api_metadata.pop('_cover_url', None)
                        metadata = api_metadata

            elif provider == 'inducks':
                series_id = selected_match.get('series_id')
                if series_id:
                    metadata = inducks.get_issue_metadata(series_id, issue_number)

            elif provider in ('anilist', 'mangadex', 'mangaupdates'):
                series_id = selected_match.get('series_id')
                preferred_title = selected_match.get('preferred_title')
                alternate_title = selected_match.get('alternate_title')
                if series_id:
                    # Use volume number if available — unless the user picked an
                    # exact issue, which always wins over the filename.
                    vol_match = re.search(r'\bv(\d+)', file_name, re.IGNORECASE)
                    if chosen_issue not in (None, '') or not vol_match:
                        manga_issue = issue_number
                    else:
                        manga_issue = vol_match.group(1).lstrip('0') or '1'

                    if provider == 'anilist':
                        from models.providers.anilist_provider import AniListProvider
                        prov = AniListProvider()
                    elif provider == 'mangadex':
                        from models.providers.mangadex_provider import MangaDexProvider
                        prov = MangaDexProvider()
                    else:
                        from models.providers.mangaupdates_provider import MangaUpdatesProvider
                        prov = MangaUpdatesProvider()

                    metadata = prov.get_issue_metadata(series_id, manga_issue,
                        preferred_title=preferred_title, alternate_title=alternate_title)

            if not metadata:
                # The volume is the one the user asked for, so the issue number
                # parsed from the filename is what's wrong (odd numbering like
                # "1.MU", "13A", a half-issue...). Offer that volume's issues
                # instead of dead-ending on a toast. Guarded on chosen_issue so
                # a picked issue that still misses can't loop the picker.
                if chosen_issue in (None, ''):
                    picker_series_id = (selected_match.get('series_id')
                                        or selected_match.get('volume_id'))
                    issue_options = _issue_options_for(provider, picker_series_id)
                    if issue_options:
                        return jsonify(_issue_selection_response(
                            provider, selected_match, issue_options,
                            selected_match.get('series_name'),
                            {"series_name": series_name,
                             "issue_number": issue_number,
                             "year": year},
                        ))
                return jsonify({"success": False, "error": "No metadata found for selection"}), 404

            # Apply metadata
            comicinfo_xml = generate_comicinfo_xml(metadata)
            add_comicinfo_to_cbz(file_path, comicinfo_xml)
            set_has_comicinfo(file_path)

            # Auto-move if enabled and we have volume data
            new_file_path = None
            if volume_data:
                try:
                    new_file_path = comicvine.auto_move_file(file_path, volume_data, current_app.config)
                except Exception as move_error:
                    app_logger.error(f"[search-metadata] Auto-move failed: {move_error}")

            response_data = {
                "success": True,
                "source": provider,
                "metadata": metadata,
                "image_url": img_url,
                "rename_config": _rename_config_for(folder_path)
            }

            if new_file_path:
                response_data["moved"] = True
                response_data["new_file_path"] = new_file_path
                log_file_if_in_data(new_file_path)
                invalidate_cache_for_path(os.path.dirname(file_path))
                invalidate_cache_for_path(os.path.dirname(new_file_path))
                update_index_on_move(file_path, new_file_path)

            app_logger.info(f"[search-metadata] {provider} returned metadata for {file_name} (via selection)")
            return jsonify(response_data)

        # Look up library provider priorities
        if library_id:
            library_providers = get_library_providers(library_id)
            provider_order = [p['provider_type'] for p in library_providers if p.get('enabled', True)]
        else:
            # Fallback: try all available providers in default order
            provider_order = []
            if metron.is_metron_configured():
                provider_order.append('metron')
            if comicvine_sqlite.check_database_status().get('cv_sqlite_available', False):
                provider_order.append('comicvine_sqlite')
            if current_app.config.get("COMICVINE_API_KEY", "").strip():
                provider_order.append('comicvine')
            if gcd.check_database_status().get('gcd_available', False):
                provider_order.append('gcd')
            # Check if GCD API credentials are configured
            try:
                from core.database import get_provider_credentials
                gcd_api_creds = get_provider_credentials('gcd_api')
                if gcd_api_creds and gcd_api_creds.get('username'):
                    provider_order.append('gcd_api')
            except Exception:
                pass
            # Mirrors the batch path's default order (routes/metadata.py's
            # batch handler above), which already includes inducks here.
            if inducks.check_database_status().get('inducks_available', False):
                provider_order.append('inducks')

        # Restrict to a single provider when requested (per-provider refine).
        if only_provider:
            provider_order = [p for p in provider_order if p == only_provider]

        # Drop providers the user has explicitly skipped.
        if skip_providers:
            provider_order = [p for p in provider_order if p not in skip_providers]

        app_logger.info(f"[search-metadata] Provider order: {provider_order}")

        # Volumes a provider identified confidently but couldn't find the issue
        # in. Collected in priority order and only used once every provider has
        # failed, so a provider that can satisfy the issue still wins outright.
        near_misses = []

        # The first automatic match whose issue date does not fit the
        # filename's year; see _issue_fits_file_year. While one is held, a
        # later provider may only replace it with a match that fits -- a
        # selection prompt would turn a usable answer into a question.
        held_match = None

        def _apply_match(provider_type, metadata, img_url, volume_data):
            app_logger.info(f"[search-metadata] {provider_type} returned metadata for {file_name}")

            # Apply metadata to file
            comicinfo_xml = generate_comicinfo_xml(metadata)
            add_comicinfo_to_cbz(file_path, comicinfo_xml)

            # Update file_index with fetched metadata
            from core.database import update_file_index_from_comicinfo
            update_file_index_from_comicinfo(file_path, metadata)

            # Auto-move if enabled and we have volume data
            new_file_path = None
            if volume_data:
                try:
                    new_file_path = comicvine.auto_move_file(file_path, volume_data, current_app.config)
                except Exception as move_error:
                    app_logger.error(f"[search-metadata] Auto-move failed: {move_error}")

            response_data = {
                "success": True,
                "source": provider_type,
                "metadata": metadata,
                "image_url": img_url,
                "rename_config": _rename_config_for(folder_path)
            }

            if new_file_path:
                response_data["moved"] = True
                response_data["new_file_path"] = new_file_path
                log_file_if_in_data(new_file_path)
                invalidate_cache_for_path(os.path.dirname(file_path))
                invalidate_cache_for_path(os.path.dirname(new_file_path))
                update_index_on_move(file_path, new_file_path)

            return jsonify(response_data)

        # Try each provider in priority order
        for provider_type in provider_order:
            app_logger.info(f"[search-metadata] Trying provider: {provider_type} for {file_name}")

            metadata = None
            img_url = None
            volume_data = None
            selection_data = None

            if provider_type == 'metron':
                metadata, img_url, selection_data = _try_metron_single(
                    cvinfo_path, series_name, issue_number, year,
                    near_misses=near_misses,
                    # A typed search term is the user asking for a name
                    # search; the cover has already had its say.
                    file_path=None if search_term_override else file_path
                )
                if selection_data and held_match is None:
                    selection_data["parsed_filename"] = {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    }
                    selection_data["provider_order"] = provider_order
                    app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                    return jsonify(selection_data)

            elif provider_type == 'comicvine_sqlite':
                metadata, img_url, volume_data, selection_data = _try_comicvine_sqlite_single(
                    cvinfo_path, series_name, issue_number, year,
                    near_misses=near_misses, collected=collected
                )
                if selection_data and held_match is None:
                    # Pause cascade - need user selection
                    selection_data["parsed_filename"] = {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    }
                    selection_data["provider_order"] = provider_order
                    app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                    return jsonify(selection_data)

            elif provider_type == 'comicvine':
                metadata, img_url, volume_data, selection_data = _try_comicvine_single(
                    cvinfo_path, series_name, issue_number, year,
                    near_misses=near_misses, collected=collected
                )
                if selection_data and held_match is None:
                    # Pause cascade - need user selection
                    selection_data["parsed_filename"] = {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    }
                    selection_data["provider_order"] = provider_order
                    app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                    return jsonify(selection_data)

            elif provider_type == 'gcd':
                metadata, _, selection_data = _try_gcd_single(series_name, issue_number, year)
                if selection_data and held_match is None:
                    selection_data["parsed_filename"] = {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    }
                    selection_data["provider_order"] = provider_order
                    app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                    return jsonify(selection_data)

            elif provider_type == 'gcd_api':
                metadata, img_url, selection_data = _try_gcd_api_single(
                    series_name, issue_number, year, file_path,
                    user_start_year=int(gcd_api_start_year) if gcd_api_start_year else None
                )
                if selection_data and held_match is None:
                    selection_data["parsed_filename"] = {
                        "series_name": series_name,
                        "issue_number": issue_number,
                        "year": year
                    }
                    selection_data["provider_order"] = provider_order
                    app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                    return jsonify(selection_data)

            elif provider_type == 'inducks':
                metadata, img_url, _ = _try_inducks_single(
                    series_name, issue_number, year, file_name,
                    near_misses=near_misses
                )

            elif provider_type in ('anilist', 'mangadex', 'mangaupdates'):
                # Manga providers: clean series name and search
                manga_series_name = extract_series_name_from_folder(series_name)
                # Use volume number if available (vNN pattern)
                vol_match = re.search(r'\bv(\d+)', file_name, re.IGNORECASE)
                manga_issue = vol_match.group(1).lstrip('0') or '1' if vol_match else issue_number

                try:
                    if provider_type == 'anilist':
                        from models.providers.anilist_provider import AniListProvider
                        prov = AniListProvider()
                    elif provider_type == 'mangadex':
                        from models.providers.mangadex_provider import MangaDexProvider
                        prov = MangaDexProvider()
                    else:
                        from models.providers.mangaupdates_provider import MangaUpdatesProvider
                        prov = MangaUpdatesProvider()

                    results = prov.search_series(manga_series_name, year)
                    if results:
                        # Check for confident match: exact (case-insensitive) title match
                        confident_match = None
                        for r in results:
                            if _same_title(r.title, manga_series_name):
                                confident_match = r
                                break

                        if confident_match:
                            match_series = confident_match
                        elif len(results) > 1:
                            if held_match is not None:
                                continue
                            # Multiple results, no exact match — prompt user
                            possible_matches = []
                            for r in results:
                                possible_matches.append({
                                    "id": r.id,
                                    "name": r.title,
                                    "start_year": r.year,
                                    "publisher_name": r.publisher or "",
                                    "image_url": r.cover_url,
                                    "description": r.description or "",
                                    "count_of_issues": r.issue_count,
                                    "alternate_title": getattr(r, 'alternate_title', None),
                                })
                            selection_data = {
                                "requires_selection": True,
                                "provider": provider_type,
                                "possible_matches": possible_matches,
                                "parsed_filename": {
                                    "series_name": series_name,
                                    "issue_number": issue_number,
                                    "year": year
                                },
                                "provider_order": provider_order
                            }
                            app_logger.info(f"[search-metadata] {provider_type} requires selection for {file_name}")
                            return jsonify(selection_data)
                        else:
                            match_series = results[0]

                        metadata = prov.get_issue_metadata(match_series.id, manga_issue,
                            preferred_title=match_series.title, alternate_title=match_series.alternate_title)
                        if metadata:
                            app_logger.info(f"[search-metadata] {provider_type} returned metadata for {file_name}")
                except Exception as e:
                    app_logger.warning(f"[search-metadata] {provider_type} lookup failed: {e}")

            if metadata:
                # Automatic match: reject one whose issue date contradicts the
                # filename. The selection follow-up above is exempt — there the
                # user picked the series themselves.
                _dc_mode, _dc_conflict, _dc_year = evaluate_issue_date(
                    file_name, _issue_date_of(metadata, provider_type), issue_number,
                    volume_start_year=(
                        year_of((volume_data or {}).get('start_year'))
                        or _volume_year_of(metadata)
                    ),
                )
                if _dc_conflict and _dc_mode == DATE_MODE_ENFORCE:
                    app_logger.info(
                        f"[search-metadata] {provider_type} match rejected for "
                        f"{file_name}: issue date contradicts the filename"
                    )
                    metadata = None

            if metadata and not _issue_fits_file_year(
                provider_type, _issue_date_of(metadata, provider_type), year,
                (volume_data or {}).get('start_year'),
            ):
                # Right name and number, wrong era -- e.g. #1 of the 2005
                # mini-series for a file that is the 2007 trade collecting it.
                # Keep the first such match and let the remaining providers
                # try for one that fits; it is still used if none does.
                if held_match is None:
                    held_match = (provider_type, metadata, img_url, volume_data)
                continue

            if metadata:
                return _apply_match(provider_type, metadata, img_url, volume_data)

            app_logger.info(f"[search-metadata] {provider_type} found no results, trying next provider")

        if held_match:
            app_logger.info(
                f"[search-metadata] No closer match for {file_name}; using "
                f"{held_match[0]}'s despite its issue date"
            )
            return _apply_match(*held_match)

        # All providers exhausted
        parsed_filename = {
            "series_name": series_name,
            "issue_number": issue_number,
            "year": year
        }

        # A provider matched the series confidently but not the issue, and
        # nothing else could fill the gap — let the user pick the issue from
        # that volume rather than falling through to the refine-search modal.
        for near_miss in near_misses:
            issue_options = _issue_options_for(
                near_miss['provider'], near_miss['selected_match'].get('series_id')
                or near_miss['selected_match'].get('volume_id')
            )
            if issue_options:
                app_logger.info(
                    f"[search-metadata] Offering issue selection from {near_miss['provider']} "
                    f"series '{near_miss['series_name']}' for {file_name}"
                )
                return jsonify(_issue_selection_response(
                    near_miss['provider'], near_miss['selected_match'], issue_options,
                    near_miss['series_name'], parsed_filename,
                    provider_order=provider_order,
                ))

        app_logger.info(f"[search-metadata] No metadata found from any provider for {file_name}")
        return jsonify({
            "success": False,
            "error": "No metadata found from any provider",
            "parsed_filename": parsed_filename
        }), 404

    except DamagedArchiveError as e:
        # A match was found; the file could not take it. No parsed_filename,
        # which would open the refine-search modal over a search that worked.
        return jsonify({"success": False, "damaged": True, "error": str(e)}), 422

    except Exception as e:
        if metron.is_connection_error(e):
            app_logger.warning(f"[search-metadata] Metron unavailable: {e}")
            return jsonify({"success": False, "error": "Metron is currently unavailable. Please try again later."}), 503
        app_logger.error(f"[search-metadata] Error: {e}")
        app_logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# ComicVine Metadata Search
# =============================================================================

@metadata_bp.route('/search-comicvine-metadata', methods=['POST'])
def search_comicvine_metadata():
    """Search ComicVine API for comic metadata and add to CBZ file"""
    from app import log_file_if_in_data, invalidate_cache_for_path, update_index_on_move
    try:
        app_logger.info(f"🔍 ComicVine search started")

        try:
            app_logger.debug("DEBUG: comicvine module imported successfully")
        except ImportError as import_err:
            app_logger.error(f"Failed to import models.comicvine module: {str(import_err)}")
            return jsonify({
                "success": False,
                "error": f"ComicVine module import error: {str(import_err)}"
            }), 500

        data = request.get_json()
        app_logger.info(f"ComicVine Request data: {data}")

        file_path = data.get('file_path')
        file_name = data.get('file_name')

        if not file_path or not file_name:
            return jsonify({
                "success": False,
                "error": "Missing file_path or file_name"
            }), 400

        denied = metadata_write_refusal(file_path)
        if denied:
            return denied

        # Check if ComicVine API key is configured
        api_key = current_app.config.get("COMICVINE_API_KEY", "").strip()
        app_logger.debug(f"DEBUG: ComicVine API key configured: {bool(api_key)}")
        app_logger.debug(f"DEBUG: API key value (first 10 chars): {api_key[:10] if api_key else 'EMPTY'}")
        app_logger.debug(f"DEBUG: All COMICVINE config keys in current_app.config: {[k for k in current_app.config.keys() if 'COMIC' in k.upper()]}")

        if not api_key:
            app_logger.error("ComicVine API key not configured")
            return jsonify({
                "success": False,
                "error": "ComicVine API key not configured. Please add your API key in Settings."
            }), 400

        # Check if Simyan library is available
        app_logger.debug(f"DEBUG: Checking if Simyan is available...")
        if not comicvine.is_simyan_available():
            app_logger.error("Simyan library not available")
            return jsonify({
                "success": False,
                "error": "Simyan library not installed. Please install it with: pip install simyan"
            }), 500
        app_logger.debug(f"DEBUG: Simyan library is available")

        # Check for cvinfo file in parent folder - can skip volume search if found
        folder_path = os.path.dirname(file_path)
        cvinfo_path = comicvine.find_cvinfo_in_folder(folder_path)

        if cvinfo_path:
            app_logger.info(f"Found cvinfo file at {cvinfo_path}")

            # Extract issue number from filename (handles extension removal internally)
            issue_number = comicvine.extract_issue_number(file_name)
            name_without_ext = os.path.splitext(file_name)[0]
            if not issue_number:
                issue_number = "1"  # Default for graphic novels/one-shots

            # Extract year from filename if present
            year_match = re.search(r'\((\d{4})\)', name_without_ext)
            year = int(year_match.group(1)) if year_match else None

            # Try ComicVine with volume ID from cvinfo
            cv_volume_id = comicvine.parse_cvinfo_volume_id(cvinfo_path)

            if cv_volume_id:
                app_logger.info(f"Using ComicVine volume ID {cv_volume_id} from cvinfo")
                issue_data = comicvine.get_issue_by_number(api_key, cv_volume_id, issue_number, year)

                if issue_data:
                    app_logger.info(f"Found issue #{issue_number} using cvinfo volume ID")

                    # Create minimal volume_data for mapping
                    volume_data = {
                        'id': cv_volume_id,
                        'name': issue_data.get('volume_name', ''),
                        # _issue_to_dict emits 'publisher', never 'publisher_name'
                        'start_year': issue_data.get('year'),
                        'publisher_name': issue_data.get('publisher', '')
                    }

                    # Prefer the series start year from cvinfo for the Volume
                    # field; issue_data['year'] is the issue's own cover year.
                    cvinfo_start_year = comicvine.read_cvinfo_fields(cvinfo_path).get('start_year')

                    # Map to ComicInfo format
                    comicinfo_data = comicvine.map_to_comicinfo(
                        issue_data, volume_data, start_year=cvinfo_start_year
                    )

                    # Generate ComicInfo.xml
                    comicinfo_xml = generate_comicinfo_xml(comicinfo_data)

                    # Add ComicInfo.xml to the CBZ file
                    add_comicinfo_to_cbz(file_path, comicinfo_xml)
                    from core.database import set_has_comicinfo
                    set_has_comicinfo(file_path)

                    # Auto-move file if enabled
                    new_file_path = None
                    try:
                        new_file_path = comicvine.auto_move_file(file_path, volume_data, app.config)
                    except Exception as move_error:
                        app_logger.error(f"Auto-move failed but metadata was added successfully: {str(move_error)}")

                    # Get image URL
                    img_url = issue_data.get('image_url')
                    if img_url and not isinstance(img_url, str):
                        img_url = str(img_url)

                    response_data = {
                        "success": True,
                        "metadata": comicinfo_data,
                        "image_url": img_url,
                        "source": "comicvine_cvinfo",
                        "volume_info": {
                            "id": cv_volume_id,
                            "name": volume_data.get('name', ''),
                            "start_year": volume_data.get('start_year')
                        },
                        "rename_config": _rename_config_for(folder_path)
                    }

                    if new_file_path:
                        response_data["moved"] = True
                        response_data["new_file_path"] = new_file_path
                        log_file_if_in_data(new_file_path)
                        invalidate_cache_for_path(os.path.dirname(file_path))
                        invalidate_cache_for_path(os.path.dirname(new_file_path))
                        update_index_on_move(file_path, new_file_path)

                    return jsonify(response_data)
                else:
                    app_logger.info(f"Issue #{issue_number} not found using cvinfo, falling back to volume search")

        # Parse series name and issue from filename (reuse GCD parsing logic)
        name_without_ext = file_name
        for ext in ('.cbz', '.cbr', '.zip'):
            name_without_ext = name_without_ext.replace(ext, '')

        # Try to parse series and issue from common formats
        series_name = None
        issue_number = None
        year = None

        # The same two functions the batch and bulk paths use, so one file
        # gets one answer whichever route asks. This route carried five
        # patterns of its own, which read "Spider-Man -1 (1990)" as issue 1
        # of a series called "Spider-Man -1".
        series_name, issue_number, year = series_issue_year_from_filename(file_name)
        app_logger.debug(f"DEBUG: File parsed - series_name={series_name}, issue_number={issue_number}, year={year}")

        if not series_name or not issue_number:
            return jsonify({
                "success": False,
                "error": f"Could not parse series name from: {name_without_ext}"
            }), 400

        # Normalize series name for searching - remove special characters
        normalized_series = comicvine_search_term(series_name)

        # Search ComicVine for volumes using normalized name
        app_logger.info(f"Searching ComicVine for '{normalized_series}' (original: '{series_name}') issue #{issue_number}")
        volumes = comicvine.search_volumes(api_key, normalized_series, year)

        if not volumes:
            return jsonify({
                "success": False,
                "error": f"No volumes found matching '{series_name}' in ComicVine"
            }), 404

        # Check if we have a confident match (every content word present in a single result)
        confident_match = None

        if len(volumes) > 1:
            # Look for a volume that contains all search words
            for volume in volumes:
                if comicvine.volume_name_matches(normalized_series, volume.get('name')):
                    confident_match = volume
                    app_logger.info(f"Confident match found: '{volume['name']}' contains every content word of '{normalized_series}'")
                    break

        # If we have a confident match, use it; otherwise show modal for multiple volumes
        if confident_match:
            selected_volume = confident_match
            app_logger.info(f"Auto-selected confident match: {selected_volume['name']} ({selected_volume['start_year']})")
        elif len(volumes) > 1:
            # Multiple volumes and no confident match - show selection modal
            return jsonify({
                "success": False,
                "requires_selection": True,
                "parsed_filename": {
                    "series_name": series_name,
                    "issue_number": issue_number,
                    "year": year
                },
                "possible_matches": volumes,
                "message": f"Found {len(volumes)} volume(s). Please select the correct one."
            }), 200
        else:
            # Single volume - auto-select
            selected_volume = volumes[0]
            app_logger.info(f"Auto-selected single volume: {selected_volume['name']} ({selected_volume['start_year']})")

        # Get the issue
        issue_data = comicvine.get_issue_by_number(api_key, selected_volume['id'], issue_number, year)

        if not issue_data:
            return jsonify({
                "success": False,
                "error": f"Issue #{issue_number} not found in volume '{selected_volume['name']}'"
            }), 404

        # Map to ComicInfo format
        comicinfo_data = comicvine.map_to_comicinfo(issue_data, selected_volume)

        # Generate ComicInfo.xml
        comicinfo_xml = generate_comicinfo_xml(comicinfo_data)

        # Add ComicInfo.xml to the CBZ file
        add_comicinfo_to_cbz(file_path, comicinfo_xml)
        from core.database import set_has_comicinfo
        set_has_comicinfo(file_path)

        # Auto-move file if enabled
        new_file_path = None
        try:
            new_file_path = comicvine.auto_move_file(file_path, selected_volume, app.config)
        except Exception as move_error:
            app_logger.error(f"Auto-move failed but metadata was added successfully: {str(move_error)}")
            # Continue execution - metadata was added successfully even if move failed

        # Return success with metadata and rename configuration
        # Ensure image_url is a string (Pydantic HttpUrl isn't JSON serializable)
        img_url = issue_data.get('image_url')
        if img_url and not isinstance(img_url, str):
            img_url = str(img_url)

        response_data = {
            "success": True,
            "metadata": comicinfo_data,
            "image_url": img_url,
            "volume_info": {
                "id": selected_volume['id'],
                "name": selected_volume['name'],
                "start_year": selected_volume['start_year']
            },
            "rename_config": _rename_config_for(folder_path)
        }

        # Add new file path to response if file was moved
        if new_file_path:
            response_data["moved"] = True
            response_data["new_file_path"] = new_file_path
            app_logger.info(f"✅ File moved to: {new_file_path}")

            # Update database caches and file index for the moved file
            log_file_if_in_data(new_file_path)
            invalidate_cache_for_path(os.path.dirname(file_path))
            invalidate_cache_for_path(os.path.dirname(new_file_path))
            update_index_on_move(file_path, new_file_path)

        return jsonify(response_data)

    except Exception as e:
        app_logger.error(f"Error in ComicVine search: {str(e)}")
        app_logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500



# =============================================================================
# ComicVine Metadata With Selection
# =============================================================================

@metadata_bp.route('/search-comicvine-metadata-with-selection', methods=['POST'])
def search_comicvine_metadata_with_selection():
    """Search ComicVine using user-selected volume"""
    from app import log_file_if_in_data, invalidate_cache_for_path, update_index_on_move
    try:
        data = request.get_json()
        file_path = data.get('file_path')
        file_name = data.get('file_name')
        volume_id = data.get('volume_id')
        publisher_name = data.get('publisher_name')
        issue_number = data.get('issue_number')
        year = data.get('year')

        app_logger.debug(f"DEBUG: search_comicvine_metadata_with_selection called - file={file_name}, volume_id={volume_id}, publisher={publisher_name}, issue={issue_number}")

        # Note: issue_number can be 0, so check for None explicitly
        if not file_path or not file_name or volume_id is None or issue_number is None:
            app_logger.error(f"ERROR: Missing required parameters - file_path={file_path}, file_name={file_name}, volume_id={volume_id}, issue_number={issue_number}")
            return jsonify({
                "success": False,
                "error": "Missing required parameters"
            }), 400

        denied = metadata_write_refusal(file_path)
        if denied:
            return denied

        # Check if ComicVine API key is configured
        api_key = current_app.config.get("COMICVINE_API_KEY", "").strip()
        if not api_key:
            return jsonify({
                "success": False,
                "error": "ComicVine API key not configured"
            }), 400

        # Get the issue
        issue_data = comicvine.get_issue_by_number(api_key, volume_id, str(issue_number), year)

        if not issue_data:
            return jsonify({
                "success": False,
                "error": f"Issue #{issue_number} not found in selected volume"
            }), 404

        # Create volume_data dict with the volume ID and publisher for metadata
        # Also include name and start_year for auto-move functionality
        volume_data = {
            'id': volume_id,
            'publisher_name': publisher_name,
            'name': issue_data.get('volume_name'),  # Series name from issue data
            'start_year': issue_data.get('year')  # Use issue year as fallback for start_year
        }

        # Map to ComicInfo format
        comicinfo_data = comicvine.map_to_comicinfo(issue_data, volume_data)

        # Generate ComicInfo.xml
        comicinfo_xml = generate_comicinfo_xml(comicinfo_data)

        # Add ComicInfo.xml to the CBZ file
        add_comicinfo_to_cbz(file_path, comicinfo_xml)
        from core.database import set_has_comicinfo
        set_has_comicinfo(file_path)

        # Auto-move file if enabled
        new_file_path = None
        try:
            new_file_path = comicvine.auto_move_file(file_path, volume_data, app.config)
        except Exception as move_error:
            app_logger.error(f"Auto-move failed but metadata was added successfully: {str(move_error)}")
            # Continue execution - metadata was added successfully even if move failed

        # Return success with metadata and rename configuration
        # Ensure image_url is a string (Pydantic HttpUrl isn't JSON serializable)
        img_url = issue_data.get('image_url')
        if img_url and not isinstance(img_url, str):
            img_url = str(img_url)

        response_data = {
            "success": True,
            "metadata": comicinfo_data,
            "image_url": img_url,
            "rename_config": _rename_config_for(os.path.dirname(file_path))
        }

        # Add new file path to response if file was moved
        if new_file_path:
            response_data["moved"] = True
            response_data["new_file_path"] = new_file_path
            app_logger.info(f"✅ File moved to: {new_file_path}")

            # Update database caches and file index for the moved file
            log_file_if_in_data(new_file_path)
            invalidate_cache_for_path(os.path.dirname(file_path))
            invalidate_cache_for_path(os.path.dirname(new_file_path))
            update_index_on_move(file_path, new_file_path)

        return jsonify(response_data)

    except Exception as e:
        app_logger.error(f"Error in ComicVine search with selection: {str(e)}")
        app_logger.error(f"Traceback: {traceback.format_exc()}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500
