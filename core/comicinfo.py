import os
import sys
import re
import io
import zipfile
import xml.etree.ElementTree as ET
import defusedxml.ElementTree as SafeET
from concurrent.futures import ThreadPoolExecutor, as_completed
from core.app_logging import app_logger
from core.settings import get_bool, get_setting


#########################
#   Helper Functions    #
#########################

def clean_markdown(md_text: str) -> str:
    """
    Removes all Markdown headings (lines starting with '#'),
    table lines (lines containing '|'), and bold text ('**...**' or '__...__')
    from the given Markdown text.

    :param md_text: The original Markdown text (string).
    :return:        The cleaned text with table lines, bold text, and headers removed.
    """
    # Split into individual lines
    lines = md_text.splitlines()
    cleaned_lines = []

    # Regex to remove bold text (including the bolded content)
    remove_bold_pattern = re.compile(r'(\*\*.*?\*\*)|(__.*?__)')

    for line in lines:
        # Trim leading whitespace to check heading more reliably
        stripped_line = line.lstrip()

        # Skip if it's a heading line (starts with one or more '#')
        if stripped_line.startswith('#'):
            continue

        # Skip if the line looks like a table line (contains '|')
        if '|' in line:
            continue

        # Remove bold text entirely
        line_no_bold = remove_bold_pattern.sub('', line)

        # Append the cleaned line
        cleaned_lines.append(line_no_bold)

    # Join lines back and strip extra whitespace
    return "\n".join(cleaned_lines).strip()


def clean_markdown_list(md_text: str) -> str:
    """
    Removes blocks of text starting with '*List' and any following tables,
    regardless of whether there's a blank line between them.
    
    A table is considered part of '*List' if it directly follows '*List'
    or if there's a blank line in between.

    :param md_text: The original Markdown text (string).
    :return:        The cleaned text with '*List' sections and associated tables removed.
    """
    lines = md_text.splitlines()
    cleaned_lines = []
    removing_list_block = False

    for i, line in enumerate(lines):
        stripped_line = line.lstrip()

        # Detect start of '*List' block
        if stripped_line.startswith('*List'):
            removing_list_block = True
            continue  # Skip this line
        
        # If removing, check for table structure (lines containing '|')
        if removing_list_block:
            # Remove tables (lines containing '|') or blank lines in between
            if stripped_line == "" or '|' in stripped_line:
                continue
            else:
                removing_list_block = False  # Stop removing if normal text appears
        
        # Append the line if it's not part of the removed section
        cleaned_lines.append(line)

    return "\n".join(cleaned_lines).strip()



def get_year_from_file(directory):
    """
    Returns the 4-digit year from the first file (sorted alphanumerically)
    in the given directory. Assumes filenames have a format like:
        
    If no match is found, returns None.
    """
    ignore_list_str = get_setting("IGNORED_FILES")
    # Parse the comma-separated ignore list into a set for faster lookups
    ignore_list = {ignore_name.strip() for ignore_name in ignore_list_str.split(',') if ignore_name.strip()}
    app_logger.info(f"Ignore these files: {ignore_list}")

    # Get all entries from the directory
    entries = os.listdir(directory)
    
    # Filter to include only files, and exclude ignored filenames
    files = [
        f for f in entries 
        if os.path.isfile(os.path.join(directory, f)) and f not in ignore_list
    ]
    
    # If there are no files left after filtering, return None
    if not files:
        return None
    
    # Sort files alphanumerically
    files.sort()
    
    # Take the first file
    first_file = files[0]
    app_logger.info(f"First File: {first_file}")
    
    # Use regex to find a 4-digit year pattern in parentheses
    match = re.search(r'\((\d{4})\)', first_file)
    if match:
        file_year = match.group(1)
        return file_year
    else:
        return None

#########################
#     ZIP Functions     #
#########################

def find_comicinfo_in_zip(zip_ref):
    """Find ComicInfo.xml path in a ZIP, case-insensitive, root-preferred.

    Returns the archive path string or None if not found.
    """
    namelist = zip_ref.namelist()
    nested_match = None
    for name in namelist:
        if os.path.basename(name).lower() == "comicinfo.xml":
            # Root-level (no directory separator) — return immediately
            if "/" not in name and "\\" not in name:
                return name
            # Track first nested match as fallback
            if nested_match is None:
                nested_match = name
    return nested_match


#########################
#     XML Functions     #
#########################

