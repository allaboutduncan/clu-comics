import os
import re
import logging
from core import filename_parse, match_guards, series_names
from core.app_logging import app_logger


# Matches any year token variant ({volume_year}/{cover_year}/{issue_year}/
# {store_year}) and the legacy {year}.
_YEAR_TOKEN = r"\{(?:volume|cover|issue|store)?_?year\}"


def strip_year_token(pattern):
    """Remove every year token (and its surrounding ()/[] and spaces) from a
    rename pattern, producing a pattern suitable for year-agnostic matching.

    The year of a file can differ between metadata sources (or be absent), so
    wanted-issue matching deliberately ignores it. Handles all year variants,
    not just the legacy {volume_year}.
    """
    if not pattern:
        return pattern
    # " ({cover_year})" / " [{volume_year}]" -> ""
    pattern = re.sub(r"\s*[\(\[]\s*" + _YEAR_TOKEN + r"\s*[\)\]]", "", pattern)
    # remaining bare " {...year}" -> ""
    pattern = re.sub(r"\s*" + _YEAR_TOKEN, "", pattern)
    return pattern.strip()


_TITLE_TOKEN = r"\{issue_title\}"


def strip_title_token(pattern):
    """Remove the {issue_title} token (and its surrounding separators/brackets)
    from a rename pattern for title-agnostic matching.

    A file's title can differ between sources or be absent (the renamer drops the
    " - " separator for untitled issues), so wanted-issue matching must not
    require it.
    """
    if not pattern:
        return pattern
    # " ({issue_title})" / " [{issue_title}]" -> ""
    pattern = re.sub(r"\s*[\(\[]\s*" + _TITLE_TOKEN + r"\s*[\)\]]", "", pattern)
    # " - {issue_title}" / " : {issue_title}" / bare " {issue_title}" -> ""
    pattern = re.sub(r"\s*[-:_]*\s*" + _TITLE_TOKEN, "", pattern)
    return pattern.strip()


# Matches both month token variants: {issue_month_m} (2-digit) / {issue_month_M} (name).
_MONTH_TOKEN = r"\{issue_month_[mM]\}"


def strip_month_token(pattern):
    """Remove month tokens ({issue_month_m}/{issue_month_M}) for month-agnostic
    matching. Mirrors strip_year_token.

    A file's month can differ between sources or be absent (downloads are often
    named with only a year, e.g. "Black Cat - 012 (2026).cbz"), so wanted-issue
    matching must not require it.
    """
    if not pattern:
        return pattern
    # " ({issue_month_M})" / " [{issue_month_m}]" -> ""
    pattern = re.sub(r"\s*[\(\[]\s*" + _MONTH_TOKEN + r"\s*[\)\]]", "", pattern)
    # bare " {month}" with an optional leading -/:/, separator -> ""
    pattern = re.sub(r"\s*[-:,]?\s*" + _MONTH_TOKEN, "", pattern)
    return pattern.strip()


def strip_empty_groups(pattern):
    """Drop ()/[] groups left holding only separators after token removal.

    Stripping year/month/title tokens from a *shared* parenthetical (e.g.
    "({issue_month_M}, {issue_year})") leaves punctuation debris like "(, )" or
    "( )" that would otherwise compile into a literal, unmatchable requirement.
    A group still containing a real {token} is preserved (the char class
    excludes "{").
    """
    if not pattern:
        return pattern
    pattern = re.sub(r"\s*[\(\[][^{}()\[\]]*[\)\]]", "", pattern)
    return pattern.strip()


def build_series_match_names(series_name, aliases):
    """Ordered, de-duplicated list of names to match a series against.

    The primary ``series_name`` comes first, followed by any GetComics search
    aliases that are case-insensitively distinct from it and each other. This
    lets a wanted series match files stored under an alternative name (e.g.
    series "Thor" with alias "Mortal Thor" matching ``Mortal Thor 011.cbz``).

    Args:
        series_name: The primary series name (matched first).
        aliases: A comma-separated string or an iterable of alias names.

    Returns:
        List of names, ``series_name`` first, with empty/duplicate entries removed.
    """
    if isinstance(aliases, str):
        alias_list = aliases.split(",")
    else:
        alias_list = aliases or []

    names = [series_name]
    seen = {series_name.lower()}
    for alias in alias_list:
        alias = str(alias).strip()
        if alias and alias.lower() not in seen:
            names.append(alias)
            seen.add(alias.lower())
    return names


def get_series_name_from_files(mapped_path, db_series_name):
    """
    Extract actual series name used in existing files.
    Falls back to database series name if no files exist.

    This helps match files when the database has "The Ultimates" but
    files are named "Ultimates 001.cbz".
    """
    if not mapped_path or not os.path.exists(mapped_path):
        app_logger.debug(
            f"get_series_name_from_files: path doesn't exist: {mapped_path}"
        )
        return db_series_name

    comic_extensions = (".cbz", ".cbr", ".zip", ".rar")
    try:
        files = [
            f for f in os.listdir(mapped_path) if f.lower().endswith(comic_extensions)
        ]
    except Exception:
        return db_series_name

    if not files:
        app_logger.debug(
            f"get_series_name_from_files: no files in {mapped_path}, using DB name: {db_series_name}"
        )
        return db_series_name

    # Try to extract series name from first file
    # Pattern: "Series Name 001 (2024).cbz" -> "Series Name"
    first_file = files[0]
    # Remove extension
    name = os.path.splitext(first_file)[0]
    # Remove all parenthetical and bracketed groups: "(2024)", "(digital)",
    # "[July 2026]". Brackets matter as much as parentheses: a rename pattern of
    # "{series_name} #{issue_number} [{issue_month_M} {issue_year}]" left the
    # "[...]" at the end, so the end-anchored issue strip below never fired and
    # the WHOLE filename ("Sicko #01 [July 2026]") became the series name --
    # baked into the match regex as a literal, so no download was ever filed.
    #
    # When the text before the FIRST group ends in an issue number, that group
    # is the anchor and everything after it is an issue title, so cut there:
    # "Batman 497 (1993) - Knightfall, Part 11" is "Batman 497", not
    # "Batman 497 - Knightfall, Part" (#790). Cutting at the first number
    # followed by a dash instead would shorten "Spider-Man 2099 - Dark Genesis
    # 001" to "Spider-Man", and a too-short name claims more files.
    prefix, has_group = filename_parse.prefix_before_first_group(name)
    if has_group and filename_parse.ends_with_issue_number(prefix):
        name = prefix
    else:
        name = re.sub(r"\s*\([^)]*\)", "", name)
        name = re.sub(r"\s*\[[^\]]*\]", "", name)
    # An explicit "#NNN" marks the issue number wherever it sits; anything after
    # it (an issue title, "- Title") is not part of the series name.
    name = re.sub(r"\s*#-?\d.*$", "", name)
    # Remove issue number at end, including "001 of 5" and "#001" forms.
    # Renamed files can use a "NNN of M" count (see cbz_ops/rename.py); without
    # the "of M" branch only " M" is stripped, leaving "Series 001 of" as the name.
    # A sign glued to the digits ("-001") and a point suffix ("001.5") are part
    # of the number too.
    name = filename_parse.TRAILING_ISSUE.sub("", name)
    # Drop a trailing separator left by a "Series - NNN" naming style, so the
    # derived name is "Black Cat" not "Black Cat -". Guarded below so a name
    # that is *only* separators falls back to the DB name.
    stripped = re.sub(r"[\s\-_:;,]+$", "", name)
    if stripped:
        name = stripped

    if name:
        extracted = name.strip()
        if extracted != db_series_name:
            app_logger.info(
                f"get_series_name_from_files: extracted '{extracted}' from '{first_file}' (DB: '{db_series_name}')"
            )
        return extracted

    return db_series_name


# Which spellings name the same series is decided in core/series_names.py, for
# the filename tier and the ComicInfo tier alike. These are aliases, kept
# because models/cbl.py and the tests import the old names -- never give one a
# body of its own here: two character tables is how the tiers came to disagree
# about a leading "The" (#780).
_APOS_CLASS = series_names.APOS_CLASS
_word_regex = series_names.word_regex


# A leading minus is part of the issue NUMBER, not a sign to be discarded:
# Marvel's 1997 "Flashback" month shipped as issue -1, and Metron/ComicVine
# carry it as "-1" (some rows as "-01"). Two things break when it is ignored:
#   * "-1" and "-01" never compare equal — plain lstrip("0") only eats zeros at
#     the front of the string, and there the front is the sign.
#   * padding is written sign-first ("Amazing Spider-Man -001 (1997).cbz"), so
#     a "0*" + "-1" pattern hunts for zeros in front of the minus and matches
#     nothing, while the pattern for #1 happily claims that same file.
# One definition, in core/filename_parse.py, shared with the provider-side
# issue-number parser so the two agree on what a sign is.
_SIGN_CHARS = filename_parse.SIGN_CHARS
_SIGN_CLASS = filename_parse.SIGN_CLASS


def issue_match_key(value):
    """Canonical form of an issue number for equality comparison.

    Drops leading zeros but keeps a leading sign, normalizing every dash
    variant to ASCII "-": "007" -> "7", "-001" -> "-1", "-01" -> "-1".
    Empty input returns "0", matching the historical ``lstrip('0') or '0'``.

    Not interchangeable with ``core.database.issue_identity_key`` (the
    reading-list matcher's form). Both were called ``normalize_issue_number``
    once; see that function for how they differ.
    """
    text = str(value if value is not None else "").strip()
    sign = ""
    if text and text[0] in _SIGN_CHARS:
        sign = "-"
        text = text[1:].strip()
    return sign + (text.lstrip("0") or "0")


