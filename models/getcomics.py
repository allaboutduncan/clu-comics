"""
GetComics.org search and download functionality.
Uses cloudscraper to bypass Cloudflare protection.
"""
import re

import cloudscraper
from bs4 import BeautifulSoup
from dataclasses import dataclass, field
import logging
import sqlite3

import threading
import time

import requests

from core.app_logging import app_logger
from core.download_utils import (
    is_cloudflare_challenge as _is_cloudflare_challenge,
    close_quietly,
    replace_session,
    note_provider_rate_limited,
    provider_cooldown_remaining,
)
from core import flaresolverr
from core.search_pacer import SearchPacer, retry_after_seconds

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# DATA CLASSES — Structured representations for parsing and scoring
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ComicTitle:
    """Parsed structure of a GetComics result title."""
    name: str = ""
    issue: str | None = None
    issue_range: tuple[int, int] | None = None  # (start, end)
    year: int | None = None
    publication_year: int | None = None
    volume: int | None = None
    is_annual: bool = False
    is_quarterly: bool = False
    is_arc: bool = False
    arc_name: str | None = None
    format_variants: list[str] = field(default_factory=list)
    is_multi_series: bool = False
    is_range_pack: bool = False
    has_tpb_in_pack: bool = False
    is_bulk_pack: bool = False
    remaining: str = ""  # text after series name (populated during scoring)


@dataclass
class ComicScore:
    """Result of scoring a ComicTitle against search criteria."""
    score: int = 0
    range_contains_target: bool = False
    series_match: bool = False
    sub_series_type: str | None = None  # 'variant', 'arc', 'different_edition', None
    variant_accepted: bool = False
    detected_variant: str | None = None
    used_the_swap: bool = False  # matched using "The " prefix swap
    remaining_is_different_series: bool = False
    year_in_series_name: bool = False  # year-labeled edition (e.g., "2025 Annual")
    issue_matched: bool = False  # target issue number positively confirmed in title
    # The title carries a year that fits the wanted issue or its volume. An
    # undated title is False: it says nothing about which volume it is (#876).
    year_matched: bool = False
    # No issue number in the title, but it qualifies as a one-shot posted under
    # its name alone (see _is_unnumbered_oneshot). The only way a title without
    # issue evidence can reach ACCEPT.
    unnumbered_oneshot: bool = False


@dataclass
class SearchCriteria:
    """Search parameters for matching a comic title."""
    series_name: str = ""
    issue_number: str = ""
    year: int | None = None
    series_volume: int | None = None
    volume_year: int | None = None
    publisher_name: str | None = None
    accept_variants: list[str] = field(default_factory=list)
    # True when the series' "issues" are collected volumes (TPB, HC, Omnibus):
    # the title must then name a collected edition. None means not known, and
    # is scored as a series of single issues.
    collected_series: bool | None = None


# ─────────────────────────────────────────────────────────────────────────────
# SCORING HELPERS — Pure functions for structured scoring
# ─────────────────────────────────────────────────────────────────────────────