def _sanitize_xml(xml_data: bytes) -> bytes:
    """
    Sanitize XML data by removing/fixing common issues that cause parse errors.

    :param xml_data: Raw XML bytes
    :return: Sanitized XML bytes
    """
    try:
        # Decode to string for manipulation
        xml_str = xml_data.decode('utf-8', errors='ignore')

        # Remove invalid XML characters (control characters except tab, newline, carriage return)
        # Valid XML chars: #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]
        import re
        # This regex removes invalid XML 1.0 characters
        xml_str = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x84\x86-\x9F]', '', xml_str)

        # Fix common XML escape issues
        # First, unescape any already-escaped entities to avoid double-escaping
        xml_str = xml_str.replace('&amp;', '&')
        xml_str = xml_str.replace('&lt;', '<')
        xml_str = xml_str.replace('&gt;', '>')
        xml_str = xml_str.replace('&quot;', '"')
        xml_str = xml_str.replace('&apos;', "'")

        # Now we need to escape only the ampersands that are not part of entity references
        # This is tricky - we'll escape all ampersands except those followed by valid entity patterns
        # Valid entities: &amp; &lt; &gt; &quot; &apos; &#nnn; &#xhh;
        def escape_ampersand(match):
            text = match.group(0)
            # Don't escape if it's already a valid entity reference
            if re.match(r'&(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);', text):
                return text
            return '&amp;'

        # Find all ampersands and escape those that aren't part of entities
        # But to keep it simple and avoid complex regex, let's just escape & that appear in text content
        # We need to be careful not to break existing valid XML structure

        # Split by tags and only fix text content between tags
        parts = re.split(r'(<[^>]+>)', xml_str)
        for i in range(len(parts)):
            # Only process text content (not tags)
            if not parts[i].startswith('<'):
                # Escape special characters in text content
                parts[i] = parts[i].replace('&', '&amp;')
                parts[i] = parts[i].replace('<', '&lt;')
                parts[i] = parts[i].replace('>', '&gt;')

        xml_str = ''.join(parts)

        return xml_str.encode('utf-8')
    except Exception as e:
        app_logger.error(f"Error sanitizing XML: {e}")
        return xml_data  # Return original if sanitization fails


def read_comicinfo_xml(xml_data: bytes) -> dict:
    """
    Parse the raw bytes of a ComicInfo.xml file and return a dictionary
    of element.tag -> element.text for each child node.

    :param xml_data: Bytes of the original ComicInfo.xml content.
    :return:         Dictionary containing the XML tags and their text values.
    """
    try:
        root = SafeET.fromstring(xml_data)
        data = {}

        # Handle both namespaced and non-namespaced XML
        # Remove namespace prefixes from tag names for consistency
        for child in root:
            # Get the tag name without namespace
            tag_name = child.tag.split('}')[-1] if '}' in child.tag else child.tag
            data[tag_name] = child.text if child.text else ""

        return data
    except ET.ParseError as e:
        app_logger.error(f"XML parsing error: {e}")
        # Try to sanitize and parse again
        try:
            app_logger.info("Attempting to sanitize and re-parse XML...")
            sanitized_xml = _sanitize_xml(xml_data)
            root = SafeET.fromstring(sanitized_xml)
            data = {}

            for child in root:
                tag_name = child.tag.split('}')[-1] if '}' in child.tag else child.tag
                data[tag_name] = child.text if child.text else ""

            app_logger.info("Successfully parsed XML after sanitization")
            return data
        except Exception as sanitize_error:
            app_logger.error(f"Failed to parse XML even after sanitization: {sanitize_error}")
            return {}
    except Exception as e:
        app_logger.error(f"Unexpected error parsing ComicInfo.xml: {e}")
        return {}


ZIP_CONTAINER_EXTENSIONS = ('.zip', '.cbz')


def is_zip_container(path: str) -> bool:
    """Whether ComicInfo.xml can be read from, or written to, *path*.

    Every function in this module that touches ComicInfo.xml raises on anything
    else, and the callers that walk a folder pick up ``.cbr`` files too. Asking
    first is not the same as catching the ValueError afterwards: the auto-tag
    loops run the whole folder inside one ``try``, so one RAR aborted the
    remaining files as well -- eleven "Only .zip or .cbz files are supported by
    this function" errors in one reported log, each one a folder abandoned
    part-way.
    """
    return os.path.splitext(path or "")[1].lower() in ZIP_CONTAINER_EXTENSIONS


def read_comicinfo_from_zip(zip_path: str) -> dict:
    """
    Reads ComicInfo.xml from a .zip or .cbz file and returns the parsed data as a dict.
    If ComicInfo.xml does not exist, returns an empty dict.

    :param zip_path: Path to the .zip or .cbz file.
    :return:         Dictionary of ComicInfo.xml data (tags -> text).
    """
    _, ext = os.path.splitext(zip_path)
    if ext.lower() not in ['.zip', '.cbz']:
        raise ValueError("Only .zip or .cbz files are supported by this function.")

    try:
        with zipfile.ZipFile(zip_path, 'r') as z:
            comicinfo_path = find_comicinfo_in_zip(z)
            if comicinfo_path is None:
                return {}
            xml_data = z.read(comicinfo_path)
            return read_comicinfo_xml(xml_data)
    except KeyError:
        return {}