def issue_number_regex(issue_number):
    r"""Regex fragment matching one issue number inside a filename.

    Used by the pattern matcher to decide which files a "-1" issue — and, just
    as importantly, which files a #1 issue — may claim. (The scan's loose
    filename fallback no longer searches for a number: it reads the one the
    file names, through ``fallback_issue_numbers``.)

    Anchors on both sides:
      (?<!\d)    the digit run must start here. Without it the separator in the
                 caller's pattern absorbed " 05" and issue #1 matched
                 "Nightwing 051 (2016).cbz" — every issue 1-40 came back
                 "owned", all pointing at #51's file.
      (?<!\d\.)  not the fractional half of a point issue: #1 must not match
                 the trailing "1" of "001.1".
      (?!\d)     the digit run must end here ("1" is not "10").
      (?!\.\d)   not the whole half of a point issue: #1 must not claim
                 "001.5.cbz". A bare "(?!\.)" would wrongly reject
                 "Nightwing 001.cbz", so only a digit after the dot counts.

    The sign is structural, never guessed from keywords. A minus glued to the
    digits and not hanging off a word is a sign ("Amazing Spider-Man -001"); a
    dash that is part of the previous word ("Batman-001"), followed by a space
    ("Batman - 001") or preceded by a digit ("Batman 001-006") is a separator.
    Issue #1 refuses the first form, issue #-1 requires it.
    """
    clean = issue_match_key(issue_number)
    negative = clean.startswith("-")
    digits = clean[1:] if negative else clean
    body = r"0*" + re.escape(digits) + r"(?!\d)(?!\.\d)"
    if negative:
        return rf"(?<![A-Za-z0-9]){_SIGN_CLASS}{body}"
    # A positive issue has to refuse that same shape, or #1 claims #-1's file.
    unsigned = rf"(?<!^{_SIGN_CLASS})(?<![^A-Za-z0-9]{_SIGN_CLASS})"
    return rf"(?<!\d)(?<!\d\.){unsigned}{body}"


# What may sit between the series name and the issue number when strict_gap is
# on. A spin-off writes its subtitle THERE ("TMNT - Nightwatcher 003"); a real
# issue title comes AFTER the number ("Nightwing 117 - Absolute Power"), so
# banning letters from the gap separates the two without touching the tail.
#
# This is deliberately structural rather than keyword-based: it never asks
# WHICH words appear, so the trap described above _COLLECTED_EDITION_TYPES —
# that "absolute"/"deluxe" are ordinary issue-title words — cannot apply.
#
# The alternatives are mutually exclusive (the final class excludes letters and
# brackets), which keeps a failed lazy match from backtracking exponentially.
#
# Brackets are excluded for a second reason (#859): a bracket may only be
# crossed as a whole balanced group. When the class took a lone "(", the gap
# could run over the file's own number and stop inside a later group, so
# "Series 058 (2010) (1).cbz" (a browser's second-copy suffix) was filed as #1
# and "Batman 012 (2010)" could have been #2010.
_STRICT_GAP = (
    r"(?:"
    r"\([^()]*\)"                                              # (2024) (Digital) (Zone-Empire)
    r"|\[[^\[\]]*\]"                                           # [2016] [c2c]
    # Issue markers, but only when digits follow: this lets "Batman No. 5"
    # through while still rejecting "Batman - No Mans Land 005".
    r"|(?:issues|issue|numbers|number|nos|no|num)\.?(?=[\s._\-]*\d)"
    # A volume marker with its number, consumed whole: "Batman v2 012" is #12.
    r"|(?:volume|vol|v)\.?[\s._\-]*\d+(?!\d)"
    # A volume marker whose number is left to be the issue ("Series v07
    # (2015)", "Series V02 - Title 2026": a collected volume). Refused when
    # another number comes straight after it, because then that one is the
    # issue: "Green Lantern V3 045" used to match #3 as well as #45 (#807). A
    # following year is not such a number ("Series v07 2015").
    r"|(?:volume|vol|v)\.?"
    r"(?=[\s._\-]*\d+(?!\d)(?![\s._\-#]*(?!(?:19|20)\d\d(?!\d))\d))"
    r"|[^A-Za-z()\[\]]"                                        # space, dash, dot, #, digits
    r")*?"
)

# A number that opens a format name is a page count, not the issue (#807):
# "Green Lantern V3 - 80 Page Giant 001" was filed as Green Lantern #80. Every
# other format name starts with a letter and is stopped by the gap above; this
# one starts with digits, so the gap lets it through and the tail after the
# number is a wildcard.
#
# It is a lookahead on the number rather than a keyword on the filename because
# position is the whole question: "Superman 183 - 80 Page Giant (1966)" IS
# Superman #183, and a keyword test would report that owned issue as missing.
# Applied only with strict_gap, so the collection-status matcher is unchanged
# and no cached match has to be purged.
_PAGE_COUNT_AHEAD = (
    r"(?![\s._\-]*page[\s._\-]+"
    r"(?:giant|super[\s._\-]+spectacular|spectacular)(?![A-Za-z]))"
)


# What {volume_number} may be in a filename: "v01", "Vol. 2", "2", or absent.
# Never able to take a volume marker without its number, which is what keeps
# "Green Lantern V3 045" from matching #3 (#807).
_VOLUME_BODY = r"(?:volume|vol\.?|v)?\s*\d+(?!\d)"
_VOLUME_OPTIONAL = rf"(?:\s*{_VOLUME_BODY})?"
_VOLUME_IN_PARENS = rf"(?:\s*\(\s*{_VOLUME_BODY}\s*\))?"


def generate_filename_pattern(custom_pattern, series_name, issue_number, strict_gap=False):
    """
    Convert CUSTOM_RENAME_PATTERN to a precise regex for matching a specific issue.

    Pattern placeholders:
    - {series_name} -> matches the series name (flexible whitespace/case)
    - {issue_number} -> matches the issue number (with optional leading zeros)
    - {volume_year}/{issue_year} (and legacy {year}) -> matches any 4-digit year
    - {issue_month_m} -> matches a 2-digit month
    - {issue_month_M} -> matches a month name
    - {volume_number} -> optionally matches "v01", "Vol. 2" or a bare number
    Any other (unrecognized) {token} is stripped defensively so it never leaks
    into the compiled regex as a literal requirement.

    Args:
        custom_pattern: The rename pattern from config (e.g., "{series_name} {issue_number} ({volume_year})")
        series_name: The series name to match
        issue_number: The issue number to match
        strict_gap: Forbid letters between the series name and the issue number,
            so a spin-off ("TMNT - Nightwatcher 003") cannot satisfy the parent
            series' pattern. Off by default — see ``_STRICT_GAP``.

    Returns:
        Compiled regex pattern or None if pattern is invalid
    """

    if not custom_pattern or not series_name:
        return None

    try:
        # First, escape literal parentheses in the custom pattern BEFORE substituting
        # This handles patterns like "{series_name} {issue_number} ({volume_year})"
        # The ( ) around {volume_year} should become \( \) in the final regex

        # Use placeholders to protect our variable markers
        pattern = custom_pattern
        pattern = pattern.replace('{series_name}', '<<<SERIES>>>')
        pattern = pattern.replace('{issue_number}', '<<<ISSUE>>>')
        # Year variants — all match any 4-digit year
        for tok in ('{volume_year}', '{issue_year}', '{year}'):  # {year} is a legacy fallback
            pattern = pattern.replace(tok, '<<<YEAR>>>')
        # Month variants — numeric (2-digit) and name
        pattern = pattern.replace('{issue_month_m}', '<<<MONTHNUM>>>')
        pattern = pattern.replace('{issue_month_M}', '<<<MONTHNAME>>>')
        pattern = pattern.replace('{volume_number}', '<<<VOLUME>>>')
        pattern = pattern.replace('{issue_title}', '<<<TITLE>>>')

        # Now escape any remaining literal parentheses
        pattern = pattern.replace('(', r'\(').replace(')', r'\)')

        # Mark the literal separator the pattern puts between the series name
        # and the issue number so it can be relaxed into the flexible gap below.
        # Only the run of non-alphanumeric literals is marked, and only when the
        # series comes first, so "{issue_number} - {series_name}" keeps its
        # anchor. Without this, a pattern that separates the two with anything
        # other than a single space -- "{series_name} #{issue_number}" is the
        # common one -- demanded that separator literally, and no file named
        # "Series 001 (2026).cbz" could ever satisfy it. That is not a
        # hypothetical shape: the renamer's own fallback logic emits it whenever
        # the custom pattern can't be filled, so CLU could rename a file into a
        # name its own matcher then refused.
        if 0 <= pattern.find('<<<SERIES>>>') < pattern.find('<<<ISSUE>>>'):
            def _relax_separator(m):
                # The strict gap cannot cross a lone bracket (#859), so a
                # pattern that itself brackets the number, such as
                # "{series_name} ({issue_number})", keeps that bracket as a
                # literal after the gap. What the pattern writes between that
                # bracket and the number ("(#") stays optional.
                bracketed = strict_gap and r'\(' in m.group(1)
                keep = r'\([^A-Za-z0-9()\[\]]*?' if bracketed else ''
                return '<<<GAP>>>' + keep + '<<<ISSUE>>>'

            pattern = re.sub(
                r'([^A-Za-z0-9<>]*)<<<ISSUE>>>', _relax_separator,
                pattern, count=1,
            )

        # The volume token is optional, with its leading space and any literal
        # "V" the pattern writes before it (#861). The renamer fills it with
        # "v01"/"v2" when it knows the volume and with nothing when it does
        # not, and this used to demand a bare number, a form it never writes:
        # every download renamed under such a pattern stayed in TARGET and
        # was fetched again. Substituted here, before the series name goes in,
        # so the "V" lookbehind can only ever see the user's own pattern.
        pattern = re.sub(
            r'\s*\\\(\s*(?:(?<![A-Za-z])[vV])?<<<VOLUME>>>\s*\\\)',
            lambda _m: _VOLUME_IN_PARENS, pattern,
        )
        pattern = re.sub(
            r'\s*(?:(?<![A-Za-z])[vV])?<<<VOLUME>>>',
            lambda _m: _VOLUME_OPTIONAL, pattern,
        )

        # The series name: optional leading "The" in both directions, optional
        # apostrophes and connecting words, and no punctuation a filename
        # cannot be relied on to carry. One table, shared with the ComicInfo
        # tier -- see core/series_names.py.
        series_pattern = series_names.series_name_regex(series_name)

        # Match issue number with optional leading zeros, anchored on both sides
        # so it can never match a fragment of a longer number, and sign-aware so
        # #1 and #-1 keep their own files. See ``issue_number_regex``.
        issue_pattern = issue_number_regex(issue_number)
        if strict_gap:
            issue_pattern += _PAGE_COUNT_AHEAD

        # Now substitute our patterns back in
        pattern = pattern.replace('<<<SERIES>>>', f'(?:{series_pattern})')
        pattern = pattern.replace('<<<ISSUE>>>', f'({issue_pattern})')
        pattern = pattern.replace('<<<YEAR>>>', r'\d{4}')
        pattern = pattern.replace('<<<MONTHNUM>>>', r'\d{2}')
        pattern = pattern.replace('<<<MONTHNAME>>>', r'[A-Za-z]+')
        pattern = pattern.replace('<<<TITLE>>>', r'[^()]*?')

        # Make spaces between components flexible (allow punctuation like trailing periods)
        # This handles cases like "K.O. 003" where there's punctuation before the space.
        # The separator may be empty: with the (?<!\d) guard on the issue pattern
        # above it can no longer swallow leading digits, and ".+?" would otherwise
        # regress "Nightwing001.cbz" (no separator at all) to a non-match.
        gap = _STRICT_GAP if strict_gap else r".*?"
        pattern = pattern.replace('<<<GAP>>>', gap)

        # Defensive: drop any unrecognized {token} (and an empty "()" it may
        # leave behind) so a stray placeholder never becomes a literal regex
        # requirement that no real filename can satisfy. Match only placeholder
        # tokens (names start with a letter/underscore) so we never clobber a
        # regex quantifier like \d{4} or \d{1,4} produced by substitution above.
        _tok = r'\{[A-Za-z_][^}]*\}'
        pattern = re.sub(r'\s*\\\(\s*' + _tok + r'\s*\\\)', '', pattern)  # " ({token})" -> ""
        pattern = re.sub(r'\s*' + _tok, '', pattern)                     # bare " {token}" -> ""

        # Add file extension matching at the end
        pattern += r'.*\.(?:cbz|cbr|zip|rar)$'

        return re.compile(pattern, re.IGNORECASE)

    except Exception as e:
        app_logger.debug(f"Failed to generate filename pattern: {e}")
        return None