def _as_year(value) -> int | None:
    """A year as an int, or None when there is none to read."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def search_criteria(
    series_name: str,
    issue_number: str,
    year: int | None,
    series_volume: int | None = None,
    volume_year: int | None = None,
    publisher_name: str | None = None,
    accept_variants: list | None = None,
    collected_series: bool | None = None,
) -> SearchCriteria:
    """Build a SearchCriteria from individual parameters.

    Years are compared as numbers throughout the scorer, so one handed over as
    text ("2026", from a query string or a database TEXT column) is converted
    here: left as a string it never equalled a year read from a title, and the
    issue-year match silently fell back to the weaker volume-year one (#876).
    """
    return SearchCriteria(
        series_name=series_name,
        issue_number=str(issue_number),
        year=_as_year(year),
        series_volume=series_volume,
        volume_year=_as_year(volume_year),
        publisher_name=publisher_name,
        accept_variants=list(accept_variants) if accept_variants else [],
        collected_series=collected_series,
    )


def _range_contains_target(issue_range_str: str, target_start: int, target_end: int) -> bool:
    """
    Check if a stored issue_range string (e.g. '(2, 5)') overlaps with [target_start, target_end].
    Used for in-memory filtering of range packs after the SQL query returns.
    """
    import ast
    try:
        r_start, r_end = ast.literal_eval(issue_range_str)
        return r_start <= target_start <= r_end or r_start <= target_end <= r_end
    except (ValueError, SyntaxError, TypeError):
        return False


def _detect_range_ends_on_target(title_lower: str, issue_num: str) -> bool:
    """
    Detect if title has a range that ENDS exactly on the target issue.
    When true, the result is a bulk pack ending on that issue → immediate -100.
    Does NOT match ranges that merely contain the target (use _detect_range_contains_target).
    """
    try:
        target_n = float(issue_num) if issue_num.replace('.', '', 1).isdigit() else -1
    except ValueError:
        target_n = -1
    if target_n == -1:
        return False

    # Pattern: " + TPBs (year-year)" at end
    tpbs_match = re.search(r'\s*\+\s*tpbs?\s*\(\d{4}[-\u2013\u2014]\d{4}\)\s*$', title_lower)
    if tpbs_match:
        before_tpbs = title_lower[:tpbs_match.start()]
        range_match = re.search(r'(\d+)\s*[-\u2013\u2014]\s*(\d+)(?:\s*\+\s*tpbs|$)', before_tpbs)
        if range_match:
            r_start, r_end = int(range_match.group(1)), int(range_match.group(2))
            if r_start <= target_n <= r_end and r_end == target_n:
                return True

    # Simple "#N-M" or "Issues N-M" without TPBs
    simple = re.search(r'#(\d+)\s*[-\u2013\u2014]\s*(\d+)', title_lower)
    if not simple:
        simple = re.search(r'\bissues?\s*(\d+)\s*[-\u2013\u2014]\s*(\d+)', title_lower, re.IGNORECASE)
    if simple:
        r_start, r_end = int(simple.group(1)), int(simple.group(2))
        if r_start <= target_n <= r_end and r_end == target_n:
            return True

    return False


def _detect_range_contains_target(title_lower: str, issue_num: str) -> bool:
    """
    Detect if title contains an issue range that includes the target issue.
    Returns True if range contains target (FALLBACK candidate).
    Returns False otherwise.
    """
    issue_str = issue_num
    issue_n = issue_str.lstrip('0') or '0'
    try:
        target_n = float(issue_n) if issue_n.replace('.', '', 1).isdigit() else -1
    except ValueError:
        target_n = -1

    # Pattern: " + TPBs (year-year)" at end
    tpbs_match = re.search(r'\s*\+\s*tpbs?\s*\(\d{4}[-\u2013\u2014]\d{4}\)\s*$', title_lower)
    if tpbs_match:
        before_tpbs = title_lower[:tpbs_match.start()]
        range_match = re.search(r'(\d+)\s*[-\u2013\u2014]\s*(\d+)(?:\s*\+\s*tpbs|$)', before_tpbs)
        if range_match:
            r_start, r_end = int(range_match.group(1)), int(range_match.group(2))
            if target_n != -1 and r_start <= target_n <= r_end:
                if r_end == target_n:
                    # Range ends on target — bulk pack ending on that issue
                    return True
                return True
        # Standalone number before "+ TPBs"
        standalone = re.search(r'\+\s*(\d+)(?:\s*\+\s*tpbs|$)', before_tpbs)
        if standalone and int(standalone.group(1)) == target_n:
            return False  # Not a range

    # Simple "#N-M" or "Issues N-M" without TPBs
    simple = re.search(r'#(\d+)\s*[-\u2013\u2014]\s*(\d+)', title_lower)
    if not simple:
        simple = re.search(r'\bissues?\s*(\d+)\s*[-\u2013\u2014]\s*(\d+)', title_lower, re.IGNORECASE)
    if simple:
        r_start, r_end = int(simple.group(1)), int(simple.group(2))
        if target_n != -1 and r_start <= target_n <= r_end:
            if r_end == target_n:
                return True  # bulk pack ending on target
            return True

    return False


def _keyword_plurals(kw: str) -> list[str]:
    """Plural spellings of a variant/publication keyword (#554).

    GetComics titles use both: "Batman Annual #1" and "Supergirl #1 – 80 +
    Annuals". Keywords that don't end in a letter ("o.s.") have none.
    """
    kw = kw.lower()
    if not kw[-1:].isalpha():
        return []
    if kw.endswith('y') and kw[-2:-1] not in ('', 'a', 'e', 'i', 'o', 'u'):
        return [kw[:-1] + 'ies']                      # quarterly -> quarterlies
    if kw.endswith(('s', 'x', 'ch', 'sh')):
        return [kw + 'es']                            # omnibus -> omnibuses
    return [kw + 's']                                 # annual -> annuals


def _keyword_pattern(kw: str) -> str:
    """Regex alternation matching ``kw`` in its singular or plural form.

    Callers keep their own boundary guards around it, so matching the plural
    widens nothing else: "Chaos" still does not contain "os".
    """
    forms = sorted([kw.lower()] + _keyword_plurals(kw), key=len, reverse=True)
    return '(?:' + '|'.join(re.escape(f) for f in forms) + ')'


def _is_publication_addon(text: str, match: re.Match) -> bool:
    """True if a publication-type keyword is tacked onto a run of regular issues.

    "Supergirl #1 – 80 + Annuals" is the main series with its annuals thrown
    in, so it is a range pack of Supergirl -- not the annual series, which
    "Batman Annual #1 – 5" is. The difference is a "+" or "&" joining the
    keyword to an issue number or range that comes before it.
    """
    before = text[:match.start()]
    return (bool(re.search(r'[+&]\s*$', before))
            and bool(re.search(r'(?:#|\bissues?\s*)\d', before, re.IGNORECASE)))


def _find_sub_series_keyword(text: str, keywords: list[str]) -> str | None:
    """The first variant keyword in ``text`` that makes the result a sub-series.

    A publication type joined on as an add-on ("#1 – 80 + Annuals") does not:
    see :func:`_is_publication_addon`.
    """
    pub_types = set(get_publication_types())
    for kw in keywords:
        pattern = rf'(?<![a-zA-Z]){_keyword_pattern(kw)}(?![a-zA-Z])'
        for m in re.finditer(pattern, text, re.IGNORECASE):
            if kw in pub_types and _is_publication_addon(text, m):
                continue
            return kw
    return None


def _score_series_match(
    title_lower: str,
    title_normalized: str,
    search: SearchCriteria,
) -> tuple[int, bool, str | None, str, bool, str | None]:
    """
    Score series name match and detect sub-series type.

    Returns:
        (score_delta, series_match, sub_series_type, remaining,
         used_the_swap, detected_variant)
    """
    series_lower = search.series_name.lower()
    VARIANT_KEYWORDS = get_variant_types()
    score_delta = 0
    series_match = False
    sub_series_type = None
    remaining = ""
    used_the_swap = False
    detected_variant = None

    # Build series name variants to try matching
    # Include separator-normalized versions so "Series: The Sub" matches "Series – Sub"
    series_sep_norm = _normalize_separators(series_lower)
    title_sep_norm = _normalize_separators(title_lower)

    series_starts = [series_lower]
    if series_lower.startswith('the '):
        series_starts.append(series_lower[4:])
    else:
        series_starts.append('the ' + series_lower)

    series_normalized = series_lower.replace('&', '+').replace('/', '+').replace(' and ', ' + ')
    if series_normalized != series_lower and series_normalized not in series_starts:
        series_starts.append(series_normalized)

    # Add separator-normalized series variants
    if series_sep_norm != series_lower and series_sep_norm not in series_starts:
        series_starts.append(series_sep_norm)
    if series_sep_norm.startswith('the '):
        sep_norm_no_the = series_sep_norm[4:]
        if sep_norm_no_the not in series_starts:
            series_starts.append(sep_norm_no_the)

    # A series named after a keyword ("Batman Annual") also matches a title
    # using the plural ("Batman Annuals #1 – 5"). Tried first: the singular is
    # a prefix of the plural and would leave a stray "s" behind.
    for kw in VARIANT_KEYWORDS:
        if re.search(rf'(?<![a-z]){re.escape(kw)}$', series_lower):
            stem = series_lower[:-len(kw)]
            series_starts[:0] = [stem + plural for plural in _keyword_plurals(kw)]
            break

    for start in series_starts:
        for check_title in (title_lower, title_normalized, title_sep_norm):
            if check_title.startswith(start):
                remaining = check_title[len(start):].strip()
                if series_lower.startswith('the ') and start == series_lower[4:]:
                    used_the_swap = True
                sub_series_type, detected_variant = _classify_remaining(
                    remaining, series_lower, VARIANT_KEYWORDS)
                series_match = True
                break
        if series_match:
            break
        # Brand era fallback
        if series_has_same_brand(search.series_name, title_lower, search.publisher_name):
            brands = get_brand_keywords(search.publisher_name)
            for brand in brands:
                if brand in series_lower and brand in title_lower:
                    series_base = series_lower.replace(brand, '').strip()
                    if series_base and title_lower.startswith(series_base):
                        series_match = True
                        remaining = title_lower[len(series_base):].strip()
                        break
            if series_match:
                break

    # Loose fallback: each strict form above normalizes one kind of
    # punctuation, so a title that differs in two at once never matched --
    # "Batman / Superman: World's Finest" vs "Batman – Superman – World’s
    # Finest", "Flash Gordon: Quarterly" vs "Flash Gordon Quarterly". The
    # remaining text is cut from the *original* title, so a dash after the
    # series still reads as an arc.
    if not series_match:
        for start in series_starts:
            rest = _strip_loose_prefix(title_lower, start)
            if rest is None:
                continue
            remaining = rest.strip()
            if series_lower.startswith('the ') and start == series_lower[4:]:
                used_the_swap = True
            sub_series_type, detected_variant = _classify_remaining(
                remaining, series_lower, VARIANT_KEYWORDS)
            series_match = True
            break

    if series_match:
        score_delta = 30

    return score_delta, series_match, sub_series_type, remaining, used_the_swap, detected_variant


def _classify_remaining(remaining: str, series_lower: str,
                        variant_keywords: list[str]) -> tuple[str | None, str | None]:
    """Sub-series type and variant keyword for the title text after the series.

    Returns ``(sub_series_type, detected_variant)``.
    """
    sub_series_type = None
    # A colon opens a subtitle exactly as a dash does: "Empyre: Avengers" is the
    # tie-in, not Empyre (#730). A series whose own name holds the colon matched
    # whole, so its subtitle never reaches here.
    if remaining.startswith(('-', '–', '—', ':')):
        dash_part = remaining.lstrip('-–—:').strip().lower()
        # Try to match a variant keyword
        detected_variant = _find_sub_series_keyword(dash_part, variant_keywords)
        if detected_variant:
            sub_series_type = 'variant'
        else:
            has_vol_before_dash = re.search(r'\bvol\.?\s*\d+\s*$', series_lower, re.IGNORECASE)
            if not has_vol_before_dash:
                sub_series_type = 'arc'
            # else: brand/imprint dash — no sub_series_type
    else:
        detected_variant = _find_sub_series_keyword(remaining, variant_keywords)
        if detected_variant:
            sub_series_type = 'variant'
        # Space-separated sequel/volume: "Season Two", "Volume 3", "Book 4"
        if sub_series_type is None:
            sequel_keywords = get_sequel_keywords()
            sequel_pattern = r'^(' + '|'.join(re.escape(kw) for kw in sequel_keywords) + r')\s+\w+'
            if re.match(sequel_pattern, remaining, re.IGNORECASE):
                sub_series_type = 'arc'
    return sub_series_type, detected_variant


_LOOSE_QUOTES = {'‘': "'", '’': "'", '“': '"', '”': '"'}
_LOOSE_SEPARATORS = frozenset(':/+&–—')


def _loose_series_key(s: str) -> tuple[str, list[int]]:
    """``s`` with every series separator turned into one space, plus an index map.

    Colons, slashes, ``+``/``&``, en/em dashes and a free-standing hyphen all
    become a space; curly quotes become straight ones; runs of space collapse.
    A hyphen inside a word ("Spider-Man") is kept. ``index[i]`` is the position
    in ``s`` that produced character ``i`` of the key, so a prefix match on the
    key maps back to a cut point in ``s``.
    """
    out: list[str] = []
    index: list[int] = []
    n = len(s)
    for i, ch in enumerate(s):
        ch = _LOOSE_QUOTES.get(ch, ch)
        if ch in _LOOSE_SEPARATORS or (
                ch == '-' and (i == 0 or i == n - 1 or s[i - 1].isspace() or s[i + 1].isspace())):
            ch = ' '
        if ch.isspace():
            if not out or out[-1] == ' ':
                continue
            ch = ' '
        out.append(ch)
        index.append(i)
    return ''.join(out), index


def _strip_loose_prefix(title: str, series: str) -> str | None:
    """``title`` minus a leading ``series`` compared by :func:`_loose_series_key`.

    The cut is made in the original ``title``, so its punctuation survives.
    Returns None when ``title`` does not start with the series as whole words.

    An ``&`` in the series is also tried as the word "and": the key turns the
    character into a space but keeps the word, so "Deadpool & Wolverine:
    WWIII" never matched "Deadpool and Wolverine – WWIII". Only the series is
    respelled, so a title's "and" is never dropped against a series without one.
    """
    rest = _strip_loose_prefix_exact(title, series)
    if rest is None and '&' in series:
        rest = _strip_loose_prefix_exact(title, re.sub(r'\s*&\s*', ' and ', series))
    return rest


def _strip_loose_prefix_exact(title: str, series: str) -> str | None:
    title_key, title_idx = _loose_series_key(title)
    series_key = _loose_series_key(series)[0].strip()
    if not series_key or not title_key.startswith(series_key):
        return None
    end = len(series_key)
    if end == len(title_key):
        return ''
    if title_key[end].isalnum() and series_key[-1].isalnum():
        return None     # "flash gordon" must not match "flash gordons"
    return title[title_idx[end]:]


def get_publication_types():
    """
    Get publication types from config settings.
    Publication types (e.g., 'annual', 'quarterly') create DIFFERENT series,
    not format variants. These are used to distinguish between:
    - "Batman Annual" (different series from "Batman")
    - "Batman Vol. 3" (same series, different volume)

    Returns:
        list of publication type keywords, or ['annual', 'quarterly'] as fallback
    """
    try:
        from core.settings import get_list
        return [v.lower() for v in get_list("PUBLICATION_TYPES")]
    except Exception:
        return ['annual', 'quarterly']


def get_variant_types():
    """
    Get variant types from config settings.
    Variant types include both publication types AND format variants.
    Format variants (tpB, omnibus, oneshot, etc.) describe the format of
    a collected edition but are still the SAME content.

    Returns:
        list of variant type keywords, or defaults from config
    """
    try:
        from core.settings import get_list
        return [v.lower() for v in get_list("VARIANT_TYPES")]
    except Exception:
        return [
            'annual', 'quarterly', 'tpb', 'oneshot', 'one-shot', 'o.s.', 'os',
            'trade paperback', 'trade-paperback', 'omni', 'omnibus', 'omb',
            'hardcover', 'deluxe', 'prestige', 'gallery', 'absolute'
        ]


def get_sequel_keywords():
    """
    Get sequel keywords from config settings.
    Sequel keywords (season, volume, book, part, chapter) indicate a
    continuation/volume of the same series, not a different series.

    Returns:
        list of sequel keywords, or defaults
    """
    try:
        from core.settings import get_list
        return [v.lower() for v in get_list("SEQUEL_KEYWORDS")]
    except Exception:
        return ['season', 'volume', 'book', 'part', 'chapter']


def get_format_variants():
    """
    Get format variants = VARIANT_TYPES - PUBLICATION_TYPES.
    Format variants describe the FORMAT (tpB, omnibus, oneshot, hardcover, etc.)
    but are the SAME content, just collected in a different format.

    Publication types (annual, quarterly) create DIFFERENT series and are NOT
    included here.

    Returns:
        list of format variant keywords
    """
    pub_types = set(get_publication_types())
    var_types = get_variant_types()
    return [v for v in var_types if v not in pub_types]


def get_crossover_keywords():
    """
    Get crossover keywords from config settings.
    Crossover keywords (meets, vs, x-over, etc.) separate two series names
    in a crossover/mashup title. Titles with crossover keywords after a
    year-like number are NOT variants of the base series.

    Returns:
        list of crossover keywords, or defaults
    """
    try:
        from core.settings import get_list
        return [v.lower() for v in get_list("CROSSOVER_KEYWORDS")]
    except Exception:
        return ['meets', 'vs', 'versus', 'x-over', 'crossover']


def get_brand_keywords(publisher_name=None):
    """
    Get brand keywords for scoring.

    Brand keywords (e.g., 'Rebirth', 'New 52', 'Marvel NOW') are era/line identifiers
    that appear in series names. When comparing "Batman Rebirth" vs "Batman Vol. 3 - Rebirth",
    both contain "Rebirth" so they should match despite different volume numbers.

    Args:
        publisher_name: Optional publisher name to get publisher-specific brands

    Returns:
        list of brand keywords (lowercase)
    """
    try:
        from core.database import get_publisher_brand_keywords_with_defaults
        if publisher_name:
            keywords = get_publisher_brand_keywords_with_defaults(publisher_name)
        else:
            # No publisher specified - no brand keywords to match against
            return []
        if keywords:
            return [kw.lower() for kw in keywords]
        return []
    except Exception:
        return []


def extract_brand_from_title(title: str) -> list:
    """
    Extract brand keywords found in a title.

    Args:
        title: GetComics result title

    Returns:
        list of brand keywords found (lowercase)
    """
    title_lower = title.lower()
    brands = get_brand_keywords()
    found = []
    for brand in brands:
        # Use word boundaries to avoid partial matches
        pattern = rf'(?<![a-zA-Z]){re.escape(brand)}(?![a-zA-Z])'
        if re.search(pattern, title_lower):
            found.append(brand)
    return found


def series_has_same_brand(search_series: str, result_title: str, publisher_name: str = None) -> bool:
    """
    Check if search series and result title share the same brand era keyword.

    Args:
        search_series: Series name from CLU (e.g., "Batman Rebirth")
        result_title: GetComics result title (e.g., "Batman Vol. 3 - Rebirth #1")
        publisher_name: Publisher name for brand keyword lookup (e.g., "DC", "Marvel")

    Returns:
        True if both contain the same brand keyword, False otherwise
    """
    # Extract brand from search series
    search_lower = search_series.lower()
    result_lower = result_title.lower()

    brands = get_brand_keywords(publisher_name)

    # If no brand keywords configured, log suggestion and return False
    if not brands:
        logger.info(
            f"No brand keywords configured for series matching. "
            f"Consider adding brand keywords (e.g., 'rebirth', 'new 52') to publisher settings."
        )
        return False

    search_brands = []
    result_brands = []

    for brand in brands:
        pattern = rf'(?<![a-zA-Z]){re.escape(brand)}(?![a-zA-Z])'
        if re.search(pattern, search_lower):
            search_brands.append(brand)
        if re.search(pattern, result_lower):
            result_brands.append(brand)

    # If both have at least one common brand, they're from the same era
    if search_brands and result_brands:
        return bool(set(search_brands) & set(result_brands))

    return False


def _make_scraper():
    """Build a fresh cloudscraper session.

    A stale/blocked Cloudflare clearance token can poison every request made
    through a single session, so retries use a brand-new scraper rather than
    reusing the shared one below.
    """
    return cloudscraper.create_scraper(
        browser={
            'browser': 'chrome',
            'platform': 'windows',
            'desktop': True
        }
    )


# Create a cloudscraper instance for bypassing Cloudflare protection
# This is reused across all requests for efficiency
scraper = _make_scraper()


# ── Live search: one limiter, retries, and a failure that is not "no results" ──
#
# getcomics.org answers a burst of searches with 429. That used to be logged
# and returned as [], which the sweep recorded as "no results" every night
# (#914). Three things, all needed:
#
# - Every search request, from every thread, takes its turn at _search_pacer.
# - A 429, a 5xx or a dropped connection is retried after Retry-After (else a
#   backoff). All waiting happens in the pacer, so the other workers wait too.
# - A search that still could not be asked is reported as *failed*
#   (SearchResults.failed), never as an empty result.
#
# When the retries are spent on 429s the whole client stands down for
# SEARCH_COOLDOWN_SECONDS (the provider-cooldown rule the downloads use):
# later searches fail at once instead of each burning its own retries, and the
# sweep records them as search_failed, to be searched again next time.
SEARCH_PROVIDER = "getcomics_search"
SEARCH_MAX_ATTEMPTS = 3
SEARCH_BACKOFF_SECONDS = (15, 45)        # before attempt 2 and attempt 3
SEARCH_RETRY_AFTER_CAP = 120
SEARCH_COOLDOWN_SECONDS = 300
_search_pacer = SearchPacer(base_interval=1.0, max_interval=8.0)
_search_cooldown_lock = threading.Lock()


class SearchResults(list):
    """A list of search results that also says whether the search was asked.

    ``failed`` is True when a search could not be completed, so "nothing came
    back" must not be read as "nothing is there". From ``search_getcomics`` it
    means page 1 was never fetched; from ``search_getcomics_for_issue`` it
    means at least one of ``total_queries`` live queries failed
    (``failed_queries`` of them), and the list holds what the others returned.
    """

    failed = False
    rate_limited = False
    failed_queries = 0
    total_queries = 0


class _SearchUnavailable(Exception):
    def __init__(self, message, rate_limited=False):
        super().__init__(message)
        self.rate_limited = rate_limited


def search_failure_detail(results):
    """Why a search's answer is incomplete, or None when it was fully asked.

    The sweep and the simulation both call this, on whatever
    ``search_getcomics_for_issue`` returned, before deciding between "no
    results"/"no match" and "search failed".
    """
    if not getattr(results, "failed", False):
        return None
    why = ("GetComics is rate limiting (HTTP 429)"
           if getattr(results, "rate_limited", False) else "the request failed")
    total = getattr(results, "total_queries", 0)
    if total:
        failed = getattr(results, "failed_queries", 0)
        return f"{failed} of {total} searches not completed: {why}"
    return f"Search not completed: {why}"


def _stand_search_down(seconds):
    """Start the search cooldown, announcing it only on the transition."""
    with _search_cooldown_lock:
        already = provider_cooldown_remaining(SEARCH_PROVIDER) > 0
        note_provider_rate_limited(SEARCH_PROVIDER, seconds)
    if not already:
        app_logger.warning(
            f"GetComics is rate limiting searches (HTTP 429 after "
            f"{SEARCH_MAX_ATTEMPTS} attempts). Standing down for {int(seconds)}s; "
            f"searches until then are recorded as failed, not as 'no results'."
        )


def _fetch_search_page(url, params, page):
    """One search page, paced and retried. Returns the response or raises
    ``_SearchUnavailable``; any other exception is the caller's to report."""
    remaining = provider_cooldown_remaining(SEARCH_PROVIDER)
    if remaining > 0:
        raise _SearchUnavailable(
            f"search is standing down for another {int(remaining)}s after HTTP 429",
            rate_limited=True,
        )

    for attempt in range(1, SEARCH_MAX_ATTEMPTS + 1):
        last_attempt = attempt == SEARCH_MAX_ATTEMPTS
        backoff = SEARCH_BACKOFF_SECONDS[min(attempt, len(SEARCH_BACKOFF_SECONDS)) - 1]
        _search_pacer.wait_turn()
        try:
            resp = scraper.get(url, params=params, timeout=30)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if last_attempt:
                raise _SearchUnavailable(f"{type(e).__name__}: {e}")
            logger.debug(f"Search page {page} attempt {attempt} failed ({e}); retrying in {backoff}s")
            _search_pacer.hold(backoff)
            continue

        # A challenged search used to end the whole search in the except
        # of the caller. Clear it once with the bundled FlareSolverr (the shared
        # scraper keeps the clearance for later pages and searches).
        challenged = _is_cloudflare_challenge(resp)
        if challenged and flaresolverr.clear_challenge(url, scraper, context="search"):
            logger.info(f"Cloudflare challenge on search page {page}; retrying with FlareSolverr clearance")
            _search_pacer.wait_turn()
            resp = scraper.get(url, params=params, timeout=30)
            challenged = _is_cloudflare_challenge(resp)
            if challenged:
                flaresolverr.note_still_challenged(url, "search")

        status = resp.status_code if isinstance(resp.status_code, int) else 200
        if status == 429:
            wait = retry_after_seconds(resp.headers, backoff, SEARCH_RETRY_AFTER_CAP)
            _search_pacer.note_rate_limited(wait)
            if last_attempt:
                _stand_search_down(max(SEARCH_COOLDOWN_SECONDS, wait))
                raise _SearchUnavailable("HTTP 429 Too Many Requests", rate_limited=True)
            logger.debug(f"Search page {page} attempt {attempt}: HTTP 429; retrying in {wait:.0f}s")
            continue
        # A challenge page is often a 503; retrying it without a clearance
        # gets the same page, so only a plain server error is retried.
        if 500 <= status < 600 and not challenged:
            if last_attempt:
                raise _SearchUnavailable(f"HTTP {status}")
            logger.debug(f"Search page {page} attempt {attempt}: HTTP {status}; retrying in {backoff}s")
            _search_pacer.hold(backoff)
            continue

        resp.raise_for_status()
        _search_pacer.note_success()
        return resp


def search_getcomics(query: str, max_pages: int = 3) -> list:
    """
    Search getcomics.org and return list of results.
    Uses cloudscraper to bypass Cloudflare protection.

    Args:
        query: Search query string
        max_pages: Maximum number of pages to search (default 3)

    Returns:
        ``SearchResults`` (a list) of dicts with keys: title, link, image.
        ``.failed`` is True when page 1 could not be fetched: an empty list
        then means "could not ask", not "no results".
    """
    results = SearchResults()
    base_url = "https://getcomics.org"

    for page in range(1, max_pages + 1):
        try:
            url = f"{base_url}/page/{page}/" if page > 1 else base_url
            params = {"s": query}

            logger.info(f"Searching getcomics.org page {page}: {query}")
            resp = _fetch_search_page(url, params, page)

            soup = BeautifulSoup(resp.text, 'html.parser')

            # Find all article posts
            articles = soup.find_all("article", class_="post")
            if not articles:
                logger.info(f"No more results on page {page}")
                break

            for article in articles:
                title_el = article.find("h1", class_="post-title")
                if not title_el:
                    continue

                link_el = title_el.find("a")
                if not link_el:
                    continue

                # Get thumbnail image
                img_el = article.find("img")
                image = ""
                if img_el:
                    # Try data-src first (lazy loading), then src
                    image = img_el.get("data-lazy-src") or img_el.get("data-src") or img_el.get("src", "")

                results.append({
                    "title": title_el.get_text(strip=True),
                    "link": link_el.get("href", ""),
                    "image": image
                })

            logger.info(f"Found {len(articles)} results on page {page}")

        except _SearchUnavailable as e:
            if page == 1:
                results.failed = True
                results.rate_limited = e.rate_limited
            # While rate limited every search fails the same way: the cooldown
            # was announced once, so this line is DEBUG.
            log = logger.debug if e.rate_limited else logger.error
            log(f"Search page {page} for '{query}' not completed: {e}")
            break
        except Exception as e:
            if page == 1:
                results.failed = True
            logger.error(f"Error fetching/parsing page {page}: {e}")
            break

    logger.info(f"Total results found: {len(results)}")
    return results


def _host_matches(url: str, *domains: str) -> bool:
    """Return True if the URL's host equals or is a sub-domain of any *domains*.

    Parses the URL and matches against the host so we never treat a hostile
    URL like ``https://pixeldrain.com.evil.com/`` or
    ``https://evil.com/?x=pixeldrain.com`` as belonging to the real provider
    (a plain substring check would). Matching is case-insensitive and ignores
    any ``user:pass@`` / ``:port`` parts.
    """
    from urllib.parse import urlparse
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def _extract_download_links(root, log: bool = True) -> dict:
    """Extract supported download links from a BeautifulSoup node.

    Handles both the modern getcomics layout (buttons carry a ``title``
    attribute or an ``aio-red``/``aio-blue`` class) and older posts where the
    provider name lives in inner ``<span>`` text of a class-less, title-less
    ``<a>`` (e.g. ``<strong><a ...><span>PIXELDRAIN</span></a> | ...</strong>``).

    Only providers CLU can download are captured: pixeldrain, mega, and
    download_now (which includes "Mirror Download" / "Download Now" buttons).
    Terabox/Mediafire labels are deliberately ignored — there is no downloader
    for them. Each tier only fills slots still empty, so earlier (more reliable)
    tiers win.

    Args:
        root: a BeautifulSoup ``soup`` or container element.
        log: log each link found. Off when scanning a post part by part, which
            logs one summary per part instead.

    Returns:
        Dict with keys: pixeldrain, download_now, mega (values are URLs or None)
    """
    links = {"pixeldrain": None, "download_now": None, "mega": None}

    # Tier 1: title attribute
    for a in root.find_all("a"):
        title = (a.get("title") or "").upper()
        href = a.get("href", "") or ""
        if not href:
            continue
        if "PIXELDRAIN" in title and not links["pixeldrain"]:
            links["pixeldrain"] = href
            if log:
                logger.info(f"Found PIXELDRAIN link: {href}")
        elif "DOWNLOAD NOW" in title and not links["download_now"]:
            links["download_now"] = href
            if log:
                logger.info(f"Found DOWNLOAD NOW link: {href}")
        elif "MEGA" in title and not links["mega"]:
            links["mega"] = href
            if log:
                logger.info(f"Found MEGA link: {href}")

    # Tier 2: aio-red/aio-blue button text
    for a in root.find_all("a", class_=lambda c: c and ('aio-red' in c or 'aio-blue' in c)):
        text = a.get_text(strip=True).upper()
        href = a.get("href", "") or ""
        if not href:
            continue
        if "PIXELDRAIN" in text and not links["pixeldrain"]:
            links["pixeldrain"] = href
            if log:
                logger.info(f"Found PIXELDRAIN link (by button text): {href}")
        elif "MEGA" in text and not links["mega"]:
            links["mega"] = href
            if log:
                logger.info(f"Found MEGA link (by button text): {href}")
        elif "DOWNLOAD" in text and not links["download_now"]:
            links["download_now"] = href
            if log:
                logger.info(f"Found DOWNLOAD link (by button text): {href}")

    # Tier 3: visible link text across all <a> (older strong/span format).
    # Restrict to short labels to avoid matching unrelated body links.
    for a in root.find_all("a"):
        text = a.get_text(strip=True).upper()
        href = a.get("href", "") or ""
        if not href or len(text) > 40:
            continue
        if "PIXELDRAIN" in text and not links["pixeldrain"]:
            links["pixeldrain"] = href
            if log:
                logger.info(f"Found PIXELDRAIN link (by text): {href}")
        elif "MEGA" in text and not links["mega"]:
            links["mega"] = href
            if log:
                logger.info(f"Found MEGA link (by text): {href}")
        elif ("MIRROR DOWNLOAD" in text or "DOWNLOAD NOW" in text) and not links["download_now"]:
            links["download_now"] = href
            if log:
                logger.info(f"Found DOWNLOAD link (by text): {href}")

    # Tier 4: href-domain backstop for still-empty slots
    for a in root.find_all("a"):
        href = a.get("href", "") or ""
        if not href:
            continue
        if _host_matches(href, "pixeldrain.com") and not links["pixeldrain"]:
            links["pixeldrain"] = href
            if log:
                logger.info(f"Found PIXELDRAIN link (by href): {href}")
        elif _host_matches(href, "mega.nz", "mega.co.nz") and not links["mega"]:
            links["mega"] = href
            if log:
                logger.info(f"Found MEGA link (by href): {href}")

    return links


def _content_list_items(soup):
    """Yield each ``<li>`` inside the post content, once, in document order.

    Only the post content is searched: iterating the whole page would pick up
    the site's nav/header/footer/sidebar ``<li>`` menu items (e.g. the "AI
    Girlfriend" advertising link in the header nav). The containers nest
    (``article`` holds ``div.entry-content``), hence the de-duplication.
    """
    seen: set[int] = set()
    for root in soup.select('article, div.post-content, div.entry-content'):
        for li in root.find_all('li'):
            if id(li) in seen:
                continue
            seen.add(id(li))
            yield li


def _list_item_title(li) -> str:
    """The title text of a post ``<li>``: everything before the first " :"."""
    li_text = li.get_text(separator=' ', strip=True)
    return li_text.split(' :')[0].strip() if ' :' in li_text else li_text


# "(470 MB)" / "(1.2 GB)" at the end of a part label.
_SIZE_SUFFIX = re.compile(r'\s*\(\s*[\d.,]+\s*[KMGT]i?B\s*\)\s*$', re.IGNORECASE)


# The mirror names and glue words a download button's own text is made of.
_MIRROR_WORDS = re.compile(
    r'\b(?:pixeldrain|mega|terabox|mediafire|zippyshare|dropbox|gofile|racaty'
    r'|google|drive|main|server|servers|mirror|mirrors|download|downloads'
    r'|now|link|links|here|click|read|online)\b',
    re.IGNORECASE,
)


def _is_mirror_button_label(text: str) -> bool:
    """True if a ``<li>``'s title is nothing but the name of a download button.

    Some posts list the mirrors of ONE comic as a ``<ul>``, a ``<li>`` per
    provider. Each item holds a supported link, so counting it as a part would
    read a single comic as three downloads: automated downloads would then find
    no part labelled with the issue and fetch nothing, and a manual grab would
    queue the same file once per mirror.

    The test subtracts rather than matches, so a real title keeps its own
    words: "Mega Man #1 - 10" is a part, "Mega" is not. A label carrying a
    ``#issue`` is always a title -- a comic can be called Mirror or Drive --
    while a numbered button ("Main Server 2") has no ``#`` and is not.
    """
    text = (text or '').strip()
    if re.search(r'#\s*\d', text):
        return False
    return not re.search(r'[^\W\d_]', _MIRROR_WORDS.sub('', text))


def _post_download_heading(soup) -> str:
    """The heading of a post's own download block, e.g. "Ginseng Roots #1 – 10".

    GetComics opens that block with a paragraph whose first ``<strong>`` is the
    heading, followed by "Language : ... | Size : ...". Falls back to the page
    title.
    """
    for root in soup.select('article, div.post-content, div.entry-content'):
        for p in root.find_all('p'):
            if 'Language' not in p.get_text():
                continue
            strong = p.find('strong')
            text = strong.get_text(' ', strip=True) if strong else ''
            if text and not text.startswith('Language'):
                return text
    title = soup.find('title')
    if title:
        text = re.split(r'\s+[-–—]\s+GetComics', title.get_text(strip=True))[0].strip()
        if text:
            return text
    return "Main download"


def _main_download_links(soup, part_items) -> dict:
    """The post's own download buttons, outside its per-part ``<li>`` items.

    Only ``aio-*`` buttons in the post content count: a plain link elsewhere --
    the sidebar's "The Omega Book" reads as MEGA to the text tiers -- is not a
    download. Buttons under a collapsed "OLD LINKS" spoiler are superseded by
    the parts and skipped.
    """
    in_part = {id(li) for li in part_items}
    seen: set[int] = set()
    buttons = []
    for root in soup.select('article, div.post-content, div.entry-content'):
        for a in root.find_all('a', class_=lambda c: c and 'aio-' in c):
            if id(a) in seen:
                continue
            seen.add(id(a))
            if any(id(p) in in_part or 'su-spoiler' in (p.get('class') or [])
                   for p in a.parents):
                continue
            buttons.append(str(a))
    return _extract_download_links(BeautifulSoup(''.join(buttons), 'html.parser'), log=False)


_READ_ONLINE = re.compile(r'\bread\s*online\b', re.IGNORECASE)


def _is_read_online_button(a) -> bool:
    """True for a post's "Read Online" button, which links to a reader site.

    It is styled ``aio-red`` like DOWNLOAD NOW, so a count of ``aio-red``
    buttons includes it: one per block on a post split into paragraph blocks,
    which shifted the Top-10 pairing by one entry (#901).
    """
    label = f"{a.get('title') or ''} {a.get_text(' ', strip=True)}"
    if _READ_ONLINE.search(label):
        return True
    try:
        from urllib.parse import urlparse
        host = (urlparse(a.get('href', '') or '').hostname or '').lower()
    except ValueError:
        return False
    return 'readcomicsonline' in host


def _block_heading_title(language_strong) -> str:
    """The title ``<strong>`` that opens a "Language :" line, or "".

    A download block is ``<strong>Title</strong><br><strong>Language :</strong>``;
    the title is the element just before the label, past the ``<br>``.
    """
    prev = language_strong.find_previous_sibling()
    while prev is not None and prev.name == 'br':
        prev = prev.find_previous_sibling()
    if prev is None or prev.name != 'strong':
        return ''
    text = prev.get_text(' ', strip=True)
    if not text or any(text.startswith(kw) for kw in _ENTRY_METADATA_LABELS):
        return ''
    return text


def _heading_blocks(roots, exclude=()) -> list[tuple[str, list]]:
    """A post's download blocks, as ``[(title, [button <a>, ...])]``.

    GetComics opens each download with a paragraph whose first ``<strong>`` is
    its title, then "Language : ... | Size : ...", then that download's buttons.
    Most posts have one block. A post holding two downloads in this layout --
    "Marvel's Voices Infinity Comic #96 – 100" is a #96 block then a #97 – 100
    block -- has no ``<li>`` to split on, so it was read as one download and
    every issue got the first block's file (#901).

    Walked in document order over ``strong`` and ``a`` alone, so it does not
    depend on how a parser nests GetComics' unclosed ``<p>`` tags. A button
    belongs to the last block opened before it. Buttons before the first
    block, inside *exclude* (a post's ``<li>`` parts), under a collapsed
    "OLD LINKS" spoiler, or labelled Read Online belong to no block.
    """
    excluded = {id(e) for e in exclude}
    seen: set[int] = set()
    blocks: list[tuple[str, list]] = []
    current = None
    for root in roots:
        for el in root.find_all(['strong', 'a']):
            if id(el) in seen:
                continue
            seen.add(id(el))
            if el.name == 'strong':
                if el.get_text(strip=True).startswith('Language'):
                    title = _block_heading_title(el)
                    current = (title, []) if title else None
                    if current:
                        blocks.append(current)
                continue
            if current is None or not any('aio-' in c for c in (el.get('class') or [])):
                continue
            if _is_read_online_button(el):
                continue
            if any(id(p) in excluded or 'su-spoiler' in (p.get('class') or [])
                   for p in el.parents):
                continue
            current[1].append(el)
    return blocks


def _links_of_buttons(buttons) -> dict:
    """:func:`_extract_download_links` over just these buttons."""
    return _extract_download_links(
        BeautifulSoup(''.join(str(b) for b in buttons), 'html.parser'), log=False)


def _heading_block_parts(soup, exclude=()) -> list[dict]:
    """The download blocks of a post that carry a supported link, as parts."""
    roots = soup.select('article, div.post-content, div.entry-content')
    parts = []
    for title, buttons in _heading_blocks(roots, exclude):
        links = _links_of_buttons(buttons)
        if not any(links.values()):
            continue
        label = _SIZE_SUFFIX.sub('', title).strip()
        if label:
            parts.append({"label": label, "links": links})
    return parts


def _parts_name_one_series(parts: list[dict]) -> bool:
    """True if every part's label names the same series before its ``#``.

    :func:`select_parts_for_issue` picks a part by issue number alone, which is
    right inside one post and wrong across a listing page, where Batman #23 and
    Star Wars #23 sit side by side. Punctuation-blind, so "Marvel's Voices –
    Infinity Comic #96" and "Marvel's Voices Infinity Comic #97 – 100" agree.
    """
    from core.series_names import ascii_words
    names = set()
    for part in parts:
        label = part.get("label") or ""
        if "#" not in label:
            return False
        names.add(ascii_words(label.split("#", 1)[0]).strip())
    return len(names) == 1 and "" not in names


def _extract_download_parts(soup) -> list[dict]:
    """Split a post into its separately-downloadable parts.

    Big packs are published as one post with a ``<li>`` per part, each carrying
    its own provider buttons (Supergirl Vol. 4 #1-80 is six ranges plus the
    annuals). Read as a whole page, :func:`_extract_download_links` keeps only
    the first part's buttons, so every other part was silently dropped (#542).

    A ``<li>`` counts as a part only if it holds a supported provider link,
    which also skips the "If you have any difficulties..." notes that share the
    list. A post that also has its own download buttons -- a main pack with an
    "UPDATE:" list of later issues, like Ginseng Roots #1-10 plus #11 and #12
    -- gets that main download as its first part, labelled with the post's
    download heading.

    A post can also hold several downloads as paragraph blocks, each a
    "<strong>Title</strong> / Language : ... Size :" heading followed by its
    buttons (:func:`_heading_blocks`). Two or more such blocks are parts too,
    ahead of any ``<li>`` parts, in place of the single main download (#901).

    Returns:
        ``[{"label": str, "links": dict}]`` when the post has two or more
        parts, else ``[]`` -- a post with a single set of buttons is read
        page-wide as before.
    """
    items, parts = [], []
    for li in _content_list_items(soup):
        links = _extract_download_links(li, log=False)
        if not any(links.values()):
            continue
        # Callers tell a split post by a label that is not None, and name the
        # part's file after it, so an item with no title of its own -- a bare
        # mirror button -- is not a part.
        label = _SIZE_SUFFIX.sub('', _list_item_title(li)).strip()
        if _is_mirror_button_label(label):
            continue
        items.append(li)
        parts.append({"label": label, "links": links})
    blocks = _heading_block_parts(soup, items)
    if len(blocks) >= 2:
        return blocks + parts
    if not parts:
        return []
    main = _main_download_links(soup, items)
    if any(main.values()):
        label = _SIZE_SUFFIX.sub('', _post_download_heading(soup)).strip()
        parts.insert(0, {"label": label or "Main download", "links": main})
    return parts if len(parts) > 1 else []


def _is_annual_only(text: str) -> bool:
    """True if a label is annuals alone, not a run of regular issues "+ Annuals"."""
    text = text or ''
    return (bool(re.search(r'\bannuals?\b', text, re.IGNORECASE))
            and not re.search(r'[+&]\s*annuals?\b', text, re.IGNORECASE))


def _same_issue_number(a: str, b: str) -> bool:
    """True if two issue numbers are the same, ignoring zero padding and case."""
    def norm(n):
        return (str(n).strip().lstrip('0') or '0').lower()
    return norm(a) == norm(b)


def select_parts_for_issue(parts: list[dict], issue_num, series_name: str = "") -> list[dict]:
    """Pick the part of a post that a download of one issue needs.

    The nightly sweep, "Check for Missing Issues" and a grab from the search
    modal (which knows the issue) want one issue, not a 3 GB post; only a grab
    with no issue queues every part. Each part's label is
    parsed for its issue number or range, and the part holding the issue wins:
    an exact single-issue label over a range, the narrowest range over a wider
    one.

    * Annual-only parts serve annual series only, and the rest regular series
      only, so ``#1`` never resolves to "Annual #1 - 2" -- while
      "#104-150 + Annuals" still serves regular #120.
    * A part whose label carries no issue number is never picked: a
      collection's "Vol. 1 – Power (2006)" says nothing about which issues it
      holds, and taking every such part would download the whole collection.
    * When no part holds the issue nothing is returned: a neighbouring part is
      the wrong comics.

    A post that is not split (a single part) is returned unchanged.

    Returns:
        ``[part]`` or ``[]``; the part is a copy carrying ``issue_range``
        ((start, end) or None) so the caller can skip the other issues that
        part covers. Unchanged single parts carry ``issue_range=None``.
    """
    if len(parts) <= 1:
        return [dict(p, issue_range=None) for p in parts]

    want_annual = bool(re.search(r'\bannuals?\b', series_name or '', re.IGNORECASE))
    try:
        target = float(str(issue_num).strip())
    except ValueError:
        target = None

    best = None  # (rank, part)
    for part in parts:
        label = part.get("label") or ""
        if _is_annual_only(label) != want_annual:
            continue
        parsed = parse_result_title(label)
        if parsed.issue_range:
            start, end = parsed.issue_range
            if target is None or not (start <= target <= end):
                continue
            rank = (1, end - start)
            chosen = dict(part, issue_range=(start, end))
        elif parsed.issue is not None and _same_issue_number(parsed.issue, issue_num):
            rank = (0, 0)
            chosen = dict(part, issue_range=None)
        else:
            continue
        if best is None or rank < best[0]:
            best = (rank, chosen)

    return [best[1]] if best else []


def is_pack_download(part: dict, tier: str) -> bool:
    """True if downloading *part* for one issue fetches more than that issue.

    A labelled part, from a split post, is a pack when its label is a range:
    Supergirl's "#1 – 15" is, Ginseng Roots' "#11 (2022)" is not, even though
    both posts are titled as ranges. An unlabelled part is the whole post, which
    is a pack when it was matched as a range fallback ("Batman #1 – 50").
    """
    if part.get("label") is not None:
        issue_range = part.get("issue_range")
        return bool(issue_range) and issue_range[0] != issue_range[1]
    return tier == "range fallback"


def pack_queue_key(result: dict, part: dict) -> str:
    """What identifies one pack for the sweep's hold on it (``pack_queue_log``).

    The post's address and the part's label, because a split post holds several
    packs and taking a different one is correct. Not the download URL:
    getcomics' /dls/ links are tokenized. ``#canonical`` only marks an old index
    row, so the same post found live has the same key.
    """
    link = (result.get("link") or "").removesuffix("#canonical")
    return f"{link}|{part.get('label') or ''}"


def download_filename(title: str) -> str:
    """The queued download's file name for a post or part title."""
    return title.replace("/", "-").replace("\\", "-").replace("#", "").strip() + ".cbz"


# Maps a provider key (as used in DOWNLOAD_PROVIDER_PRIORITY and the dicts
# returned by _extract_download_links) to the label the download status UI
# shows. "download_now" is GetComics' own main server.
PROVIDER_LABELS = {
    "pixeldrain": "pixeldrain",
    "download_now": "getcomics",
    "mega": "mega",
}


def is_unresolved_gc_redirect(url: str) -> bool:
    """True if *url* is still a getcomics ``/dls/`` or ``/dlds/`` redirector.

    These tokenized links front every provider (Pixeldrain, the main server,
    Mega) behind identical-looking URLs, so one that never resolved cannot be
    routed to a downloader or attributed to a provider.
    """
    from urllib.parse import urlparse
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    if not _host_matches(url, "getcomics.org"):
        return False
    return parts.path.startswith(("/dls/", "/dlds/"))


def provider_from_url(final_url: str) -> str:
    """Infer the status-UI provider label from a *resolved* download URL.

    Only a fallback for downloads that arrive without a provider key (external
    / browser-extension requests, which never ran the priority selection).
    Deliberately kept in lockstep with the routing branches in
    ``api.process_download`` -- using stricter host matching here than the
    routing uses would let the reported provider contradict the handler that
    actually ran.
    """
    if "pixeldrain.com" in final_url:
        return "pixeldrain"
    if "comicbookplus.com" in final_url:
        return "comicbookplus"
    if "mega.nz" in final_url or "mega.co.nz" in final_url:
        return "mega"
    return "getcomics"


def provider_label(provider_key, final_url: str) -> str:
    """Label to show in the download status UI.

    Prefers the provider the configured priority actually chose. Falls back to
    sniffing the resolved URL only when no key is available -- getcomics wraps
    every provider's button in an indistinguishable ``/dls/`` redirector, so the
    URL alone is not a reliable signal.
    """
    return PROVIDER_LABELS.get(provider_key) or provider_from_url(final_url)


def select_download_url(links: dict, priority_str: str):
    """Pick the highest-priority link the post actually offers.

    Providers absent from *priority_str* are never used, even when the post has
    that link.

    Args:
        links: dict from :func:`_extract_download_links` (provider key -> URL or None).
        priority_str: comma-separated provider keys, highest priority first.

    A provider currently standing down under a rate-limit cooldown is moved to
    the back rather than dropped: it is still better than nothing when it is the
    only link the post offers, and the downloader refuses it on arrival anyway.
    Without this the sweep kept electing the one provider that was refusing
    every request -- 35 attempts, 4 files, no successes in one reported log.

    Returns:
        ``((provider_key, url), fallbacks)`` where *fallbacks* is the remaining
        ``(provider_key, url)`` pairs in priority order. The winner is
        ``(None, None)`` when no configured provider is available.
    """
    from core.download_utils import provider_rate_limited

    order = [p.strip() for p in (priority_str or "").split(",") if p.strip()]
    available = [(p, links[p]) for p in order if links.get(p)]
    available.sort(key=lambda pair: provider_rate_limited(pair[0]))
    return (available[0] if available else (None, None)), available[1:]


def _looks_like_rendered_post(soup) -> bool:
    """True if the page looks like a fully-rendered getcomics post.

    Used to tell a post that genuinely exposes no CLU-supported providers apart
    from a thin / soft-blocked response where retrying is worthwhile. A real
    post always renders the ``aio-*`` download buttons (or at least names an
    unsupported provider like Terabox/Mediafire), even when every provider on it
    is one CLU can't download.
    """
    if soup.select_one('a[class*="aio-"]'):
        return True
    text = soup.get_text(" ", strip=True).upper()
    return any(label in text for label in (
        "TERABOX", "MEDIAFIRE", "VIKINGFILE", "DATANODES",
        "ZIPPYSHARE", "READ ONLINE",
    ))


def get_download_parts(page_url: str, max_attempts: int = 3,
                       stored_download_url: str | None = None) -> list[dict]:
    """
    Fetch a getcomics page and extract the download links of each of its parts.
    Uses cloudscraper to bypass Cloudflare protection.

    Most posts have one set of provider buttons and yield a single part with no
    label. A post split into several downloads (a ``<li>`` per range, see
    :func:`_extract_download_parts`) yields one labelled part per download.

    A single fetch can come back as a Cloudflare challenge, a transient error,
    or a thin/incomplete page — any of which yields zero links even though the
    post has downloadable mirrors. Those cases are retried (with a fresh scraper
    session) before giving up, and the logging distinguishes "we were blocked"
    from "the post genuinely has no CLU-supported providers" so the caller's
    "No download link found" warning is actionable.

    A ``page#entry-slug`` URL -- how the scrape index addresses one comic on a
    multi-comic listing page -- returns **that entry's** links alone. If the
    entry is no longer on the page the result is one part with no links, never
    the page's first part: the first entry of a listing page is a different
    comic, so falling back to it downloads the wrong comic under the right name.

    Args:
        page_url: URL of the getcomics page, optionally ``#entry-slug``
        max_attempts: How many times to try before giving up (default 3)
        stored_download_url: the link the scrape index holds for this entry,
            used only when the entry is no longer on its page.

    Returns:
        ``[{"label": str | None, "links": dict}]`` -- never empty. ``links`` has
        keys pixeldrain, download_now, mega (values are URLs or None); a post
        with nothing downloadable yields one part whose links are all None.
    """
    empty = {"pixeldrain": None, "download_now": None, "mega": None}
    last_reason = "unknown error"

    # A scrape-index result addresses ONE comic on a multi-comic listing page as
    # "<page>#<entry slug>" (:func:`_slugify_entry_title`), because
    # getcomics_urls.url is UNIQUE and the bare page URL cannot key several rows.
    # HTTP drops the fragment, so fetching such a URL returns the whole page --
    # and returning its first part hands back a DIFFERENT comic. That is exactly
    # how 20 wanted Star Wars issues each downloaded the page's first entry,
    # "Star Wars - Jedi Knights 010", instead of the issue they matched.
    fetch_url, _, entry_slug = page_url.partition("#")
    # "#canonical" is the migration marker for a single-comic page indexed
    # before multi-entry scraping existed -- it names the page, not an entry.
    if entry_slug == "canonical":
        entry_slug = ""

    # Start on the shared, already-cleared scraper. Only swap in a fresh session
    # after a Cloudflare challenge, since that's the case where a poisoned
    # clearance token would otherwise block every remaining attempt.
    s = scraper
    flaresolverr_tried = False
    flaresolverr_cleared = False
    try:
        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(
                    f"Fetching download links from: {page_url} "
                    f"(attempt {attempt}/{max_attempts})"
                )
                resp = s.get(fetch_url, timeout=30)

                if _is_cloudflare_challenge(resp):
                    last_reason = "Cloudflare challenge"
                    logger.warning(
                        f"Cloudflare challenge fetching {page_url} "
                        f"(attempt {attempt}/{max_attempts})"
                    )
                    # First choice: real clearance from the bundled FlareSolverr,
                    # applied to the session in hand (the shared scraper keeps it
                    # for the rest of the sweep). Once per call -- a clearance
                    # that is still challenged falls back to a fresh scraper.
                    if flaresolverr_cleared:
                        flaresolverr.note_still_challenged(fetch_url, "page")
                        flaresolverr_cleared = False
                    if not flaresolverr_tried:
                        flaresolverr_tried = True
                        if flaresolverr.clear_challenge(fetch_url, s, context="page"):
                            flaresolverr_cleared = True
                            logger.info(f"Retrying {page_url} with FlareSolverr clearance")
                            continue
                    # A dropped fresh scraper is not reclaimed: even after
                    # gc.collect() its adapter, pool and SSL context (with its
                    # CA store) stay alive, holding one TLS connection open —
                    # CLOSE_WAIT once Cloudflare hangs up — for the life of the
                    # process. Close the one being replaced explicitly; the
                    # shared module-level scraper is never closed.
                    #
                    # replace_session() swallows a failing close(), which
                    # matters here: a raising close() inside this try would be
                    # caught below and skip the reassignment, leaving the next
                    # attempt on the very session whose clearance token just
                    # failed the challenge.
                    s = (_make_scraper() if s is scraper
                         else replace_session(s, _make_scraper))
                    continue

                resp.raise_for_status()

                soup = BeautifulSoup(resp.text, 'html.parser')

                # One entry of a listing page: return ITS buttons, or nothing.
                # Never fall through to the page-wide extraction below -- that
                # is the bug this branch exists to stop, and a download of the
                # wrong comic is far worse than no download at all.
                if entry_slug:
                    entry_links = _entry_links_for_slug(soup, entry_slug)
                    if entry_links and any(entry_links.values()):
                        providers = ", ".join(k for k, v in entry_links.items() if v)
                        logger.info(
                            f"Resolved page entry '{entry_slug}' on {fetch_url} "
                            f"({providers})"
                        )
                        return [{"label": None, "links": entry_links}]
                    # A post split into labelled parts: the caller picks the
                    # part by its label (select_parts_for_issue), which is
                    # better evidence than a stored link. Rows indexed before
                    # #901 paired a split post's own title ("#96 – 100") with
                    # its FIRST block's link (#96 only), so that stored link is
                    # the wrong comic.
                    split = _extract_download_parts(soup)
                    if split and _parts_name_one_series(split):
                        logger.info(
                            f"Page entry '{entry_slug}' not found on {fetch_url} — "
                            f"the post is split; returning its {len(split)} labelled parts"
                        )
                        return split
                    # The page has changed since it was indexed. The link stored
                    # for this entry is the stalest copy of the answer -- and has
                    # no mirrors -- but it is still *this* entry's link, so it
                    # beats giving up. What it must never do is fall through to
                    # the page-wide read below.
                    if stored_download_url:
                        logger.warning(
                            f"Page entry '{entry_slug}' not found on {fetch_url} — "
                            f"falling back to its stored download link"
                        )
                        return [{"label": None,
                                 "links": _links_from_url(stored_download_url)}]
                    logger.warning(
                        f"Page entry '{entry_slug}' not found on {fetch_url} and no "
                        f"stored link — refusing to use the page's first entry, "
                        f"which is a different comic"
                    )
                    return [{"label": None, "links": dict(empty)}]

                parts = _extract_download_parts(soup)
                if parts:
                    logger.info(f"Found {len(parts)} download parts on: {page_url}")
                    for part in parts:
                        providers = ", ".join(k for k, v in part["links"].items() if v)
                        logger.info(f"  Part: {part['label']} ({providers})")
                    return parts

                links = _extract_download_links(soup)

                if any(links.values()):
                    return [{"label": None, "links": links}]

                # No supported links found. If the page rendered fully, the post
                # simply has no provider CLU can download — retrying won't help.
                if _looks_like_rendered_post(soup):
                    logger.info(
                        f"No CLU-supported download providers on page: {page_url}"
                    )
                    return [{"label": None, "links": links}]

                last_reason = "no links on an incomplete page"
                logger.warning(
                    f"No links and page looks incomplete for {page_url} "
                    f"(attempt {attempt}/{max_attempts})"
                )

            except Exception as e:
                last_reason = str(e)
                logger.error(
                    f"Error fetching/parsing page {page_url} "
                    f"(attempt {attempt}/{max_attempts}): {e}"
                )

        logger.error(
            f"Giving up on download links for {page_url} after {max_attempts} "
            f"attempts ({last_reason})"
        )
        return [{"label": None, "links": dict(empty)}]
    finally:
        # close_quietly, not s.close(): a raising close() here would replace
        # this function's return value -- a list of parts on every path, which
        # every caller relies on -- with an exception.
        if s is not scraper:
            close_quietly(s)


def get_download_links(page_url: str, max_attempts: int = 3) -> dict:
    """The download links of a post's first part.

    Only right for a caller that wants a single download: a post split into
    several downloads has more than one part -- use :func:`get_download_parts`.

    Returns:
        Dict with keys: pixeldrain, download_now, mega (values are URLs or None)
    """
    return get_download_parts(page_url, max_attempts)[0]["links"]


def get_result_parts(result: dict) -> list[dict]:
    """The download parts behind a GetComics search result.

    Reuses what :func:`scrape_and_score_candidate` already scraped -- the
    ``links`` of the one listing entry that matched, or the ``parts`` of a
    split post -- and fetches the post only for results that carry neither
    (live search, scrape index). Fetching a listing entry again would read the
    whole page, whose first entry is usually a different comic.
    """
    if result.get("parts"):
        return result["parts"]
    if result.get("links"):
        return [{"label": None, "links": result["links"]}]
    # A scrape-index result carries neither, and its ``link`` is a
    # "<page>#<entry slug>" address for one comic on a listing page. Hand the
    # stored link along so a page that has changed since it was indexed can
    # still fall back to this entry's own link rather than the wrong comic --
    # see get_download_parts.
    # Resolve each search result independently: a page may be only partially
    # visible on one request, even when all the parts it returned have links.
    return get_download_parts(result["link"],
                              stored_download_url=result.get("download_url"))



ACCEPT_THRESHOLD = 40   # score >= this → ACCEPT
FALLBACK_MIN     = 0    # range fallback requires score >= this


def _normalize_separators(s):
    """Normalize colons/en-dashes/em-dashes to ' - ' for series matching.

    Handles cases where databases store series names with colons
    (e.g. "Adventures of Superman: The Book of El") but GetComics uses
    en-dashes (e.g. "Adventures of Superman – Book of El").
    Also strips optional "The" after the separator.
    Safe for hyphenated names like "Spider-Man" (no spaces around the hyphen).
    """
    s = re.sub(r'\s*:\s*', ' - ', s)
    s = re.sub(r'\s*[\u2013\u2014]\s*', ' - ', s)
    s = re.sub(r' - the ', ' - ', s, flags=re.IGNORECASE)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


# Emoji / pictographic-symbol ranges. GetComics' header/sidebar promotes
# emoji-decorated ad categories (e.g. "💗AI Girlfriend💗"); such titles are
# never real comics and must not be stored or matched. Deliberately excludes
# accented Latin and CJK so legit manga/BD titles survive.
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"  # symbols, pictographs, emoticons, transport, supplemental
    "\U00002600-\U000026FF"  # miscellaneous symbols
    "\U00002700-\U000027BF"  # dingbats (incl. ❤ U+2764)
    "\U00002B00-\U00002BFF"  # misc symbols & arrows (stars ★, etc.)
    "\U0001F1E6-\U0001F1FF"  # regional indicator symbols (flags)
    "\U0000FE00-\U0000FE0F"  # variation selectors
    "\U0000200D"             # zero-width joiner
    "]"
)


def is_valid_series_name(name: str) -> bool:
    """Reject scraped titles that are site nav/ad junk rather than comics.

    Returns False for empty/whitespace-only names or any name containing an
    emoji/pictograph (e.g. the "💗AI Girlfriend💗" advertising category); True
    otherwise. Used to keep junk out of stored series names and search aliases.
    """
    if not name or not name.strip():
        return False
    if _EMOJI_RE.search(name):
        return False
    return True


def _clean_alias_csv(csv: str) -> str:
    """Drop invalid (emoji/junk) entries from a comma-separated alias string."""
    if not csv:
        return csv
    return ",".join(a for a in csv.split(",") if is_valid_series_name(a.strip()))


def normalize_series_name(name: str) -> tuple[str, dict]:
    """
    Normalize a series name and extract metadata.

    Handles patterns like:
    - "Batman Vol. 3" -> ("Batman", {volume: 3})
    - "Batman V3" -> ("Batman", {volume: 3})
    - "Batman vol 3" -> ("Batman", {volume: 3})
    - "Justice League Dark 2021 Annual" -> ("Justice League Dark 2021 Annual", {}) - year is PART of name
    - "Flash Gordon Annual 2014" -> ("Flash Gordon Annual", {publication_year: 2014})
    - "Batman / Superman" -> ("Batman / Superman", {is_crossover: True})

    Returns:
        (normalized_name, metadata) where metadata contains:
        - volume: extracted volume number (or None)
        - publication_year: year that appears AFTER variant keywords (or None)
        - is_annual: True if "annual" in name
        - is_quarterly: True if "quarterly" in name
        - is_crossover: True if name contains /, +, or &
    """
    import re

    if not name:
        return "", {}

    original = name
    name = name.strip()

    metadata = {
        'volume': None,
        'publication_year': None,
        'is_annual': False,
        'is_quarterly': False,
        'is_crossover': False,
    }

    # Check for crossovers
    if '/' in name or '+' in name or '&' in name:
        metadata['is_crossover'] = True

    # Normalize multiple spaces to single space
    name = re.sub(r'\s+', ' ', name)

    # Extract volume number
    # Patterns: "Vol. 3", "Vol 3", "V3", "V.3", "Volume 3", "volume 3"
    volume_match = re.search(r'\b(?:vol\.?|v(?:ol(?:ume)?)?)\s*\.?\s*(\d+)', name, re.IGNORECASE)
    if volume_match:
        metadata['volume'] = int(volume_match.group(1))
        # Remove volume designation from name
        name = re.sub(r'\b(?:vol\.?|v(?:ol(?:ume)?)?)\s*\.?\s*\d+', '', name, flags=re.IGNORECASE)
        name = re.sub(r'\s+', ' ', name).strip()

    # Check for publication types and extract publication year
    # Publication year appears AFTER the variant keyword
    # e.g., "Flash Gordon Annual 2014" - 2014 is publication year
    # But "Justice League Dark 2021 Annual" - 2021 is part of series name
    for kw in get_publication_types():
        kw_pattern = _keyword_pattern(kw)
        if re.search(rf'\b{kw_pattern}\b', name, re.IGNORECASE):
            metadata[f'is_{kw}'] = True
            # Look for year AFTER the keyword
            year_match = re.search(rf'\b{kw_pattern}\b\s+(\d{{4}})', name, re.IGNORECASE)
            if year_match:
                metadata['publication_year'] = int(year_match.group(1))

    # Clean up name
    name = name.strip()
    # Remove trailing punctuation
    name = name.rstrip('.,')

    return name, metadata


def normalize_series_for_compare(name: str) -> str:
    """
    Normalize a series name for comparison.

    This normalizes various separators so that names like:
    - "Batman - Year One" and "Batman: Year One" match
    - "Batman & Robin" and "Batman and Robin" match
    - "Batman / Superman" and "Batman + Superman" match

    Normalization:
    - Crossover separators: &, /, and -> +
    - Title separators: :, -, –, — -> space
    - Collapse multiple spaces

    Args:
        name: Series name to normalize

    Returns:
        Normalized series name for comparison
    """
    if not name:
        return ""

    name = name.lower().strip()
    # Normalize crossover separators
    name = name.replace('&', '+').replace('/', '+').replace(' and ', ' + ')
    # Normalize title separators
    name = re.sub(r'[-–—:]', ' ', name)
    # Collapse multiple spaces
    name = re.sub(r'\s+', ' ', name).strip()

    return name


def parse_result_title(title: str) -> ComicTitle:
    """
    Parse a GetComics result title into a ComicTitle dataclass.

    This function extracts ALL values from the title in a single pass,
    then constructs the series name by removing all found patterns.

    Returns:
        ComicTitle with all parsed fields populated.
        Empty ComicTitle (all defaults) if title is empty.
    """
    if not title:
        return ComicTitle()

    original = title

    # Normalize common encoding artifacts from GetComics pages.
    # BeautifulSoup sometimes mis-decodes Windows-1252/ISO-8859-1 as UTF-8,
    # producing replacement characters (U+FFFD) or wrong bytes. We also handle
    # raw Windows-1252 bytes that appear when UTF-8 decoding fails.
    title = title.replace('\x96', '-').replace('\x97', '-')  # Windows-1252 dashes
    title = title.replace('\x91', "'").replace('\x92', "'")  # Windows-1252 quotes
    title = title.replace('\x93', '"').replace('\x94', '"')  # Windows-1252 quotes
    title = title.replace('\ufffd', '-')  # U+FFFD replacement character often means a missing dash
    # Heuristic: "digit U+FFFD digit" in issue ranges like "Top 10 #1 � 12" — replace
    # U+FFFD (0xFFFD) that sits between digits with a dash so ranges parse correctly.
    title = re.sub(r'(\d)\ufffd(\d)', r'\1-\2', title)

    # Fields collected during parsing
    parsed_issue = None
    parsed_issue_range = None
    parsed_year = None
    parsed_volume = None
    parsed_publication_year = None
    parsed_is_annual = False
    parsed_is_quarterly = False
    parsed_is_arc = False
    parsed_arc_name = None
    parsed_format_variants: list[str] = []
    parsed_is_multi_series = False
    parsed_is_range_pack = False
    parsed_has_tpb_in_pack = False
    parsed_is_bulk_pack = False

    # Track all matched patterns so we can remove them from the title to get the series name
    matched_patterns = []

    # Extract year from parentheses at end: "(2020)"
    year_match = re.search(r'\((\d{4})\)\s*$', title)
    if year_match:
        parsed_year = int(year_match.group(1))
        matched_patterns.append((year_match.start(), year_match.end()))

    # Extract issue number and range: "#1", "#1-50", "#1 – 19", "Issue 5", "Issues 1-12"
    issue_match = re.search(r'#(\d+(?:\s*[-\u2013\u2014]\s*\d+)?)', title, re.IGNORECASE)
    if not issue_match:
        issue_match = re.search(r'\bissues?\s*(\d+(?:\s*[-\u2013\u2014]\s*\d+)?)\b', title, re.IGNORECASE)
    if issue_match:
        issue_str = issue_match.group(1)
        dash_match = re.search(r'\s*[-\u2013\u2014]\s*', issue_str)
        if dash_match:
            parts = re.split(r'\s*[-\u2013\u2014]\s*', issue_str)
            parsed_issue_range = (int(parts[0]), int(parts[1]))
            parsed_issue = issue_str
        else:
            parsed_issue = issue_str
        matched_patterns.append((issue_match.start(), issue_match.end()))

    # Extract volume
    volume_match = re.search(r'\b(?:vol\.?|v(?:ol(?:ume)?)?)\s*\.?\s*(\d+)', title, re.IGNORECASE)
    if volume_match:
        parsed_volume = int(volume_match.group(1))
        matched_patterns.append((volume_match.start(), volume_match.end()))

    # Format variants
    format_variants = get_format_variants()
    for variant in format_variants:
        # Leading (?<![a-zA-Z]) guard so short tokens like "os"/"omb" don't match
        # mid-word (e.g. "Chaos", "Cosmos", "Bomb Queen") and wrongly flag a format
        # variant, which would penalize and reject a legitimate issue.
        # _keyword_pattern, never a hand-rolled "s?": that spells the plural of
        # "omnibus" and "gallery" as "omnibuss"/"gallerys" and so matches
        # neither. The pack is then not flagged as a format, the range-pack
        # rejection in score_comic never fires, and "Batman Omnibuses #1 - 3"
        # becomes a fallback for regular Batman #2.
        pattern = rf'\+?\s*(?<![a-zA-Z]){_keyword_pattern(variant)}\b'
        variant_match = re.search(pattern, title, re.IGNORECASE)
        if variant_match:
            parsed_format_variants.append(variant)
            matched_patterns.append((variant_match.start(), variant_match.end()))

    # Arc notation
    arc_match = re.search(r'[-–—]\s*(.+?)\s*(?:#|$)', title)
    if arc_match:
        potential_arc = arc_match.group(1).strip()
        pub_type_end_pattern = r'^(\d{4}\s+)?(' + '|'.join(get_publication_types()) + r')$'
        prefix_match = re.search(r'([^#\d]+)\s*[-–—]\s*.+$', title)
        if prefix_match:
            prefix = prefix_match.group(1).strip()
            has_volume_before_dash = re.search(r'\bvol\.?\s*\d+\s*$', prefix, re.IGNORECASE)
            # If the title at the arc position starts with "prefix-M", the hyphen is part of
            # a hyphenated name (Spider-Man, X-Men) — the dash is NOT an arc separator.
            # prefix_match.group(1) is the non-digit/hash prefix, but the regex greedily
            # stops before the arc dash. Check if the title resumes with "-M" at that point.
            arc_pos_in_full = prefix_match.start(0) + len(prefix_match.group(1))
            full_match_text = prefix_match.group(0)
            title_at_arc = title[arc_pos_in_full:]
            # title[arc_pos_in_full:] starts with the arc dash, e.g. "-Man #1"
            # If what follows is "-Word" (no space after dash), the prefix is hyphenated.
            prefix_is_compound_hyphen = (
                title_at_arc.startswith('-') and
                len(title_at_arc) > 1 and
                title_at_arc[1] not in ' \t\n-' and
                arc_pos_in_full > 0 and
                title[arc_pos_in_full - 1] not in ' \t-'
            )
            if (len(prefix) > 2 and not re.match(pub_type_end_pattern, prefix, re.IGNORECASE)
                    and not has_volume_before_dash and not prefix_is_compound_hyphen):
                parsed_is_arc = True
                # Remove the arc from the REAL separator position (arc_pos_in_full),
                # not the first dash — otherwise a hyphenated series name
                # (Spider-Man, X-Men) is sliced at its internal hyphen
                # ("Spider-Man - Blue" -> name "Spider", arc "Man - Blue"). Derive
                # the arc name from the text after the real separator too.
                arc_tail = title[arc_pos_in_full:].lstrip(' \t-–—')
                parsed_arc_name = arc_tail.split('#')[0].strip() or potential_arc
                matched_patterns.append((arc_pos_in_full, len(title)))

    # Publication types (annual, quarterly)
    # Singular or plural: "Annual #1" and "#1 – 80 + Annuals" both carry annuals.
    pub_type_match, keyword = None, None
    for kw in get_publication_types():
        m = re.search(rf'\b{_keyword_pattern(kw)}\b', title, re.IGNORECASE)
        if m and (pub_type_match is None or m.start() < pub_type_match.start()):
            pub_type_match, keyword = m, kw
    if pub_type_match:
        if keyword == 'annual':
            parsed_is_annual = True
        elif keyword == 'quarterly':
            parsed_is_quarterly = True
        after_keyword = title[pub_type_match.end():]
        year_after_match = re.search(r'\b(\d{4})\b(?!\s*\))', after_keyword)
        if year_after_match:
            parsed_publication_year = int(year_after_match.group(1))

    # Range pack detection
    if re.search(r'#\d+\s*[-–—]\s*\d+', title, re.IGNORECASE):
        parsed_is_range_pack = True
        range_match = re.search(r'#(\d+)\s*[-–—]\s*(\d+)', title, re.IGNORECASE)
        if range_match:
            range_start = int(range_match.group(1))
            range_end = int(range_match.group(2))
            if range_end - range_start >= 10:
                parsed_is_bulk_pack = True
        if parsed_is_range_pack:
            fmt_pattern = r'\+\s*(' + '|'.join(re.escape(v) for v in format_variants) + r')s?\b'
            if re.search(fmt_pattern, title, re.IGNORECASE):
                parsed_has_tpb_in_pack = True

    # Multi-series detection
    title_before_parens = original.split('(')[0]
    title_for_analysis = title_before_parens.lower()
    normalized_for_series = title_for_analysis.replace('&', '+').replace('/', '+').replace(' + ', '+')
    normalized_for_series = normalized_for_series.replace('\u2013', '+').replace('\u2014', '+')
    series_separators = normalized_for_series.count('+')
    # Not multi-series if this is an arc (a dash-separated subtitle, not a
    # crossover) — otherwise en/em-dash arcs like "X-Men – Inferno" get flagged.
    if series_separators >= 1 and not parsed_is_arc:
        # Check the range guard against normalized_for_series (where en/em-dashes
        # were converted to '+'), not the raw title — otherwise a same-series
        # en-dash range pack like "Batman #1 – 12" is misflagged as multi-series
        # and silently excluded from results.
        if not re.search(r'#\d+\s*\+\s*\d+', normalized_for_series):
            fmt_pattern = r'\+\s*(' + '|'.join(re.escape(v) for v in format_variants) + r')s?\b'
            if not re.search(fmt_pattern, normalized_for_series, re.IGNORECASE):
                parsed_is_multi_series = True

    # Construct series name by removing all matched patterns
    if matched_patterns:
        matched_patterns.sort(key=lambda x: x[0], reverse=True)
        for start, end in matched_patterns:
            title = title[:start].strip() + ' ' + title[end:].strip()
        title = ' '.join(title.split())

    # Clean up
    title = re.sub(r'[-–—]', ' ', title)
    title = re.sub(r'\s+', ' ', title)
    title = title.strip(' .,')

    return ComicTitle(
        name=title,
        issue=parsed_issue,
        issue_range=parsed_issue_range,
        year=parsed_year,
        publication_year=parsed_publication_year,
        volume=parsed_volume,
        is_annual=parsed_is_annual,
        is_quarterly=parsed_is_quarterly,
        is_arc=parsed_is_arc,
        arc_name=parsed_arc_name,
        format_variants=parsed_format_variants,
        is_multi_series=parsed_is_multi_series,
        is_range_pack=parsed_is_range_pack,
        has_tpb_in_pack=parsed_has_tpb_in_pack,
        is_bulk_pack=parsed_is_bulk_pack,
    )


def match_structured(search: dict, result: dict) -> tuple[int, str]:
    """
    Structured matching between search criteria and parsed result.

    This is an alternative to score_getcomics_result() that uses structured
    data comparison instead of string-based scoring.

    Args:
        search: dict with keys:
            - name: series name (normalized)
            - volume: volume number (or None)
            - issue_number: issue number to match
            - year: publication year (or None)
            - brand: brand keyword if detected (e.g., "Rebirth", "New 52") or None
            - is_annual: True if series is an Annual series
            - is_crossover: True if series is a crossover

        result: dict from parse_result_title() with keys:
            - name: normalized series name from title
            - volume: volume number (or None)
            - issue: issue number (or None)
            - issue_range: tuple (start, end) if range (or None)
            - year: publication year (or None)
            - publication_year: year after variant keyword (or None)
            - is_annual: True if annual detected
            - is_arc: True if dash arc notation detected
            - arc_name: arc name if is_arc
            - format_variants: list of detected format variants (uses format_variants config)

    Returns:
        (score, match_type) where match_type is:
        - "accept": Strong match, should accept
        - "fallback": Range pack or secondary match
        - "reject": No match
    """
    score = 0
    match_type = "reject"

    # Get brand keywords once for use throughout
    brands = get_brand_keywords()

    # ── NAME MATCHING ─────────────────────────────────────────────────────────
    search_name = search.get('name', '').lower().strip()
    result_name = result.get('name', '').lower().strip()
    result_arc_name = (result.get('arc_name') or '').lower().strip()

    # Normalize both names for comparison
    search_name_norm = normalize_series_for_compare(search_name)
    result_name_norm = normalize_series_for_compare(result_name)

    # If result has an arc_name, also consider result name + arc as combined
    if result_arc_name:
        combined_name = normalize_series_for_compare(result_name + ' ' + result_arc_name)
    else:
        combined_name = None

    name_exact_match = search_name == result_name
    name_normalized_match = search_name_norm == result_name_norm
    name_combined_match = combined_name and search_name_norm == combined_name

    if not name_exact_match and not name_normalized_match and not name_combined_match:
        # Check if this is a brand era match
        # e.g., "Batman Vol. 3 - Rebirth" matches "Batman Rebirth" when both have "Rebirth"
        search_brand = search.get('brand', '')
        result_brand_in_name = None

        # Extract brand from result name if present
        for brand in brands:
            if brand.lower() in result_name:
                result_brand_in_name = brand.lower()
                break

        if search_brand:
            if result_brand_in_name == search_brand:
                # Both have same brand - compare base names (using normalized)
                search_base = normalize_series_for_compare(search_name.replace(search_brand, '').strip())
                result_base = normalize_series_for_compare(result_name.replace(result_brand_in_name, '').strip())
                if search_base == result_base:
                    name_exact_match = True
            elif result_brand_in_name is None and not name_exact_match:
                # Search has brand but result doesn't - check if base names match (using normalized)
                # e.g., search "Batman Rebirth" vs result "Batman Vol. 3"
                search_base = normalize_series_for_compare(search_name.replace(search_brand, '').strip())
                result_base_norm = normalize_series_for_compare(result_name.strip())
                if search_base == result_base_norm:
                    # Base names match and search has brand - this is a match
                    name_exact_match = True

        if not name_exact_match:
            return 0, "reject"

    # Name matched - add score
    score += 30

    # ── VOLUME MATCHING ───────────────────────────────────────────────────────
    search_volume = search.get('volume')
    result_volume = result.get('volume')

    if search_volume is not None and result_volume is not None:
        if search_volume == result_volume:
            score += 10
        else:
            # Check if same brand era allows different volumes
            search_brand = search.get('brand', '')
            result_brand_in_name = None
            for brand in brands:
                if brand.lower() in result_name:
                    result_brand_in_name = brand.lower()
                    break

            if search_brand and result_brand_in_name == search_brand:
                # Same brand era - volumes can differ, don't penalize
                pass
            else:
                # Different volumes = different series
                return 0, "reject"

    # ── ISSUE MATCHING ────────────────────────────────────────────────────────
    search_issue = search.get('issue_number', '')
    result_issue = result.get('issue')
    result_range = result.get('issue_range')

    if result_range:
        # Range pack - check if target issue is in range. Ranges are integer-only;
        # a decimal/suffix issue ("001.1"/"1.MU") can't be int()'d, so compare on
        # its integer part and treat a non-numeric issue as out-of-range.
        try:
            search_issue_int = int(str(search_issue).split('.')[0])
        except (ValueError, TypeError):
            search_issue_int = None
        if search_issue_int is not None and result_range[0] <= search_issue_int <= result_range[1]:
            score += 10  # Range contains target
            match_type = "fallback"
        else:
            # Range doesn't contain target
            return 0, "reject"
    elif result_issue:
        # Standalone issue - must match
        if search_issue == result_issue:
            score += 30
            match_type = "accept"
        else:
            # Wrong issue number
            return 0, "reject"
    else:
        # No issue in result - can't confirm match
        score -= 10

    # ── YEAR MATCHING ────────────────────────────────────────────────────────
    search_year = search.get('year')
    result_year = result.get('year') or result.get('publication_year')

    if search_year and result_year:
        if search_year == result_year:
            score += 20
        else:
            # Wrong year - for non-range packs, this is a harder rejection
            # because the exact issue should have the right year
            if match_type != "fallback":
                score -= 30  # Stronger penalty for exact matches
            else:
                score -= 20  # Range packs can span years


    # ── SERIES TYPE COMPATIBILITY ─────────────────────────────────────────────
    # Annual series must match annual
    if search.get('is_annual') and not result.get('is_annual'):
        # Searching for Annual but result isn't
        return 0, "reject"
    elif result.get('is_annual') and not search.get('is_annual'):
        # Result is Annual but searching for regular
        score -= 30

    # Arc sub-series - penalized but check if base names match first
    # Arcs like "Batman - Court of Owls" are DIFFERENT from plain "Batman" issues
    # even though they share the base series name
    if result.get('is_arc'):
        # If search doesn't have arc info, check if base names match
        # e.g., search "Batman Year One" vs result "Batman - Year One" with arc=True
        # The base names should be considered matching
        search_name_for_compare = search.get('name', '').lower().replace(':', ' ').replace('-', ' ').replace('  ', ' ')
        result_name_for_compare = result.get('name', '').lower().replace(':', ' ').replace('-', ' ').replace('  ', ' ')
        if search_name_for_compare == result_name_for_compare:
            # Base names match but this is an arc sub-series - force fallback
            # because arcs are story lines, not main series issues
            if match_type == "accept":
                match_type = "fallback"
            else:
                score -= 30
            # Arcs can be fallback if score is positive
            if match_type == "fallback" or score >= FALLBACK_MIN:
                pass  # Keep as fallback
            else:
                return score, "reject"
        else:
            score -= 30
            # Arcs can be fallback if score is positive
            if match_type == "fallback" or score >= FALLBACK_MIN:
                pass  # Keep as fallback
            else:
                return score, "reject"

    # Format variants (TPB, omnibus, oneshot)
    # These are format differences, not different series
    # But they should be fallback, not accept - a TPB containing issue #1 is
    # a secondary match compared to direct single-issue #1
    result_format_variants = result.get('format_variants', [])
    if result_format_variants:
        if not search.get('is_annual'):  # Not an annual series
            # Force fallback for format variants (even with exact issue match)
            if match_type == "accept":
                match_type = "fallback"
            else:
                score -= 20

    # ── FINAL DECISION ────────────────────────────────────────────────────────
    # For range packs, ALWAYS return "fallback" (not "accept") even if score is high
    # Range packs are by definition bulk/fallback matches
    if match_type == "fallback":
        return max(score, FALLBACK_MIN), "fallback"

    if score >= ACCEPT_THRESHOLD:
        return score, "accept"
    else:
        return max(0, score), "reject"


def score_getcomics_result(
    result_title: str,
    series_name: str,
    issue_number: str,
    year: int,
    accept_variants: list = None,
    series_volume: int = None,
    volume_year: int = None,
    publisher_name: str = None,
    series_aliases: list = None,
    return_issue_matched: bool = False,
    collected_series: bool | None = None,
) -> tuple:
    """
    Score a GetComics search result against a wanted issue.

    Args:
        result_title: Title from GetComics search result
        series_name: Series name to match
        issue_number: Issue number to match
        year: Year to match (used for year-in-title matching)
        accept_variants: Optional list of variant types to accept without penalty.
                        E.g., ['annual'] - if Annual is detected but user searched for it,
                        don't penalize as sub-series. Maps to global VARIANT_TYPES config.
        series_volume: Volume number of the series (e.g., 3 for "Vol. 3")
        volume_year: Volume year of the series (e.g., 2024 for "Flash Gordon 2024")
        publisher_name: Publisher name for brand keyword matching (e.g., "DC", "Marvel")
        series_aliases: Optional list of GetComics search aliases for the series
                        (e.g., ["2000AD"] for series "2000 AD"). The result is
                        scored against the series name and each alias; the best
                        score wins.
        collected_series: True when the series' issues are collected volumes
                        (helpers.collection.is_collected_series). The title must
                        then name a collected edition: a single issue or a pack
                        of singles is rejected whatever it scores. None (not
                        known) scores the series as single issues.
    Returns:
        (score, range_contains_target, series_match), or, when
        ``return_issue_matched`` is True,
        (score, range_contains_target, series_match, issue_matched).
        - score:                 Integer score; higher = better match
        - range_contains_target: True if title is a range pack containing the issue
        - series_match:          True if series name matched the title
        - issue_matched:         True if the target issue number was positively
                                 confirmed in the title (used by Usenet auto-download
                                 to require a confirmed issue before accepting)

    Scoring (max 95 + bonuses):
        +30  Series name match (starts-with, handles "The" prefix swaps)
        +15  Title tightness (zero extra words beyond series/issue/year; bracketed
             release tags after the year group are not words)
        +30  Issue number match via #N or "Issue N" pattern
        +20  Issue number match via standalone bare number (lower confidence)
        +20  Issue year match (title year == issue pub year — strongest signal)
        +10  Volume year match (title year == volume start year +/-1) when issue year not found
        +10  Volume match (when both search and result have explicit volumes)

    Penalties:
        -10  Title tightness (1+ extra words)
        -30  Sub-series detected (dash after series name OR variant keyword)
        -30  Different series (remaining text indicates different series)
        -30  The prefix swap used but remaining does not match (e.g., The Flash Gordon vs Flash Gordon)
        -10  Title has no year at all while the issue's or the volume's year is known
        -10  Title has a year, volume_year set but no issue_year, and year doesn't match volume_year
        -30  Title year matches NEITHER volume_year nor issue_year when both are known
             (drops wrong-volume-reprint collisions below ACCEPT threshold)
        -20  Wrong year explicitly present in title (when only issue year is set)
        -30  Collected edition keyword (omnibus, TPB, hardcover, etc.)
        -40  Confirmed issue mismatch (#N present but points to wrong number)
        -40  Volume mismatch (both search and result have explicit volumes but they differ)
        -50  Format pack mismatch (searching for regular issue, result is a TPB/omnibus/
             oneshot pack); -10 instead when the result is an issue *range* pack
        -10  Format pack partial (searching for format, result pack contains format but not standalone)

    Sub-series handling:
        - Variants (Annual, TPB, Quarterly, etc.): Penalized unless variant keyword in accept_variants
        - Arcs (Batman - Court of Owls): ALWAYS penalized - arc issue numbering differs from main series
        - Different Series (Batman Inc, Flash Gordon): Penalized - not the same series

    "The" prefix handling:
        The swap logic allows "The Flash" to match "Flash" for series flexibility.
        However, if the search uses "The " but result doesn't (or vice versa),
        the match is penalized as a different series.

    Range fallback logic:
        When a range like "#1-12" contains the target issue,
        range_contains_target=True is returned and the score is capped below
        ACCEPT_THRESHOLD. Use accept_result() to decide whether to use it.
        FALLBACK requires series_match=True — arc sub-series range packs ARE allowed
        (arcs are often bundled in packs).
    """
    best = score_result(
        result_title, series_name, issue_number, year,
        accept_variants=accept_variants,
        series_volume=series_volume,
        volume_year=volume_year,
        publisher_name=publisher_name,
        series_aliases=series_aliases,
        collected_series=collected_series,
    )
    result = (best.score, best.range_contains_target, best.series_match, best.issue_matched)
    return result if return_issue_matched else result[:3]


def score_result(
    result_title: str,
    series_name: str,
    issue_number: str,
    year: int,
    accept_variants: list = None,
    series_volume: int = None,
    volume_year: int = None,
    publisher_name: str = None,
    series_aliases: list = None,
    collected_series: bool | None = None,
) -> ComicScore:
    """Score a result like :func:`score_getcomics_result`, returning the whole
    :class:`ComicScore` instead of a tuple.

    For a caller that needs more than the score to choose between results:
    Usenet and DC++ read ``year_matched`` to prefer a dated release over an
    undated one (:func:`better_accept`).
    """
    # Try the canonical series name plus any configured GetComics search
    # aliases, keeping the best-scoring match. A series listed as "2000 AD"
    # won't startswith-match a "2000AD" result title, but scoring against its
    # "2000AD" alias will — this mirrors the manual search, which swaps the
    # alias in as the query name.
    names = [series_name]
    for alias in (series_aliases or []):
        alias = (alias or "").strip()
        if alias and alias.lower() != series_name.lower() and alias not in names:
            names.append(alias)

    best = None
    for name in names:
        search = search_criteria(
            series_name=name,
            issue_number=issue_number,
            year=year,
            series_volume=series_volume,
            volume_year=volume_year,
            publisher_name=publisher_name,
            accept_variants=accept_variants,
            collected_series=collected_series,
        )
        comic_score = score_comic(result_title, search)
        if best is None or comic_score.score > best.score:
            best = comic_score
    return best


_COLLECTED_NUMBER = re.compile(
    r'\b(?:vol(?:ume)?\.?|v|book)\s*\.?\s*0*(\d+)\b', re.IGNORECASE)
_COLLECTED_WORD = re.compile(
    r'\b(?:tp|hc|gn|ogn|compendium|collection|collected|complete)\b', re.IGNORECASE)


def score_comic(result_title: str, search: SearchCriteria) -> ComicScore:
    """Score a comic title against search criteria — pure functional core.

    A series of single issues is scored by :func:`_score_issue_title`. A series
    whose issues are collected volumes (``search.collected_series``) is read by
    :func:`_score_collected_title` instead, and may never be satisfied by a
    title that names an issue: "Laura Kinney – Wolverine #2 (2025)" is the
    single, not volume 2 of the trade series, and it scored 95 (#730).
    """
    if search.collected_series:
        collected = _score_collected_title(result_title, search)
        if collected is not None:
            return collected
    scored = _score_issue_title(result_title, search)
    if search.collected_series and (scored.issue_matched or scored.range_contains_target):
        return ComicScore(score=-100, range_contains_target=scored.range_contains_target)
    return scored


def _score_collected_title(result_title: str, search: SearchCriteria) -> ComicScore | None:
    """Score a title that names a collected edition, for a collected series.

    Returns None when the title carries no collected marker ("Vol. 2", "v02",
    "Book 2", TPB, HC, Omnibus...), leaving it to the single-issue scorer --
    whose only way through for such a series is the unnumbered one-shot rule.

    - The volume number is the issue number: "Vol. 2" is #2, and any other
      number is a different book. A title with a format word and no number
      can only be #1, and only when it carries the wanted year.
    - Text between the series name and the marker is another book ("Batman
      Beyond Vol. 2" is not Batman); the subtitle after it is ignored.
    - A run of volumes ("Vol. 1 – 9") is not taken: nothing downstream can
      split it.
    """
    title_lower = result_title.lower()
    title_normalized = (title_lower
        .replace('&', '+').replace('/', '+').replace(' and ', ' + ')
        .replace('\u2013', '+').replace('\u2014', '+'))
    delta, series_match, _, remaining, _, _ = _score_series_match(
        title_lower, title_normalized, search)
    if not series_match:
        return None
    if _UNOFFICIAL_MARKER.search(remaining):
        return ComicScore(score=-100)

    number = _COLLECTED_NUMBER.search(remaining)
    format_words = [m for m in (
        re.search(rf'(?<![a-z]){_keyword_pattern(kw)}(?![a-z])', remaining)
        for kw in get_format_variants()) if m]
    word = _COLLECTED_WORD.search(remaining)
    if word:
        format_words.append(word)
    series_is_format = _detect_searching_for_format(
        search.series_name.lower(), get_format_variants())
    if not number and not format_words and not series_is_format:
        return None
    if not number and not format_words:
        # "Batman Omnibus #2": the series name is the only marker, so the
        # single-issue scorer reads the number and score_comic lets it stand.
        return None

    reject = ComicScore(score=0, series_match=True)

    # Only the text before the marker names the book.
    cut = number.start() if number else min(m.start() for m in format_words)
    paren = remaining.find('(')
    if paren != -1:
        cut = min(cut, paren)
    head = remaining[:cut]
    for kw in get_format_variants():
        head = re.sub(rf'(?<![a-z]){_keyword_pattern(kw)}(?![a-z])', ' ', head)
    head = _COLLECTED_WORD.sub(' ', head)
    if re.search(r'[a-z0-9]', head):
        return reject

    issue_num = str(search.issue_number).lstrip('0') or '0'
    if number:
        if re.match(r'\s*[-+\u2013\u2014]\s*\d', remaining[number.end():]):
            return reject
        if (number.group(1).lstrip('0') or '0') != issue_num:
            return reject
    elif issue_num != '1':
        return reject

    score, _, year_mismatch = _score_year(
        delta + 30, result_title, remaining, search, search.series_name.lower(), issue_num)
    year_matched = score > delta + 30
    issue_matched = bool(number) or year_matched
    if year_mismatch or not issue_matched:
        score = min(score, ACCEPT_THRESHOLD - 1)
    if _is_undated_back_issue(remaining, search):
        score = min(score, ACCEPT_THRESHOLD - 1)
    return ComicScore(score=score, series_match=True, issue_matched=issue_matched,
                      year_matched=year_matched)


def _score_issue_title(result_title: str, search: SearchCriteria) -> ComicScore:
    """
    Score a title against a series of single issues.

    This is the main scoring composition. It delegates to small, focused helpers
    for each scoring phase while maintaining sequential state.

    Args:
        result_title: Raw GetComics result title string
        search: SearchCriteria dataclass with all search parameters

    Returns:
        ComicScore with score, series_match, sub_series_type, and all
        intermediate state used for downstream scoring decisions.
    """
    score = 0
    title_lower = result_title.lower()
    title_normalized = (title_lower
        .replace('&', '+').replace('/', '+').replace(' and ', ' + ')
        .replace('\u2013', '+').replace('\u2014', '+'))

    issue_str = str(search.issue_number)
    issue_num = issue_str.lstrip('0') or '0'
    is_dot_issue = '.' in issue_str
    series_lower = search.series_name.lower()

    # Parse title into structured data
    parsed = parse_result_title(result_title)
    result_volume = parsed.volume
    result_format_variants = parsed.format_variants
    result_has_format = len(result_format_variants) > 0

    # Detect "searching for format" — series name contains format variant keyword
    searching_for_format = _detect_searching_for_format(series_lower, result_format_variants)

    # Series name matching — must happen before range rejection logic
    delta, series_match, sub_series_type, remaining, used_the_swap, detected_variant = \
        _score_series_match(title_lower, title_normalized, search)

    score += delta

    if not series_match:
        return ComicScore(score=score, series_match=False)

    # A fan-made or unofficial edition is never the wanted issue, whatever it
    # scores (#730). Read from the text after the series name, so a series
    # whose own name carries the word is not caught.
    if _UNOFFICIAL_MARKER.search(remaining):
        return ComicScore(score=-100)

    # Range detection — early return for DIFFERENT-SERIES ranges ending on target
    range_contains_target = _detect_range_contains_target(title_lower, issue_num)
    range_ends_on_target = _detect_range_ends_on_target(title_lower, issue_num)
    if range_ends_on_target and sub_series_type is not None:
        return ComicScore(score=-100, range_contains_target=True)
    # Arcs have their own issue numbering — range containing target is NOT that issue
    if sub_series_type == 'arc' and range_contains_target:
        return ComicScore(score=-100, range_contains_target=True)
    if range_contains_target and result_has_format and sub_series_type is not None:
        return ComicScore(score=-100, range_contains_target=True)

    # Volume matching
    if search.series_volume is not None and result_volume is not None:
        if search.series_volume == result_volume:
            score += 10
        elif not series_has_same_brand(search.series_name, result_title, search.publisher_name):
            # A pack that names another volume is that volume's run. As a score
            # the -40 was cancelled by name + range points and landed on exactly
            # FALLBACK_MIN: one wanted Wolverine Vol. 3 issue queued the
            # 189-issue Vol. 2 pack (#730).
            if range_contains_target:
                return ComicScore(score=-100, range_contains_target=True)
            score -= 40

    # Variant acceptance
    variant_accepted = False
    if sub_series_type in ('variant', 'arc'):
        series_name_norm = series_lower.replace('-', '').replace('\u2013', '').replace('\u2014', '').lower()
        det_norm = (detected_variant or '').replace('-', '').lower()
        if det_norm and det_norm in series_name_norm:
            variant_accepted = True
        elif detected_variant:
            pub_types = set(get_publication_types())
            if det_norm not in pub_types:
                for kw in search.accept_variants:
                    kw_n = kw.replace('-', '').lower()
                    if (kw_n == det_norm or det_norm.startswith(kw_n) or kw_n in det_norm):
                        variant_accepted = True
                        break

    # A publication type numbers its own issues, like an arc: "Batman Annual
    # #1 – 5" holds no regular Batman #2, whatever the range says. (A "+ Annuals"
    # add-on never gets here -- it is not a sub-series.)
    if (sub_series_type == 'variant' and not variant_accepted and range_contains_target
            and detected_variant in set(get_publication_types())):
        return ComicScore(score=-100, range_contains_target=True)

    # Sub-series penalty (arcs penalized only when range doesn't contain target)
    should_penalize = (
        sub_series_type is not None and not variant_accepted and not range_contains_target
    )
    if should_penalize:
        score -= 30

    # Format mismatch penalty
    if result_has_format and not searching_for_format:
        score -= 50 if not parsed.issue_range else 10
    elif searching_for_format and not result_has_format and sub_series_type is None:
        score -= 10

    # Remaining analysis: check if text after series name indicates a different series
    remaining_is_different_series, rem_delta = _score_remaining(
        remaining, sub_series_type, used_the_swap,
        name_years={str(y) for y in (search.year, search.volume_year) if y},
    )
    score += rem_delta

    # A range under another series' name holds that series' issues: "Green
    # Lantern Corps #0 – 37" has no Green Lantern #0 in it. Same reasoning as
    # the arc rejection above. (A "The" swap is a naming difference, not a
    # different run, so it keeps its range fallback.)
    if range_contains_target and remaining_is_different_series and not used_the_swap:
        return ComicScore(score=-100, range_contains_target=True)

    allow_issue_match = series_match and (
        (sub_series_type is None and not remaining_is_different_series) or
        (variant_accepted and sub_series_type != 'arc') or
        (sub_series_type == 'arc' and range_contains_target and not remaining_is_different_series)
    ) and not (result_has_format and not searching_for_format)

    # ── Scoring phases ─────────────────────────────────────────────────────────

    # Phase 1: Issue matching (+30/#N, +20/standalone, -40/mismatch)
    score, issue_matched = _score_issue(
        score, title_lower, result_title, issue_num, is_dot_issue,
        allow_issue_match, series_match, range_contains_target, remaining
    )

    # Phase 2: Year matching (+20/-20, +10/-10 with volume_year)
    score_before_year = score
    score, year_in_series_name, year_mismatch = _score_year(
        score, result_title, remaining, search, series_lower, issue_num
    )
    year_matched = score > score_before_year
    # A pack dated outside the wanted run is another volume's run: "30 Days of
    # Night #1 – 6 (2017-2018)" for the series that started in 2012 (#730).
    if range_contains_target and year_mismatch:
        return ComicScore(score=-100, range_contains_target=True)
    # ...and so is a pack that began before the wanted volume did. When one run
    # ends in the year the next begins, the old run's span holds the wanted
    # issue's year and reads as a match above: "Marvel Adventures – Spider-Man
    # #1 – 61 (2005-2010)" tied with the real 2010 pack (#858).
    if range_contains_target and _span_starts_before_volume(result_title, search.volume_year):
        return ComicScore(score=-100, range_contains_target=True)

    # ...and so is a pack that opens the run at #1 well after the wanted volume
    # began. Batman (2011) #50 came out in 2016, inside the span of the next
    # volume's "Batman #1 – 85 (2016-2020)" (#558).
    if range_contains_target and _pack_opens_a_later_volume(result_title, search.volume_year):
        return ComicScore(score=-100, range_contains_target=True)

    # Phase 3: Title tightness (+15/-10)
    score += _score_title_tightness(title_lower, series_lower, issue_num, is_dot_issue, search)

    # Phase 4: Collected edition penalty (-30)
    score += _score_collected_edition(title_lower, series_lower, sub_series_type, variant_accepted)

    # Range fallback cap
    if range_contains_target and score >= FALLBACK_MIN:
        score = min(score, ACCEPT_THRESHOLD - 1)

    # Issue evidence (#729). A title that names neither the wanted issue nor a
    # range holding it is not a match for that issue, however well the series
    # name fits: "Empyre" scored 45 on name + tightness alone and was accepted
    # for every missing issue of Empyre. A score never overrides that -- a
    # missed download is retried next sweep, a wrong one is found by hand.
    unnumbered_oneshot = False
    if not issue_matched and not range_contains_target:
        unnumbered_oneshot = _is_unnumbered_oneshot(
            title_lower, series_lower, issue_num, search,
            sub_series_type, remaining_is_different_series)
        if not unnumbered_oneshot:
            score = min(score, ACCEPT_THRESHOLD - 1)

    # A title with no year says nothing about which volume it is, and the
    # scorer treated that as agreement: "Amazing Fantasy #15" was accepted for
    # the 2004 series and was the 2012 reprint (#730). Posts without a year are
    # listing entries for new releases, so only a back-catalogue issue is held
    # back; a current one still downloads.
    if not range_contains_target and _is_undated_back_issue(remaining, search):
        score = min(score, ACCEPT_THRESHOLD - 1)

    return ComicScore(
        score=score,
        unnumbered_oneshot=unnumbered_oneshot,
        range_contains_target=range_contains_target,
        series_match=series_match,
        sub_series_type=sub_series_type,
        variant_accepted=variant_accepted,
        detected_variant=detected_variant,
        used_the_swap=used_the_swap,
        remaining_is_different_series=remaining_is_different_series,
        year_in_series_name=year_in_series_name,
        issue_matched=issue_matched,
        year_matched=year_matched,
    )


_UNOFFICIAL_MARKER = re.compile(
    r'\bfan[\s-]?(?:made|edit(?:ed|s)?)\b|\bunofficial\b|\bbootleg\b|\bcustom\s+omnibus\b',
    re.IGNORECASE)
_TITLE_YEAR = re.compile(r'\b(?:19|20)\d{2}\b')
_YEAR_SPAN = re.compile(r'\b((?:19|20)\d{2})\s*[-\u2013\u2014]\s*((?:19|20)\d{2})\b')


def _is_undated_back_issue(remaining: str, search: SearchCriteria) -> bool:
    """Whether a title carries no year while the wanted issue is back catalogue.

    ``remaining`` is the title after the series name, so a year that is part of
    the name ("Spider-Man 2099") is not mistaken for a date. "Back catalogue"
    is older than last year; the clock is read per call. An issue with no known
    year is never held back.
    """
    wanted_year = search.year or search.volume_year
    if not wanted_year or _TITLE_YEAR.search(remaining or ''):
        return False
    return int(wanted_year) < _current_year() - 1


def _current_year() -> int:
    """This year. A function so the tests can pin the clock."""
    return time.localtime().tm_year


def _year_in_title_span(title: str, year: int | None) -> bool:
    """True when ``year`` lies inside a "(2001-2008)" span in the title."""
    if not year:
        return False
    return any(int(a) <= year <= int(b) for a, b in _YEAR_SPAN.findall(title))


def _span_starts_before_volume(title: str, volume_year: int | None) -> bool:
    """True when a "(2005-2010)" span in the title opens before the volume began.

    A run cannot start before its own series, whatever issue it starts on, so
    this does not ask for "#1". One year is tolerated, as everywhere else
    (cover date against store date). No span or no volume year says nothing:
    the reading-list path has no volume year and is untouched.
    """
    if not volume_year:
        return False
    return any(int(a) < volume_year - 1 for a, _ in _YEAR_SPAN.findall(title))


_PACK_FROM_ONE = re.compile(r'#0*1\s*[-\u2013\u2014]\s*#?\d')


def _pack_opens_a_later_volume(title: str, volume_year: int | None) -> bool:
    """True when a "#1 – 85 (2016-2020)" pack starts after the volume began.

    A volume's #1 comes out when the volume begins, so a pack from #1 dated
    later is another volume's. Only packs from #1: "#41 – 52 (2015-2016)" is a
    later stretch of the same run. The same one year is tolerated.
    """
    if not volume_year or not _PACK_FROM_ONE.search(title):
        return False
    spans = _YEAR_SPAN.findall(title)
    return bool(spans) and all(int(a) > volume_year + 1 for a, _ in spans)


_ONESHOT_NOISE = frozenset({
    'the', 'a', 'an', 'of', 'and', 'in', 'by', 'for', 'to', 'from', 'with',
    'on', 'at', 'or', 'is', 'vol', 'volume', 'comic', 'comics', 'getcomics'})


def _is_unnumbered_oneshot(
    title_lower: str,
    series_lower: str,
    issue_num: str,
    search: SearchCriteria,
    sub_series_type: str | None,
    remaining_is_different_series: bool,
) -> bool:
    """Whether a title with no issue number may still stand for the wanted issue.

    The one exception to the issue-evidence rule: a one-shot or graphic novel is
    posted under its name alone ("Batman – The Killing Joke (2008)"). All of
    these must hold, and each closes a way the bare-title bug got in:

    - the wanted issue is #1 -- a bare page can never be issue 3 of a series;
    - the title carries the issue's year or the volume's start year, so it is
      this edition and not merely something of the same name;
    - the title is nothing but the series name and that year -- one extra word
      is a tie-in, a format or a different book.
    """
    if issue_num != '1' or sub_series_type is not None or remaining_is_different_series:
        return False
    years = {str(y) for y in (search.year, search.volume_year) if y}
    title_years = set(re.findall(r'\b(\d{4})\b', title_lower))
    if not years or not (years & title_years):
        return False
    expected = set(re.findall(r'[a-z0-9]+', series_lower)) | years
    return all(
        w in expected or w in _ONESHOT_NOISE or len(w) < 2
        for w in re.findall(r'[a-z0-9]+', title_lower))


def _named_issue(title_lower: str, remaining: str, is_dot_issue: bool) -> str | None:
    """The issue a title names in the issue position, or None when it names none.

    An explicit "#N" / "issue N" anywhere, else a bare number that opens the
    text after the series name: Usenet and DC++ titles rarely use '#', and a
    bare wrong issue in that slot must still be caught.
    """
    # Capture an alphanumeric suffix too (".MU"/".NOW") so a correct suffix
    # issue isn't falsely flagged as a mismatch against a numeric-only regex.
    explicit = re.search(r'(?:#|issue\s)0*(\d+(?:\.\w+)?)\b', title_lower, re.IGNORECASE)
    if explicit:
        return explicit.group(1).lstrip('0') or '0'
    if is_dot_issue or not remaining:
        return None
    rem = remaining.lstrip()
    if rem[:1] in ('-', '–', '—', ':', '(', '['):
        return None
    bare = re.match(r'^0*(\d+(?:\.\w+)?)\b', rem)
    if not bare:
        return None
    token = bare.group(1)
    int_part = token.split('.')[0]
    # A 4-digit calendar year (e.g. "2025 Annual") is not an issue.
    if len(int_part) == 4 and 1900 <= int(int_part) <= 2099:
        return None
    return token.lstrip('0') or '0'


def _score_issue(
    score: int,
    title_lower: str,
    result_title: str,
    issue_num: str,
    is_dot_issue: bool,
    allow_issue_match: bool,
    series_match: bool,
    range_contains_target: bool,
    remaining: str,
) -> tuple[int, bool]:
    """
    Phase 1 — Issue number matching.

    ``remaining`` is the lowercased text after the series name (the "issue
    slot"); it lets the mismatch check catch a bare wrong issue number, since
    Usenet titles rarely use a '#' prefix.

    Returns (new_score, issue_matched).
    """
    issue_matched = False
    if is_dot_issue:
        if allow_issue_match:
            for pattern in [
                rf'#0*{re.escape(issue_num)}\b',
                rf'issue\s*0*{re.escape(issue_num)}\b',
                rf'\b0*{re.escape(issue_num)}\b',
            ]:
                if re.search(pattern, title_lower, re.IGNORECASE):
                    score += 30
                    issue_matched = True
                    break
    else:
        if allow_issue_match:
            for pattern in [rf'#0*{re.escape(issue_num)}\b', rf'issue\s*0*{re.escape(issue_num)}\b']:
                if re.search(pattern, title_lower, re.IGNORECASE):
                    score += 30
                    issue_matched = True
                    break
            # A title that names another issue in the issue position is that
            # issue. The standalone search below reads the whole title, so for
            # wanted #2 it took the count out of "Filthy Lambs 001 (2026)
            # (2 covers)" and the mismatch check after it never ran.
            named = _named_issue(title_lower, remaining, is_dot_issue)
            if not issue_matched and (
                    named is None or named == issue_num or range_contains_target):
                standalone = re.search(rf'\b0*{re.escape(issue_num)}\b', title_lower)
                if standalone:
                    prefix = result_title[max(0, standalone.start() - 10):standalone.start()].lower()
                    # Skip numbers that are a range/volume marker, or the total in
                    # an "N of M" count (e.g. "1 of 5" \u2014 the 5 is the count, not
                    # the issue), which would otherwise be read as issue M.
                    if not re.search(r'[-\u2013\u2014]\s*$', prefix) and \
                       not re.search(r'\bvol(?:ume)?\.?\s*$', prefix) and \
                       not re.search(r'\bof\s*$', prefix):
                        score += 20
                        issue_matched = True

    # Confirmed issue mismatch
    if not issue_matched and series_match and not range_contains_target:
        found_num = _named_issue(title_lower, remaining, is_dot_issue)
        if found_num is not None and found_num != issue_num:
            score -= 40

    return score, issue_matched


def _score_year(
    score: int,
    result_title: str,
    remaining: str,
    search: SearchCriteria,
    series_lower: str,
    issue_num: str,
) -> tuple[int, bool, bool]:
    """
    Phase 2 — Year matching.

    Returns (new_score, year_in_series_name, year_mismatch).
    year_in_series_name is True when a year at the start of remaining text
    is part of the series name (e.g. "Flash Gordon Annual 2014" — the 2014
    belongs to the series name, not a publication year to match).
    year_mismatch is True when the title is dated and its date fits neither the
    wanted issue nor the volume; a range pack is rejected on it. A pack's
    "(2001-2008)" span matches any issue year inside it, not only its two ends.
    """
    year_in_series_name = False
    year_mismatch = False
    in_span = _year_in_title_span(result_title, search.year)
    if search.volume_year is not None:
        result_years = re.findall(r'\b(\d{4})\b', result_title)
        if result_years:
            year_ints = [int(y) for y in result_years]
            ryr = year_ints[0]
            vol_match = (ryr == search.volume_year or abs(ryr - search.volume_year) == 1)
            issue_match = search.year is not None and (
                search.year in year_ints or in_span)

            if issue_match:
                # Title year matches the wanted issue's publication year — strongest
                # signal. GetComics posts for ongoing long-running series typically
                # use the issue's pub year rather than the volume start year, so
                # this correctly distinguishes reprints/reboots sharing an issue number.
                score += 20
            elif vol_match:
                score += 10
            elif search.year is not None:
                # Both volume_year and issue_year are known, yet the title's year
                # matches neither. This is a strong signal of a wrong-volume match
                # (common on reboots sharing issue numbers) — penalize hard enough
                # to drop a same-series-and-issue-number collision below ACCEPT.
                score -= 30
                year_mismatch = True
            else:
                score -= 10
                year_mismatch = True
        else:
            # No year at all. With a volume year known this used to cost
            # nothing, while the branch below charged 10 for it -- so the
            # undated "ComicTitle 05" (any volume's #5) outscored the dated
            # scene release of the wanted one (#876).
            score -= 10
    else:
        if remaining and search.year is None:
            yr_match = re.match(r'^(\d{4})\s+', remaining.strip())
            if yr_match:
                rem_check = (remaining.replace('-', '').replace('\u2013', '')
                             .replace('\u2014', '').lower())
                after = rem_check[yr_match.end():]
                for kw in get_variant_types():
                    if after.startswith(kw):
                        year_in_series_name = True
                        break

        if search.year and (str(search.year) in result_title or in_span):
            score += 20 if not year_in_series_name else -20
        elif search.year:
            other_years = re.findall(r'\b(\d{4})\b', result_title)
            if other_years:
                if any(int(y) != search.year for y in other_years):
                    score -= 20
                    # With no volume year to go by, a pack dated one year off
                    # still holds the issue (cover date against store date).
                    year_mismatch = not any(
                        abs(int(y) - search.year) <= 1 for y in other_years)
            else:
                score -= 10

    return score, year_in_series_name, year_mismatch


_BRACKET_GROUP = re.compile(r'\([^()]*\)|\[[^\[\]]*\]')


def _strip_release_tags(title: str) -> str:
    """Drop the bracketed groups that follow the title's year group.

    A scene release is named "Series 005 (2026) (Digital) (Shan-Empire)" or
    "Series 005 [2026] [Digital] [F] [Shan-Empire]": everything bracketed after
    the year is the format and the release group, not part of the title. Only
    those groups go. Text outside brackets, and any group before the year,
    still counts, and an undated title is returned as it is.
    """
    for group in _BRACKET_GROUP.finditer(title):
        if _TITLE_YEAR.search(group.group()):
            return title[:group.end()] + _BRACKET_GROUP.sub(' ', title[group.end():])
    return title


def _score_title_tightness(
    title_lower: str,
    series_lower: str,
    issue_num: str,
    is_dot_issue: bool,
    search: SearchCriteria,
) -> int:
    """
    Phase 3 — Title tightness bonus/penalty.

    Returns the score delta: +15 for a tight match, -10 for loose.

    Release tags after the year are not words of the title
    (:func:`_strip_release_tags`), and the volume's start year is as expected
    as the issue's: both used to make the correctly dated release "loose" and
    a bare undated title "tight", a 25-point swing the wrong way (#876).
    """
    title_lower = _strip_release_tags(title_lower)
    noise = {'the', 'a', 'an', 'of', 'and', 'in', 'by', 'for', 'to', 'from', 'with', 'on', 'at', 'or', 'is'}
    expected = set(re.findall(r'[a-z0-9]+', series_lower))
    expected.add(issue_num)
    if is_dot_issue:
        expected.add(issue_num.split('.')[0])
    if search.year:
        expected.add(str(search.year))
    if search.volume_year:
        expected.add(str(search.volume_year))
    expected.update(['vol', 'volume', 'issue', 'comic', 'comics'])
    title_words = [w for w in re.findall(r'[a-z0-9]+', title_lower)
                   if w not in noise and len(w) > 1]
    extra = len(title_words) - sum(
        1 for w in title_words
        if w in expected or (w.isdigit() and (w.lstrip('0') or '0') == issue_num))
    return 15 if extra == 0 else -10


def _score_collected_edition(
    title_lower: str,
    series_lower: str,
    sub_series_type: str | None,
    variant_accepted: bool,
) -> int:
    """
    Phase 4 — Collected edition penalty.

    Returns the score delta: -30 if the result title looks like a collected
    edition (TPB, omnibus, compendium, etc.) but the search is for a single issue.
    A publication type joined onto a run of issues ("#1 – 80 + Annuals") is an
    add-on to a range pack, not a collected edition.
    """
    if sub_series_type is not None or variant_accepted:
        return 0
    title_rem = title_lower.replace(series_lower, '', 1)
    if title_rem == title_lower:
        # Matched only loosely ("Flash Gordon: Quarterly" vs "Flash Gordon
        # Quarterly"), so the literal name is not in the title; a keyword that
        # belongs to the series name must still not count as a format.
        loose_rem = _strip_loose_prefix(title_lower, series_lower)
        if loose_rem is not None:
            title_rem = loose_rem
    for kw in get_format_variants() + [r'\bcompendium\b',
           r'\bcomplete\s+collection\b', r'\blibrary\s+edition\b', r'\bbook\s+\d+\b']:
        if re.search(kw, title_rem):
            return -30
    pub_pattern = r'\b(?:' + '|'.join(_keyword_pattern(p) for p in get_publication_types()) + r')\b'
    for m in re.finditer(pub_pattern, title_rem):
        if not _is_publication_addon(title_rem, m):
            return -30
    return 0


_LEADING_VOLUME = re.compile(r'^vol\.?\s*\d+\b\s*', re.IGNORECASE)
_ISSUE_MARKER = re.compile(r'#|\bissues?\s*\d', re.IGNORECASE)
_NAME_NUMBER = re.compile(
    r"^(\d[\w.']*)\s+(?:vol\.?\s*\d+\s+)?(?:#|issues?\s*\d)", re.IGNORECASE)


def _score_remaining(
    remaining: str,
    sub_series_type: str | None,
    used_the_swap: bool,
    name_years: set[str] | frozenset[str] = frozenset(),
) -> tuple[bool, int]:
    """
    Analyze text remaining after the series name to determine if it indicates
    a different series and calculate any score penalty.

    Args:
        remaining: Text after the series name in the result title (may be empty)
        sub_series_type: 'variant', 'arc', 'different_edition' or None from series matching
        used_the_swap: True if "The " prefix swap was used to match the series
        name_years: the wanted issue's and volume's years, as strings. A
            leading number equal to one of them is a date, not part of a name.

    Returns:
        (remaining_is_different_series, score_delta):
        - remaining_is_different_series: True if remaining text indicates a different series
        - score_delta: -30 if different series, 0 otherwise
    """
    if not remaining or sub_series_type is not None:
        return False, 0

    if used_the_swap:
        return True, -30

    # A leading "Vol. N" is a volume marker on the same series, not a different
    # series: "Catwoman Vol. 2 #5" names Catwoman #5. (The volume itself is
    # compared separately, and a mismatch is penalised there.) Without this the
    # issue number after it was never allowed to count as a match.
    remaining = _LEADING_VOLUME.sub('', remaining.strip())
    if not remaining:
        return False, 0

    # A number between the name and the issue marker belongs to the name:
    # "Spider-Man 2099 #1" and "Justice League 3001 #6" are other series, not
    # issue 2099 or 3001 of this one (#730). Checked before the pure-range test
    # below, which would read "2099 #1 (2015)" as nothing but numbers.
    name_number = _NAME_NUMBER.match(remaining.strip())
    if name_number and name_number.group(1) not in name_years:
        return True, -30

    remaining_cleaned = (remaining.strip()
        .replace('-', '').replace('\u2013', '').replace('\u2014', '')
        .replace(' ', '').replace('#', '').replace('(', '').replace(')', ''))
    is_purely_range = bool(remaining_cleaned) and all(
        c.isdigit() or c == '.' for c in remaining_cleaned)
    starts_with_issue = bool(re.match(r'^#?\d', remaining.strip()))
    starts_with_issue_word = bool(re.match(r'^issues?\s*\d', remaining.strip(), re.IGNORECASE))

    if is_purely_range:
        return False, 0

    # Crossover detection: "Batman '66 Meets Steed and Mrs Peel" or "Batman 1984 Meets..."
    # A year-like number (66, '66, 1984, '1984) followed by a crossover keyword
    # indicates a crossover/mashup series — NOT the base series being searched.
    crossover_kws = get_crossover_keywords()
    kw_parts = []
    for kw in crossover_kws:
        if kw == 'vs':
            kw_parts.append(r'vs\.?')
        elif kw == 'x-over':
            kw_parts.append(r'x-?over')
        else:
            kw_parts.append(re.escape(kw))
    crossover_pat = r'[#\s]*[\'"]?(\d{2,4})[\'"]?\s+(' + '|'.join(kw_parts) + r')'
    if re.match(crossover_pat, remaining.strip(), re.IGNORECASE):
        return True, -30

    if not starts_with_issue and not starts_with_issue_word:
        if not remaining.startswith(('-', '\u2013', '\u2014', ':')):
            # Only the text BEFORE the issue marker says what the series is. A
            # keyword after it is an add-on to the run: "Corps #0 \u2013 37 + Annual"
            # is Green Lantern Corps, and its "+ Annual" must not excuse the
            # "Corps" (#729).
            head = _ISSUE_MARKER.split(remaining, maxsplit=1)[0]
            rem_check = (head.replace('-', '').replace('\u2013', '')
                         .replace('\u2014', '').lower())
            for kw in get_variant_types():
                if re.search(rf'\b{_keyword_pattern(kw)}\b', rem_check, re.IGNORECASE):
                    return False, 0
            return True, -30

    return False, 0


def _detect_searching_for_format(
    series_lower: str,
    format_variants: list[str],
) -> bool:
    """
    Detect if the search series name contains a format variant keyword,
    indicating the user is searching for a collected edition rather than
    single issues.

    Args:
        series_lower: series name in lowercase (with hyphens and special chars)
        format_variants: list of format variant keywords (from get_format_variants)

    Returns:
        True if series name contains a format variant keyword
    """
    series_norm = series_lower.replace('-', '').replace('\u2013', '').replace('\u2014', '').lower()
    for fv in format_variants:
        fv_n = fv.replace('-', '').replace('.', '').lower()
        if re.search(rf'\b{re.escape(fv)}\b', series_lower, re.IGNORECASE):
            return True
        if re.search(rf'\b{re.escape(fv_n)}\b', series_norm, re.IGNORECASE):
            return True
    return False



def accept_result(
    score: int,
    range_contains_target: bool,
    series_match: bool,
    single_issue_found: bool = False,
) -> str:
    """
    Two-tier acceptance decision for a scored GetComics result.

    Tier 1 — ACCEPT:   score >= ACCEPT_THRESHOLD (direct single-issue match)
    Tier 2 — FALLBACK: range pack containing the issue, series confirmed,
                       score >= FALLBACK_MIN, no better single-issue found yet
    Otherwise — REJECT

    Args:
        score:                 From score_getcomics_result()
        range_contains_target: From score_getcomics_result()
        series_match:          From score_getcomics_result()
        single_issue_found:    Set True once a Tier-1 result is found to
                               suppress range fallbacks in the same search pass.

    Returns:
        "ACCEPT", "FALLBACK", or "REJECT"
    """
    if score >= ACCEPT_THRESHOLD:
        return "ACCEPT"
    if (range_contains_target
            and score >= FALLBACK_MIN
            and series_match
            and not single_issue_found):
        return "FALLBACK"
    return "REJECT"


def better_accept(current, candidate, score, year_matched):
    """The ACCEPT to keep: ``current`` or the one just scored.

    Both are ``(candidate, score, year_matched)``. A result whose title carries
    a fitting year beats one that carries none, whatever the scores: an undated
    "ComicTitle 05" is #5 of any volume, and on a relaunched title the result
    set holds the dated release of the wanted one right beside it (#876).
    Between two of a kind the higher score wins and a tie keeps the earlier.

    Used by Usenet and DC++, whose result sets mix every volume of a series.
    """
    if current is None or (bool(year_matched), score) > (bool(current[2]), current[1]):
        return (candidate, score, bool(year_matched))
    return current


def better_fallback(current, candidate, score):
    """The FALLBACK to keep: ``current`` or the ``(candidate, score)`` just scored.

    The highest score wins and a tie keeps the earlier result. Every caller
    used to keep whichever FALLBACK came first, so a pack that barely qualified
    beat a clean one later in the same result list (#730).
    """
    if current is None or score > current[1]:
        return (candidate, score)
    return current


# How many range fallbacks are tried for one issue. Resolving one can cost a
# page fetch with retries, so a run of dead posts has to end somewhere.
MAX_FALLBACKS_TRIED = 3


def rank_fallbacks(fallbacks: list) -> list:
    """The ``(candidate, score)`` FALLBACKs to try, best first.

    The best-scoring post may be gone, hold no part for the issue or be a pack
    that may not be taken, while the next one would do (#558). The order is
    :func:`better_fallback`'s: highest score first, a tie keeps the earlier.
    """
    return sorted(fallbacks, key=lambda f: -f[1])[:MAX_FALLBACKS_TRIED]


def simulate_search(
    series_name: str,
    issue_number: str,
    year: int = None,
    series_volume: int = None,
    volume_year: int = None,
    accept_variants: list = None,
    max_pages: int = 1,
) -> None:
    """
    Simulate a GetComics search and show detailed scoring for each result.
    Useful for debugging and understanding scoring decisions.

    Args:
        series_name: Series name to search for
        issue_number: Issue number to search for
        year: Year to match (optional)
        series_volume: Volume number (optional)
        volume_year: Volume start year for soft year matching (optional)
        accept_variants: List of variant types to accept (optional)
        max_pages: Maximum pages to search (default 1)
    """
    import pprint

    print(f"\n{'='*70}")
    print(f"SIMULATE SEARCH")
    print(f"{'='*70}")
    print(f"Series: {series_name}")
    print(f"Issue: {issue_number}")
    print(f"Year: {year}")
    print(f"Series Volume: {series_volume}")
    print(f"Volume Year: {volume_year}")
    print(f"Accept Variants: {accept_variants}")
    print(f"{'='*70}\n")

    # Build search query
    query_parts = [series_name, issue_number]
    if year:
        query_parts.append(str(year))
    query = " ".join(query_parts)

    print(f"Query: '{query}'")
    print(f"{'-'*70}\n")

    try:
        results = search_getcomics(query, max_pages=max_pages)
    except Exception as e:
        print(f"Search failed: {e}")
        return

    if not results:
        print("No results found.")
        return

    print(f"Found {len(results)} results\n")

    for i, result in enumerate(results, 1):
        title = result['title']
        print(f"[{i}] {title}")
        print(f"    Link: {result['link']}")

        score, range_contains, series_match = score_getcomics_result(
            title,
            series_name,
            issue_number,
            year,
            accept_variants=accept_variants,
            series_volume=series_volume,
            volume_year=volume_year,
        )

        decision = accept_result(score, range_contains, series_match)
        print(f"    Score: {score}")
        print(f"    Range contains target: {range_contains}")
        print(f"    Series match: {series_match}")
        print(f"    Decision: {decision}")
        print()



#########################
#   Weekly Packs        #
#########################

def get_weekly_pack_url_for_date(pack_date: str) -> str:
    """
    Generate the GetComics weekly pack URL for a specific date.

    Args:
        pack_date: Date in YYYY.MM.DD or YYYY-MM-DD format

    Returns:
        URL string like https://getcomics.org/other-comics/2026-01-14-weekly-pack/
    """
    # Normalize date to YYYY-MM-DD format
    normalized = pack_date.replace('.', '-')
    return f"https://getcomics.org/other-comics/{normalized}-weekly-pack/"


def get_weekly_pack_dates_in_range(start_date: str, end_date: str) -> list:
    """
    Generate list of weekly pack dates between start_date and end_date.
    Weekly packs are released on Wednesdays (or Tuesdays sometimes).

    Args:
        start_date: Start date in YYYY-MM-DD format
        end_date: End date in YYYY-MM-DD format

    Returns:
        List of date strings in YYYY.MM.DD format (newest first)
    """
    from datetime import datetime, timedelta

    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')

    # Find all Wednesdays in the range (weekly packs typically release Wed)
    # Also include Tuesdays as some packs release then
    dates = []
    current = end

    while current >= start:
        # Check if this is a Tuesday (1) or Wednesday (2)
        if current.weekday() in [1, 2]:  # Tuesday or Wednesday
            dates.append(current.strftime('%Y.%m.%d'))
        current -= timedelta(days=1)

    return dates


def find_latest_weekly_pack_url():
    """
    Find the latest weekly pack URL from getcomics.org homepage.
    Uses cloudscraper to bypass Cloudflare protection.

    Searches the .cover-blog-posts section for links matching:
    <h2 class="post-title"><a href="...weekly-pack/">YYYY.MM.DD Weekly Pack</a></h2>

    Returns:
        Tuple of (pack_url, pack_date) or (None, None) if not found
        pack_date is in format "YYYY.MM.DD"
    """
    base_url = "https://getcomics.org"

    try:
        logger.info("Fetching getcomics.org homepage to find weekly pack")
        resp = scraper.get(base_url, timeout=30)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, 'html.parser')

        # Find the cover-blog-posts section
        cover_section = soup.find(class_="cover-blog-posts")
        if not cover_section:
            logger.warning("Could not find .cover-blog-posts section on homepage")
            # Fall back to searching entire page
            cover_section = soup

        # Look for weekly pack links
        # Pattern: YYYY.MM.DD Weekly Pack or YYYY-MM-DD Weekly Pack
        weekly_pack_pattern = re.compile(r'(\d{4})[.\-](\d{2})[.\-](\d{2})\s*Weekly\s*Pack', re.IGNORECASE)

        for h2 in cover_section.find_all(['h2', 'h3'], class_='post-title'):
            link = h2.find('a')
            if not link:
                continue

            title = link.get_text(strip=True)
            href = link.get('href', '')

            match = weekly_pack_pattern.search(title)
            if match:
                # Found a weekly pack
                year, month, day = match.groups()
                pack_date = f"{year}.{month}.{day}"
                logger.info(f"Found weekly pack: {title} -> {href} (date: {pack_date})")
                return (href, pack_date)

        # Also check the URL pattern if title didn't match
        for link in cover_section.find_all('a', href=True):
            href = link.get('href', '')
            if 'weekly-pack' in href.lower():
                # Extract date from URL like: /other-comics/2026-01-14-weekly-pack/
                url_match = re.search(r'(\d{4})-(\d{2})-(\d{2})-weekly-pack', href, re.IGNORECASE)
                if url_match:
                    year, month, day = url_match.groups()
                    pack_date = f"{year}.{month}.{day}"
                    logger.info(f"Found weekly pack via URL: {href} (date: {pack_date})")
                    return (href, pack_date)

        logger.warning("No weekly pack found on homepage")
        return (None, None)

    except Exception as e:
        logger.error(f"Error fetching/parsing homepage for weekly pack: {e}")
        return (None, None)