def read_credits(path):
    """The credits stored with a "read" record, and the ComicInfo they came from.

    Returns ``(credits, comic_info)``. ``credits`` always has the keys
    ``writer``, ``penciller``, ``characters`` and ``publisher`` (``''`` when
    unknown), ready to pass to ``core.database.mark_issue_read``.
    ``comic_info`` is the parsed ComicInfo, or None when the file has no
    reader (a ``.cbr``), is missing, or could not be read. It never raises:
    marking an issue read must not depend on its metadata.
    """
    credits = {"writer": "", "penciller": "", "characters": "", "publisher": ""}
    comic_info = None
    try:
        if os.path.exists(path) and path.lower().endswith((".cbz", ".zip")):
            comic_info = read_comicinfo_from_zip(path)
            if comic_info:
                credits = {
                    "writer": comic_info.get("Writer", "") or "",
                    "penciller": comic_info.get("Penciller", "") or "",
                    "characters": comic_info.get("Characters", "") or "",
                    "publisher": comic_info.get("Publisher", "") or "",
                }
    except Exception as e:
        comic_info = None
        app_logger.warning(f"Could not extract ComicInfo.xml metadata: {e}")
    return credits, comic_info


# ---------------------------------------------------------------------------
# "Already tagged?" policy
#
# Notes doubles as the sentinel every auto-tagging path reads to decide whether
# a file has already been tagged by a real provider. A handful of markers are
# written by scrapers whose metadata we do NOT want to preserve -- a file
# carrying only one of those must stay eligible for re-tagging.
#
# There are six independent entry points that make this decision (two in app.py,
# one in models/comicvine.py, three in routes/metadata.py) and no shared choke
# point between them, so the *check* has to be repeated -- but the marker list
# must not be. Add a new exclusion here and every path inherits it.
# ---------------------------------------------------------------------------

UNTRUSTED_NOTES_MARKERS = (
    'Scraped metadata from Amazon',
    'Scraped metadata from Comixology',
)


def has_trusted_notes(notes) -> bool:
    """True when a file's Notes shows it was tagged by a real metadata provider.

    Empty/whitespace Notes means untagged. Notes containing any marker in
    :data:`UNTRUSTED_NOTES_MARKERS` is treated as untagged too, so the file can
    be overwritten with real provider metadata.

    Matching is case-insensitive: these strings come from third-party scrapers
    that don't spell their own product consistently ("Comixology" vs
    "comiXology"), and the cost of a missed match is a file that can never be
    re-tagged.
    """
    text = (notes or '').strip()
    if not text:
        return False
    lowered = text.lower()
    return not any(marker.lower() in lowered for marker in UNTRUSTED_NOTES_MARKERS)


MANUAL_EDIT_NOTES_PREFIX = "Metadata entered manually in CLU"

# ---------------------------------------------------------------------------
# Which provider wrote a file's metadata?
#
# Notes is the only record, and every provider words it differently. This is
# the ONE table that maps that wording to a ProviderType value. Order matters:
# a more specific label must precede one it contains ("ComicVine (Local DB)"
# before "ComicVine", "GCD REST API" before "GCD").
# ---------------------------------------------------------------------------

PROVIDER_NOTES_MARKERS = (
    ('comicvine (local db)', 'comicvine_sqlite'),
    ('comicvine cvdb', 'comicvine_sqlite'),
    ('comicvine', 'comicvine'),
    ('metron', 'metron'),
    ('gcd rest api', 'gcd_api'),
    ('grand comic', 'gcd'),
    ('gcd', 'gcd'),
    ('inducks', 'inducks'),
    ('anilist', 'anilist'),
    ('bedetheque', 'bedetheque'),
    ('mangadex', 'mangadex'),
    ('mangaupdates', 'mangaupdates'),
)

PROVIDER_MANUAL = 'manual'


def provider_from_notes(notes):
    """Return the ProviderType value that wrote ``notes``, or None.

    ``'manual'`` marks a hand-typed file (see :func:`manual_edit_notes`). None
    means untagged, untrusted-scraper or unrecognised -- the file counts as
    having no provider. Only text of the form ``Metadata from <X>`` is read, so
    a provider name inside a free-text note is not mistaken for provenance.
    """
    text = (notes or '').strip()
    if not text or not has_trusted_notes(text):
        return None
    lowered = text.lower()
    if lowered.startswith(MANUAL_EDIT_NOTES_PREFIX.lower()):
        return PROVIDER_MANUAL
    marker = 'metadata from '
    idx = lowered.find(marker)
    if idx < 0:
        return None
    label = lowered[idx + len(marker):]
    for needle, provider in PROVIDER_NOTES_MARKERS:
        if label.startswith(needle):
            return provider
    return None


# The record timestamp the Metron mapper writes into Notes ("... modified
# 2026-11-27 11:52:37.013696-05:00."). Older files carry the ISO "T" form.
_PROVIDER_TIMESTAMP = re.compile(
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*(Z|[+-]\d{2}:?\d{2})?"
)
_NOTES_MODIFIED = re.compile(r"\bmodified\s+(" + _PROVIDER_TIMESTAMP.pattern + ")")