# Collected editions: they reprint a run and renumber from 1, so they can never
# stand in for a single issue. Deliberately NOT the wider VARIANT_TYPES list
# used by the GetComics scorer — that one carries adjectives ("absolute",
# "deluxe", "prestige", "gallery") which are common in real issue titles
# ("Nightwing 117 - Absolute Power"), and excluding those files would report
# owned issues as missing and re-download them.
_COLLECTED_EDITION_TYPES = (
    'tpb', 'trade paperback', 'omnibus', 'hardcover', 'one-shot', 'oneshot',
    'giant-size', 'epic collection',
)

# Words in a SERIES name that say its "issues" are collected volumes. Wider
# than the list above on purpose: that one filters files out of a singles
# series, where "masterworks" or "compendium" would be a guess; this one only
# decides how a volume marker in a filename is read (#795).
_COLLECTED_SERIES_WORDS = (
    'tpb', 'trade paperback', 'omnibus', 'hardcover', 'epic collection',
    'masterworks', 'compendium',
)
# The ordinal may be spelled out: Metron names trades "Volume One".
_VOLUME_ISSUE_NAME = re.compile(
    r'^\s*(?:vol(?:ume)?\.?|book)\s*(?:\d+|(?:one|two|three|four|five|six|seven'
    r'|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen'
    r'|seventeen|eighteen|nineteen|twenty)\b)',
    re.IGNORECASE)
# An issue whose whole name is a format: ComicVine names a one-volume trade's
# only issue "TPB", "HC" or "TPB/HC" (#730).
_FORMAT_WORD = r'(?:tpb|tp|hc|sc|gn|ogn|hardcover|softcover|trade paperback|omnibus)'
_FORMAT_ISSUE_NAME = re.compile(
    rf'^\s*{_FORMAT_WORD}(?:\s*[/&,]\s*{_FORMAT_WORD})*\s*$',
    re.IGNORECASE)
# Metron names an issue for its series and number, with the series type's
# format between the series name and the year: "The Power Fantasy TPB (2025)
# #3" (#856). The format must sit directly before the "(year) #n" that ends
# the name; anywhere else it is a word in an issue title. A single issue's
# name there is "The Power Fantasy (2024) #3", with no format.
_SERIES_FORMAT_ISSUE_NAME = re.compile(
    rf'^.*\S\s+{_FORMAT_WORD}\s*\((?:19|20)\d{{2}}\)\s*#\s*\S+\s*$',
    re.IGNORECASE)


# What may follow the wanted series name inside a ComicInfo <Series> value and
# still be the same series: a volume marker or a bracketed year/tag. Same
# structural rule as _STRICT_GAP — anything with letters of its own is a
# subtitle, and a subtitle means a different series.
_BENIGN_SERIES_EXTRA = re.compile(
    r"^(?:"
    r"\([^()]*\)"
    r"|\[[^\[\]]*\]"
    r"|(?:volume|vol|v)\.?(?=[\s._\-]*\d)"
    r"|[^A-Za-z]"
    r")*$",
    re.IGNORECASE,
)


# Series identity is a SYMMETRIC question, and it did not used to be. The
# shorter-name direction was a raw substring test, accepted outright on the
# grounds that "dropped words are how real libraries differ" -- so a file whose
# ComicInfo said <Series>Batman</Series> satisfied a wanted issue of
# "Superman-Batman ''Batman V Superman - Dawn of Justice Day'' Special Edition",
# and 26 filed Batman issues were moved out of their own folder into
# Superman/Batman's. The same hole let "Batman" stand in for "Batman Beyond",
# "Absolute Batman" and "Superman/Batman".
#
# So both directions now earn it the way the longer-name direction always did:
# subtract the shorter name and require what is left to be benign. A dropped
# LEADING article is the only relaxation -- it is the one real libraries
# actually exhibit ("Ultimates" for "The Ultimates"), and unlike a general
# droppable-word set it cannot silently merge two distinct series.
_LEADING_ARTICLE = series_names.LEADING_ARTICLE

# The class both names are flattened with is the one generate_filename_pattern
# uses, because it is literally the same object. It deliberately excludes
# parentheses and brackets: _BENIGN_SERIES_EXTRA reads those to recognize
# "(2025)" and "[Digital]".
_SERIES_SEP_RE = series_names.SERIES_SEP_RE
_norm_series_text = series_names.norm_series_text


def _subtraction_is_benign(longer, shorter):
    """True when removing *shorter* from *longer* leaves only benign material.

    The occurrence has to be a whole word on both sides, and every placement is
    tried: a name can appear more than once and only one of them may leave a
    benign remainder.
    """
    if not shorter:
        return False
    word = re.compile(r"(?<!\w)" + re.escape(shorter) + r"(?!\w)")
    for m in word.finditer(longer):
        leftover = longer[: m.start()] + " " + longer[m.end() :]
        if _BENIGN_SERIES_EXTRA.match(leftover):
            return True
    return False


# Memo for the rule below. It is asked once per (ComicInfo series, wanted name)
# pair inside a tier that runs per wanted issue x per remaining file, so without
# this a large library pays the regex cost millions of times. Pure function of
# its two arguments, and the distinct-pair count is bounded by the number of
# series in the library.
_series_identity_memo = {}


def _comicinfo_series_matches(meta_series, wanted_name):
    """True when a file's ComicInfo <Series> names the series we want.

    The ComicInfo tier is the filename guard's blind spot: it never looks at
    the filename, so the question has to be settled on the names alone.

    Both directions are treated the same way. Whichever name is longer must
    contain the other as a whole word, and what remains after subtracting it
    must be benign -- a volume marker, a bracketed year/tag, or punctuation
    (``_BENIGN_SERIES_EXTRA``). Anything with letters of its own is a subtitle
    or a qualifier, and that means a different series:

        "Batman: White Knight" vs "Batman"        -> subtitle
        "Absolute Batman"      vs "Batman"        -> qualifier in front
        "Batman"               vs "Batman Beyond" -> the same, mirrored
        "Batman"               vs "Superman-Batman ... Special Edition"

    The single exception is a LEADING article, dropped from both names and
    retried, because "Ultimates" really is how a library spells
    "The Ultimates".
    """
    wanted = _norm_series_text(wanted_name)
    meta = _norm_series_text(meta_series)
    if not wanted or not meta:
        return False

    key = (meta, wanted)
    cached = _series_identity_memo.get(key)
    if cached is not None:
        return cached

    result = False
    if meta == wanted:
        result = True
    else:
        for a, b in (
            (meta, wanted),
            (_LEADING_ARTICLE.sub("", meta), _LEADING_ARTICLE.sub("", wanted)),
        ):
            if a == b:
                result = True
                break
            longer, shorter = (a, b) if len(a) >= len(b) else (b, a)
            if _subtraction_is_benign(longer, shorter):
                result = True
                break

    # Bounded by the number of distinct series names on both sides; a runaway
    # would mean something is feeding it generated strings, so cap it rather
    # than grow without limit.
    if len(_series_identity_memo) < 50000:
        _series_identity_memo[key] = result
    return result