def get_weekly_pack_page_status(pack_url: str) -> str:
    """
    Determine the status of a weekly pack page.
    Uses cloudscraper to bypass Cloudflare protection.

    Unlike a plain availability boolean, this distinguishes a page that does
    not exist (e.g. a Tuesday/Wednesday date with no pack that week) from a
    page whose links simply aren't ready yet. That lets callers skip missing
    dates instead of treating them as "not ready" and retrying forever.

    Returns:
        One of:
            'available' - download links are present
            'pending'   - page exists but links are not ready yet
            'missing'   - page does not exist (HTTP 404)
            'error'     - request/parse failed for another reason
    """
    try:
        logger.info(f"Checking weekly pack status: {pack_url}")
        resp = scraper.get(pack_url, timeout=30)

        if resp.status_code == 404:
            logger.info(f"Weekly pack page not found (404): {pack_url}")
            return 'missing'

        resp.raise_for_status()

        page_text = resp.text.lower()

        # Check for the "not ready" message
        not_ready_phrases = [
            "will be updated once all the files is complete",
            "will be updated once all the files are complete",
            "download link will be updated",
            "links will be updated"
        ]

        for phrase in not_ready_phrases:
            if phrase in page_text:
                logger.info(f"Weekly pack links not ready yet (found: '{phrase}')")
                return 'pending'

        # Check if PIXELDRAIN links exist
        soup = BeautifulSoup(resp.text, 'html.parser')
        pixeldrain_links = soup.find_all('a', href=lambda h: h and ('pixeldrain' in h.lower() or 'getcomics.org/dls/' in h.lower() or 'getcomics.org/dlds/' in h.lower()))

        if pixeldrain_links:
            logger.info(f"Weekly pack links are available ({len(pixeldrain_links)} PIXELDRAIN links found)")
            return 'available'

        logger.info("No PIXELDRAIN links found on weekly pack page")
        return 'pending'

    except Exception as e:
        # A 404 is handled above via resp.status_code; anything reaching here
        # (network error, non-404 HTTP error, parse failure) is a transient
        # error, not a definitive "missing" or "not ready" verdict.
        status_code = getattr(getattr(e, 'response', None), 'status_code', None)
        if status_code == 404:
            logger.info(f"Weekly pack page not found (404): {pack_url}")
            return 'missing'
        logger.error(f"Error checking pack status: {e}")
        return 'error'