def parse_provider_timestamp(text):
    """Parse a provider's ``modified`` timestamp into an aware datetime, or None.

    A timestamp with no offset is read as UTC. Never raises: this is a change
    token read from files and API rows, and an unreadable one means "unknown".
    """
    from datetime import datetime, timezone

    match = _PROVIDER_TIMESTAMP.search(str(text or ""))
    if not match:
        return None
    stamp, offset = match.group(1), match.group(2) or ""
    if offset == "Z":
        offset = "+00:00"
    elif offset and ":" not in offset:
        offset = f"{offset[:3]}:{offset[3:]}"
    try:
        parsed = datetime.fromisoformat(stamp.replace(" ", "T") + offset)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def notes_modified(notes):
    """The provider record's ``modified`` time a file's Notes was written from.

    None when the Notes carries no stamp ("modified Unknown", a file tagged
    before the stamp existed) or one that cannot be read.
    """
    match = _NOTES_MODIFIED.search(str(notes or ""))
    if not match:
        return None
    return parse_provider_timestamp(match.group(1))


# ComicVine issue ids as taggers write them. Web is the strongest signal; the
# explicit ComicVine forms in Notes are CLU's own urn ("[Issue ID 4000-N]
# urn:comicvine:4000-N") and ComicTagger's older "[CVDB N]". A bare "Issue ID:
# N" is read only when provider_from_notes says ComicVine wrote the Notes --
# Metron and GCD write the same words with their own ids.
_CV_WEB_RE = re.compile(r"comicvine\.gamespot\.com/[^\s]*?4000-(\d+)", re.I)
_CV_URN_RE = re.compile(r"urn:comicvine:4000-(\d+)|\[CVDB\s*(\d+)\]", re.I)
_COMICVINE_PROVIDERS = ("comicvine", "comicvine_sqlite")

# The one Notes -> issue-id parser, shared by the metadata backfill and the
# reading-list matcher.
_NOTES_ISSUE_ID = re.compile(r"Issue ID:\s*([A-Za-z0-9_\-]+)")
_METRON_URL_ID = re.compile(r"/issue/(\d+)")


def extract_issue_id(provider, info):
    """The provider's own issue id for a file, from what the file already says.

    ``info`` is a ComicInfo dict (``MetronId``, ``Notes``). Returns a string,
    or None when the file carries no id for that provider.
    """
    if provider == "metron":
        mid = str(info.get("MetronId") or "").strip()
        if mid.isdigit() and int(mid) > 0:
            return mid
    notes = str(info.get("Notes") or "")
    m = _NOTES_ISSUE_ID.search(notes)
    if m:
        return m.group(1)
    if provider == "metron":
        m = _METRON_URL_ID.search(notes)
        if m:
            return m.group(1)
    return None


def comicvine_issue_id(web=None, notes=None):
    """The ComicVine issue id a ComicInfo.xml records, or None.

    "Issue ID: N" alone is not enough: Metron, GCD and ComicTagger-from-Metron
    write the same words with their own ids, and a merged or hand-edited Notes
    can mention ComicVine anywhere. It counts only when
    :func:`provider_from_notes` -- the one Notes-to-provider table -- says the
    Notes were written by ComicVine.
    """
    m = _CV_WEB_RE.search(web or "")
    if m:
        return int(m.group(1))
    notes = notes or ""
    m = _CV_URN_RE.search(notes)
    if m:
        return int(m.group(1) or m.group(2))
    provider = provider_from_notes(notes)
    if provider in _COMICVINE_PROVIDERS:
        raw = extract_issue_id(provider, {"Notes": notes}) or ""
        m = re.fullmatch(r"(?:4000-)?(\d+)", raw)
        if m and int(m.group(1)) > 0:
            return int(m.group(1))
    return None


def manual_edit_notes(today=None) -> str:
    """Notes stamp for a file whose metadata a user typed in by hand.

    Unlike generate_comicinfo_xml's refusal to invent Notes, this provenance is
    known: the user wrote it. The stamp is a trusted Notes value (see
    has_trusted_notes), so the auto-tag sweeps leave a hand-tagged one-off alone
    instead of overwriting it with a provider's guess.
    """
    from datetime import date
    return f"{MANUAL_EDIT_NOTES_PREFIX} on {(today or date.today()).isoformat()}."


# What a provider is called in the Notes stamp CLU writes when the USER says
# which provider tagged a file. Each label must round-trip through
# provider_from_notes (a test asserts it for every entry).
NOTES_LABELS = {
    'metron': 'Metron',
    'comicvine': 'ComicVine',
    'comicvine_sqlite': 'ComicVine (Local DB)',
    'gcd': 'GCD (Grand Comics Database)',
    'gcd_api': 'GCD REST API',
    'inducks': 'INDUCKS',
    'anilist': 'AniList',
    'bedetheque': 'Bedetheque',
    'mangadex': 'MangaDex',
    'mangaupdates': 'MangaUpdates',
}
SETTABLE_PROVIDERS = tuple(NOTES_LABELS) + (PROVIDER_MANUAL,)