def series_names_compatible(candidate_name, wanted_name):
    """Public spelling of ``_comicinfo_series_matches``.

    Named for the general question rather than the ComicInfo tier, because the
    reading-list matcher (``models/cbl.py``) asks exactly the same one of a
    ComicInfo <Series> value and needs the same asymmetric answer.
    """
    return _comicinfo_series_matches(candidate_name, wanted_name)


def _publication_type_keywords():
    """Keywords marking a publication with its own issue numbering.

    PUBLICATION_TYPES (default "annual,quarterly") is user-editable, so a
    library with another recurring special can add it.
    """
    try:
        from models.getcomics import get_publication_types

        pub_types = get_publication_types()
    except Exception:
        pub_types = ['annual', 'quarterly']
    return list(pub_types) + list(_COLLECTED_EDITION_TYPES)


def _normalize_for_keywords(text):
    """Lower-case, punctuation-free, space-padded form for whole-word tests."""
    return " " + series_names.ascii_words(text) + " "


def is_collected_series(series_name, issues):
    """True when the series' "issues" are collected volumes (TPB, Omnibus...).

    No provider series type is stored, so the evidence is the name (a format
    word) or the issue list (at least half the issues are named "Vol. N",
    are named nothing but a format: "TPB", "TPB/HC", or carry the format before
    the year the way Metron names them: "Series TPB (2025) #3").
    Such a series' files are commonly named "Series V02 - Title 2026" or
    "Series v07 (2015)", and the "v07" is the number. On a singles series the
    same marker is the series volume ("Batman v2 012"), which is why this is
    asked of the series and never assumed from the filename.
    """
    haystack = _normalize_for_keywords(series_name)
    for word in _COLLECTED_SERIES_WORDS:
        if _normalize_for_keywords(word) in haystack:
            return True
    names = []
    for issue in issues or []:
        name = getattr(issue, 'name', None)
        if name is None and isinstance(issue, dict):
            name = issue.get('name')
        if isinstance(name, (list, tuple)):
            name = name[0] if name else ''
        names.append(str(name or ''))
    if not names:
        return False
    volumes = sum(1 for name in names
                  if _VOLUME_ISSUE_NAME.match(name) or _FORMAT_ISSUE_NAME.match(name)
                  or _SERIES_FORMAT_ISSUE_NAME.match(name))
    return volumes > 0 and volumes * 2 >= len(names)


def fallback_issue_numbers(filename, series_name, collected=False):
    """The issue number(s) ``filename`` names, for the loose scan tier.

    Returns ``(numbers, is_range)`` with ``numbers`` a set of normalised,
    lower-cased issue numbers. The series name is skipped when the file starts
    with it, so a number inside the name ("Spider-Man 2099", "The New 52",
    "X-23") is never an issue number; a file that does not start with it is
    still read (#792). Whether such a file names another series outright is
    the caller's question (``match_guards.foreign_series_name``, #919).
    """
    stem = os.path.splitext(filename or '')[0]
    start = 0
    if series_name:
        try:
            lead = re.match(
                series_names.series_name_regex(series_name), stem, re.IGNORECASE
            )
        except re.error:
            lead = None
        # The name must end where a word ends: "X" is not the start of "Xena".
        if lead and lead.end() and not stem[lead.end():lead.end() + 1].isalpha():
            start = lead.end()
    tokens, is_range = filename_parse.issue_numbers(
        stem, start=start, prefer_volume=collected
    )
    return {issue_match_key(t).lower() for t in tokens}, is_range


def filename_contradicts_issue(filename, issue_number, series_names_for_file):
    """True when ``filename`` names an issue number and it is not ``issue_number``.

    The filer matches a download to an issue and then hands the file to the
    auto-taggers, which read the number out of the filename again. When the two
    disagree the tagger writes another issue's metadata and renames the file to
    it (#807: a file filed as #80 was tagged and renamed as #1).

    Only positive disagreement counts. A name no parser reads a number from
    returns False, so a file matched through its ComicInfo keeps being tagged.
    The number is accepted if any reading gives it: the taggers' own parser,
    and the scan's reading with and without a volume marker as the number
    ("Series v02 - Title 2026" is volume 2 of a collected series).
    """
    wanted = issue_match_key(issue_number).lower()
    found = set()
    try:
        from models.providers.base import extract_issue_number

        parsed = extract_issue_number(filename or "")
        if parsed:
            found.add(issue_match_key(parsed).lower())
    except Exception as e:
        app_logger.debug(f"Could not read an issue number from '{filename}': {e}")
    for name in series_names_for_file or []:
        for collected in (False, True):
            try:
                numbers, _is_range = fallback_issue_numbers(
                    filename, name, collected=collected
                )
            except Exception:
                continue
            found.update(numbers)
    return bool(found) and wanted not in found


def names_other_publication_type(filename, series_name):
    """True when ``filename`` advertises a publication format the series is not.

    "Nightwing 2022 Annual Annual 001 (2023).cbz" sitting in the Nightwing
    folder was being reported as Nightwing #1, because every matching tier lets
    arbitrary text sit between the series name and the issue number: the
    rename-pattern separator is a wildcard, the ComicInfo tier compares series
    names by substring, and the filename fallback only looks for " 001 ".
    An annual/TPB/omnibus restarts its numbering at 1, so it can never stand in
    for a regular issue of the parent series.

    Only the text before the first "(" is considered, so release tags
    ("(2023) (Digital) (Deluxe-Empire)") can't trip the check, and a series that
    *is* the format ("Nightwing Annual") keeps its own files.
    """
    name_part = os.path.splitext(filename or "")[0].split("(")[0]
    return _names_other_format(name_part, series_name)


def names_other_format_after_year(filename, series_name):
    """True when a format word follows the first group and no number precedes it.

    "Symbiote Spider-Man (2019) Volume 01 TPB.cbz" is another manager's name
    for a trade, and in the five-issue series' folder it was reported as #1
    (#857): ``names_other_publication_type`` stops at the first "(", and the
    scan's last tier reads the spelled-out "Volume 01".

    The first group is the anchor (``core/filename_parse.py``): the issue
    number sits before it and what follows is title text. So the text after
    it is a format label only when no issue number sits on either side of the
    group. "Nightwing 001 (2016) - Annual Checkup" is Nightwing #1 and is not
    flagged, and neither is "Batman (2016) #058 - Annual Checkup", which is
    what a rename pattern with the year first writes: there the number opens
    the text after the group and the word is still title text. Flagging that
    shape reported owned issues as missing on every install using such a
    pattern. Text inside any group is never read, so release tags
    ("(Digital) (TPB-Empire)") cannot trip it.

    The caller must not ask this of a collected series: ComicVine's one-book
    "All-New Doop" trade volume is correctly "All-New Doop (2014) Volume 01
    TPB.cbz". Nor of a series with a single issue, where "Series (1988)
    One-Shot" is that issue.
    """
    stem = os.path.splitext(filename or "")[0]
    prefix, has_group = filename_parse.prefix_before_first_group(stem)
    if not has_group:
        return False
    numbers, _is_range = fallback_issue_numbers(prefix, series_name)
    if numbers:
        return False
    tail = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", stem[len(prefix):])
    if filename_parse.leads_with_issue_number(tail):
        return False
    return _names_other_format(tail, series_name)


def _names_other_format(text, series_name):
    """Whole-word test: ``text`` carries a format keyword the series does not."""
    haystack = _normalize_for_keywords(text)
    series_haystack = _normalize_for_keywords(series_name)
    for keyword in _publication_type_keywords():
        kw = _normalize_for_keywords(keyword)
        if kw == " ":
            continue
        plural = kw[:-1] + "s "  # " annual " -> " annuals "
        in_file = kw in haystack or plural in haystack
        in_series = kw in series_haystack or plural in series_haystack
        if in_file and not in_series:
            return True
    return False


def extract_comicinfo(file_path):
    """
    Extract ComicInfo.xml from a CBZ file.

    Args:
        file_path: Path to the CBZ file

    Returns:
        Dict with series, number, volume, year or None
    """
    import zipfile
    import defusedxml.ElementTree as SafeET

    if not file_path.lower().endswith(('.cbz', '.zip')):
        return None

    try:
        with zipfile.ZipFile(file_path, 'r') as zf:
            from core.comicinfo import find_comicinfo_in_zip
            comicinfo_path = find_comicinfo_in_zip(zf)
            if comicinfo_path:
                with zf.open(comicinfo_path) as ci:
                    tree = SafeET.parse(ci)
                    root = tree.getroot()
                    return {
                        'series': root.findtext('Series', ''),
                        'number': root.findtext('Number', ''),
                        'volume': root.findtext('Volume', ''),
                        'year': root.findtext('Year', '')
                    }
    except Exception:
        pass

    return None


def extract_comicinfo_cached(file_path, cache):
    """Return the ComicInfo dict for ``file_path``, opening the archive at most once.

    ``cache`` is a caller-owned dict mapping path -> parsed dict (``{}`` when the
    file has no readable ComicInfo.xml). Non-CBZ/ZIP paths resolve to ``{}``
    without a disk read. This lets a scan open each archive a single time
    instead of once per wanted issue (the previous O(issues x files) cost).
    """
    cached = cache.get(file_path)
    if cached is not None:
        return cached
    if not file_path.lower().endswith((".cbz", ".zip")):
        cache[file_path] = {}
        return cache[file_path]
    cache[file_path] = extract_comicinfo(file_path) or {}
    return cache[file_path]


TARGET_COMIC_EXTENSIONS = (".cbz", ".cbr", ".zip", ".rar")