def check_weekly_pack_availability(pack_url: str) -> bool:
    """
    Check if weekly pack download links are available yet.

    Thin wrapper over get_weekly_pack_page_status() kept for backwards
    compatibility with existing callers.

    Returns:
        True if download links are present, False otherwise
    """
    return get_weekly_pack_page_status(pack_url) == 'available'


def find_first_actionable_weekly_pack(start_date: str, publishers: list,
                                      format_pref: str, is_downloaded_fn) -> dict:
    """
    Find the oldest weekly pack on/after start_date that still needs attention.

    Iterates candidate Tue/Wed pack dates from start_date forward (oldest
    first), skipping dates whose publishers are all already downloaded and
    dates whose page doesn't exist (404). Returns the first date whose page
    exists and isn't fully downloaded.

    Args:
        start_date: Start date in YYYY-MM-DD format
        publishers: List of publishers to consider (e.g. ['DC', 'Marvel'])
        format_pref: 'JPG' or 'WEBP'
        is_downloaded_fn: Callable(pack_date, publisher, format_pref) -> bool.
            Injected to avoid coupling this module to core.database.

    Returns:
        dict with keys 'pack_date', 'pack_url', 'status' ('available' |
        'pending' | 'error') for the first actionable pack, or None if every
        in-range pack is already downloaded or missing.
    """
    from datetime import datetime

    today = datetime.now().strftime('%Y-%m-%d')
    # Newest-first; reverse to process oldest-first.
    pack_dates = get_weekly_pack_dates_in_range(start_date, today)

    for pack_date in reversed(pack_dates):
        if publishers and all(
            is_downloaded_fn(pack_date, pub, format_pref) for pub in publishers
        ):
            continue

        pack_url = get_weekly_pack_url_for_date(pack_date)
        status = get_weekly_pack_page_status(pack_url)

        if status == 'missing':
            # No pack published on this date (e.g. Tuesday when release was Wed).
            continue

        return {'pack_date': pack_date, 'pack_url': pack_url, 'status': status}

    return None