def notes_for_provider(provider, existing_notes=None, today=None):
    """The Notes value that makes a file read as tagged by ``provider``.

    Used when a file's provider is Unknown and the user supplies it. Provenance
    lives only in Notes (the scanner re-derives ``ci_provider`` from it on every
    scan), so recording it anywhere else would be undone by the next rescan.

    Free-text Notes are kept after the stamp rather than destroyed. A scraper
    marker (:data:`UNTRUSTED_NOTES_MARKERS`) is dropped: that Notes is exactly
    what the auto-taggers are allowed to overwrite.

    Raises ValueError for a provider outside :data:`SETTABLE_PROVIDERS`.
    """
    from datetime import date
    if provider == PROVIDER_MANUAL:
        return manual_edit_notes(today)
    if provider not in NOTES_LABELS:
        raise ValueError(f"unknown provider: {provider}")
    stamp = (f"Metadata from {NOTES_LABELS[provider]}. "
             f"Provider set manually in CLU on {(today or date.today()).isoformat()}.")
    existing = (existing_notes or '').strip()
    if existing and has_trusted_notes(existing):
        return f"{stamp} {existing}"
    return stamp


def update_comicinfo_xml(xml_data: bytes, updates: dict, drop_empty: bool = False) -> bytes:
    """
    Given the raw bytes of a ComicInfo.xml file (xml_data) and a dict (updates),
    parse and update the specified tags, then return the updated XML as bytes.

    :param xml_data:   Bytes of the original ComicInfo.xml content.
    :param updates:    Dict of XML tag -> new value, e.g. {'Title': 'My New Title'}.
    :param drop_empty: When True, a None or blank value removes the tag instead of
                       writing an empty element, and existing tags are matched by
                       local name so a namespaced source is edited in place rather
                       than gaining a duplicate. Used by the hand-editing route;
                       the default keeps the long-standing behaviour.
    :return:           Updated XML bytes.
    """
    try:
        root = SafeET.fromstring(xml_data)
    except ET.ParseError as e:
        app_logger.error(f"XML parsing error in update_comicinfo_xml: {e}")
        app_logger.info("Attempting to sanitize XML before updating...")
        try:
            sanitized_xml = _sanitize_xml(xml_data)
            root = SafeET.fromstring(sanitized_xml)
            app_logger.info("Successfully parsed XML after sanitization")
        except Exception as sanitize_error:
            app_logger.error(f"Failed to parse XML even after sanitization: {sanitize_error}")
            raise  # Re-raise to let caller handle it

    if drop_empty:
        def _local(tag):
            return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else tag

        for tag, new_value in updates.items():
            matches = [child for child in root if _local(child.tag) == tag]
            text = None if new_value is None else str(new_value).strip()
            if not text:
                for child in matches:
                    root.remove(child)
                continue
            if matches:
                matches[0].text = text
                for extra in matches[1:]:
                    root.remove(extra)
            else:
                ET.SubElement(root, tag).text = text

        ET.indent(root)
        return ET.tostring(root, encoding='utf-8', xml_declaration=True)

    # Update or add the specified tags
    for tag, new_value in updates.items():
        elem = root.find(tag)
        if elem is not None:
            elem.text = new_value
        else:
            ET.SubElement(root, tag).text = new_value

    # Convert the updated XML back into bytes (with XML declaration)
    updated_xml_bytes = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    return updated_xml_bytes


def merge_comicinfo_bytes(new_xml: bytes, existing_xml=None) -> bytes:
    """Carry forward ComicInfo tags that only the file's current XML has.

    Provider metadata is written by rebuilding ComicInfo.xml from scratch, so any
    tag the new provider did not supply used to be destroyed -- re-tagging a
    GCD-sourced file with ComicVine wiped its Genre, because ComicVine has no
    genre data at all.

    Tags present in ``new_xml`` always win, including when their value differs.
    Only tags that are absent there are copied over from ``existing_xml``.

    This merges XML rather than the metadata dict on purpose: fields outside the
    generate_comicinfo_xml allowlists (Format, Tags, GTIN, BlackAndWhite, Review
    and the <Pages> bookmark block) survive re-tagging as well.

    :param new_xml:      Freshly generated ComicInfo.xml bytes.
    :param existing_xml: The archive's current ComicInfo.xml bytes, or None.
    :return:             Merged XML bytes; ``new_xml`` unchanged on any problem.
    """
    if not existing_xml:
        return new_xml

    import copy

    try:
        new_root = SafeET.fromstring(new_xml)
    except Exception as e:
        app_logger.warning(f"merge_comicinfo_bytes: new XML unparseable, not merging: {e}")
        return new_xml

    try:
        old_root = SafeET.fromstring(existing_xml)
    except ET.ParseError:
        try:
            old_root = SafeET.fromstring(_sanitize_xml(existing_xml))
        except Exception as e:
            # A corrupt existing file must never block writing good metadata.
            app_logger.warning(f"merge_comicinfo_bytes: existing XML unparseable, not merging: {e}")
            return new_xml
    except Exception as e:
        app_logger.warning(f"merge_comicinfo_bytes: existing XML unreadable, not merging: {e}")
        return new_xml

    def _local(tag):
        # ComicInfo.xml is written without namespaces on purpose (ComicRack
        # chokes on them), so strip any the source file carried rather than
        # re-serializing a carried tag as ns0:Genre.
        return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else tag

    present = {_local(child.tag) for child in new_root}
    carried = []
    for child in old_root:
        tag = _local(child.tag)
        if tag in present:
            continue
        # Skip empty placeholders so a blank old tag can't shadow nothing useful.
        if not (child.text or '').strip() and len(child) == 0:
            continue
        carried_child = copy.deepcopy(child)
        carried_child.tag = tag
        for sub in carried_child.iter():
            sub.tag = _local(sub.tag)
        new_root.append(carried_child)
        present.add(tag)
        carried.append(tag)

    if not carried:
        return new_xml

    app_logger.info(f"merge_comicinfo_bytes: preserved existing tags {', '.join(carried)}")
    ET.indent(new_root)
    return ET.tostring(new_root, encoding='utf-8', xml_declaration=True)