def _resolve_mapped_dirs(mapped_dirs):
    """Realpaths of the series folders, loading them if the caller didn't."""
    if mapped_dirs is None:
        try:
            from core.database import get_all_mapped_series

            mapped_dirs = [
                s.get("mapped_path") for s in (get_all_mapped_series() or [])
            ]
        except Exception as e:
            # Fail OPEN on the listing, not on the guard: a database hiccup
            # must not turn every series folder into fair game. The caller's
            # own per-move check (app.process_incoming_wanted_issues) is the
            # backstop, and a restricted walk is unaffected.
            app_logger.error(f"Could not load series folders to protect: {e}")
            return set()

    resolved = set()
    for path in mapped_dirs or []:
        if not path:
            continue
        try:
            resolved.add(os.path.realpath(path))
        except Exception:
            continue
    return resolved


def collect_target_candidates(
    target_folder, mapped_dirs=None, skip_converted_siblings=True
):
    """Comics in TARGET that are plausibly *incoming*, and nothing else.

    Returns ``(files, restricted)`` — ``files`` a list of ``(filename, path)``
    tuples for the matcher, ``restricted`` True when the walk was confined to
    the top level.

    This used to be an inline ``os.walk`` in ``process_incoming_wanted_issues``
    with no exclusions at all, and with ``TARGET`` set to a library root it
    handed the matcher every comic in the library. A file already filed in a
    series folder was therefore offered up as a fresh download, and 26 of them
    were moved into another series' folder. Two exclusions, and both are
    needed:

    * **A directory that is, or is under, a series ``mapped_path`` is pruned.**
      A comic sitting in a series folder has already been filed. Unconditional,
      so it holds for every layout — including a library nested somewhere
      TARGET does not resemble.
    * **When TARGET is inside an enabled library, the walk does not descend.**
      There, every subdirectory *is* library structure, and a download wrapper
      folder is indistinguishable from a series folder — so guessing wrong
      moves a filed comic. Mapped-path pruning alone is not enough, because it
      only protects series CLU knows about: a library of 500 folders with 30
      mapped leaves 470 exposed.

    The cost of the second rule is real and deliberate: in that layout a
    download that arrives inside its own wrapper folder is not auto-filed, and
    stays visible at the top of TARGET. ``helpers.library.watch_target_verdict``
    is what tells the user so when they save the setting.

    The TARGET root itself is never pruned, even if it happens to be a mapped
    series folder — the caller has named it as the staging area, and silently
    collecting nothing would be worse than the edge case.

    Args:
        target_folder: The folder to scan.
        mapped_dirs: Iterable of series folder paths; loaded from the database
            when None. Injectable for tests, and passed by callers that already
            have the list.
        skip_converted_siblings: Drop a non-CBZ archive whose ``.cbz`` twin sits
            in the same directory. True for the wanted scan (a failed
            conversion deliberately keeps the source, and filing both puts
            ``Batman 001.cbr`` next to ``Batman 001.cbz`` in the library);
            False for the replacement pass, which decides that for itself in
            ``is_acceptable_replacement``.
    """
    from helpers.library import library_root_for

    files = []
    if not target_folder or not os.path.isdir(target_folder):
        return files, False

    try:
        target_real = os.path.realpath(target_folder)
    except Exception:
        target_real = target_folder

    restricted = library_root_for(target_folder) is not None
    protected = _resolve_mapped_dirs(mapped_dirs)
    skipped = 0

    for root, dirs, filenames in os.walk(target_folder):
        if restricted:
            # Top level only. Emptying dirs here rather than breaking keeps the
            # single-pass shape and still yields this level's files.
            dirs[:] = []
        else:
            keep = []
            for d in dirs:
                try:
                    d_real = os.path.realpath(os.path.join(root, d))
                except Exception:
                    keep.append(d)
                    continue
                if d_real in protected or any(
                    d_real.startswith(p + os.sep) for p in protected
                ):
                    skipped += 1
                    continue
                keep.append(d)
            dirs[:] = keep

        try:
            root_real = os.path.realpath(root)
        except Exception:
            root_real = root
        if root_real != target_real and root_real in protected:
            continue

        converted = {
            os.path.splitext(f)[0].lower()
            for f in filenames
            if f.lower().endswith(".cbz")
        } if skip_converted_siblings else set()

        for f in filenames:
            low = f.lower()
            if not low.endswith(TARGET_COMIC_EXTENSIONS):
                continue
            if (
                skip_converted_siblings
                and not low.endswith(".cbz")
                and os.path.splitext(low)[0] in converted
            ):
                app_logger.debug(
                    f"  SKIP: {os.path.join(root, f)} (already converted to .cbz)"
                )
                continue
            files.append((f, os.path.join(root, f)))

    # One line per scan, not per skipped folder -- this runs once per completed
    # download, and a per-item line here is what filled 930 lines of a reported
    # 5,000-line log.
    if skipped:
        app_logger.debug(
            f"Skipped {skipped} series folder(s) under TARGET: already filed"
        )
    return files, restricted


_FILE_YEAR_RE = re.compile(r"[\(\[]((?:19|20)\d{2})[\)\]]")


def _file_year(filename, src, comicinfo_cache):
    """The year a candidate file carries: a bracketed year in its name, else
    ComicInfo ``Year``. None when it has neither (most CBRs, many downloads)."""
    m = _FILE_YEAR_RE.findall(filename or "")
    if m:
        return int(m[-1])
    ci = extract_comicinfo_cached(src, comicinfo_cache)
    year = (ci or {}).get("year") or ""
    return int(year) if re.fullmatch(r"(?:19|20)\d{2}", str(year).strip()) else None


def _year_of(value):
    m = re.match(r"\s*((?:19|20)\d{2})", str(value or ""))
    return int(m.group(1)) if m else None


def wanted_year_fit(file_year, issue):
    """``(rank, distance)`` of a file for a wanted issue, or ``(None, None)``.

    The year is a filter on positive evidence plus a tie-breaker -- never a
    requirement. A filename's year can legitimately differ from the series'
    (re-releases, #549), so only a year outside the series' own run rules it
    out: before ``volume_year`` (one year of slack) or after ``year_end``.
    Within the run, a year near the issue's own date ranks higher.
    ``rank`` is 1 when the year fits a known run, else 0.
    """
    volume_year = _year_of(issue.get("volume_year"))
    year_end = _year_of(issue.get("year_end"))
    issue_year = _year_of(issue.get("store_date")) or _year_of(issue.get("cover_date"))
    if not file_year:
        # No file year: prefer the series that has a dated, released issue.
        return 0, (0 if issue_year else 1)
    if volume_year and file_year < volume_year - 1:
        return None, None
    if year_end and file_year > year_end + 1:
        return None, None
    rank = 1 if (volume_year or year_end) else 0
    return rank, (abs(file_year - issue_year) if issue_year else 99)


def _announce_cover_only(filename, src, reason):
    """WARNING the first time a file is held back, DEBUG after that.

    The file stays where it is and is matched again on every pass while the
    issue stays wanted, and a pass runs per completed download.
    """
    from core import app_state

    try:
        st = os.stat(src)
        fingerprint = ("cover-only", st.st_mtime, st.st_size)
    except OSError:
        fingerprint = ("cover-only",)
    message = f"Not filing {filename}: {reason}, so it is not the issue"
    if app_state.first_filing_refusal(src, fingerprint):
        app_logger.warning(f"{message}. Left in place: {src}")
    else:
        app_logger.debug(message)