def parse_weekly_pack_page(pack_url: str, format_preference: str, publishers: list) -> dict:
    """
    Parse a weekly pack page and extract PIXELDRAIN download links.
    Uses cloudscraper to bypass Cloudflare protection.

    Args:
        pack_url: URL of the weekly pack page
        format_preference: 'JPG' or 'WEBP'
        publishers: List of publishers to download ['DC', 'Marvel', 'Image', 'INDIE']

    Returns:
        Dict mapping publisher to pixeldrain URL: {publisher: url}
        Returns empty dict if links not yet available
    """
    result = {}

    try:
        logger.info(f"Parsing weekly pack page: {pack_url}")
        logger.info(f"Looking for format: {format_preference}, publishers: {publishers}")

        resp = scraper.get(pack_url, timeout=30)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, 'html.parser')

        # Find the section for the requested format (JPG or WEBP)
        # Structure: <h3><span style="color: #3366ff;">JPG</span></h3> followed by <ul>
        target_section = None

        for h3 in soup.find_all('h3'):
            h3_text = h3.get_text(strip=True).upper()
            if format_preference.upper() in h3_text:
                # Found the right format section
                # Get the following <ul> element
                target_section = h3.find_next_sibling('ul')
                if target_section:
                    logger.info(f"Found {format_preference} section")
                    break

        if not target_section:
            logger.warning(f"Could not find {format_preference} section on page")
            return {}

        # Parse each <li> item for publisher packs
        # Structure: <li>2026.01.14 DC Week (489 MB) :<br>...<a href="...">PIXELDRAIN</a>...</li>
        for li in target_section.find_all('li'):
            li_text = li.get_text(strip=True)

            # Check which publisher this line is for
            for publisher in publishers:
                # Match patterns like "DC Week", "Marvel Week", "Image Week", "INDIE Week"
                publisher_patterns = [
                    rf'\b{re.escape(publisher)}\s*Week\b',
                    rf'\b{re.escape(publisher)}\b.*Week'
                ]

                matched = False
                for pattern in publisher_patterns:
                    if re.search(pattern, li_text, re.IGNORECASE):
                        matched = True
                        break

                if matched:
                    # Found the right publisher, now find the PIXELDRAIN link
                    pixeldrain_link = None

                    for a in li.find_all('a', href=True):
                        href = a.get('href', '')
                        link_text = a.get_text(strip=True).upper()

                        # Check if this is a PIXELDRAIN link
                        # Can be direct pixeldrain.com URL or getcomics.org/dls/ (or legacy /dlds/) redirect
                        if 'PIXELDRAIN' in link_text or 'pixeldrain.com' in href.lower():
                            pixeldrain_link = href
                            break
                        # Check for getcomics redirect link with PIXELDRAIN in text
                        elif ('getcomics.org/dls/' in href.lower() or 'getcomics.org/dlds/' in href.lower()) and 'PIXELDRAIN' in link_text:
                            pixeldrain_link = href
                            break

                    if pixeldrain_link:
                        result[publisher] = pixeldrain_link
                        logger.info(f"Found {publisher} {format_preference} link: {pixeldrain_link[:80]}...")
                    else:
                        logger.warning(f"Could not find PIXELDRAIN link for {publisher}")

                    break  # Move to next li item

        logger.info(f"Parsed {len(result)} publisher links from weekly pack")
        return result

    except Exception as e:
        logger.error(f"Error fetching/parsing pack page: {e}")
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# SITEMAP INDEX — URL lookup and building
# ─────────────────────────────────────────────────────────────────────────────

def _norm_series_key(name: str | None) -> str | None:
    """The value stored in, and matched against, ``getcomics_urls.series_norm_norm``.

    Every writer of that column has to agree with ``lookup_series_urls``'s
    ``WHERE series_norm_norm = ?``, and a row that disagrees is indexed and then
    never found. This expression was copy-pasted at each of them.
    """
    if not name:
        return None
    return (name.replace('-', ' ')
                .replace('–', ' ')
                .replace('—', ' ')
                .strip()
                .lower())


# Where the series name ends in an entry title: a volume marker, the issue
# marker, a parenthetical, a subtitle colon or an arc dash.
_ENTRY_SERIES_CUT = re.compile(
    r'\s+vol(?:ume)?\.?\s*\d|\s+v\d+\b|\s*#|\s*\(|\s*:|\s+-\s+',
    re.IGNORECASE,
)


def _series_words(name: str | None) -> list[str]:
    """Lower-cased words of a series name, punctuation-blind, leading article dropped."""
    words = re.sub(r'[\W_]+', ' ', (name or '').lower()).split()
    if len(words) > 1 and words[0] == 'the':
        words = words[1:]
    return words


def _series_from_entry_title(title: str | None) -> str:
    """The series an entry title names: the text before its first marker."""
    title = title or ''
    cut = _ENTRY_SERIES_CUT.search(title)
    head = title[:cut.start()] if cut else title
    return head.strip(' -.,')


def _title_names_series(title: str | None, series: str | None) -> bool:
    """True when ``title`` opens with ``series`` (whole words, punctuation-blind).

    "Punisher #4" names "The Punisher" and "Spider Man #5" names "Spider-Man";
    "2000AD #2400" names "2000 AD" because the two are the same once spaces go.
    "Batgirl Vol. 1: ..." does not name "52", wherever a 52 appears on its page.
    """
    want = _series_words(series)
    if not want:
        return False
    if _series_words(title)[:len(want)] == want:
        return True
    head = _series_words(_series_from_entry_title(title))
    return bool(head) and ''.join(head) == ''.join(want)


def _entry_series_key(title: str | None, page_series: str | None) -> str:
    """The series an indexed entry is filed under (``getcomics_urls.series_norm``).

    ``page_series`` is only a hint: it is the sitemap slug's guess for the whole
    page, or the series somebody happened to be *searching for* when the page
    came back. A live search for "52" returns every DC "New 52" collection, and
    filing those under the hint put 458 unrelated trades under series "52"
    (#777). So the hint is kept only when the entry's own title names it;
    otherwise the entry is filed under the series its title names.
    """
    if page_series and _title_names_series(title, page_series):
        return page_series
    derived = normalize_series_name(_series_from_entry_title(title))[0]
    return derived or (page_series or "")


def lookup_series_urls(series_name: str) -> list[dict]:
    """
    Look up indexed GetComics URLs for a series from the local sitemap DB.

    Matches on both exact series_norm and url_slug pattern. The url_slug pattern
    finds related series that share the same name prefix in the URL slug
    (e.g., "flash-gordon-kings-cross" matches "flash gordon").

    If series_name is a registered alias, resolves to the canonical series first.

    Args:
        series_name: Series name to look up (e.g., "Flash Gordon", "Batman")

    Returns:
        List of dicts with keys: series_norm, url_slug, full_url, category
    """
    # Ensure table exists before querying (handles fresh databases)
    _ensure_urls_table()

    # Resolve alias to canonical before looking up
    resolved = resolve_series_alias(series_name)
    series_norm, _ = normalize_series_name(resolved)

    # Build url_slug pattern: "Flash Gordon" -> "flash-gordon-%"
    slug_pattern = series_norm.replace(' ', '-').lower() + '%'

    # Lazy import to avoid circular dependency at module load time
    from core.database import get_db_connection
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row

    norm_key = _norm_series_key(series_norm)
    c = conn.execute(
        "SELECT series_norm, url_slug, full_url, category FROM getcomics_urls "
        "WHERE series_norm_norm = ? COLLATE NOCASE "
        "   OR search_aliases LIKE ? COLLATE NOCASE "
        "ORDER BY series_norm, url_slug",
        (norm_key, f"%{norm_key}%")
    )
    rows = c.fetchall()
    conn.close()

    # One row per *entry*, and a listing page holds many entries that share a
    # full_url -- so the caller, which scrapes full_url, got the same page
    # several times over. A reported run filled all 20 of its candidate slots
    # with just three distinct pages (8x, 7x, 5x), scraping each of them once
    # per repeat behind a 2-permit/1s rate limiter, for every issue searched.
    # That is most of why one sweep took 9,408s, and the real page holding the
    # issue never got a slot. scrape_and_score_candidate already scores every
    # entry on a page and returns the right one's links, so one visit is enough.
    seen = set()
    unique = []
    for row in rows:
        url = row["full_url"]
        if url in seen:
            continue
        seen.add(url)
        unique.append(dict(row))
    return unique


def build_sitemap_index(max_sitemaps: int | None = None, force_refresh: bool = False) -> int:
    """
    Build (or refresh) the GetComics sitemap URL index.

    Uses conditional fetching: stores the Last-Modified header for each sitemap
    page and sends If-Modified-Since on subsequent runs. Skips a sitemap
    entirely if it hasn't changed (304 Not Modified).

    Per-URL incremental updates: each sitemap URL entry carries a <lastmod>
    timestamp. If a URL's lastmod hasn't changed since the last index, we
    skip re-processing it.

    Args:
        max_sitemaps: Maximum number of post-sitemaps to process. None = all.
                      The first sitemap (post-sitemap.xml) is always processed.
        force_refresh: If True, ignore cached Last-Modified and re-fetch all
                       sitemaps (but still skips unchanged individual URLs).

    Returns:
        Total number of URLs added or updated
    """
    # defusedxml, not the stdlib parser: every document here comes off
    # getcomics.org over the network, which is the definition of untrusted
    # input, and a sitemap is an attacker-shaped target -- entity expansion in
    # a 71-page crawl costs nothing to send and a lot to parse. The rest of the
    # codebase already parses through SafeET (core/comicinfo.py, models/cbl.py,
    # helpers/collection.py, models/indexers/newznab_indexer.py); this was the
    # one holdout.
    import defusedxml.ElementTree as SafeET
    from urllib.parse import urlparse
    from core.database import db_conn

    # Ensure table exists before querying (handles fresh databases)
    _ensure_urls_table()

    SITEMAP_INDEX = "https://getcomics.org/sitemap.xml"
    sitemap_urls = []

    # ── Discover sitemap URLs from the sitemap index ───────────────────────
    try:
        resp = scraper.get(SITEMAP_INDEX, timeout=30)
        resp.raise_for_status()
        root = SafeET.fromstring(resp.text)
        ns = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}

        for sitemap in root.findall('sm:sitemap/sm:loc', ns):
            url = sitemap.text
            if url and 'post-sitemap' in url:
                sitemap_urls.append(url)
    except Exception as e:
        logger.warning(f"Could not fetch sitemap index: {e}")

    if not sitemap_urls:
        # Fallback: try the first sitemap directly
        sitemap_urls = ["https://getcomics.org/post-sitemap.xml"]

    if max_sitemaps:
        sitemap_urls = sitemap_urls[:max_sitemaps]

    logger.info(f"Checking {len(sitemap_urls)} sitemap(s)")

    # ── Load stored page metadata for conditional fetching ─────────────────
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        stored_pages = {}
        for row in conn.execute("SELECT sitemap_url, last_modified, etag FROM getcomics_sitemap_pages"):
            stored_pages[row["sitemap_url"]] = {
                "last_modified": row["last_modified"],
                "etag": row["etag"],
            }

    # ── Pre-load existing URL lastmod values for per-URL incremental skip ──
    existing_lastmod = {}
    with db_conn() as conn:
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT full_url, lastmod FROM getcomics_urls"):
            existing_lastmod[row["full_url"]] = row["lastmod"]

    total_indexed = 0
    total_skipped = 0

    for sm_url in sitemap_urls:
        headers = {}
        if not force_refresh and sm_url in stored_pages:
            prev = stored_pages[sm_url]
            if prev["etag"]:
                headers["If-None-Match"] = prev["etag"]
            elif prev["last_modified"]:
                headers["If-Modified-Since"] = prev["last_modified"]

        try:
            resp = scraper.get(sm_url, timeout=60, headers=headers)

            # 304 Not Modified — sitemap hasn't changed, skip all its URLs
            if resp.status_code == 304:
                logger.info(f"  [304] {sm_url} — unchanged, skipping")
                if sm_url in stored_pages:
                    with db_conn() as conn:
                        conn.execute(
                            "UPDATE getcomics_sitemap_pages SET last_checked = CURRENT_TIMESTAMP "
                            "WHERE sitemap_url = ?",
                            (sm_url,)
                        )
                        conn.commit()
                continue

            resp.raise_for_status()

            # Extract lastmod/etag from response for next time
            last_modified = resp.headers.get("Last-Modified")
            etag = resp.headers.get("ETag")

            root = SafeET.fromstring(resp.text)
            ns = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}

            url_entries = []
            entries_count = 0

            for url_el in root.findall('sm:url/sm:loc', ns):
                page_url = url_el.text
                if not page_url or page_url == 'https://getcomics.org/':
                    continue

                # Get per-URL lastmod from the sitemap XML entry
                lastmod_el = url_el.find("sm:lastmod", ns)
                url_lastmod = lastmod_el.text if lastmod_el is not None else None

                # Skip URL if we've already seen it with the same or newer lastmod
                if existing_lastmod.get(page_url) == url_lastmod and url_lastmod is not None:
                    total_skipped += 1
                    continue

                parsed = urlparse(page_url)
                path_parts = [p for p in parsed.path.strip('/').split('/') if p]
                if len(path_parts) < 2:
                    continue

                category = path_parts[0]
                url_slug = path_parts[-1]

                # Extract series name from URL slug
                # e.g. "flash-gordon-1-2-1995" -> "flash gordon"
                parts = url_slug.split('-')
                series_parts = []
                for part in parts:
                    if re.match(r'^\d+$', part):
                        break
                    series_parts.append(part)
                series_from_slug = ' '.join(series_parts) if series_parts else url_slug

                series_norm, _ = normalize_series_name(series_from_slug)

                url_entries.append({
                    # `url` is the row key and is NOT NULL. Omitting it made
                    # every executemany below raise "NOT NULL constraint
                    # failed: getcomics_urls.url", which the per-sitemap
                    # `except` swallowed -- so a rebuild indexed 0 URLs from all
                    # ~71 sitemaps and reported "check network access". A
                    # sitemap row describes a whole page, so its key is the page
                    # URL; a scraped *entry* is keyed "<page>#<slug>" and the
                    # two cannot collide.
                    'url': page_url,
                    'series_norm': series_norm,
                    # lookup_series_urls matches on series_norm_norm, so a row
                    # without it is indexed and then never found.
                    'series_norm_norm': _norm_series_key(series_norm),
                    'url_slug': url_slug,
                    'full_url': page_url,
                    'category': category,
                    'lastmod': url_lastmod,
                })
                existing_lastmod[page_url] = url_lastmod  # prevent duplicate processing
                entries_count += 1

            if url_entries:
                with db_conn() as conn:
                    c = conn.cursor()
                    # Upsert, not INSERT OR REPLACE. A single-comic page that has
                    # already been scraped carries its title, issue number and
                    # download_url on this very row; REPLACE deletes the row and
                    # re-inserts it, so a sitemap refresh would throw all of that
                    # away. COALESCE keeps whatever the scrape learned and lets the
                    # sitemap fill only what is still blank.
                    c.executemany(
                        "INSERT INTO getcomics_urls "
                        "(url, full_url, series_norm, series_norm_norm, url_slug, "
                        " category, lastmod, indexed_at) "
                        "VALUES (:url, :full_url, :series_norm, :series_norm_norm, "
                        "        :url_slug, :category, :lastmod, CURRENT_TIMESTAMP) "
                        "ON CONFLICT(url) DO UPDATE SET "
                        "  series_norm = COALESCE(getcomics_urls.series_norm, excluded.series_norm), "
                        "  series_norm_norm = COALESCE(getcomics_urls.series_norm_norm, excluded.series_norm_norm), "
                        "  url_slug = COALESCE(getcomics_urls.url_slug, excluded.url_slug), "
                        "  category = COALESCE(getcomics_urls.category, excluded.category), "
                        "  lastmod = excluded.lastmod, "
                        "  indexed_at = CURRENT_TIMESTAMP",
                        url_entries
                    )
                    conn.commit()
                total_indexed += len(url_entries)

            # Update sitemap page tracking metadata
            with db_conn() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO getcomics_sitemap_pages "
                    "(sitemap_url, last_modified, etag, last_checked) "
                    "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                    (sm_url, last_modified, etag)
                )
                conn.commit()

            changed = "refreshed" if url_entries else "no changes"
            logger.info(f"  [200] {sm_url}: {entries_count} new/changed URLs ({changed})")

        except Exception as e:
            logger.error(f"Error processing sitemap {sm_url}: {e}")
            continue

    logger.info(
        f"Sitemap index complete: {total_indexed} URLs added/updated, "
        f"{total_skipped} skipped (unchanged)"
    )
    return total_indexed