def fill_blank_comicinfo_bytes(existing_xml: bytes, new_xml: bytes):
    """The inverse of :func:`merge_comicinfo_bytes`: the file's own values win.

    Starts from ``existing_xml`` and copies in only the tags that are absent or
    blank there and non-blank in ``new_xml``. A value the user changed by hand
    (a cover date, a rewritten summary) is therefore never touched. ``Notes`` is
    never filled -- it is the provenance record and the existing one stays.

    :return: ``(xml_bytes, filled_tags)``. ``existing_xml`` is returned
             unchanged with ``[]`` when nothing was filled or either side cannot
             be parsed -- a failed backfill must be a no-op, never a rewrite.
    """
    if not existing_xml or not new_xml:
        return existing_xml, []
    try:
        old_root = SafeET.fromstring(existing_xml)
        new_root = SafeET.fromstring(new_xml)
    except Exception as e:
        app_logger.warning(f"fill_blank_comicinfo_bytes: XML unparseable, not filling: {e}")
        return existing_xml, []

    def _local(tag):
        return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else tag

    def _blank(el):
        return not (el.text or '').strip() and len(el) == 0

    import copy
    have = {}
    for child in old_root:
        have.setdefault(_local(child.tag), child)

    filled = []
    for child in new_root:
        tag = _local(child.tag)
        if tag == 'Notes' or _blank(child):
            continue
        current = have.get(tag)
        if current is not None and not _blank(current):
            continue
        new_child = copy.deepcopy(child)
        for sub in new_child.iter():
            sub.tag = _local(sub.tag)
        if current is not None:
            old_root.remove(current)
        old_root.append(new_child)
        have[tag] = new_child
        filled.append(tag)

    if not filled:
        return existing_xml, []
    for el in old_root.iter():
        el.tag = _local(el.tag)
    ET.indent(old_root)
    return ET.tostring(old_root, encoding='utf-8', xml_declaration=True), filled


def _as_text(val):
    """Normalize a metadata value to ComicInfo text, or None/'' if it has none.

    Providers hand credits/characters through as either a pre-joined string or a
    list; ComicInfo wants comma-separated text either way. Without this a list
    would serialize as its Python repr, e.g. ``['Alan Moore', 'Dave Gibbons']``.
    """
    if val is None:
        return None
    if isinstance(val, (list, tuple, set)):
        # ComicInfo expects comma-separated for multi-credits
        return ", ".join(str(x) for x in val if x is not None and str(x).strip())
    return str(val)