def match_wanted_issues_to_files(wanted, files, match_pattern, alias_lookup=None):
    """Match wanted issues against a pool of files without touching the filesystem.

    Replaces the old ``for each wanted issue: for each file`` scan (which
    rebuilt the folder-derived series name, reloaded aliases, recompiled the
    regex, and re-opened every archive on every iteration). Here all per-file
    work (ComicInfo.xml) happens at most once, and all per-series work
    (folder-derived name, aliases, compiled regexes) is memoized, so the cost
    drops to roughly O(issues + files) archive/directory reads.

    Matching semantics are identical to the previous inline loop: a filename
    regex built from ``match_pattern`` (year/month/title already stripped by the
    caller), with a ComicInfo.xml fallback that compares the normalized issue
    number plus a loose series-name substring. Each file is matched to at most
    one wanted issue, wanted issues are considered in order, and for each the
    first matching remaining file wins.

    Args:
        wanted: Iterable of dicts with ``series_name``, ``number``, ``mapped_path``
            (and any extra keys the caller needs, e.g. ``series_id``).
        files: Iterable of ``(filename, full_path)`` tuples.
        match_pattern: Rename pattern with year/month/title tokens removed.
        alias_lookup: Callable ``name -> comma-separated aliases``; defaults to
            ``models.getcomics.get_series_aliases``. Injectable for tests.

    Returns:
        List of dicts ``{"issue", "series_name", "filename", "src"}`` — one per
        matched file, in the order matches were found.
    """
    if alias_lookup is None:
        from models.getcomics import get_series_aliases
        alias_lookup = get_series_aliases

    debug = app_logger.isEnabledFor(logging.DEBUG)

    # Per-series memoization (many wanted issues share one folder / name).
    series_name_cache = {}   # mapped_path -> folder-derived series name
    alias_cache = {}         # db_series_name -> [alias, ...]
    match_names_cache = {}   # (mapped_path, db_series_name) -> [name, ...]
    regex_cache = {}         # (name, issue_number) -> compiled regex or None
    # Per-file ComicInfo memo (archive opened at most once).
    comicinfo_cache = {}
    # (filename, series) -> "this file is an annual/TPB/... of another
    # publication", memoized so the whole-word scan stays O(files + issues).
    variant_skip_cache = {}

    remaining = list(files)  # (filename, src) tuples
    matches = []
    candidates = []  # (-rank, dist, issue_idx, file_order, issue, filename, src)
    series_names_by_idx = {}

    for issue_idx, issue in enumerate(wanted):
        db_series_name = issue["series_name"]
        issue_number = issue["number"]
        mapped_path = issue["mapped_path"]

        # Folder-derived name — once per folder, not once per issue.
        if mapped_path not in series_name_cache:
            series_name_cache[mapped_path] = get_series_name_from_files(
                mapped_path, db_series_name
            )
        actual_series_name = series_name_cache[mapped_path]
        series_names_by_idx[issue_idx] = actual_series_name

        # Aliases — once per DB series name.
        if db_series_name not in alias_cache:
            try:
                raw_aliases = alias_lookup(db_series_name) or ""
            except Exception as e:
                app_logger.debug(f"Failed to load aliases for '{db_series_name}': {e}")
                raw_aliases = ""
            alias_cache[db_series_name] = [
                a.strip() for a in raw_aliases.split(",") if a.strip()
            ]

        mn_key = (mapped_path, db_series_name)
        if mn_key not in match_names_cache:
            # The DB name rides along after the folder-derived one. The
            # derivation reads one arbitrary file, and when it misreads it
            # (an unfamiliar naming style, one odd comic in the folder) the
            # derived name matches nothing -- which silently stopped every
            # download for the series from being filed. The DB name is what an
            # empty folder already matches on, so it adds no new risk.
            match_names_cache[mn_key] = build_series_match_names(
                actual_series_name, [db_series_name] + alias_cache[db_series_name]
            )
        match_names = match_names_cache[mn_key]

        # Compiled regexes — cached per (name, issue) so a repeated series/issue
        # (e.g. via aliases) doesn't recompile.
        regexes = []
        for name in match_names:
            rk = (name, str(issue_number))
            if rk not in regex_cache:
                # strict_gap: this matcher feeds shutil.move + a rename, so a
                # spin-off claiming the parent's issue is destructive. The
                # collection-status matcher deliberately stays loose.
                regex_cache[rk] = generate_filename_pattern(
                    match_pattern, name, issue_number, strict_gap=True
                )
            r = regex_cache[rk]
            if r:
                regexes.append(r)
        if not regexes:
            app_logger.debug(
                f"Failed to generate pattern for: {actual_series_name} #{issue_number}"
            )
            continue

        if debug:
            app_logger.debug(f"Checking: '{actual_series_name}' #{issue_number}")

        check_num = issue_match_key(issue_number)
        for file_order, (filename, src) in enumerate(remaining):
            # A downloaded annual/TPB would otherwise satisfy issue #1 and get
            # moved into (and renamed inside) the series folder — the same
            # publication-type confusion the series page hit, but destructive.
            skip_key = (filename, mn_key)
            if skip_key not in variant_skip_cache:
                variant_skip_cache[skip_key] = bool(match_names) and all(
                    names_other_publication_type(filename, n) for n in match_names
                )
            if variant_skip_cache[skip_key]:
                continue

            match_result = any(r.match(filename) for r in regexes)

            # Fallback: ComicInfo.xml (archive opened at most once per file).
            if not match_result:
                ci = extract_comicinfo_cached(src, comicinfo_cache)
                if ci and ci.get("number"):
                    meta_num = issue_match_key(ci["number"])
                    if meta_num == check_num:
                        meta_series = (ci.get("series") or "").lower()
                        if meta_series and any(
                            _comicinfo_series_matches(meta_series, n)
                            for n in match_names
                        ):
                            match_result = True
                        elif debug:
                            # The number agreed and only the series identity
                            # refused. A silent drop here is invisible in a
                            # debug bundle, and this tier is now the strict
                            # one -- see _comicinfo_series_matches.
                            app_logger.debug(
                                f"  ComicInfo #{meta_num} matches but series "
                                f"identity refused: '{meta_series}' vs "
                                f"{match_names}"
                            )

            if debug:
                app_logger.debug(
                    f"  Testing '{filename}' -> {'MATCH' if match_result else 'no match'}"
                )
            if not match_result:
                continue

            # Two mapped series can share a name ("Vampirella" 1969 / 2019), so
            # the first one in the list used to claim every download. The
            # year only ever decides *between* candidates or rules one out on
            # positive evidence; a yearless file behaves as before.
            file_year = _file_year(filename, src, comicinfo_cache)
            rank, dist = wanted_year_fit(file_year, issue)
            if rank is None:
                app_logger.debug(
                    f"  '{filename}' ({file_year}) is outside the "
                    f"{issue.get('volume_year')}-{issue.get('year_end')} run of "
                    f"'{db_series_name}'; not a candidate for #{issue_number}"
                )
                continue
            candidates.append((-rank, dist, issue_idx, file_order, issue, filename, src))

    # Assign best-first. With no year information every candidate ties on
    # (rank, dist), so this reduces to the old order: wanted issues in turn,
    # each taking its first matching file.
    candidates.sort(key=lambda c: c[:4])
    from helpers.archive_content import cover_only_reason

    used_files = set()
    used_issues = set()
    cover_only = set()  # (filename, src) refused in this pass
    claims = {}  # (filename, src) -> distinct series that matched it
    for c in candidates:
        claims.setdefault((c[5], c[6]), set()).add(c[4].get("series_id"))
    for _r, _d, issue_idx, _o, issue, filename, src in candidates:
        if issue_idx in used_issues or (filename, src) in used_files:
            continue
        # A cover pack named like the issue (#794). Asked here, at the claim,
        # for two reasons: it is one archive listing per file that is about to
        # be filed rather than one per candidate, and a refusal leaves the
        # issue open for the next candidate -- the real comic sitting beside
        # the pack. The file stays unused too, and is refused again for any
        # other issue it matched.
        if (filename, src) in cover_only:
            continue
        reason = cover_only_reason(src, filename)
        if reason:
            cover_only.add((filename, src))
            _announce_cover_only(filename, src, reason)
            continue
        used_issues.add(issue_idx)
        used_files.add((filename, src))
        if len(claims[(filename, src)]) > 1:
            app_logger.info(
                f"'{filename}' matched {len(claims[(filename, src)])} series; "
                f"filed under '{issue['series_name']}' (id {issue.get('series_id')}) by year"
            )
        matches.append(
            {
                "issue": issue,
                "series_name": series_names_by_idx[issue_idx],
                "filename": filename,
                "src": src,
            }
        )

    return matches


_OF_BEFORE = re.compile(r'\d\s+of\s+$', re.IGNORECASE)


def _comicinfo_names_this_series(ci, series_name):
    """The scan's loose ComicInfo series test: no <Series>, or one name inside
    the other. Deliberately a substring test; see series-name-matching.md.

    Asked a second time with punctuation flattened: a file tagged "Batman -
    The Dark Knight" is in "Batman: The Dark Knight"'s folder, and the raw
    test refused it, leaving the issue to the filename tier alone.
    """
    meta_series = (ci.get('series') or '').lower()
    wanted_series = (series_name or '').lower()
    if not meta_series or wanted_series in meta_series or meta_series in wanted_series:
        return True
    meta_words = series_names.ascii_words(meta_series)
    wanted_words = series_names.ascii_words(wanted_series)
    if not meta_words or not wanted_words:
        return False
    return wanted_words in meta_words or meta_words in wanted_words


# What the last scan of each series reported, so a re-scan that finds the same
# thing says nothing. A folder with an unmatched file and a missing issue is
# re-scanned on every view (see the cache checks below).
_scan_findings_seen = {}
_MAX_SCAN_FINDINGS_SEEN = 5000
_MAX_FINDINGS_PER_LINE = 10


def scan_findings(wanted, matched, file_metadata, named, foreign, collected=False):
    """Files a scan could not take at their word, as ``(filename, why)`` pairs.

    Three kinds (#919), each a file the collection view would otherwise show
    nothing about:

    - its name gives another series, so the filename tier passed over it;
    - it names an issue another file already holds, so it matched nothing
      (a second copy, or a mis-numbered file whose real issue reads missing);
    - it was matched by its ComicInfo to an issue its filename does not name.
      The tags still win (#792), but one of the two is wrong. Not asked of
      a collected series, where a trade is tagged <Number>1 of its own
      volume whatever volume of the line it is.

    A file that simply matches no issue (a variant, an issue the provider
    does not list) is not a finding.
    """
    holder = {}  # normalised issue number -> file holding it
    conflicts = []
    for idx, (file_path, matched_via) in matched.items():
        number = issue_match_key(wanted[idx][0]).lower()
        holder.setdefault(number, file_path)
        if matched_via != 'comicinfo' or collected:
            continue
        numbers, is_range = named.get(file_path, (set(), False))
        if numbers and not is_range and number not in numbers:
            conflicts.append((
                file_metadata[file_path]['filename'],
                f"tagged #{wanted[idx][0]} but named #{', #'.join(sorted(numbers))}",
            ))

    used = {file_path for file_path, _via in matched.values()}
    findings = []
    for file_path, metadata in file_metadata.items():
        if file_path in used:
            continue
        if file_path in foreign:
            findings.append((
                metadata['filename'],
                f"names another series ('{foreign[file_path]}')",
            ))
            continue
        numbers, _is_range = named.get(file_path, (set(), False))
        taken = sorted(n for n in numbers if n in holder)
        if taken:
            other = file_metadata[holder[taken[0]]]['filename']
            findings.append((
                metadata['filename'],
                f"names #{taken[0]}, which '{other}' already holds",
            ))
    return findings + conflicts


def _report_scan_findings(key, series_name, wanted, matched, file_metadata,
                          named, foreign, collected):
    """One WARNING per series when what ``scan_findings`` reports changes."""
    try:
        findings = scan_findings(
            wanted, matched, file_metadata, named, foreign, collected
        )
    except Exception as e:
        app_logger.debug(f"Could not summarise the scan of '{series_name}': {e}")
        return
    fingerprint = frozenset(findings)
    if _scan_findings_seen.get(key, frozenset()) == fingerprint:
        return
    if len(_scan_findings_seen) >= _MAX_SCAN_FINDINGS_SEEN:
        _scan_findings_seen.clear()
    _scan_findings_seen[key] = fingerprint
    if not findings:
        return
    shown = "; ".join(
        f"'{filename}' {why}" for filename, why in findings[:_MAX_FINDINGS_PER_LINE]
    )
    more = len(findings) - _MAX_FINDINGS_PER_LINE
    if more > 0:
        shown += f"; and {more} more"
    app_logger.warning(
        f"Series '{series_name}': {len(findings)} file(s) need a look: {shown}"
    )