_SITE_SUFFIX = re.compile(r'\s*[-–—\x97|]?\s*GetComics\b.*$', re.IGNORECASE)
_DASH_VARIANTS = str.maketrans({'–': '-', '—': '-', '\x97': '-'})


def _strip_site_suffix(text: str) -> str:
    """A page or entry title without the trailing " – GetComics", dashes normalized.

    Only the site's own suffix is removed. This used to cut at the FIRST dash,
    which threw away exactly what tells two posts apart: "Astonishing X-Men –
    Infinity Comic #5 – 7 – GetComics" was scored as "Astonishing X-Men", a
    bare series name that then matched every missing issue of that series
    (#729), and the pack "Supergirl Vol. 4 #1 – 80" was scored as issue #1.
    """
    return _SITE_SUFFIX.sub('', text or '').translate(_DASH_VARIANTS).strip()


def scrape_and_score_candidate(
    url: str,
    series_name: str,
    issue_number: str,
    year: int | None,
    series_volume: int | None = None,
    volume_year: int | None = None,
    publisher_name: str | None = None,
    accept_variants: list | None = None,
    collected_series: bool | None = None,
    fallbacks: list | None = None,
    series_aliases: list | None = None,
) -> tuple[dict, int] | None:
    """
    Scrape a GetComics candidate URL and score it against search criteria.

    Handles multi-entry listing pages: extracts ALL div.post-content entries,
    scores each heading individually, and returns the best match with its
    specific download URL.

    Used by the sitemap-first lookup: tries each indexed URL for a series
    and returns the first ACCEPT-scoring result.

    Args:
        url: Full GetComics page URL from sitemap index
        series_name: Series to match
        issue_number: Issue number to match
        year: Year to match
        series_volume: Volume number of the series
        volume_year: Volume start year
        publisher_name: Publisher name for brand matching
        accept_variants: List of accepted variant keywords
        fallbacks: Optional list. When no entry is an ACCEPT, all range
            packs holding the issue (FALLBACKs) are appended to it as
            ``(result_dict, score)``; the return value is still None (#558).

    Returns:
        (result_dict, score) if download links found and score is positive, else None.
        result_dict has keys: title, url, link, links (pixeldrain, download_now, mega)
        and, for a page-level match, parts (see _extract_download_parts; empty
        unless the post is split into several downloads).
    """
    try:
        resp = scraper.get(url, timeout=30)
        if resp.status_code != 200:
            return None

        soup = BeautifulSoup(resp.text, 'html.parser')

        _extract_title = _strip_site_suffix

        def _extract_links(container) -> dict:
            """Extract download links from a soup container."""
            return _extract_download_links(container)

        best_score = -999
        best_result = None
        page_fallbacks = []

        # Listing page: extract each div.post-content entry and score individually
        post_entries = soup.select("div.post-content")
        if post_entries:
            for el in post_entries:
                h5 = el.select_one("h5 a") or el.select_one("h4 a") or el.select_one("h3 a")
                if not h5:
                    continue
                heading = _extract_title(h5.get_text(strip=True))
                if not heading:
                    continue
                entry_links = _extract_links(el)
                if not any(entry_links.values()):
                    continue

                score, is_range, series_match = score_getcomics_result(
                    heading, series_name, issue_number, year,
                    accept_variants=accept_variants,
                    series_volume=series_volume,
                    volume_year=volume_year,
                    publisher_name=publisher_name,
                    series_aliases=series_aliases,
                    collected_series=collected_series,
                )
                entry_result = {
                    "title": heading,
                    "url": url,
                    "link": url,
                    "links": entry_links,
                }
                if accept_result(score, is_range, series_match) == "FALLBACK":
                    # The index uses the entry slug, not the page URL: one
                    # listing page can offer several different packs.
                    entry_url = f"{url}#{_slugify_entry_title(h5.get_text(strip=True))}"
                    page_fallbacks.append((dict(entry_result, link=entry_url), score))

                if score > best_score:
                    best_score = score
                    best_result = entry_result

        # Also check page-level title + links (for individual comic pages)
        title_tag = soup.find("title")
        if title_tag:
            page_title = _extract_title(title_tag.get_text(strip=True))
            if page_title:
                page_links = _extract_links(soup)
                if any(page_links.values()):
                    score, is_range, series_match = score_getcomics_result(
                        page_title, series_name, issue_number, year,
                        accept_variants=accept_variants,
                        series_volume=series_volume,
                        volume_year=volume_year,
                        publisher_name=publisher_name,
                        series_aliases=series_aliases,
                        collected_series=collected_series,
                    )
                    page_result = {
                        "title": page_title,
                        "url": url,
                        "link": url,
                        "links": page_links,
                        # page_links holds only the first part of a split
                        # post; get_result_parts() prefers these.
                        "parts": _extract_download_parts(soup),
                    }
                    if accept_result(score, is_range, series_match) == "FALLBACK":
                        page_fallbacks.append((page_result, score))
                    if score > best_score:
                        best_score = score
                        best_result = page_result

        if best_result is None or best_score < ACCEPT_THRESHOLD:
            if fallbacks is not None:
                fallbacks.extend(page_fallbacks)
            return None

        return (best_result, best_score)

    except Exception as e:
        logger.debug(f"Error scraping candidate {url}: {e}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# SCRAPE INDEX — Structured content index from GetComics sitemap URLs
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# UNIFIED GETCOMICS URLS TABLE
# Replaces getcomics_sitemap_urls + getcomics_scrape_index with a single table.
# Stores both discovered URLs (sitemap stage) and scraped metadata (download_url,
# title, issue_num, year, etc.) in one place. The sitemap lastmod drives when to
# re-scrape; download_url being populated indicates a fresh, usable entry.
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_urls_table():
    """
    Create (or migrate) the unified getcomics_urls table.

    Migration from old schema:
      - getcomics_sitemap_urls: id, series_norm, url_slug, full_url, category, lastmod, indexed_at
      - getcomics_scrape_index: url, series_norm, url_slug, title, issue_num, issue_range,
                                year, volume, is_annual, is_bulk_pack, is_multi_series,
                                format_variants, download_url, lastmod, indexed_at, search_aliases
    """
    from core.database import db_conn

    with db_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                full_url TEXT NOT NULL,
                url_slug TEXT,
                series_norm TEXT,
                series_norm_norm TEXT,
                search_aliases TEXT,
                title TEXT,
                issue_num TEXT,
                issue_range TEXT,
                year INTEGER,
                volume INTEGER,
                is_annual INTEGER DEFAULT 0,
                is_bulk_pack INTEGER DEFAULT 0,
                is_multi_series INTEGER DEFAULT 0,
                format_variants TEXT,
                download_url TEXT,
                category TEXT,
                lastmod TEXT,
                indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                scrape_status TEXT DEFAULT 'pending' CHECK (scrape_status IN ('pending','success','failed','empty')),
                scrape_attempts INTEGER DEFAULT 0,
                last_scrape_attempt TIMESTAMP,
                url_last_modified TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_series_norm ON getcomics_urls(series_norm)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_series_norm_norm ON getcomics_urls(series_norm_norm)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_year ON getcomics_urls(year)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_volume ON getcomics_urls(volume)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_issue ON getcomics_urls(issue_num)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_aliases ON getcomics_urls(search_aliases)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_scrape_status ON getcomics_urls(scrape_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_missing_since ON getcomics_urls(last_scrape_attempt)")

        # Migration: add scrape_status columns to existing getcomics_urls table
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(getcomics_urls)").fetchall()}

        # Migration: add 'id' column for auto-increment PK if it doesn't exist.
        # Old entries have url as PRIMARY KEY without '#' — migrate them to url || '#canonical'
        # to avoid conflicts with the new multi-entry-per-page scraping.
        if 'id' not in existing_cols:
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN id INTEGER")
            # Use a temp table to avoid SQLite self-reference UPDATE issues
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _url_id_map AS SELECT url, ROWID as mapped_id FROM getcomics_urls")
            conn.execute("""
                UPDATE getcomics_urls SET id = (
                    SELECT mapped_id FROM _url_id_map WHERE _url_id_map.url = getcomics_urls.url
                )
            """)
            conn.execute("DROP TABLE IF EXISTS _url_id_map")
            # Mark old-format entries (no '#' in url) with #canonical suffix
            conn.execute("UPDATE getcomics_urls SET url = url || '#canonical' WHERE url NOT LIKE '%#%'")
            logger.info("Migrated getcomics_urls: added id column, suffixed old URLs with #canonical")

        if 'scrape_status' not in existing_cols:
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN scrape_status TEXT DEFAULT 'pending'")
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN scrape_attempts INTEGER DEFAULT 0")
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN last_scrape_attempt TIMESTAMP")
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN url_last_modified TEXT")
            # Backfill: existing rows with download_url are 'success', without are 'empty'
            conn.execute("UPDATE getcomics_urls SET scrape_status = 'success' WHERE download_url IS NOT NULL AND download_url != ''")
            conn.execute("UPDATE getcomics_urls SET scrape_status = 'empty' WHERE scrape_status = 'pending'")
            logger.info("Migrated scrape_status columns for existing getcomics_urls entries")

        # Re-read columns after potential ALTER TABLE additions
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(getcomics_urls)").fetchall()}

        # Migration: add search_aliases and series_norm_norm columns if missing.
        # These were added to CREATE TABLE but had no ALTER TABLE migration.
        if 'search_aliases' not in existing_cols:
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN search_aliases TEXT")
            logger.info("Migrated getcomics_urls: added search_aliases column")

        if 'series_norm_norm' not in existing_cols:
            conn.execute("ALTER TABLE getcomics_urls ADD COLUMN series_norm_norm TEXT")
            # Backfill: pre-compute normalized series_norm for existing rows
            conn.execute("""
                UPDATE getcomics_urls
                SET series_norm_norm = LOWER(REPLACE(REPLACE(REPLACE(series_norm, '-', ' '), '\\u2013', ' '), '\\u2014', ' '))
                WHERE series_norm_norm IS NULL AND series_norm IS NOT NULL
            """)
            logger.info("Migrated getcomics_urls: added series_norm_norm column")

        # Migration: remove spurious UNIQUE constraint on full_url.
        # The old CREATE TABLE had "full_url TEXT NOT NULL UNIQUE" which was
        # incorrect — multiple page entries can share the same full_url (each
        # entry has a unique entry_url with fragment). We must rebuild the
        # table without the UNIQUE constraint on full_url.
        try:
            # Check if the UNIQUE index on full_url still exists
            autoindexes = [r[1] for r in conn.execute("PRAGMA index_list(getcomics_urls)").fetchall()
                           if r[1].startswith('sqlite_autoindex')]
            has_full_url_unique = any(
                idx for idx in autoindexes
                if conn.execute(f"PRAGMA index_info({idx})").fetchall()
                   and conn.execute(f"PRAGMA index_info({idx})").fetchall()[0][2] == 'full_url'
            )
            if has_full_url_unique:
                logger.info("Removing UNIQUE constraint on full_url (rebuilding table)...")
                # Create new table without UNIQUE on full_url
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS _getcomics_urls_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        url TEXT NOT NULL,
                        full_url TEXT NOT NULL,
                        url_slug TEXT,
                        series_norm TEXT,
                        series_norm_norm TEXT,
                        search_aliases TEXT,
                        title TEXT,
                        issue_num TEXT,
                        issue_range TEXT,
                        year INTEGER,
                        volume INTEGER,
                        is_annual INTEGER DEFAULT 0,
                        is_bulk_pack INTEGER DEFAULT 0,
                        is_multi_series INTEGER DEFAULT 0,
                        format_variants TEXT,
                        download_url TEXT,
                        category TEXT,
                        lastmod TEXT,
                        indexed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        scrape_status TEXT DEFAULT 'pending' CHECK (scrape_status IN ('pending','success','failed','empty')),
                        scrape_attempts INTEGER DEFAULT 0,
                        last_scrape_attempt TIMESTAMP,
                        url_last_modified TEXT
                    )
                """)
                conn.execute(f"""
                    INSERT INTO _getcomics_urls_new
                    SELECT id, url, full_url, url_slug, series_norm, series_norm_norm, search_aliases,
                           title, issue_num, issue_range, year, volume, is_annual, is_bulk_pack,
                           is_multi_series, format_variants, download_url, category, lastmod, indexed_at,
                           scrape_status, scrape_attempts, last_scrape_attempt, url_last_modified
                    FROM getcomics_urls
                """)
                conn.execute("DROP TABLE getcomics_urls")
                conn.execute("ALTER TABLE _getcomics_urls_new RENAME TO getcomics_urls")
                # Recreate indexes (without UNIQUE on full_url)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_series_norm ON getcomics_urls(series_norm)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_series_norm_norm ON getcomics_urls(series_norm_norm)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_year ON getcomics_urls(year)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_volume ON getcomics_urls(volume)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_issue ON getcomics_urls(issue_num)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_aliases ON getcomics_urls(search_aliases)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_scrape_status ON getcomics_urls(scrape_status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_urls_missing_since ON getcomics_urls(last_scrape_attempt)")
                logger.info("Removed UNIQUE constraint on full_url, rebuilt table")
        except Exception as e:
            logger.debug(f"UNIQUE constraint removal (may already be done): {e}")

        # Migration: if old tables exist and new table is empty, populate from them
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM getcomics_urls")
        existing_count = c.fetchone()[0]

        if existing_count == 0:
            migrated = _migrate_from_old_tables(conn)
            logger.info(f"Migrated {migrated} entries from old tables to getcomics_urls")

        # Migration: make `url` UNIQUE so `INSERT OR REPLACE INTO getcomics_urls`
        # actually replaces instead of appending a duplicate row. Older builds had
        # no unique index on `url` (and the spurious one on full_url was removed
        # above), so every re-scrape accumulated duplicates. De-dupe first (keep the
        # newest row per url — matches the go-forward replace semantics), then add
        # the unique index. Gated on the index's absence so it runs at most once.
        try:
            idx_names = {r[1] for r in conn.execute("PRAGMA index_list(getcomics_urls)").fetchall()}
            if 'idx_urls_url' not in idx_names:
                conn.execute("""
                    DELETE FROM getcomics_urls
                    WHERE id NOT IN (SELECT MAX(id) FROM getcomics_urls GROUP BY url)
                """)
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_urls_url ON getcomics_urls(url)")
                logger.info("Added UNIQUE index on getcomics_urls(url); de-duplicated existing rows")
        except Exception as e:
            logger.debug(f"getcomics_urls url-unique migration skipped: {e}")

        # Conditional-fetch metadata, one row per post-sitemap. Recreated here
        # because _migrate_from_old_tables drops it -- and on a fresh database that
        # migration always runs (getcomics_urls is empty), so build_sitemap_index
        # raised "no such table: getcomics_sitemap_pages" on its very first query,
        # before it fetched anything. The weekly job caught that and reported
        # "0 URLs -- check network access". It holds nothing but HTTP cache hints,
        # so losing it to the drop costs one unconditional refetch.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_sitemap_pages (
                sitemap_url TEXT PRIMARY KEY,
                last_modified TEXT,
                etag TEXT,
                last_checked TIMESTAMP
            )
        """)

        conn.commit()


def _migrate_from_old_tables(conn) -> int:
    """
    Populate getcomics_urls from the old getcomics_sitemap_urls and
    getcomics_scrape_index tables. Scrape index rows take precedence
    (they have full metadata); sitemap rows fill in gaps.

    After migration, the old tables are dropped.
    """
    import sqlite3

    migrated = 0

    # ── Step 1: Migrate all scrape_index entries (full metadata) ───────────
    try:
        c = conn.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='getcomics_scrape_index'")
        if c.fetchone():
            # Collect all scrape_index entries keyed by URL
            scrape_rows = {}
            for row in conn.execute("SELECT * FROM getcomics_scrape_index"):
                scrape_rows[row['url']] = dict(row)

            for url, row in scrape_rows.items():
                norm_series = row.get('series_norm', '') or ''
                conn.execute("""
                    INSERT OR REPLACE INTO getcomics_urls
                    (url, full_url, url_slug, series_norm, series_norm_norm, search_aliases,
                     title, issue_num, issue_range, year, volume,
                     is_annual, is_bulk_pack, is_multi_series, format_variants,
                     download_url, lastmod, indexed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    row.get('url'),
                    row.get('url'),  # full_url = url for scrape entries
                    row.get('url_slug'),
                    norm_series,
                    _norm_series_key(norm_series),
                    row.get('search_aliases'),
                    row.get('title'),
                    row.get('issue_num'),
                    row.get('issue_range'),
                    row.get('year'),
                    row.get('volume'),
                    row.get('is_annual', 0),
                    row.get('is_bulk_pack', 0),
                    row.get('is_multi_series', 0),
                    row.get('format_variants'),
                    row.get('download_url'),  # <-- was missing from INSERT
                    row.get('lastmod'),
                    row.get('indexed_at'),
                ))
                migrated += 1
    except Exception as e:
        logger.debug(f"Migration step 1 (scrape_index) error: {e}")

    # ── Step 2: Add sitemap-only entries (url exists in sitemap but not in scrape) ──
    try:
        c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='getcomics_sitemap_urls'")
        if c.fetchone():
            for row in conn.execute("SELECT * FROM getcomics_sitemap_urls"):
                url = row['full_url']
                # Skip if already migrated from scrape_index
                existing = conn.execute("SELECT url FROM getcomics_urls WHERE url = ?", (url,)).fetchone()
                if existing:
                    continue
                norm_series = row.get('series_norm', '') or ''
                conn.execute("""
                    INSERT OR REPLACE INTO getcomics_urls
                    (url, full_url, url_slug, series_norm, series_norm_norm, category, lastmod, indexed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    url,
                    url,
                    row.get('url_slug'),
                    norm_series,
                    _norm_series_key(norm_series),
                    row.get('category'),
                    row.get('lastmod'),
                    row.get('indexed_at'),
                ))
                migrated += 1
    except Exception as e:
        logger.debug(f"Migration step 2 (sitemap) error: {e}")

    # ── Step 3: Drop old tables ──────────────────────────────────────────────
    try:
        c.execute("DROP TABLE IF EXISTS getcomics_scrape_index")
        c.execute("DROP TABLE IF EXISTS getcomics_sitemap_urls")
        c.execute("DROP TABLE IF EXISTS getcomics_sitemap_pages")
    except Exception as e:
        logger.debug(f"Migration step 3 (drop old tables) error: {e}")

    return migrated


# ─────────────────────────────────────────────────────────────────────────────
# EXPLICIT SERIES ALIAS TABLE
# Stores user-defined aliases that map alternative series names to their
# canonical GetComics series. Used to avoid redundant scraping when the same
# series appears under multiple names (e.g., "Spider-Man" → "Amazing Spider-Man").
# ─────────────────────────────────────────────────────────────────────────────

def _normalize_alias(name: str) -> str:
    """Normalize a series name for alias storage and lookup.

    The same key as ``_norm_series_key`` -- the alias table and the URL index
    are joined on it -- except that an empty name stays "" instead of None.
    """
    return _norm_series_key(name) or ''


_ALIASES_PURGED = False


def purge_invalid_aliases() -> int:
    """Remove junk (emoji/ad) aliases already stored in the DB.

    Deletes invalid rows from getcomics_series_aliases and re-filters the
    comma-separated search_aliases on every getcomics_urls row. Idempotent —
    a second run finds nothing to clean and returns 0. Returns the number of
    entries removed.
    """
    from core.database import get_db_connection
    conn = get_db_connection()
    cleaned = 0
    try:
        # Canonical alias table: drop rows whose alias is junk.
        for (alias,) in conn.execute("SELECT alias FROM getcomics_series_aliases").fetchall():
            if not is_valid_series_name(alias):
                conn.execute("DELETE FROM getcomics_series_aliases WHERE alias = ?", (alias,))
                cleaned += 1
        # Scrape index: re-filter the search_aliases CSV per row.
        rows = conn.execute(
            "SELECT id, search_aliases FROM getcomics_urls "
            "WHERE search_aliases IS NOT NULL AND search_aliases != ''"
        ).fetchall()
        for row_id, csv in rows:
            filtered = _clean_alias_csv(csv)
            if filtered != csv:
                cleaned += len([a for a in csv.split(",") if a.strip()]) - \
                    len([a for a in filtered.split(",") if a.strip()])
                conn.execute(
                    "UPDATE getcomics_urls SET search_aliases = ? WHERE id = ?",
                    (filtered or None, row_id),
                )
        conn.commit()
    finally:
        conn.close()
    return cleaned