def generate_comicinfo_xml(issue_data) -> bytes:
    """Build a ComicInfo.xml that ComicRack will actually read.

    - No XML namespaces
    - UTF-8 bytes with an XML declaration
    - Elements only written when there is a non-empty value
    - Numeric fields emitted as integers-as-text

    This is the single writer for every provider path. It used to be two
    near-duplicates (routes/metadata.py and models/comicvine.py) that drifted,
    so a field added to one was silently dropped by the other.

    The tag list here is an explicit allowlist: a field a provider maps but that
    has no ``add()`` line below is computed and then discarded. Anything the
    caller does not supply is preserved from the file's current XML separately,
    by :func:`merge_comicinfo_bytes`.

    Every numeric coercion is guarded. Providers really do return values like a
    Volume of "v2", and most callers have no try/except of their own.
    """
    root = ET.Element("ComicInfo")  # IMPORTANT: no xmlns/xsi attributes

    def add(tag, value):
        val = _as_text(value)
        # An empty list normalizes to "" and a whitespace-only value to blank;
        # neither should produce a tag.
        if val and val.strip():
            ET.SubElement(root, tag).text = val

    # --- Identity -----------------------------------------------------------
    add("Title", issue_data.get("Title"))
    add("Series", issue_data.get("Series"))

    # Number: whole numbers lose leading zeros, decimals keep their original
    # formatting ("012.1" stays "012.1"), and a trailing .0 is dropped.
    num = issue_data.get("Number")
    if num is not None and str(num).strip():
        num_str = str(num).strip()
        try:
            if num_str.replace(".", "", 1).isdigit():
                if "." in num_str:
                    num_val = float(num_str)
                    add("Number", str(int(num_val)) if num_val == int(num_val) else num_str)
                else:
                    add("Number", str(int(num_str)))
            else:
                add("Number", num_str)
        except (ValueError, TypeError):
            # str.isdigit() is True for characters int()/float() reject ("²")
            add("Number", num_str)

    if issue_data.get("Count") not in (None, ""):
        try:
            add("Count", str(int(issue_data["Count"])))
        except (ValueError, TypeError):
            add("Count", issue_data["Count"])

    vol = issue_data.get("Volume")
    if vol is not None and str(vol).strip():
        try:
            add("Volume", str(int(vol)))
        except (ValueError, TypeError):
            add("Volume", vol)

    add("Summary", issue_data.get("Summary"))

    # --- Dates --------------------------------------------------------------
    # Truthiness guards on purpose: a Year or Day of 0 carries no information.
    if issue_data.get("Year"):
        try:
            add("Year", str(int(issue_data["Year"])))
        except (ValueError, TypeError):
            pass
    if issue_data.get("Month"):
        try:
            m = int(issue_data["Month"])
            if 1 <= m <= 12:
                add("Month", str(m))
        except (ValueError, TypeError):
            pass
    if issue_data.get("Day"):
        try:
            d = int(issue_data["Day"])
            if 1 <= d <= 31:
                add("Day", str(d))
        except (ValueError, TypeError):
            pass

    # --- Credits ------------------------------------------------------------
    add("Writer", issue_data.get("Writer"))
    add("Penciller", issue_data.get("Penciller"))
    add("Inker", issue_data.get("Inker"))
    add("Colorist", issue_data.get("Colorist"))
    add("Letterer", issue_data.get("Letterer"))
    add("CoverArtist", issue_data.get("CoverArtist"))
    add("Editor", issue_data.get("Editor"))
    add("Translator", issue_data.get("Translator"))

    add("Publisher", issue_data.get("Publisher"))

    # --- Content ------------------------------------------------------------
    add("Genre", issue_data.get("Genre"))
    add("Characters", issue_data.get("Characters"))
    add("Teams", issue_data.get("Teams"))
    add("Locations", issue_data.get("Locations"))
    add("StoryArc", issue_data.get("StoryArc"))
    add("AlternateSeries", issue_data.get("AlternateSeries"))
    add("AgeRating", issue_data.get("AgeRating"))

    # ComicRack likes LanguageISO, e.g. 'en'
    add("LanguageISO", issue_data.get("LanguageISO") or "en")

    # via float() so a provider's "24.0" survives as 24 instead of being dropped
    if issue_data.get("PageCount"):
        try:
            add("PageCount", str(int(float(issue_data["PageCount"]))))
        except (ValueError, TypeError):
            pass

    # ComicRack expects "Yes", "No" or "YesAndRightToLeft". Every manga-aware
    # provider sets this explicitly, so defaulting to "No" never mislabels.
    add("Manga", issue_data.get("Manga") or "No")

    add("Web", issue_data.get("Web"))
    add("MetronId", issue_data.get("MetronId"))

    # No fallback string here on purpose. A serializer cannot know a file's
    # provenance, and Notes doubles as the "already tagged, skip this file"
    # sentinel several callers read -- inventing one would both mislabel the
    # source and make every file it touches permanently un-retaggable.
    add("Notes", issue_data.get("Notes"))

    # Pretty-print and serialize as UTF-8 BYTES (not a Python str)
    ET.indent(root)  # Python 3.9+
    tree = ET.ElementTree(root)
    buf = io.BytesIO()
    tree.write(buf, encoding="utf-8", xml_declaration=True)
    return buf.getvalue()  # BYTES