def match_issues_to_collection(mapped_path, issues, series_info, use_cache=True):
    """
    Match Metron issues to local files in the mapped directory with caching.

    Strategy:
    1. Check database cache first (if use_cache=True)
    2. For uncached issues, use CUSTOM_RENAME_PATTERN to generate precise regex
    3. Fall back to ComicInfo.xml matching
    4. Cache results in database

    Args:
        mapped_path: Path to the series directory
        issues: List of issue objects from Metron
        series_info: Series info object
        use_cache: Whether to use cached results (default True)

    Returns:
        Dict mapping issue_number -> {'found': bool, 'file_path': str or None}
    """
    from core.database import (
        get_collection_status_for_series,
        save_collection_status_bulk,
    )

    results = {}
    comic_extensions = ('.cbz', '.cbr', '.zip', '.rar')

    # Get series info
    series_id = getattr(series_info, 'id', None) or (series_info.get('id') if isinstance(series_info, dict) else None)
    series_name = getattr(series_info, 'name', '') or (series_info.get('name', '') if isinstance(series_info, dict) else '')

    # Step 1: Check cache first
    if use_cache and series_id:
        cached = get_collection_status_for_series(series_id)
        if cached:
            # Validate cache by checking file existence and mtime
            valid_cache = True
            for entry in cached:
                if entry['file_path']:
                    if not os.path.exists(entry['file_path']):
                        valid_cache = False
                        app_logger.debug(f"Cache invalid: file no longer exists {entry['file_path']}")
                        break
                    try:
                        current_mtime = os.path.getmtime(entry['file_path'])
                        if entry['file_mtime'] and abs(current_mtime - entry['file_mtime']) > 1:
                            valid_cache = False
                            app_logger.debug(f"Cache invalid: mtime changed for {entry['file_path']}")
                            break
                    except OSError:
                        valid_cache = False
                        break

            # Detect newly-added files that could satisfy a still-missing issue.
            # The existence/mtime loop above only re-validates issues that were
            # cached as *found* (their file_path is set). Issues cached as
            # not-found have file_path=None, so a file added after the last scan
            # would never invalidate the cache — the issue would stay "missing"
            # forever, keep showing on the wanted page, and get re-downloaded
            # every night. If the folder now holds more comic files than the
            # cache matched and something is still missing, force a re-scan.
            if valid_cache and any(not entry['found'] for entry in cached):
                found_paths = {e['file_path'] for e in cached if e['file_path']}
                try:
                    current_comic_count = sum(
                        1 for f in os.listdir(mapped_path)
                        if f.lower().endswith(comic_extensions)
                    )
                    if current_comic_count > len(found_paths):
                        valid_cache = False
                        app_logger.debug(
                            f"Cache invalid for series {series_id}: {current_comic_count} "
                            f"comic file(s) on disk > {len(found_paths)} matched, missing issues present"
                        )
                except OSError:
                    pass

            # Detect an issue the cache has never seen (#797). The cache is
            # written per issue id, and the branch below answers from cached
            # rows only, so an issue a series re-fetch added afterwards is
            # simply absent from the result. Every caller reads "absent" as
            # "missing": the issue went on the wanted list and was downloaded
            # again while its file sat in the folder. The check above cannot
            # catch it either -- with every cached row found, it never runs.
            # Only issues the scan below would cache are compared (number and
            # id both set), or one that can never get a row would force a
            # re-scan on every call.
            if valid_cache:
                cached_ids = {entry['issue_id'] for entry in cached}
                for issue in issues:
                    number = getattr(issue, 'number', '') or (issue.get('number', '') if isinstance(issue, dict) else '')
                    issue_id = getattr(issue, 'id', None) or (issue.get('id') if isinstance(issue, dict) else None)
                    if number and issue_id and issue_id not in cached_ids:
                        valid_cache = False
                        app_logger.debug(
                            f"Cache invalid for series {series_id}: issue #{number} "
                            f"(id {issue_id}) has no cached row"
                        )
                        break

            if valid_cache:
                # Return cached results
                for entry in cached:
                    results[entry['issue_number']] = {
                        'found': bool(entry['found']),
                        'file_path': entry['file_path']
                    }
                app_logger.debug(f"Using cached collection status for series {series_id} ({len(results)} issues)")
                return results
            else:
                app_logger.debug(f"Cache invalid for series {series_id}, re-scanning")

    # Step 2: Scan directory and build file metadata
    local_files = []
    file_metadata = {}
    collected = is_collected_series(series_name, issues)
    # A series with one issue has no "#1 of a miniseries" for a trade to
    # stand in for, and "Series (1988) One-Shot" is that one issue.
    ask_format_after_year = not collected and len(issues or []) > 1

    try:
        # A fixed order, shortest name first. Two files can name one issue
        # ("X 002 (1983).cbz" and "X 002 (1983) (1).cbz") and the first one
        # offered wins; in os.listdir order the winner depended on the
        # filesystem (#919). The shorter name is the one without a copy suffix.
        for filename in sorted(os.listdir(mapped_path), key=lambda f: (len(f), f)):
            if filename.lower().endswith(comic_extensions):
                # An annual/TPB/omnibus in the series folder numbers its own
                # issues from 1, so it must never be offered to any tier below:
                # all three would happily match "... Annual 001 ..." as #1.
                # The format word may also follow the year ("Series (2019)
                # Volume 01 TPB", #857); on a collected series that name is
                # the series' own volume, so it is not asked there.
                if names_other_publication_type(filename, series_name) or (
                    ask_format_after_year
                    and names_other_format_after_year(filename, series_name)
                ):
                    app_logger.debug(
                        f"Skipping '{filename}' for series '{series_name}': "
                        "names a different publication type"
                    )
                    continue
                file_path = os.path.join(mapped_path, filename)
                local_files.append(file_path)
                try:
                    mtime = os.path.getmtime(file_path)
                except OSError:
                    mtime = None
                file_metadata[file_path] = {
                    'filename': filename,
                    'path': file_path,
                    'mtime': mtime,
                }
    except Exception as e:
        app_logger.error(f"Error scanning directory {mapped_path}: {e}")
        return results

    # Step 3: Get custom rename pattern from DB
    from core.database import get_user_preference
    custom_pattern = get_user_preference('custom_rename_pattern', default='') or ''

    # Step 4: Match each issue
    cache_entries = []
    # ComicInfo.xml is read at most once per file across all issues (shared with
    # the scan path via extract_comicinfo_cached).
    comicinfo_cache = {}
    # Files already assigned to an issue by a PRECISE match (4a/4b). Without
    # this one archive could be reported as owned for many issues at once - the
    # series page showed dozens of owned issues whose "view file" all opened the
    # same archive. The loose 4c filename fallback never consumes, and it
    # passes over a claimed file unless that file names a range: a range file
    # ("Nightwing 001-006.cbz") legitimately satisfies several issues, and
    # claiming it would mark the rest missing.
    claimed = set()

    wanted = []
    for issue in issues:
        issue_num = str(getattr(issue, 'number', '') or (issue.get('number', '') if isinstance(issue, dict) else ''))
        issue_id = getattr(issue, 'id', None) or (issue.get('id') if isinstance(issue, dict) else None)
        if issue_num:
            wanted.append((issue_num, issue_id))

    # The tiers run as passes over every issue, not per issue: a precise match
    # anywhere in the list must claim its file before the loose tier looks at
    # it. Per issue, "Alpha Flight 5 (1983)" tagged <Number>6 was handed to #5
    # by the filename before #6 ever asked for it by ComicInfo (#792).
    matched = {}  # index into ``wanted`` -> (file_path, matched_via)

    # The number each file names in the issue position, read once. 4c compares
    # against it, and 4a uses it to refuse a hit its wildcard gap reached past.
    named = {
        file_path: fallback_issue_numbers(metadata['filename'], series_name, collected)
        for file_path, metadata in file_metadata.items()
    }

    # A file whose name gives another series outright ("Amazing Spider-Man
    # Annual 006" in the Spectacular Spider-Man Annual folder) is not this
    # series' #6 on its number alone (#919). Only the filename tier asks:
    # 4a's pattern carries the series name and 4b goes by the file's tags.
    home = match_guards.home_names(
        mapped_path, [series_name],
        [metadata['filename'] for metadata in file_metadata.values()],
    )
    foreign = {}
    for file_path, metadata in file_metadata.items():
        other_series = match_guards.foreign_series_name(metadata['filename'], home)
        if other_series:
            foreign[file_path] = other_series

    # 4a: Try CUSTOM_RENAME_PATTERN matching first (most reliable for user's files)
    if custom_pattern and series_name:
        for idx, (issue_num, _issue_id) in enumerate(wanted):
            pattern_regex = generate_filename_pattern(custom_pattern, series_name, issue_num)
            if not pattern_regex:
                continue
            check_num = issue_match_key(issue_num).lower()
            for file_path, metadata in file_metadata.items():
                if file_path in claimed:
                    continue
                hit = pattern_regex.search(metadata['filename'])
                # The gap between series and number is a wildcard, so with a
                # pattern that puts a title after the number, "X #22 - The
                # Straw Man, Part 4 - The Crooked House (2026)" also fits #4:
                # the gap runs over "#22 - The Straw Man, Part". #4 then
                # claimed the file and #22 read as missing, tags or not. A
                # file that names a different issue in the issue position is
                # that issue. Only positive disagreement counts: a name no
                # number is read from, or a range, is left to the pattern.
                numbers, is_range = named[file_path]
                if hit and numbers and not is_range and check_num not in numbers:
                    continue
                # The gap between series and number is a wildcard here, so
                # "X 012 of 6 (2001)" also fits #6. A number that follows
                # "of" is a count, never the issue.
                if hit and hit.lastindex and _OF_BEFORE.search(
                    metadata['filename'][:hit.start(1)]
                ):
                    continue
                if hit:
                    matched[idx] = (file_path, 'pattern')
                    claimed.add(file_path)
                    break

    # 4b: Fallback to ComicInfo.xml matching
    for idx, (issue_num, _issue_id) in enumerate(wanted):
        if idx in matched:
            continue
        check_num = issue_match_key(issue_num)
        for file_path, metadata in file_metadata.items():
            if file_path in claimed:
                continue
            # Lazy-load ComicInfo.xml only when needed (once per file).
            ci = extract_comicinfo_cached(file_path, comicinfo_cache)
            if ci.get('number') and issue_match_key(ci['number']) == check_num:
                # A <Number> with no <Series> says nothing about which series
                # it counts in. When the filename names a different issue the
                # stray number does not outrank it (#919).
                if not ci.get('series'):
                    numbers, is_range = named[file_path]
                    if numbers and not is_range and check_num.lower() not in numbers:
                        continue
                # Check series name matches (loose match)
                if _comicinfo_names_this_series(ci, series_name):
                    matched[idx] = (file_path, 'comicinfo')
                    claimed.add(file_path)
                    break

    # 4c: Final fallback to the filename alone. Each file is read ONCE for the
    # number it names in the issue position; the wanted number is compared with
    # that, never searched for. Searching found "1" in "Batman 400 - Knightfall
    # Part 1" and "2099" in "Spider-Man 2099 005 (1993)", so issues nobody
    # owned read as owned and were never looked for (#792), while "Series V02 -
    # Title" was never volume 2 and was downloaded again (#795).
    if len(matched) < len(wanted):
        for idx, (issue_num, _issue_id) in enumerate(wanted):
            if idx in matched:
                continue
            check_num = issue_match_key(issue_num).lower()
            for file_path in file_metadata:
                numbers, is_range = named[file_path]
                if check_num not in numbers:
                    continue
                if file_path in foreign:
                    continue
                if not is_range:
                    # A file a precise tier gave to another issue is that
                    # issue. Only a real range file serves several.
                    if file_path in claimed:
                        continue
                    # Its own ComicInfo naming a different issue of this
                    # series outranks the filename. Not asked of a collected
                    # series: a trade is often tagged <Number>1 of its own
                    # volume, whatever volume of the line it is.
                    if not collected:
                        ci = extract_comicinfo_cached(file_path, comicinfo_cache)
                        if (
                            ci.get('number')
                            and issue_match_key(ci['number']).lower() != check_num
                            and ci.get('series')
                            and _comicinfo_names_this_series(ci, series_name)
                        ):
                            continue
                matched[idx] = (file_path, 'filename')
                break

    _report_scan_findings(
        series_id or mapped_path, series_name, wanted, matched, file_metadata,
        named, foreign, collected,
    )

    for idx, (issue_num, issue_id) in enumerate(wanted):
        matched_file, matched_via = matched.get(idx, (None, None))
        match_found = matched_file is not None

        results[issue_num] = {
            'found': match_found,
            'file_path': matched_file
        }

        # Prepare cache entry
        if series_id and issue_id:
            cache_entries.append({
                'series_id': series_id,
                'issue_id': issue_id,
                'issue_number': issue_num,
                'found': 1 if match_found else 0,
                'file_path': matched_file,
                'file_mtime': file_metadata.get(matched_file, {}).get('mtime') if matched_file else None,
                'matched_via': matched_via
            })

    # Step 5: Save to cache
    if cache_entries:
        save_collection_status_bulk(cache_entries)
        app_logger.debug(f"Cached collection status for series {series_id} ({len(cache_entries)} issues)")

    return results