def clear_scrape_generated_aliases() -> int:
    """Remove all scrape-generated search aliases from getcomics_urls.

    The scrape indexer used to auto-derive a search alias from each page title,
    which frequently produced wrong/junk aliases (a different title on the page,
    or "Name (Year) :" fragments) that broke GetComics matching. Auto-alias
    derivation has been removed; this one-time cleanup wipes what it left behind.

    Only the getcomics_urls.search_aliases CSV is cleared. User-defined aliases
    live in getcomics_series_aliases (the scrape never writes there) and are left
    intact — get_series_aliases() falls back to that table, so they keep working.

    Idempotent — a second run finds nothing to clear and returns 0. Returns the
    number of rows cleared.
    """
    from core.database import get_db_connection
    conn = get_db_connection()
    try:
        cleared = conn.execute(
            "UPDATE getcomics_urls SET search_aliases = NULL "
            "WHERE search_aliases IS NOT NULL AND search_aliases != ''"
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    return cleared


def _ensure_alias_table():
    """Create the getcomics_series_aliases table if it doesn't exist."""
    from core.database import db_conn
    with db_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS getcomics_series_aliases (
                alias TEXT PRIMARY KEY,
                alias_norm TEXT NOT NULL,
                canonical TEXT NOT NULL,
                canonical_norm TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_alias_norm ON getcomics_series_aliases(alias_norm)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_norm ON getcomics_series_aliases(canonical_norm)")
        conn.commit()

    # One-time cleanup of junk aliases stored before write-side validation
    # existed. Guarded by an in-process flag (set first to avoid re-entrancy,
    # since purge_invalid_aliases() triggers _ensure_* itself) plus a persistent
    # preference so the scan runs at most once per database.
    global _ALIASES_PURGED
    if not _ALIASES_PURGED:
        _ALIASES_PURGED = True
        try:
            from core.database import get_user_preference, set_user_preference
            if not get_user_preference("getcomics_aliases_purged_v1"):
                n = purge_invalid_aliases()
                set_user_preference("getcomics_aliases_purged_v1", "1", category="getcomics")
                if n:
                    logger.info(f"Purged {n} invalid GetComics alias(es) from the database")
            # One-time removal of scrape-generated aliases now that the indexer no
            # longer auto-derives them. User aliases in getcomics_series_aliases are
            # untouched and still surface via get_series_aliases()'s fallback.
            if not get_user_preference("getcomics_scrape_aliases_cleared_v1"):
                n = clear_scrape_generated_aliases()
                set_user_preference("getcomics_scrape_aliases_cleared_v1", "1", category="getcomics")
                if n:
                    logger.info(f"Cleared scrape-generated GetComics aliases from {n} row(s)")
        except Exception as e:
            logger.debug(f"GetComics alias purge skipped: {e}")


def is_alias(name: str) -> bool:
    """
    Check if a series name is registered as an alias.

    Args:
        name: Series name to check

    Returns:
        True if name is a registered alias, False otherwise
    """
    _ensure_alias_table()
    from core.database import get_db_connection
    norm = _normalize_alias(name)
    conn = get_db_connection()
    c = conn.execute(
        "SELECT 1 FROM getcomics_series_aliases WHERE alias_norm = ? LIMIT 1",
        (norm,)
    )
    result = c.fetchone()
    conn.close()
    return result is not None


def get_canonical_series(alias: str) -> str | None:
    """
    Get the canonical series name for an alias.

    Args:
        alias: The alias to look up

    Returns:
        The canonical series name, or None if not found
    """
    _ensure_alias_table()
    norm = _normalize_alias(alias)
    from core.database import get_db_connection
    conn = get_db_connection()
    c = conn.execute(
        "SELECT canonical FROM getcomics_series_aliases WHERE alias_norm = ? LIMIT 1",
        (norm,)
    )
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def resolve_series_alias(name: str) -> str:
    """
    Given any series name (alias or canonical), return the canonical series name.

    If name is a registered alias, returns the canonical series.
    Otherwise returns the original name unchanged.

    Args:
        name: Series name to resolve

    Returns:
        Canonical series name, or original name if not an alias
    """
    canonical = get_canonical_series(name)
    return canonical if canonical else name


def add_series_alias(alias: str, canonical: str) -> bool:
    """
    Register an alias → canonical series mapping.

    Also syncs the alias into getcomics_urls.search_aliases for the canonical
    series, so both alias systems stay consistent.

    Args:
        alias: The alias name (e.g., "Spider-Man")
        canonical: The canonical series name (e.g., "Amazing Spider-Man")

    Returns:
        True if added successfully, False if alias already exists
    """
    if not alias or not canonical:
        return False
    if alias.strip().lower() == canonical.strip().lower():
        return False  # Can't alias to itself

    _ensure_alias_table()
    _ensure_urls_table()

    from core.database import get_db_connection
    conn = get_db_connection()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO getcomics_series_aliases
            (alias, alias_norm, canonical, canonical_norm)
            VALUES (?, ?, ?, ?)
        """, (
            alias.strip(),
            _normalize_alias(alias),
            canonical.strip(),
            _normalize_alias(canonical),
        ))

        # Also sync to getcomics_urls.search_aliases so both alias systems stay in sync
        norm_canonical = _normalize_alias(canonical)
        existing_row = conn.execute(
            "SELECT search_aliases FROM getcomics_urls WHERE series_norm_norm = ? LIMIT 1",
            (norm_canonical,)
        ).fetchone()
        existing_aliases = existing_row[0] if existing_row else ""
        existing_list = [a.strip() for a in existing_aliases.split(',') if a.strip()] if existing_aliases else []
        norm_alias = _normalize_alias(alias)
        if norm_alias not in existing_list:
            existing_list.append(norm_alias)
        new_aliases = ','.join(existing_list)

        conn.execute("""
            UPDATE getcomics_urls
            SET search_aliases = ?
            WHERE series_norm_norm = ?
        """, (new_aliases, norm_canonical))

        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def delete_series_alias(alias: str) -> bool:
    """
    Remove an alias mapping.

    Also removes the alias from getcomics_urls.search_aliases for all
    matching entries, so both alias systems stay in sync.

    Args:
        alias: The alias to remove

    Returns:
        True if deleted, False if not found
    """
    _ensure_alias_table()
    _ensure_urls_table()
    from core.database import db_conn
    with db_conn() as conn:

        # First look up the canonical series for this alias so we can update search_aliases
        norm_alias = _normalize_alias(alias)
        canonical_row = conn.execute(
            "SELECT canonical FROM getcomics_series_aliases WHERE alias_norm = ?",
            (norm_alias,)
        ).fetchone()

        c = conn.execute(
            "DELETE FROM getcomics_series_aliases WHERE alias_norm = ?",
            (norm_alias,)
        )
        deleted = c.rowcount > 0

        # Also remove from getcomics_urls.search_aliases so both systems stay in sync
        if deleted and canonical_row:
            norm_canonical = _normalize_alias(canonical_row[0])
            existing_row = conn.execute(
                "SELECT search_aliases FROM getcomics_urls WHERE series_norm_norm = ? LIMIT 1",
                (norm_canonical,)
            ).fetchone()
            if existing_row and existing_row[0]:
                existing_list = [a.strip() for a in existing_row[0].split(',') if a.strip()]
                if norm_alias in existing_list:
                    existing_list.remove(norm_alias)
                    new_aliases = ','.join(existing_list)
                    conn.execute("""
                        UPDATE getcomics_urls
                        SET search_aliases = ?
                        WHERE series_norm_norm = ?
                    """, (new_aliases, norm_canonical))

        conn.commit()
    return deleted


def get_all_aliases() -> list[dict]:
    """
    List all registered series aliases.

    Returns:
        List of dicts with keys: alias, alias_norm, canonical, canonical_norm, created_at
    """
    _ensure_alias_table()
    from core.database import get_db_connection
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    c = conn.execute(
        "SELECT alias, alias_norm, canonical, canonical_norm, created_at "
        "FROM getcomics_series_aliases ORDER BY alias"
    )
    rows = c.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _extract_content_li_entries(soup) -> list[tuple[str, str | None]]:
    """Extract <li>-based comic entries from a getcomics post page.

    Older getcomics pages list each issue (or range) as an ``<li>`` containing
    the title text followed by its download links. Only the post content is
    searched -- see :func:`_content_list_items` -- so site menu items are never
    stored as bogus series titles/aliases.

    The download URL is the first supported provider link, recognised by its
    label: getcomics wraps every provider in a ``getcomics.org/dls/`` redirector,
    so the href alone says nothing. Failing that, the first non-getcomics link.

    Args:
        soup: BeautifulSoup of the full page.

    Returns:
        List of (title_text, download_url) tuples, in document order, deduped.
    """
    entries: list[tuple[str, str | None]] = []
    for li in _content_list_items(soup):
        li_text = li.get_text(separator=' ', strip=True)
        if not li_text or len(li_text) < 10:
            continue
        title_text = _list_item_title(li)
        if not title_text or len(title_text) < 5:
            continue
        links = _extract_download_links(li, log=False)
        download_url = next((url for url in links.values() if url), None)
        if download_url is None:
            for a in li.find_all('a', href=True):
                href = a.get('href', '')
                if href.startswith('http') and 'getcomics' not in href:
                    download_url = href
                    break
        entries.append((title_text, download_url))
    return entries


# Labels that appear in <strong> tags on a Top-10-style page but are metadata,
# not comic titles. Module-level so the indexer and the download-time entry
# lookup below cannot drift apart on what counts as a title.
_ENTRY_METADATA_LABELS = ('Language', 'Image Format', 'Year', 'Size',
                          'Download', 'Mirror', 'Notes', 'Screenshots', 'If you')


def _slugify_entry_title(text: str) -> str:
    """The entry key for one comic on a multi-comic GetComics page.

    A listing page holds many comics, so the scrape index stores one row per
    comic keyed ``<page url>#<this slug>`` (:func:`_scrape_url_to_index`) --
    ``url`` is UNIQUE, so the bare page URL cannot be the key. The same slug is
    recomputed at download time by :func:`_entry_links_for_slug` to find that
    entry's own buttons again, which is why this must live at module level and
    stay byte-identical for both callers.
    """
    issue_match = re.search(r'#?(\d+(?:\s*[-–—]\s*\d+)?)', text)
    issue_slug = (issue_match.group(1).replace(' ', '')
                  .replace('–', '-').replace('—', '-')) if issue_match else ""
    slug = re.sub(r'[^a-z0-9]+', '-', text.lower())
    slug = slug.strip('-')
    if issue_slug:
        return f"{issue_slug}-{slug[:40]}"
    return slug[:50]


def _strong_title_entries(soup) -> list[tuple[str, dict, str | None]]:
    """The Top-10-style ("variant 2") entries of a page: ``(title, links, url)``.

    One copy for the indexer and :func:`_enumerate_page_entries`, so an entry's
    slug and the links it resolves to come from the same pairing.

    * A page whose entries are heading blocks (:func:`_heading_blocks`) pairs
      each title with its own block's buttons.
    * Otherwise titles (``<strong>`` children of a ``<p>``) and ``aio-red``
      buttons are paired by document order, as before. Read Online buttons are
      not downloads and are left out of the count: kept in, they paired
      "Marvel's Voices – Infinity Comic #96" with a readcomicsonline link
      (#901).

    *url* is the link the index stores for the entry; *links* has every
    provider the entry offers.
    """
    articles = soup.find_all('article', class_='post-body')
    if not articles:
        return []
    article = articles[0]

    entries = []
    for title, buttons in _heading_blocks([article]):
        links = _links_of_buttons(buttons)
        if any(links.values()):
            url = next((b.get('href') for b in buttons
                        if 'aio-red' in (b.get('class') or []) and b.get('href')),
                       None) or next((b.get('href') for b in buttons if b.get('href')), None)
            entries.append((title, links, url))
    if len(entries) >= 2:
        return entries

    all_buttons = [b for b in article.find_all('a', class_=lambda c: c and 'aio-red' in c)
                   if not _is_read_online_button(b)]
    if len(all_buttons) < 2:
        return []
    titles_found: list = []
    for p in article.find_all('p'):
        for s in p.find_all('strong', recursive=False):
            text = s.get_text(strip=True)
            if text and not any(text.startswith(kw) for kw in _ENTRY_METADATA_LABELS):
                if len(text) > 3:
                    titles_found.append(text)
                    break
    entries = []
    for title_text, btn in zip(titles_found, all_buttons):
        href = btn.get('href', '') if btn else None
        links = (_extract_download_links(btn.parent, log=False)
                 if href and btn.parent else {})
        if href and not any(links.values()):
            links = {"pixeldrain": None, "download_now": href, "mega": None}
        entries.append((title_text, links, href))
    return entries


def _enumerate_page_entries(soup) -> list[tuple[str, dict]]:
    """Every comic on a listing page, as ``(entry_slug, links)``.

    Mirrors the three listing layouts :func:`_scrape_url_to_index` indexes, so a
    ``#fragment`` it stored can be resolved back to the buttons it was taken
    from. The individual-comic page is deliberately absent: it is stored under
    the bare page URL and so never carries a fragment to resolve.

    Each entry's links come from :func:`_extract_download_links` over that
    entry's own container, so an entry keeps every provider it offers and the
    caller keeps its mirror failover.
    """
    entries: list[tuple[str, dict]] = []
    seen: set[str] = set()

    def _add(title_text, links):
        if not title_text or not any(links.values()):
            return
        slug = _slugify_entry_title(title_text)
        if slug in seen:
            return
        seen.add(slug)
        entries.append((slug, links))

    # Variant 1: post-content divs, each with its own heading and buttons.
    for el in soup.select("div.post-content"):
        h = el.select_one("h5 a") or el.select_one("h4 a") or el.select_one("h3 a")
        if not h:
            continue
        _add(h.get_text(strip=True), _extract_download_links(el, log=False))

    # Variant 2: Top-10-style page -- <strong> titles, each with its own
    # heading block's buttons or, failing that, paired by document order.
    for title_text, links, _url in _strong_title_entries(soup):
        _add(title_text, links)

    # Variant 3: one <li> per comic.
    for li in _content_list_items(soup):
        title_text = _list_item_title(li)
        if not title_text or len(title_text) < 5:
            continue
        _add(title_text, _extract_download_links(li, log=False))

    return entries


def _entry_links_for_slug(soup, entry_slug: str) -> dict | None:
    """The links of the one page entry *entry_slug* names, or None.

    A slug matching two entries is treated as no match. Both collapsed into one
    row under ``INSERT OR REPLACE`` on the UNIQUE ``url``, so the stored row is
    whichever wrote last and the page cannot say which -- picking the first is a
    coin toss between two different comics.
    """
    matches = [links for slug, links in _enumerate_page_entries(soup)
               if slug == entry_slug]
    return matches[0] if len(matches) == 1 else None


def _links_from_url(url: str) -> dict:
    """A one-provider links dict for a bare download URL.

    Used only as the fallback when a stored entry can no longer be found on its
    page. The provider is read from the host, never from a substring, so
    ``https://pixeldrain.com.evil.com/`` is not taken for Pixeldrain. Anything
    unrecognised -- notably getcomics' own ``/dls/`` redirector, which hides
    every provider behind one host -- becomes ``download_now``, the generic key
    the default priority carries and which api.py downloads over plain HTTP.
    """
    links = {"pixeldrain": None, "download_now": None, "mega": None}
    if not url:
        return links
    if _host_matches(url, "pixeldrain.com"):
        links["pixeldrain"] = url
    elif _host_matches(url, "mega.nz", "mega.co.nz"):
        links["mega"] = url
    else:
        links["download_now"] = url
    return links


def _scrape_url_to_index(url: str, url_slug: str = "", series_norm: str = "", lastmod: str = "", search_aliases: str = "") -> list[dict] | None:
    """
    Scrape a GetComics URL and store parsed results in the scrape index.
    Returns the stored rows as dicts, or None if page not modified (304).

    Handles multi-entry listing pages by generating a unique URL per entry:
      - Individual comic page: url is used as-is (single entry)
      - Listing page: each div.post-content entry gets url || '#' || slugified(h5_text)

    This means re-scraping the same page with the same titles will UPDATE existing
    entries rather than create duplicates. Old entries without '#' in URL are
    treated as canonical entries (migration adds #canonical suffix).

    Does NOT use conditional fetching — always scrapes and stores.
    Use update_scrape_index() for conditional re-scraping.
    """
    import re
    from core.database import db_conn

    # The entry key is shared with download-time link resolution
    # (_entry_links_for_slug), so it lives at module level -- a private copy
    # here is how the two would silently stop agreeing.
    _slugify = _slugify_entry_title

    # One session per page (the callers run this from a thread pool, and a
    # requests session is not thread-safe) -- closed in the finally below. A
    # cloudscraper session that is merely dropped is never reclaimed, even by
    # gc.collect(): it keeps its socket and about a megabyte for the life of
    # the process. This function runs once per page, so a sweep leaked
    # hundreds of each (#842).
    scraper = cloudscraper.create_scraper()
    # Load stored Last-Modified for conditional fetch (skip if page unchanged).
    # Closed before the fetch: no connection is held across network I/O.
    with db_conn() as conn:
        stored_lastmod = conn.execute(
            "SELECT url_last_modified FROM getcomics_urls WHERE full_url = ? LIMIT 1",
            (url,)
        ).fetchone()
    headers = {}
    if stored_lastmod and stored_lastmod[0]:
        headers["If-Modified-Since"] = stored_lastmod[0]

    try:
        resp = scraper.get(url, timeout=15, headers=headers)
        if resp.status_code == 304:
            return None
        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, 'html.parser')
        results = []
        http_last_modified = resp.headers.get("Last-Modified")
        # Rows parsed from this page, written together in one transaction once
        # the whole page is parsed. One connection and commit per entry was a
        # write transaction per comic on a listing page, and a write that
        # raised left its connection -- and the WAL write lock -- to the GC.
        pending_rows = []

        def _parse_and_store(title_text: str, download_url: str | None, entry_url: str):
            """Parse a title and stage its row for the scrape index."""
            if not title_text or len(title_text) < 3 or not is_valid_series_name(title_text):
                return
            # Normalize ALL dash variants to ASCII dash immediately, before any
            # split or parse. BeautifulSoup's get_text() can return Unicode
            # en-dashes (U+2013) directly from HTML — we normalize those here.
            title_text = title_text.replace('\u2013', '-').replace('\u2014', '-')  # Unicode dashes
            title_text = title_text.replace('\x96', '-').replace('\x97', '-')      # Windows-1252
            title_text = title_text.replace('\ufffd', '-')                          # Replacement char
            title_text = re.sub(r'(\d)\ufffd(\d)', r'\1-\2', title_text)          # digit�digit → digit-digit
            # Normalize title suffix — but only split on " - " when it looks like
            # a suffix separator (followed by something like "GetComics" or a year),
            # NOT when " - " is part of an issue range like "Top 10 #1 - 12".
            # We detect this by checking: if the character before " - " is a digit,
            # it's likely an issue range separator, not a title suffix.
            suffix_split = False
            for sep in [" - ", " \u2013 ", " \u2014 ", " \x97 "]:
                idx = title_text.find(sep)
                if idx > 0 and idx < len(title_text) - len(sep):
                    char_before = title_text[idx - 1]
                    if char_before.isdigit():
                        continue  # Skip this separator — it's an issue range dash
                if sep in title_text:
                    title_text = title_text.split(sep)[0].strip()
                    suffix_split = True
                    break
            if not suffix_split:
                if "GetComics" in title_text:
                    title_text = title_text.split("GetComics")[0].strip().rstrip("-").rstrip()

            parsed = parse_result_title(title_text)
            # The scrape indexer does NOT derive search aliases from page titles.
            # Auto-generated aliases were frequently wrong (a different title on the
            # page, or "Name (Year) :" junk) and broke GetComics matching. Search
            # aliases are user-defined only and live in getcomics_series_aliases.
            entry_aliases = search_aliases  # always "" from callers; kept for signature stability
            # series_norm is a hint for the whole page (the sitemap slug's
            # guess, or the series a live search was run for). The entry is
            # filed under it only when its own title names it (#777).
            stored_series = _entry_series_key(title_text, series_norm)

            if download_url:
                scrape_status = 'success'
            else:
                scrape_status = 'empty'
            pending_rows.append((
                entry_url,     # unique per-entry URL
                url,           # base page URL for lookups
                url_slug,
                stored_series,
                _norm_series_key(stored_series),
                entry_aliases,
                title_text,
                parsed.issue,
                str(parsed.issue_range) if parsed.issue_range else None,
                parsed.year,
                parsed.volume,
                int(parsed.is_annual),
                int(parsed.is_bulk_pack),
                int(parsed.is_multi_series),
                ','.join(parsed.format_variants) if parsed.format_variants else None,
                download_url,
                lastmod,
                scrape_status,
                http_last_modified,
            ))
            results.append({
                'url': entry_url, 'full_url': url, 'series_norm': stored_series, 'url_slug': url_slug,
                'title': title_text, 'issue_num': parsed.issue,
                'issue_range': parsed.issue_range, 'year': parsed.year,
                'volume': parsed.volume, 'is_annual': parsed.is_annual,
                'is_bulk_pack': parsed.is_bulk_pack, 'download_url': download_url,
            })

        # Individual comic page: title from <title> tag, download from button
        title_tag = soup.find("title")
        if title_tag:
            title_text = title_tag.get_text(strip=True)
            download_url = None
            for btn in soup.select('a[class*="aio-red"], a[class*="aio-blue"]'):
                href = btn.get('href', '')
                if href.startswith('http'):
                    download_url = href
                    break
            _parse_and_store(title_text, download_url, url)  # single entry uses base url

        # Listing page (variant 1): titles from post-content divs
        # Each entry gets a unique URL: base_url + '#' + slugified(h5_text)
        for el in soup.select("div.post-content"):
            h5 = el.select_one("h5 a") or el.select_one("h4 a") or el.select_one("h3 a")
            if not h5:
                continue
            title_text = h5.get_text(strip=True)
            entry_slug = _slugify(title_text)
            entry_url = f"{url}#{entry_slug}"
            download_url = None
            for btn in el.select('a[class*="aio-red"], a[class*="aio-blue"]'):
                href = btn.get('href', '')
                if href.startswith('http'):
                    download_url = href
                    break
            _parse_and_store(title_text, download_url, entry_url)

        # Listing page (variant 2): Top-10-style collection page, or a post
        # holding several downloads as heading blocks (#901). Shared with
        # _enumerate_page_entries, so the slug stored here resolves to the
        # same entry's links at download time.
        for title_text, _links, download_url in _strong_title_entries(soup):
            entry_slug = _slugify(title_text)
            entry_url = f"{url}#{entry_slug}"
            _parse_and_store(title_text, download_url, entry_url)

        # Listing page (variant 3): <li> based pages with inline-styled download links.
        # Structure: each comic entry is a <li> containing title text followed by
        # download links in <strong><a href="..."><span style="color: #ff0000;">...
        # Links use inline styles (color: #ff0000 for Main Server) not CSS classes.
        # Scoped to the post content container by _extract_content_li_entries so
        # site nav/header/footer menu items (e.g. advertising links) are never
        # mistaken for comic titles.
        for title_text, download_url in _extract_content_li_entries(soup):
            entry_slug = _slugify(title_text)
            entry_url = f"{url}#{entry_slug}"
            _parse_and_store(title_text, download_url, entry_url)

        if pending_rows:
            _store_scraped_rows(pending_rows)
        return results
    except Exception as e:
        logger.debug(f"Error scraping {url}: {e}")
        return []
    finally:
        close_quietly(scraper)


def _store_scraped_rows(rows: list) -> None:
    """Write one scraped page's rows to ``getcomics_urls`` in one transaction.

    Each row is ``_scrape_url_to_index``'s staged tuple: every column of the
    insert except ``scrape_attempts``, which is read here per row before
    ``INSERT OR REPLACE`` wipes it. Reads inside the transaction see its own
    earlier writes, so two entries on one page sharing a slug count their
    attempts exactly as the old one-commit-per-entry writes did.

    Raises on failure; the connection is closed (and the transaction rolled
    back) on every path, so a failed write never holds the WAL write lock.
    """
    from core.database import db_conn

    with db_conn() as conn:
        if conn is None:
            raise RuntimeError("could not open the database to store scraped entries")
        for row in rows:
            entry_url = row[0]
            current = conn.execute(
                "SELECT COALESCE(scrape_attempts, 0) FROM getcomics_urls WHERE url = ?",
                (entry_url,),
            ).fetchone()
            attempts = (current[0] if current else 0) + 1
            conn.execute("""
                INSERT OR REPLACE INTO getcomics_urls
                (url, full_url, url_slug, series_norm, series_norm_norm, search_aliases,
                 title, issue_num, issue_range, year, volume,
                 is_annual, is_bulk_pack, is_multi_series, format_variants,
                 download_url, lastmod, indexed_at, scrape_status, scrape_attempts,
                 last_scrape_attempt, url_last_modified)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP,
                        ?, ?, CURRENT_TIMESTAMP, ?)
            """, (*row[:-1], attempts, row[-1]))
        conn.commit()


def build_scrape_index(
    max_urls: int | None = None,
    force_refresh: bool = False,
    max_workers: int = 10,
    rate_limit: float = 0.5,
    progress_callback=None,
) -> int:
    """
    Build the GetComics scrape index using concurrent threaded scraping.

    Populates the getcomics_scrape_index table with parsed title data from
    sitemap URLs. Uses a ThreadPoolExecutor for concurrent I/O — 10 workers
    at 0.5s rate limit means ~20 URLs/sec, so 70K URLs takes ~1 hour.

    Args:
        max_urls: Maximum number of URLs to scrape (None = all)
        force_refresh: Re-scrape even already-indexed URLs
        max_workers: Number of concurrent scraping threads (default 10)
        rate_limit: Seconds to wait between requests per thread (default 0.5)
        progress_callback: Optional callable(processed, total) for progress updates

    Returns:
        Number of URLs successfully scraped and indexed
    """
    import time
    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from core.database import get_db_connection

    _ensure_urls_table()

    conn = get_db_connection()
    if force_refresh:
        query = "SELECT full_url, url_slug, series_norm, lastmod FROM getcomics_urls"
        if max_urls:
            query += f" LIMIT {max_urls}"
        urls_to_scrape = conn.execute(query).fetchall()
    else:
        # Retry entries that need scraping: pending, empty, or failed.
        # Cap retries at 5 attempts to avoid hammering GetComics.
        query = """SELECT full_url, url_slug, series_norm, lastmod
                   FROM getcomics_urls
                   WHERE scrape_status IN ('pending', 'empty', 'failed')
                     AND (scrape_attempts IS NULL OR scrape_attempts < 5)"""
        if max_urls:
            query += f" LIMIT {max_urls}"
        urls_to_scrape = conn.execute(query).fetchall()
    conn.close()

    total = len(urls_to_scrape)
    scraped = 0
    scraped_lock = threading.Lock()

    def _scrape_one(row):
        nonlocal scraped
        _, full_url, url_slug, series_norm, lastmod = row
        time.sleep(rate_limit)  # Per-worker rate limit
        results = _scrape_url_to_index(full_url, url_slug, series_norm, lastmod or "")
        with scraped_lock:
            if results is not None:
                scraped += 1
            if progress_callback:
                progress_callback(scraped, total)
        return results

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_scrape_one, row): row for row in urls_to_scrape}
        for future in as_completed(futures):
            # Results collected via callback; any exception is logged and ignored
            try:
                future.result()
            except Exception as e:
                logger.debug(f"Scraping error: {e}")

    return scraped


def update_scrape_index(
    series_name: str,
    force_refresh: bool = False,
    max_workers: int = 10,
    rate_limit: float = 0.5,
    progress_callback=None,
    freshness_days: int = 3,
    refresh_for_issue: str | None = None,
) -> int:
    """
    Update the scrape index for a specific series using concurrent scraping.

    Uses sitemap lastmod for conditional fetching — only re-scrapes URLs whose
    sitemap entry has changed since last index, OR whose index entry is older
    than freshness_days (to catch new releases not in sitemap lastmod).

    Additionally, when an upcoming issue is known (refresh_for_issue), the
    metadata provider tells us which issue number is about to release. If that
    issue is not yet indexed or is stale, we mark it for scraping so the index
    is ready when the scheduled download runs.

    Args:
        series_name: Series to update (e.g., "Spider-Man")
        force_refresh: Re-scrape all URLs for series regardless of lastmod
        max_workers: Number of concurrent threads (default 10)
        rate_limit: Seconds between requests per thread (default 0.5)
        progress_callback: Optional callable(processed, total) for progress updates
        freshness_days: Re-scrape entries older than this many days (default 3).
                        Set to 0 to disable time-based refresh.
        refresh_for_issue: Issue number coming soon (e.g., "50"). If the scrape
                          index doesn't have an entry for this issue, the
                          relevant URL will be scraped proactively.

    Returns:
        Number of URLs successfully scraped and indexed
    """
    import time
    import threading
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from core.database import get_db_connection

    _ensure_urls_table()

    urls = lookup_series_urls(series_name)
    if not urls:
        return 0

    # Pre-load existing indexed_at timestamps, lastmod, and scrape_status
    conn = get_db_connection()
    existing = {}
    for row in conn.execute("SELECT url, lastmod, indexed_at, scrape_status FROM getcomics_urls").fetchall():
        existing[row[0]] = {"lastmod": row[1], "indexed_at": row[2], "scrape_status": row[3]}
    conn.close()

    now = time.time()

    # Build a set of issue numbers we already have indexed for this series
    # to determine if refresh_for_issue is missing
    indexed_issues: set[str] = set()
    for idx_url in existing:
        # URL format: .../series-name-ISSUE-2024/ → extract issue number
        # e.g., spider-man-50-2024 → issue 50
        url_lower = idx_url.lower()
        # Try to find an issue number in the URL
        import re
        url_issue = re.search(r'/([a-z-]+)-(\d+)(?:-\d{4})?/', url_lower)
        if url_issue:
            indexed_issues.add(url_issue.group(2))

    # Filter to URLs that need scraping
    urls_to_scrape = []
    for entry in urls:
        url = entry['full_url']
        sm_lastmod = entry.get('lastmod') or ""
        idx_info = existing.get(url)

        if force_refresh:
            urls_to_scrape.append(entry)
            continue

        if idx_info is None:
            # Not yet indexed — scrape it
            urls_to_scrape.append(entry)
            continue

        # Check scrape status — 'empty' and 'failed' entries need re-scrape regardless
        # of lastmod (rate-limiting or partial scrape means we don't trust lastmod)
        scrape_status = idx_info.get("scrape_status", "pending")
        if scrape_status in ('empty', 'failed'):
            urls_to_scrape.append(entry)
            continue

        # Already indexed — check staleness (sitemap lastmod only)
        # Note: Time-based staleness removed — proactive scraping via
        # refresh_for_issue and live-result indexing handle freshness.
        is_stale = False

        if sm_lastmod and idx_info["lastmod"] != sm_lastmod:
            # Sitemap lastmod changed — fresh content on GetComics
            is_stale = True

        # If we know an upcoming issue and this URL is for that issue but
        # not yet indexed — scrape it proactively
        needs_proactive_scrape = False
        if refresh_for_issue and not is_stale:
            # Check if this URL matches the upcoming issue number
            url_lower = url.lower()
            if f"-{refresh_for_issue}-" in url_lower or url_lower.endswith(f"-{refresh_for_issue}/"):
                # This URL is for the upcoming issue — make sure it's fresh
                idx_at = idx_info["indexed_at"] if idx_info else None
                if idx_info and idx_at:
                    try:
                        from datetime import datetime, timedelta
                        cutoff = datetime.now() - timedelta(days=1)
                        idx_dt = datetime.fromisoformat(idx_at) if idx_at else None
                        if idx_dt is None or idx_dt < cutoff:
                            needs_proactive_scrape = True
                    except Exception:
                        pass
                elif idx_info is None:
                    needs_proactive_scrape = True

        if is_stale or needs_proactive_scrape:
            urls_to_scrape.append(entry)

    total = len(urls_to_scrape)
    scraped = 0
    scraped_lock = threading.Lock()

    def _scrape_one(entry):
        nonlocal scraped
        url = entry['full_url']
        url_slug = entry['url_slug']
        series_norm = entry['series_norm']
        lastmod = entry.get('lastmod') or ""
        time.sleep(rate_limit)
        results = _scrape_url_to_index(url, url_slug, series_norm, lastmod)
        with scraped_lock:
            if results is not None:
                scraped += 1
            if progress_callback:
                progress_callback(scraped, total)
        return results

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_scrape_one, entry): entry for entry in urls_to_scrape}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                logger.debug(f"Scraping error: {e}")

    logger.info(f"update_scrape_index('{series_name}'): scraped {scraped}/{total} URLs")
    return scraped


def index_live_results(urls: list[str], series_norm: str = "", rate_limit: float = 1.0) -> int:
    """
    Index live search result URLs into the scrape index.

    Checks which URLs are new or have changed since last indexed,
    then scrapes and stores them. Only indexes URLs not already in
    the index with the same content — respects conditional fetching
    via lastmod comparison.

    This is called after a live GetComics search finds results,
    so we capture those URLs for future scrape-index lookups.

    Args:
        urls: List of GetComics page URLs to index
        series_norm: The series the search was run for. A hint only: a search
                     returns pages for other series too, so each entry is filed
                     under it only when its own title names it
                     (see _entry_series_key). Extracted from the URL slug if
                     not provided.
        rate_limit: Seconds between requests (default 1.0 — good GetComics citizen)

    Returns:
        Number of URLs newly indexed or updated
    """
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading
    from core.database import get_db_connection

    if not urls:
        return 0

    _ensure_urls_table()

    # Check which URLs need indexing (new or changed since last index)
    conn = get_db_connection()
    existing = {}
    for row in conn.execute(
        "SELECT url, lastmod, indexed_at FROM getcomics_urls WHERE url IN ("
        + ",".join("?" * len(urls)) + ")",
        urls
    ).fetchall():
        existing[row[0]] = {"lastmod": row[1], "indexed_at": row[2]}
    conn.close()

    # For new URLs we have no lastmod — scrape them
    # For existing URLs, we need to check if GetComics page has changed
    # We don't store lastmod for live results, so we scrape and compare ETag/Last-Modified
    to_scrape = []
    for url in urls:
        if url not in existing:
            to_scrape.append((url, "new"))
        # For already-indexed URLs, we rely on update_scrape_index to handle refreshes
        # based on sitemap lastmod. Live-result URLs won't have lastmod from sitemap,
        # so we skip re-scraping existing ones here (they'll be picked up in periodic refresh).

    if not to_scrape:
        logger.debug(f"index_live_results: all {len(urls)} URLs already indexed, skipping")
        return 0

    total = len(to_scrape)
    indexed = 0
    lock = threading.Lock()

    def _scrape_one(item):
        nonlocal indexed
        url, reason = item
        time.sleep(rate_limit)

        # Extract series_norm from URL slug if not provided
        # e.g., "https://getcomics.org/marvel/spider-man-1-2019/" -> "spider-man"
        slug_series = series_norm
        if not slug_series:
            parts = url.rstrip("/").split("/")
            slug = parts[-1] if parts else ""
            slug_series = slug.replace("-", " ").replace("_", " ").strip()

        result = _scrape_url_to_index(url, url_slug="", series_norm=slug_series, lastmod="")
        with lock:
            if result is not None:
                indexed += 1

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(_scrape_one, item): item for item in to_scrape}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                logger.debug(f"index_live_results error: {e}")

    logger.info(f"index_live_results: indexed {indexed}/{total} new URLs for series '{series_norm}'")
    return indexed


SERIES_TAGS_REPAIRED_FLAG = "getcomics_series_tags_repaired_v1"
_SERIES_TAG_REPAIR_CHUNK = 500


def repair_series_tags() -> int:
    """Re-file scraped entries that were stored under a series they do not name.

    One-time repair for #777: live-search results used to be indexed under the
    series being *searched for*, so a search for "52" filed hundreds of DC
    "New 52" trades under series "52". Each row with a title is checked against
    its own tag and, when the title does not name it, re-keyed with
    ``_entry_series_key`` -- the rule the indexer now applies on write.

    Rows without a title are sitemap rows nobody has scraped yet; their tag is
    the slug's guess and there is nothing to check it against.

    Runs from the scheduled jobs, never from ``_ensure_urls_table``: that is
    called on request threads and this reads the whole table. The flag is set
    only after every chunk was written, so a failed run is retried.

    Returns:
        Number of rows re-keyed (0 when already done or nothing was wrong).
    """
    from core.database import db_conn, get_user_preference, set_user_preference

    if get_user_preference(SERIES_TAGS_REPAIRED_FLAG):
        return 0
    _ensure_urls_table()

    with db_conn() as conn:
        if conn is None:
            return 0
        rows = conn.execute(
            "SELECT id, title, series_norm FROM getcomics_urls "
            "WHERE title IS NOT NULL AND title != '' "
            "  AND series_norm IS NOT NULL AND series_norm != ''"
        ).fetchall()

    fixes = []
    for row_id, title, tag in rows:
        if _title_names_series(title, tag):
            continue
        new_tag = _entry_series_key(title, tag)
        if new_tag and new_tag != tag:
            fixes.append((new_tag, _norm_series_key(new_tag), row_id))

    # Short transactions: this shares the database with every other writer.
    for start in range(0, len(fixes), _SERIES_TAG_REPAIR_CHUNK):
        with db_conn() as conn:
            if conn is None:
                raise RuntimeError("could not open the database to repair series tags")
            conn.executemany(
                "UPDATE getcomics_urls SET series_norm = ?, series_norm_norm = ? WHERE id = ?",
                fixes[start:start + _SERIES_TAG_REPAIR_CHUNK],
            )
            conn.commit()

    set_user_preference(SERIES_TAGS_REPAIRED_FLAG, "1", category="getcomics")
    if fixes:
        logger.info(
            f"GetComics scrape index: re-filed {len(fixes)} of {len(rows)} entries "
            f"that were stored under a series their title does not name"
        )
    return len(fixes)


def prepopulate_series_index(series_name: str, max_workers: int = 5, rate_limit: float = 0.5):
    """
    Pre-populate the scrape index for a newly added series.

    This runs in a background thread and updates the scrape index for the
    given series so it's ready for future searches. Called when a series
    is subscribed/mapped to a pull list.

    Args:
        series_name: Series to prepopulate (e.g., "Batman", "Spider-Man")
        max_workers: Concurrent scraping threads (default 5)
        rate_limit: Seconds between requests per thread (default 0.5)
    """
    import threading

    def _background_scrape():
        logger.info(f"Pre-populating scrape index for series: {series_name}")
        try:
            count = update_scrape_index(
                series_name,
                force_refresh=False,
                max_workers=max_workers,
                rate_limit=rate_limit,
            )
            logger.info(f"Pre-populated {count} URLs for series '{series_name}'")
        except Exception as e:
            logger.error(f"Error pre-populating scrape index for {series_name}: {e}")

    thread = threading.Thread(target=_background_scrape, daemon=True)
    thread.start()


def update_series_aliases(series_name: str, aliases: str) -> int:
    """
    Update search_aliases for all scrape index entries matching a series.

    Also syncs each alias to getcomics_series_aliases so resolve_series_alias()
    works correctly — both alias systems stay in sync.

    Called when a user edits aliases on the series page. The aliases string
    is comma-separated, stored normalized (lowercase, hyphens→spaces).

    Args:
        series_name: The series whose entries to update
        aliases: Comma-separated alias names to store

    Returns:
        Number of entries updated
    """
    from core.database import db_conn
    _ensure_urls_table()
    _ensure_alias_table()

    # Normalize aliases: lowercase, hyphens to spaces
    alias_list = []
    for a in aliases.split(','):
        a = a.strip().lower().replace('-', ' ').replace('\u2013', ' ').replace('\u2014', ' ')
        if a:
            alias_list.append(a)

    normalized_aliases = ','.join(alias_list)

    with db_conn() as conn:
        norm_series, _ = normalize_series_name(series_name)
        # The stored key, from its one definition. This was a pasted copy without
        # the .strip(): "Batman - Vol 3" normalizes to "Batman -", which the copy
        # keyed as "batman  " while every writer stored "batman", so the UPDATE
        # below matched no rows and the aliases were never attached.
        norm_series_lower = _norm_series_key(norm_series) or ''

        updated = conn.execute("""
            UPDATE getcomics_urls
            SET search_aliases = ?
            WHERE series_norm_norm = ?
        """, (normalized_aliases, norm_series_lower)).rowcount

        # Sync to getcomics_series_aliases so resolve_series_alias() works
        # First delete existing alias mappings for this canonical series
        conn.execute(
            "DELETE FROM getcomics_series_aliases WHERE canonical_norm = ?",
            (_normalize_alias(norm_series_lower),)
        )
        # Then insert all current aliases
        for alias_val in alias_list:
            if alias_val and alias_val != norm_series_lower:
                conn.execute("""
                    INSERT OR IGNORE INTO getcomics_series_aliases
                    (alias, alias_norm, canonical, canonical_norm)
                    VALUES (?, ?, ?, ?)
                """, (
                    alias_val,
                    _normalize_alias(alias_val),
                    norm_series_lower,
                    _normalize_alias(norm_series_lower),
                ))

        conn.commit()
    return updated


def get_series_aliases(series_name: str) -> str:
    """
    Read the stored search aliases for a series.

    Reads from getcomics_urls.search_aliases first (per scrape-index entry).
    If no scrape-index row carries aliases — e.g. the series hasn't been
    scraped yet — falls back to getcomics_series_aliases, which
    update_series_aliases() always writes to. This keeps the series page in
    sync with what was actually saved regardless of scrape coverage.

    Args:
        series_name: The series to look up

    Returns:
        Comma-separated alias string (normalized), or "" if none stored
    """
    from core.database import get_db_connection
    _ensure_urls_table()
    _ensure_alias_table()

    norm_series, _ = normalize_series_name(series_name)
    norm_series_lower = _norm_series_key(norm_series) or ''

    conn = get_db_connection()
    try:
        row = conn.execute("""
            SELECT search_aliases FROM getcomics_urls
            WHERE series_norm_norm = ?
              AND search_aliases IS NOT NULL AND search_aliases != ''
            LIMIT 1
        """, (norm_series_lower,)).fetchone()
        if row and row[0]:
            # Drop any junk (emoji/ad) aliases stored before write-side validation
            # existed, so they never reach matching even on legacy databases.
            return _clean_alias_csv(row[0])

        # Fallback: rebuild from the canonical alias table
        alias_rows = conn.execute("""
            SELECT alias FROM getcomics_series_aliases
            WHERE canonical_norm = ?
            ORDER BY rowid
        """, (_normalize_alias(norm_series_lower),)).fetchall()
        return ','.join(r[0] for r in alias_rows if r[0] and is_valid_series_name(r[0]))
    finally:
        conn.close()


def get_series_alias_list(series_name: str) -> list[str]:
    """
    Return the configured GetComics search aliases for a series as a clean list.

    Wraps get_series_aliases() (which returns a comma-separated string), dropping
    blanks and any alias equal to the series name (case-insensitive). Returns an
    empty list on any error so callers can always safely iterate.

    Args:
        series_name: The canonical series name (e.g., "2000 AD")

    Returns:
        List of alias strings (e.g., ["2000AD"]), or [] if none configured
    """
    try:
        raw = get_series_aliases(series_name) or ""
    except Exception as e:
        logger.debug(f"Failed to load search aliases for '{series_name}': {e}")
        return []
    out: list[str] = []
    seen = {series_name.strip().lower()}
    for alias in raw.split(","):
        alias = alias.strip()
        if alias and alias.lower() not in seen:
            out.append(alias)
            seen.add(alias.lower())
    return out


def get_sitemap_subseries_aliases(series_name: str) -> list[str]:
    """
    Get candidate aliases for a series from the GetComics sitemap.

    Returns all series_norm values in the sitemap that share the same URL
    prefix as the given series. These are GetComics' own categorization
    and make good candidate aliases for the series page.

    Args:
        series_name: Series to look up (e.g., "Spider-Man", "Amazing Spider-Man")

    Returns:
        List of unique series_norm values (normalized) that share the URL prefix
    """
    from core.database import get_db_connection

    norm_series, _ = normalize_series_name(series_name)
    slug_pattern = norm_series.replace(' ', '-') + '%'

    conn = get_db_connection()
    conn.row_factory = sqlite3.Row

    rows = conn.execute("""
        SELECT DISTINCT series_norm
        FROM getcomics_urls
        WHERE url_slug LIKE ? COLLATE NOCASE
        ORDER BY series_norm
    """, (slug_pattern,)).fetchall()

    conn.close()
    return [dict(r)['series_norm'] for r in rows]


@dataclass
class ScrapeSearchCriteria:
    """Structured search criteria for the scrape index."""
    series_norm: str = ""
    year: int | None = None
    volume: int | None = None
    issue_num: str = ""
    issue_range: tuple[int, int] | None = None
    is_annual: bool = False
    is_bulk_pack: bool | None = None  # None = no filter, True = only bulk, False = exclude bulk
    is_multi_series: bool | None = None  # None = no filter, True = only multi, False = exclude multi
    accept_variants: list[str] = field(default_factory=list)


def search_scrape_index(criteria: ScrapeSearchCriteria, limit: int = 50) -> list[dict]:
    """
    Search the scrape index using structured criteria.

    Args:
        criteria: ScrapeSearchCriteria with series_norm, year, volume, issue_num, etc.
        limit: Maximum results to return

    Returns:
        List of matching index rows as dicts (includes download_url)
    """
    from core.database import get_db_connection
    _ensure_urls_table()

    # Resolve alias to canonical before searching
    resolved_series = resolve_series_alias(criteria.series_norm)

    conn = get_db_connection()

    # Normalize series_norm to match sitemap convention: hyphens → spaces
    # The sitemap stores 'spider man', 'batman', etc. (spaces, lowercase)
    # The search query might use 'Spider-Man' (hyphens) or 'Spider Man' (spaces)
    norm_series = _norm_series_key(resolved_series) or ''

    # Use series_norm_norm (pre-computed, indexed) when available.
    # Falls back to LOWER/REPLACE for existing installs that haven't migrated.
    norm_col = "series_norm_norm"
    if not conn.execute("PRAGMA table_info(getcomics_urls)").fetchall():
        norm_col = None
    else:
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(getcomics_urls)").fetchall()}
        if "series_norm_norm" not in existing_cols:
            norm_col = None

    if norm_col:
        query = f"""SELECT * FROM getcomics_urls WHERE {norm_col} = ? COLLATE NOCASE"""
    else:
        query = """SELECT * FROM getcomics_urls
                   WHERE LOWER(REPLACE(REPLACE(series_norm, '-', ' '), '\u2013', ' ')) = ? COLLATE NOCASE"""
    alias_query = """SELECT * FROM getcomics_urls
                    WHERE LOWER(REPLACE(REPLACE(search_aliases, '-', ' '), '\u2013', ' ')) LIKE ? COLLATE NOCASE"""
    params = [norm_series]
    alias_params = [f"%{norm_series}%"]

    if criteria.year is not None:
        query += " AND (year = ? OR year IS NULL)"
        params.append(criteria.year)
        alias_query += " AND (year = ? OR year IS NULL)"
        alias_params.append(criteria.year)

    if criteria.volume is not None:
        query += " AND volume = ?"
        params.append(criteria.volume)
        alias_query += " AND volume = ?"
        alias_params.append(criteria.volume)

    if criteria.issue_num:
        query += " AND (issue_num = ? OR issue_num LIKE ?"
        params.extend([criteria.issue_num, f"{criteria.issue_num}-%"])
        if criteria.issue_range:
            # Also include range packs so the in-memory filter can check containment
            query += " OR issue_range IS NOT NULL"
        query += ")"
        alias_query += " AND (issue_num = ? OR issue_num LIKE ?"
        alias_params.extend([criteria.issue_num, f"{criteria.issue_num}-%"])
        if criteria.issue_range:
            alias_query += " OR issue_range IS NOT NULL"
        alias_query += ")"
    elif criteria.issue_range:
        # No exact issue_num requested — fetch everything for this series so we can
        # check range packs in-memory (issue_range stored as string "(start,end)")
        pass
    elif not criteria.issue_num and not criteria.issue_range:
        # No issue filter at all — multi-series and other NULL-issue entries are valid
        pass

    if criteria.is_annual:
        query += " AND is_annual = 1"
        alias_query += " AND is_annual = 1"

    if criteria.is_bulk_pack is not None:
        query += " AND is_bulk_pack = ?"
        params.append(int(criteria.is_bulk_pack))
        alias_query += " AND is_bulk_pack = ?"
        alias_params.append(int(criteria.is_bulk_pack))

    # Only search entries that have been fully scraped (download_url is usable)
    query += " AND scrape_status = 'success'"
    alias_query += " AND scrape_status = 'success'"

    if criteria.is_multi_series is not None:
        # multi-series entries have NULL issue_num — only filter if explicitly requested
        query += " AND is_multi_series = ?"
        params.append(int(criteria.is_multi_series))
        alias_query += " AND is_multi_series = ?"
        alias_params.append(int(criteria.is_multi_series))

    query += " ORDER BY year DESC, volume DESC, issue_num LIMIT ?"
    params.append(limit)
    alias_query += " ORDER BY year DESC, volume DESC, issue_num LIMIT ?"
    alias_params.append(limit)

    rows = conn.execute(query, params).fetchall()

    # If no results, fall back to searching by search_aliases — useful when GetComics
    # uses a generic name (e.g. "spider man") but CLU's canonical name is "Amazing Spider-Man"
    if not rows:
        rows = conn.execute(alias_query, alias_params).fetchall()
    conn.close()

    # In-memory range pack filter: keep rows whose issue_range contains the target issue
    if criteria.issue_range:
        target_start, target_end = criteria.issue_range
        rows = [
            r for r in rows
            if r['issue_range'] is None or _range_contains_target(r['issue_range'], target_start, target_end)
        ]

    results = []
    for row in rows:
        results.append({
            'url': row['url'],
            'series_norm': row['series_norm'],
            'url_slug': row['url_slug'],
            'title': row['title'],
            'issue_num': row['issue_num'],
            'issue_range': row['issue_range'],
            'year': row['year'],
            'volume': row['volume'],
            'is_annual': bool(row['is_annual']),
            'is_bulk_pack': bool(row['is_bulk_pack']),
            'is_multi_series': bool(row['is_multi_series']),
            'format_variants': row['format_variants'].split(',') if row['format_variants'] else [],
            'download_url': row['download_url'],
            'search_aliases': row['search_aliases'],
        })
    return results


def _best_accepted_row(
    rows: list[dict],
    search_name: str,
    issue_num,
    issue_year=None,
    series_volume=None,
    series_year=None,
    search_variants=None,
    series_aliases=None,
    collected_series=None,
    fallbacks=None,
    publisher_name=None,
) -> tuple[dict | None, int]:
    """Score scrape-index rows with the shared scorer; return the best ACCEPT.

    A row's ``series_norm`` says which series it was *filed under*, which is not
    evidence that it is that series (#777), and its stored issue range says
    nothing about whose issues those are. The title is the evidence, and
    ``score_getcomics_result`` is the one place that reads it -- the same call
    the sweep and the simulation make on whatever this returns.

    With no ACCEPT, append each range holding the issue to ``fallbacks``
    as ``(result_dict, score)`` when requested (#558).
    """
    best = None
    best_score = 0
    row_fallbacks = []
    for row in rows:
        title = row.get('title') or ''
        if not title:
            continue
        score, range_contains, series_match = score_getcomics_result(
            title, search_name, str(issue_num), issue_year,
            accept_variants=search_variants,
            series_volume=series_volume,
            volume_year=series_year,
            series_aliases=series_aliases,
            publisher_name=publisher_name,
            collected_series=collected_series,
        )
        decision = accept_result(score, range_contains, series_match)
        if decision == "FALLBACK" and fallbacks is not None:
            row_fallbacks.append((_index_row_result(row), score))
        if decision != "ACCEPT":
            continue
        if best is None or score > best_score:
            best, best_score = row, score
    if best is None:
        if fallbacks is not None:
            fallbacks.extend(row_fallbacks)
        return None, 0
    return _index_row_result(best), best_score


def _index_row_result(row: dict) -> dict:
    """A scrape-index row in the shape of a search result."""
    return {
        'title': row['title'],
        'link': row['url'],
        'image': '',
        'download_url': row.get('download_url') or None,
    }


def try_scrape_index(
    search_name: str,
    issue_num,
    issue_year=None,
    series_volume=None,
    series_year=None,
    search_variants=None,
    series_aliases=None,
    collected_series=None,
    fallbacks=None,
    publisher_name=None,
    canonical_name=None,
) -> tuple[dict | None, int]:
    """
    Search the scrape index for a matching comic and return the best ACCEPT result.

    This is the core of the scrape-index-first search strategy: rather than hitting
    GetComics live, we search the locally-stored scrape index which has already been
    populated by background scraping.

    The index is only a prefilter (series tag, year, volume, issue number or a
    range holding it). Every candidate is then scored against its own title, and
    only a row the shared scorer accepts is returned, with that score. There used
    to be a first tier that returned any tag + issue-number hit at a fixed 50
    without reading the title: it "accepted" a Batgirl trade for every issue of
    52 (2006) in its range, and because the caller returns an index hit instead
    of searching live, the real issue was never looked for (#777).

    Args:
        search_name: Index key to look up; canonical_name, when given, is the name to score.
        issue_num: Issue number to match
        issue_year: Year of the issue (optional)
        series_volume: Volume number (optional)
        series_year: Volume year for soft year matching (optional)
        search_variants: List of variant keywords to accept (optional)
        series_aliases: GetComics search aliases for the series (optional)
        fallbacks: Optional list; see :func:`_best_accepted_row` (#558)

    Returns:
        (result_dict, score) if ACCEPT found, else (None, 0)
        result_dict has keys: title, link, image, download_url
    """
    try:
        target_issue = float(str(issue_num).lstrip('0') or '0') if issue_num else None
    except ValueError:
        target_issue = None

    criteria = ScrapeSearchCriteria(
        series_norm=search_name,
        year=issue_year,
        volume=series_volume,
        issue_num=str(issue_num),
        issue_range=(target_issue, target_issue) if target_issue is not None else None,
    )
    # The limit is applied in SQL, before the range-containment filter, so a
    # series with many range rows needs room for the single-issue row.
    rows = search_scrape_index(criteria, limit=200)
    return _best_accepted_row(
        rows, canonical_name or search_name, issue_num, issue_year, series_volume, series_year,
        search_variants, series_aliases,
        collected_series=collected_series,
        fallbacks=fallbacks, publisher_name=publisher_name,
    )


def search_getcomics_for_issue(
    series_name,
    issue_num,
    issue_year=None,
    series_volume=None,
    series_year=None,  # Volume year (e.g., 2024 for "Flash Gordon 2024")
    search_variants=None,
    rate_limit=2,
    series_aliases=None,
    collected_series=None,
    publisher_name=None,
    include_unresolved_packs=True,
):
    """
    Search GetComics for a specific issue, combining base and variant searches.

    Strategy:
    1. Try sitemap index to pre-filter: skip if series not in GetComics at all
    2. Try direct URL candidates from sitemap index (bypasses search for indexed series)
    3. Fall back to search queries if sitemap doesn't yield ACCEPT

    A range pack is never an ACCEPT, and the live search finds one only for a
    number its title carries (the first or last issue). Range packs from the
    sitemap and scrape index are held back and added to the live results:
    the caller chooses its best FALLBACK, and only when
    the live search found no single issue (#558). It is not added when a live
    query failed, so a search that could not be completed stays a failed
    search (#914).

    Args:
        series_name: Name of the series (e.g., "Captain America")
        issue_num: Issue number (e.g., "1", "1.5", "10A")
        issue_year: Year of the issue release (e.g., 2005) - optional
        series_volume: Volume number of the series (e.g., 5 for Vol 5) - optional
        series_year: Volume year of the series (e.g., 2024 for "Flash Gordon 2024") - optional
        search_variants: List of variant keywords to include in search - optional
        rate_limit: Unused, kept for callers that pass it. Every live search
                    takes its turn at the shared ``_search_pacer`` instead; a
                    sleep in each worker did not space the workers against
                    each other (#914).
        series_aliases: Optional list of GetComics search aliases for the series
                        (e.g., ["2000AD"] for "2000 AD"). Used as alternate series
                        names in the live-search queries so alias-named posts are
                        found. If None, aliases are loaded from the DB.
        publisher_name: Publisher context used by the caller's scorer.
        include_unresolved_packs: False when Download Packs is off. A held
            result is then added only if its page is already scraped and has a
            part for this issue that is not itself a pack. Live results are
            unchanged.

    Returns:
        list: Combined search results from GetComics (deduplicated), or empty list if none found.
        When the live search ran it is a ``SearchResults``: ``.failed`` says
        that some query could not be completed (see ``search_failure_detail``),
        so an empty or unaccepted list is not proof the issue is not there.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not series_name or not issue_num:
        return []

    search_variants = search_variants or []
    if series_aliases is None:
        series_aliases = get_series_alias_list(series_name)

    # Build searchable context for logging
    ctx_parts = [f"{series_name} #{issue_num}"]
    if series_volume:
        ctx_parts.insert(1, f"Vol {series_volume}")
    if issue_year:
        ctx_parts.append(str(issue_year))
    search_context = "[" + ", ".join(ctx_parts) + "]"

    # (result, score) FALLBACKs from the sitemap and scrape index (#558)
    held_fallbacks = []

    # Rate-limit semaphore: allows up to 2 concurrent requests, each waits 1s between calls
    rate_limiter = threading.Semaphore(2)
    def _rate_limited_scrape(url, *args, **kwargs):
        with rate_limiter:
            time.sleep(1)
            return scrape_and_score_candidate(url, *args, **kwargs)

    # ── STEP 1: Try sitemap index ─────────────────────────────────────────────
    series_urls = lookup_series_urls(series_name)

    if not series_urls:
        # No sitemap URLs - check scrape index directly
        app_logger.info(f"🔍 Series '{series_name}' not in sitemap index, checking scrape index "
                       f"{search_context}")
        scrape_result, scrape_score = try_scrape_index(
            series_name, issue_num, issue_year, series_volume, series_year, search_variants,
            series_aliases=series_aliases, collected_series=collected_series,
            fallbacks=held_fallbacks, publisher_name=publisher_name,
        )
        if scrape_result:
            app_logger.info(f"✅ Scrape index ACCEPT (score={scrape_score}): "
                           f"{scrape_result['title'][:60]} {search_context}")
            return [scrape_result]
        # Fall through to live search
    else:
        # Have sitemap URLs - try scraping them AND check scrape index
        app_logger.info(f"🔍 Sitemap index has {len(series_urls)} URLs for '{series_name}', "
                       f"trying candidates {search_context}")

        # Try sitemap candidates CONCURRENTLY — up to 10 workers scraping in parallel
        candidates_accepted = []
        accept_lock = threading.Lock()
        # Per candidate, so a tie between two range packs does not depend on
        # which page answered first.
        candidate_fallbacks = [[] for _ in series_urls[:20]]

        def _try_candidate(entry, entry_fallbacks):
            # DEBUG: up to 20 of these per issue, and a sweep searches hundreds
            # of issues. They were 851 lines of one reported 5,000-line log --
            # which is how the log ended up covering only eight minutes. The
            # ACCEPT / Best / direct-match lines below still say what happened.
            app_logger.debug(f"   Trying sitemap candidate: {entry['full_url']}")
            result_tuple = _rate_limited_scrape(
                entry['full_url'], series_name, issue_num, issue_year,
                series_volume=series_volume, volume_year=series_year,
                publisher_name=publisher_name, series_aliases=series_aliases,
                accept_variants=search_variants,
                collected_series=collected_series,
                fallbacks=entry_fallbacks,
            )
            if result_tuple:
                result, score = result_tuple
                app_logger.info(f"   Sitemap candidate ACCEPT (score={score}): "
                               f"{result['title'][:60]}")
                with accept_lock:
                    candidates_accepted.append((result, score))

        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(_try_candidate, entry, entry_fallbacks)
                       for entry, entry_fallbacks in zip(series_urls[:20], candidate_fallbacks)]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass
        for entry_fallbacks in candidate_fallbacks:
            held_fallbacks.extend(entry_fallbacks)

        # Try scrape index for comparison
        scrape_result, scrape_score = try_scrape_index(
            series_name, issue_num, issue_year, series_volume, series_year, search_variants,
            series_aliases=series_aliases, collected_series=collected_series,
            fallbacks=held_fallbacks, publisher_name=publisher_name,
        )

        # Pick the best result between sitemap and scrape index
        if candidates_accepted:
            candidates_accepted.sort(key=lambda x: -x[1])
            best_sitemap = candidates_accepted[0]
            app_logger.info(f"   Best sitemap: score={best_sitemap[1]}, title={best_sitemap[0]['title'][:60]}")
        else:
            best_sitemap = None

        if scrape_result:
            app_logger.info(f"   Scrape index: score={scrape_score}, title={scrape_result['title'][:60]}")

        # Return best of both, or fall through to live search if neither
        if best_sitemap and scrape_result:
            if best_sitemap[1] >= scrape_score:
                app_logger.info(f"✅ Best match from sitemap (score={best_sitemap[1]}): "
                               f"{best_sitemap[0]['title'][:60]} {search_context}")
                return [best_sitemap[0]]
            else:
                app_logger.info(f"✅ Best match from scrape index (score={scrape_score}): "
                               f"{scrape_result['title'][:60]} {search_context}")
                return [scrape_result]
        elif best_sitemap:
            app_logger.info(f"✅ Sitemap direct match (score={best_sitemap[1]}): "
                           f"{best_sitemap[0]['title'][:60]} {search_context}")
            return [best_sitemap[0]]
        elif scrape_result:
            app_logger.info(f"✅ Scrape index ACCEPT (score={scrape_score}): "
                           f"{scrape_result['title'][:60]} {search_context}")
            return [scrape_result]

        app_logger.info(f"   No match from sitemap or scrape index, falling back to live search "
                       f"(tried {min(20, len(series_urls))} sitemap candidates) {search_context}")
        # Fall through to live search (Step 2)

    criteria_check = ScrapeSearchCriteria(series_norm=series_name, issue_num=str(issue_num))
    hit_count = len(search_scrape_index(criteria_check, limit=1))
    if hit_count > 0:
        app_logger.info(f"   Scrape index had {hit_count} candidates but no ACCEPT "
                       f"— falling through to live search {search_context}")
    else:
        base_name = series_name
        for prefix in ["Amazing ", "Incredible ", "Super ", "The "]:
            if base_name.startswith(prefix):
                base_name = base_name[len(prefix):].strip()
                break
        if base_name != series_name:
            app_logger.info(f"   No scrape index hits for canonical '{series_name}', "
                           f"trying base name '{base_name}' {search_context}")
            result, score = try_scrape_index(
                base_name, issue_num, issue_year, series_volume, series_year, search_variants,
                canonical_name=series_name,
                series_aliases=series_aliases, collected_series=collected_series,
                fallbacks=held_fallbacks, publisher_name=publisher_name,
            )
            if result:
                app_logger.info(f"✅ Scrape index ACCEPT via base name (score={score}): "
                               f"{result['title'][:60]} {search_context}")
                return [result]
            app_logger.info(f"   No scrape index hits for base name either "
                           f"— falling through to live search {search_context}")
        else:
            app_logger.info(f"   No scrape index hits for '{series_name}' "
                           f"— falling through to live search {search_context}")

    # ── STEP 2: Build search queries ───────────────────────────────────────────
    def _queries_for(name):
        """Build the ordered set of live-search queries for a given series name."""
        q = []
        if series_year:
            q.append(" ".join([name, str(series_year), issue_num]))
        if series_volume and series_year:
            q.append(" ".join([name, "vol.", str(series_volume), str(series_year), issue_num]))
            q.append(" ".join([name, "vol", str(series_volume), str(series_year), issue_num]))
            q.append(" ".join([name, "volume", str(series_volume), str(series_year), issue_num]))
        if series_volume and not series_year:
            q.append(" ".join([name, "vol.", str(series_volume), issue_num]))
            q.append(" ".join([name, "vol", str(series_volume), issue_num]))
            q.append(" ".join([name, "volume", str(series_volume), issue_num]))
        if issue_year and issue_year != series_year:
            q.append(" ".join([name, str(issue_year), issue_num]))
        if series_volume:
            q.append(" ".join([name, "vol.", str(series_volume), issue_num]))
        q.append(" ".join([name, issue_num]))  # bare query always last
        return q

    # Search under the canonical name plus any configured aliases (e.g. "2000AD"
    # for "2000 AD"), so alias-named posts are found in the live search too.
    queries_to_try = []
    for name in [series_name, *series_aliases]:
        for q in _queries_for(name):
            if q not in queries_to_try:
                queries_to_try.append(q)
    if series_aliases:
        app_logger.info(f"   Including {len(series_aliases)} search alias(es) "
                       f"for '{series_name}': {', '.join(series_aliases)} {search_context}")

    # Execute all queries CONCURRENTLY (3 workers)
    all_results = []
    results_lock = threading.Lock()
    search_semaphore = threading.Semaphore(3)
    # [queries sent, queries not completed, any of them rate limited]
    outcome = {"total": 0, "failed": 0, "rate_limited": False}

    def _note_outcome(query_results):
        with results_lock:
            outcome["total"] += 1
            if getattr(query_results, "failed", False):
                outcome["failed"] += 1
                if getattr(query_results, "rate_limited", False):
                    outcome["rate_limited"] = True

    def _run_query(query):
        with search_semaphore:
            app_logger.info(f"🔍 Searching GetComics: {query} {search_context}")
            query_results = search_getcomics(query, max_pages=1)
            _note_outcome(query_results)
            if query_results:
                with results_lock:
                    seen_links = {r["link"] for r in all_results}
                    for r in query_results:
                        if r["link"] not in seen_links:
                            all_results.append(r)
                app_logger.info(f"   Found {len(query_results)} results")

    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = [executor.submit(_run_query, q) for q in queries_to_try]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                pass

    results = list(all_results)  # snapshot under lock

    # Variant searches — also concurrent with main searches
    if search_variants:
        variant_futures = []
        def _run_variant(query):
            with search_semaphore:
                variant_query_parts = query.split()
                variant_query_parts[-1:-1] = search_variants
                variant_query = " ".join(variant_query_parts)
                app_logger.info(f"🔍 Variant search: {variant_query}")
                variant_results = search_getcomics(variant_query, max_pages=1)
                _note_outcome(variant_results)
                if variant_results:
                    with results_lock:
                        seen_links = {r["link"] for r in results}
                        for r in variant_results:
                            if r["link"] not in seen_links:
                                results.append(r)

        with ThreadPoolExecutor(max_workers=3) as executor:
            variant_futures = [executor.submit(_run_variant, q) for q in queries_to_try]
            for future in as_completed(variant_futures):
                try:
                    future.result()
                except Exception:
                    pass

        app_logger.info(f"✅ Total: {len(results)} unique results after variant searches")

    # ── STEP 3: Background index — fire-and-forget daemon thread ───────────────
    # Index results in background so future searches hit the scrape index immediately.
    # This runs asynchronously while the caller processes results.
    if results:
        live_urls = [r.get("link") or r.get("url") for r in results if r.get("link") or r.get("url")]

        def _background_index():
            try:
                if live_urls:
                    index_live_results(live_urls, series_norm=series_name, rate_limit=0.5)
            except Exception as e:
                app_logger.debug(f"Background index of live results failed: {e}")

        index_thread = threading.Thread(target=_background_index, daemon=True)
        index_thread.start()

    # Added after the background index: these pages are indexed already.
    # Not when a query failed (e.g. a 429 stand-down): the search that could
    # have found the single issue did not run, so the issue is left as a
    # failed search to be tried again rather than settled with a pack (#914).
    if not outcome["failed"]:
        seen = {r.get("link") for r in results}
        for result, _score in held_fallbacks:
            link = result["link"]
            if link in seen:
                continue
            # With packs off a held pack could only be skipped, and it can
            # outrank a live split post that has the issue as its own part. A
            # bare index row would cost a post fetch just to find that out.
            if not include_unresolved_packs:
                if not (result.get("links") or result.get("parts")):
                    continue
                parts = select_parts_for_issue(
                    get_result_parts(result), issue_num, series_name)
                if all(is_pack_download(part, "range fallback") for part in parts):
                    continue
            results.append(result)
            seen.add(link)

    answer = SearchResults(results)
    answer.total_queries = outcome["total"]
    answer.failed_queries = outcome["failed"]
    answer.failed = outcome["failed"] > 0
    answer.rate_limited = outcome["rate_limited"]
    if answer.failed:
        # Per issue, so DEBUG; the sweep records the outcome and the cooldown
        # is announced once at WARNING.
        app_logger.debug(f"   {search_failure_detail(answer)} {search_context}")
    return answer