def update_comicinfo_in_zip(zip_path: str, updates: dict, drop_empty: bool = False):
    """
    Updates the 'ComicInfo.xml' entry in a ZIP or CBZ without extracting
    all files to disk. Internally, this still rebuilds the ZIP because
    in-place edits aren't supported by the ZIP format.

    If the archive has no ComicInfo.xml, a fresh one is created at the
    root containing only the provided tags.

    :param zip_path:   Path to the .zip or .cbz file.
    :param updates:    Dict of XML tag -> new value, e.g. {'Title': 'Updated Title'}.
    :param drop_empty: Passed to update_comicinfo_xml: blank values remove tags.
    """
    _, ext = os.path.splitext(zip_path)
    if ext.lower() not in ['.zip', '.cbz']:
        raise ValueError("Only .zip or .cbz files are supported by this function.")

    from helpers import open_zip_for_write

    # open_zip_for_write assembles the archive on a local volume and moves it
    # into place (never seeking the data mount, which can raise
    # "OSError: [Errno 29] Illegal seek" on mergerfs/network/FUSE), then matches
    # parent-folder permissions. The source is read and closed inside — before
    # the move.
    with open_zip_for_write(zip_path) as new_zip:
        with zipfile.ZipFile(zip_path, 'r') as old_zip:
            comicinfo_path = find_comicinfo_in_zip(old_zip)

            for item in old_zip.infolist():
                if comicinfo_path and item.filename == comicinfo_path:
                    # 1. Read the XML data from the old zip
                    xml_data = old_zip.read(item.filename)

                    # 2. Pass it to our separate function for updates
                    updated_xml_data = update_comicinfo_xml(xml_data, updates, drop_empty)

                    # 3. Write the updated file into the new zip
                    new_zip.writestr(item, updated_xml_data)
                else:
                    # Copy all other files as-is
                    new_zip.writestr(item, old_zip.read(item.filename))

            if comicinfo_path is None:
                empty_xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo/>'
                new_xml = update_comicinfo_xml(empty_xml, updates, drop_empty)
                new_zip.writestr('ComicInfo.xml', new_xml)


def bulk_update_comicinfo_in_zips(items, progress_callback=None, max_workers=4):
    """Run update_comicinfo_in_zip in parallel across many CBZ files.

    :param items: Iterable of (zip_path, updates_dict) tuples. Paths must be
                  distinct — parallel calls on the same file would race on the
                  final move into place.
    :param progress_callback: Optional callable(completed_count, total, path, error)
                              invoked once per file as it finishes. `error` is
                              None on success, an Exception otherwise.
    :param max_workers: Hard cap on concurrent workers. Actual worker count is
                        min(max_workers, len(items)).
    """
    items = list(items)
    total = len(items)
    if total == 0:
        return

    worker_count = min(max_workers, max(1, total))

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(update_comicinfo_in_zip, path, updates): path
            for path, updates in items
        }
        for i, future in enumerate(as_completed(futures), start=1):
            path = futures[future]
            try:
                future.result()
                err = None
            except Exception as e:
                err = e
                app_logger.error(f"Failed to update ComicInfo in {path}: {e}")
            if progress_callback is not None:
                try:
                    progress_callback(i, total, path, err)
                except Exception as cb_err:
                    app_logger.error(f"progress_callback failed for {path}: {cb_err}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        app_logger.error("No directory provided!")
    else:
        directory = sys.argv[1]
    
    # Get the year from first file
    file_year = get_year_from_file(directory)
    app_logger.info(f"Year from First File is: {file_year}")
    
    # Loop over all files in the specified directory.
    # For each .zip or .cbz, read the current info and update it.
    for filename in os.listdir(directory):
        if filename.lower().endswith(('.zip', '.cbz')):
            comic_path = os.path.join(directory, filename)

            # 1) Read the current ComicInfo.xml data
            info_before = read_comicinfo_from_zip(comic_path)
            app_logger.info(f"Processing: {filename}")
            comments = info_before.get("Comments", "Not found")
            volume = file_year
            app_logger.info("Before update:")
            app_logger.info(f"Comments: {comments}")
            app_logger.info(f"Volume: {volume}")

            # 2) If you want to mix in existing fields (e.g., partially preserve "Comments"),
            #    you can incorporate them here. For example, to keep old Comments + new:
            # xml_updates["Comments"] = (
            #     info_before.get("Comments", "") + "\n---\n" + "Your appended text"
            # )

            # Or if you wanted to apply clean_markdown() on the existing Comments:
            # if "Comments" in info_before:
            #     old_comments = info_before["Comments"]
            #     xml_updates["Comments"] = clean_markdown(old_comments)
            #################################################################################
            # Any fields you want to update go in this dictionary
            # e.g., you could replace "Comments" with a new cleaned markdown,
            # change "Volume" values, or anything else the ComicInfo.xml has.    
                    
            # Initialize xml_updates
            xml_updates = {}

            # Update xml_updates based on settings
            if get_bool("XML_YEAR"):
                xml_updates["Volume"] = file_year

            xml_list = get_bool("XML_LIST")
            if get_bool("XML_MARKDOWN") and not xml_list:
                xml_updates["Comments"] = clean_markdown(comments)
            elif xml_list:
                xml_updates["Comments"] = clean_markdown_list(comments)

            # 3) Update the CBZ with new values
            update_comicinfo_in_zip(comic_path, xml_updates)
            
            # 4) Read again to verify
            info_after = read_comicinfo_from_zip(comic_path)
            comments = info_after.get("Comments", "")
            volume = info_after.get("Volume", "")
            app_logger.info("After update:")
            app_logger.info(f"Comments: {comments}")
            app_logger.info(f"Volume: {volume}")
            app_logger.info("-" * 50)

    app_logger.info("\nAll .cbz/.zip files in the directory have been processed.")