def reconcile_wanted_for_series(series_id):
    """
    Re-check a mapped series against the files on disk and prune any wanted-cache
    rows that are now satisfied.

    This is the single reconciliation path used whenever a file lands in a
    subscribed series folder. It invalidates the collection-status cache by
    series id (robust, unlike path-based invalidation), re-runs the canonical
    matcher, removes the now-found issues from the wanted cache, and — as a side
    effect of the fresh collection-status scan — stops the nightly GetComics
    auto-download from re-downloading issues that already exist.

    Args:
        series_id: Metron series ID

    Returns:
        Number of wanted rows removed.
    """
    from core.database import (
        get_series_by_id,
        get_issues_for_series,
        invalidate_collection_status_for_series,
        remove_wanted_issues,
    )
    from models.issue import IssueObj, SeriesObj

    if not series_id:
        return 0

    try:
        series = get_series_by_id(series_id)
        if not series:
            return 0

        mapped_path = series.get("mapped_path")
        if not mapped_path or not os.path.exists(mapped_path):
            return 0

        issues = get_issues_for_series(series_id)
        if not issues:
            return 0

        # Force a fresh scan of the folder so newly-added files are recognized.
        invalidate_collection_status_for_series(series_id)

        issue_objs = [IssueObj(i) for i in issues]
        series_obj = SeriesObj(series)
        status = match_issues_to_collection(mapped_path, issue_objs, series_obj)

        found_numbers = [num for num, s in status.items() if s.get("found")]
        removed = remove_wanted_issues(series_id, found_numbers)
        if removed:
            app_logger.info(
                f"Reconciled series {series_id}: removed {removed} satisfied wanted issue(s)"
            )
        return removed
    except Exception as e:
        app_logger.error(f"Failed to reconcile wanted for series {series_id}: {e}")
        return 0


def rebuild_wanted_for_series(series_id):
    """
    Recompute the wanted cache for one series from what is actually on disk.

    reconcile_wanted_for_series only *removes* rows that a file now satisfies, so
    it can't put an issue back on the wanted list after its file is deleted. This
    rewrites the series' rows in both directions — the same computation
    ``app.refresh_wanted_cache_background`` performs for every series, scoped to
    one — so a deleted issue is wanted again immediately instead of waiting for
    the next full refresh.

    Args:
        series_id: Metron series ID

    Returns:
        Number of wanted issues cached for the series.
    """
    from core.database import (
        get_series_by_id,
        get_issues_for_series,
        invalidate_collection_status_for_series,
        get_manual_status_for_series,
        save_wanted_issues_for_series,
    )
    from models.issue import IssueObj, SeriesObj

    if not series_id:
        return 0

    try:
        series = get_series_by_id(series_id)
        if not series:
            return 0

        mapped_path = series.get("mapped_path")
        if not mapped_path or not os.path.exists(mapped_path):
            return 0

        issues = get_issues_for_series(series_id)
        if not issues:
            return 0

        # Force a fresh scan so the just-changed folder is re-read.
        invalidate_collection_status_for_series(series_id)

        # Unmonitored series carry no wanted rows — the nightly rebuild clears
        # the cache and then skips them, so mirror that end state here.
        if series.get("monitored") == 0:
            save_wanted_issues_for_series(
                series_id, series.get("name", ""), series.get("volume"), []
            )
            return 0

        issue_objs = [IssueObj(i) for i in issues]
        series_obj = SeriesObj(series)
        status = match_issues_to_collection(mapped_path, issue_objs, series_obj)
        manual_status = get_manual_status_for_series(series_id)

        wanted_list = []
        for issue in issues:
            issue_num = str(issue.get("number", ""))
            if status.get(issue_num, {}).get("found"):
                continue
            if issue_num in manual_status:
                continue
            wanted_list.append(issue)

        save_wanted_issues_for_series(
            series_id, series.get("name", ""), series.get("volume"), wanted_list
        )
        app_logger.info(
            f"Rebuilt wanted cache for series {series_id}: {len(wanted_list)} wanted"
        )
        return len(wanted_list)
    except Exception as e:
        app_logger.error(f"Failed to rebuild wanted for series {series_id}: {e}")
        return 0


def _series_id_for_path(file_path):
    """
    Resolve the mapped series that owns a file (or directory) path.

    Matches by normalized path prefix so subfolders, trailing slashes, and
    case-insensitive filesystems (e.g. /data) all resolve — unlike the exact
    `mapped_path = ?` equality used elsewhere. When a file sits under nested
    mapped folders, the longest (most specific) mapped_path wins.

    Returns:
        The series id, or None if the path is not under any mapped series.
    """
    from core.database import get_all_mapped_series

    try:
        directory = file_path if os.path.isdir(file_path) else os.path.dirname(file_path)
        norm_dir = os.path.normcase(os.path.normpath(directory))

        best_id = None
        best_len = -1
        for series in get_all_mapped_series():
            mapped_path = series.get("mapped_path")
            if not mapped_path:
                continue
            norm_mapped = os.path.normcase(os.path.normpath(mapped_path))
            if norm_dir == norm_mapped or norm_dir.startswith(norm_mapped + os.sep):
                if len(norm_mapped) > best_len:
                    best_len = len(norm_mapped)
                    best_id = series.get("id")
        return best_id
    except Exception as e:
        app_logger.error(f"Failed to resolve series for path {file_path}: {e}")
        return None


def reconcile_wanted_for_path(file_path):
    """
    Resolve the series that owns file_path and reconcile its wanted list.

    Called when a comic file is added, moved, or removed under the collection so
    the wanted cache and collection-status cache stay in sync without waiting for
    a full manual refresh.

    Returns:
        Number of wanted rows removed (0 if the path is not under a mapped series).
    """
    series_id = _series_id_for_path(file_path)
    if not series_id:
        return 0
    return reconcile_wanted_for_series(series_id)
