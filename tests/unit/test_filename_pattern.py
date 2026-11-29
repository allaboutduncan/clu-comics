"""Tests for helpers.collection.generate_filename_pattern.

Regression coverage for the wanted-issue matching bug: custom rename patterns
that use a year token other than the legacy {volume_year} (e.g. {issue_year})
left the literal placeholder in the compiled regex, so no file ever matched.
See helpers/collection.py.
"""
import re
import pytest

from helpers.collection import (
    generate_filename_pattern,
    strip_year_token,
    strip_title_token,
    strip_month_token,
    strip_empty_groups,
    build_series_match_names,
    names_other_format_after_year,
    names_other_publication_type,
    filename_contradicts_issue,
    issue_match_key,
)


# ---- helper -------------------------------------------------------------

def _no_placeholder_leak(regex):
    """The compiled pattern must not contain a literal {token} placeholder.

    Regex quantifiers like \\d{4} or \\d{1,4} are allowed; only alphabetic
    placeholder tokens ({cover_year}, ...) are forbidden.
    """
    stripped = re.sub(r'\{\d', '', regex.pattern)  # drop {4 / {1,4 quantifier starts
    return not re.search(r'\{[A-Za-z_]', stripped)


# ---- year token variants ------------------------------------------------

class TestYearTokenVariants:

    @pytest.mark.parametrize("token", [
        "volume_year", "issue_year", "year",
    ])
    def test_year_token_matches_file_with_year(self, token):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({%s})" % token,
            "Absolute Catwoman", "1",
        )
        assert regex is not None
        assert regex.search("Absolute Catwoman 001 (2025).cbz")
        assert _no_placeholder_leak(regex)

    @pytest.mark.parametrize("token", [
        "volume_year", "issue_year",
    ])
    def test_no_literal_placeholder_in_pattern(self, token):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({%s})" % token,
            "Daredevil", "3",
        )
        assert "{%s}" % token not in regex.pattern
        assert _no_placeholder_leak(regex)

    def test_year_is_four_digits(self):
        # The year placeholder must compile to a real 4-digit matcher, not be
        # collapsed by the unknown-token safety net.
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({issue_year})", "Daredevil", "3",
        )
        assert r"\d{4}" in regex.pattern
        assert not regex.search("Daredevil 003 (12).cbz")  # 2-digit not a year


# ---- month token variants ----------------------------------------------

class TestMonthTokens:

    def test_numeric_month(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} {issue_month_m} ({issue_year})",
            "Sentry", "4",
        )
        assert regex.search("Sentry 004 03 (2024).cbz")
        assert _no_placeholder_leak(regex)

    def test_name_month(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} {issue_month_M} ({issue_year})",
            "Sentry", "4",
        )
        assert regex.search("Sentry 004 March (2024).cbz")
        assert _no_placeholder_leak(regex)


# ---- defensive safety net ----------------------------------------------

class TestUnknownTokenSafetyNet:

    def test_unknown_token_stripped_not_required(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({totally_made_up})", "Sentry", "4",
        )
        assert _no_placeholder_leak(regex)
        # Stripping the unknown ({token}) must not leave a dangling space that
        # blocks a plain filename.
        assert regex.search("Sentry 004.cbz")


# ---- regressions / existing behaviour -----------------------------------

class TestExistingBehaviour:

    def test_volume_year_still_matches(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({volume_year})",
            "Spider-Man 2099", "44",
        )
        assert regex.search("Spider-Man 2099 044 (1992).cbz")

    def test_wrong_issue_number_rejected(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({volume_year})",
            "Spider-Man 2099", "44",
        )
        assert not regex.search("Spider-Man 2099 045 (1992).cbz")

    def test_leading_zeros_flexible(self):
        regex = generate_filename_pattern(
            "{series_name} {issue_number} ({cover_year})", "Black Cat", "11",
        )
        assert regex.search("Black Cat 011 (2024).cbz")

    def test_empty_pattern_returns_none(self):
        assert generate_filename_pattern("", "Foo", "1") is None
        assert generate_filename_pattern("{series_name}", "", "1") is None


# ---- strip_year_token (app.py no-year matching path) --------------------

class TestStripYearToken:

    @pytest.mark.parametrize("token", [
        "volume_year", "cover_year", "issue_year", "store_year", "year",
    ])
    def test_strips_parenthesized_year(self, token):
        out = strip_year_token("{series_name} {issue_number} ({%s})" % token)
        assert out == "{series_name} {issue_number}"

    def test_strips_bracketed_year(self):
        out = strip_year_token("{series_name} [{volume_year}] {issue_number}")
        assert out == "{series_name} {issue_number}"

    def test_strips_bare_year(self):
        out = strip_year_token("{series_name} - {cover_year}")
        assert out == "{series_name} -"

    def test_no_year_token_unchanged(self):
        out = strip_year_token("{series_name} {issue_number}")
        assert out == "{series_name} {issue_number}"

    def test_empty(self):
        assert strip_year_token("") == ""


# ---- strip_title_token (title-agnostic matching path) -------------------

class TestStripTitleToken:

    def test_strips_parenthesized_title(self):
        out = strip_title_token("{series_name} {issue_number} ({issue_title})")
        assert out == "{series_name} {issue_number}"

    def test_strips_bracketed_title(self):
        out = strip_title_token("{series_name} {issue_number} [{issue_title}]")
        assert out == "{series_name} {issue_number}"

    def test_strips_dash_separated_title(self):
        out = strip_title_token("{series_name} {issue_number} - {issue_title}")
        assert out == "{series_name} {issue_number}"

    def test_strips_bare_title(self):
        out = strip_title_token("{series_name} {issue_number} {issue_title}")
        assert out == "{series_name} {issue_number}"

    def test_no_title_token_unchanged(self):
        out = strip_title_token("{series_name} {issue_number}")
        assert out == "{series_name} {issue_number}"

    def test_empty(self):
        assert strip_title_token("") == ""


# ---- strip_month_token (month-agnostic matching path) -------------------

class TestStripMonthToken:

    @pytest.mark.parametrize("token", ["issue_month_m", "issue_month_M"])
    def test_strips_parenthesized_month(self, token):
        out = strip_month_token("{series_name} {issue_number} ({%s})" % token)
        assert out == "{series_name} {issue_number}"

    def test_strips_bracketed_month(self):
        out = strip_month_token("{series_name} [{issue_month_M}] {issue_number}")
        assert out == "{series_name} {issue_number}"

    def test_strips_bare_month(self):
        out = strip_month_token("{series_name} {issue_number} {issue_month_m}")
        assert out == "{series_name} {issue_number}"

    def test_strips_comma_separated_month(self):
        # Month leading a shared date group: only the token is removed here.
        out = strip_month_token("{series_name} ({issue_month_M}, {issue_year})")
        assert out == "{series_name} (, {issue_year})"

    def test_no_month_token_unchanged(self):
        out = strip_month_token("{series_name} {issue_number}")
        assert out == "{series_name} {issue_number}"

    def test_empty(self):
        assert strip_month_token("") == ""


# ---- strip_empty_groups (drop debris left by token removal) -------------

class TestStripEmptyGroups:

    def test_removes_comma_debris(self):
        assert strip_empty_groups("{series_name} {issue_number} (, )") == (
            "{series_name} {issue_number}"
        )

    def test_removes_whitespace_only_group(self):
        assert strip_empty_groups("{series_name} {issue_number} ( )") == (
            "{series_name} {issue_number}"
        )

    def test_removes_bracketed_debris(self):
        assert strip_empty_groups("{series_name} {issue_number} [ - ]") == (
            "{series_name} {issue_number}"
        )

    def test_preserves_group_with_token(self):
        out = strip_empty_groups("{series_name} {issue_number} ({volume_number})")
        assert out == "{series_name} {issue_number} ({volume_number})"

    def test_empty(self):
        assert strip_empty_groups("") == ""


class TestMonthAgnosticMatching:
    """A month in the rename pattern must not be required for matching: a
    year-only download must match a library named "Series - NNN (Month, Year)".
    Regression for 'Black Cat - 012 (2026).cbz' -> no match."""

    def _regex(self):
        match_pattern = strip_empty_groups(
            strip_month_token(
                strip_title_token(
                    strip_year_token(
                        "{series_name} - {issue_number} ({issue_month_M}, {issue_year})"
                    )
                )
            )
        )
        return generate_filename_pattern(match_pattern, "Black Cat", "12")

    def test_year_only_download_matches(self):
        assert self._regex().match("Black Cat - 012 (2026).cbz")

    def test_month_form_still_matches(self):
        assert self._regex().match("Black Cat - 012 (October, 2025).cbz")

    def test_wrong_issue_rejected(self):
        assert not self._regex().match("Black Cat - 013 (2026).cbz")


class TestTitleAgnosticMatching:
    """A title in the rename pattern must not be required for matching: both
    untitled and titled files for the same issue must match, and a wrong issue
    is still rejected. Regression for 'Hidden Springs 001.cbz' -> no match."""

    def _regex(self):
        match_pattern = strip_title_token(
            strip_year_token("{series_name} {issue_number} - {issue_title} ({volume_year})")
        )
        return generate_filename_pattern(match_pattern, "Hidden Springs", "1")

    def test_untitled_file_matches(self):
        assert self._regex().match("Hidden Springs 001.cbz")

    def test_titled_file_matches(self):
        assert self._regex().match("Hidden Springs 001 - The Dawn.cbz")

    def test_wrong_issue_rejected(self):
        assert not self._regex().match("Hidden Springs 002.cbz")


class TestPunctuationInSeriesName:
    """Apostrophes and slashes in a series name must not block matching.

    Regression for "Batman / Superman: World's Finest" #51 never matching
    'Batman-Superman - World's Finest 051 (2026).cbz': the apostrophe was
    deleted from the name ("Worlds") so the file's "World's" could not match,
    and the "/" compiled to a literal that no filename can ever contain.
    """

    def _regex(self, name, number="51"):
        match_pattern = strip_empty_groups(
            strip_month_token(
                strip_title_token(
                    strip_year_token("{series_name} {issue_number} ({volume_year})")
                )
            )
        )
        return generate_filename_pattern(match_pattern, name, number)

    def test_slash_name_matches_dashed_file(self):
        regex = self._regex("Batman / Superman: World's Finest")
        assert regex.match("Batman-Superman - World's Finest 051 (2026).cbz")

    def test_folder_derived_name_matches_apostrophe_file(self):
        regex = self._regex("Batman - Superman - World's Finest")
        assert regex.match("Batman-Superman - World's Finest 051 (2026).cbz")

    def test_apostrophe_in_name_optional_in_file(self):
        regex = self._regex("Batman / Superman: World's Finest")
        assert regex.match("Batman-Superman - Worlds Finest 051 (2026).cbz")

    def test_apostrophe_in_file_optional_in_name(self):
        regex = self._regex("Batman Superman Worlds Finest")
        assert regex.match("Batman-Superman - World's Finest 051 (2026).cbz")

    def test_curly_apostrophe_matches(self):
        regex = self._regex("Batman / Superman: World’s Finest")
        assert regex.match("Batman-Superman - World's Finest 051 (2026).cbz")

    def test_wrong_issue_still_rejected(self):
        regex = self._regex("Batman / Superman: World's Finest")
        assert not regex.match("Batman-Superman - World's Finest 052 (2026).cbz")

    def test_different_series_still_rejected(self):
        regex = self._regex("Batman / Superman: World's Finest")
        assert not regex.match("Superman - World's Finest 051 (2026).cbz")

    def test_slash_series_matches_dash_file(self):
        regex = self._regex("Spider-Man/Deadpool", "7")
        assert regex.match("Spider-Man - Deadpool 007 (2016).cbz")

    def test_optional_apostrophe_does_not_over_match(self):
        # The trailing-"s" allowance must not let a shorter series name match.
        regex = self._regex("Ultimates", "5")
        assert not regex.match("Ultimate 005 (2024).cbz")


# ---- search-alias matching (Thor -> Mortal Thor) ------------------------

class TestBuildSeriesMatchNames:

    def test_primary_name_first(self):
        assert build_series_match_names("Thor", "")[0] == "Thor"

    def test_comma_string_aliases(self):
        names = build_series_match_names("Thor", "mortal thor, ultimate thor")
        assert names == ["Thor", "mortal thor", "ultimate thor"]

    def test_iterable_aliases(self):
        names = build_series_match_names("Thor", ["mortal thor"])
        assert names == ["Thor", "mortal thor"]

    def test_dedups_case_insensitively(self):
        names = build_series_match_names("Thor", "thor, THOR, Mortal Thor")
        assert names == ["Thor", "Mortal Thor"]

    def test_skips_blank_entries(self):
        names = build_series_match_names("Thor", " , mortal thor , ")
        assert names == ["Thor", "mortal thor"]

    def test_no_aliases(self):
        assert build_series_match_names("Thor", "") == ["Thor"]


class TestAliasMatching:
    """An aliased file should match via the alias name, not the series name."""

    def test_alias_matches_aliased_file(self):
        # Aliases are stored normalized (lowercase). Series "Thor" with alias
        # "mortal thor" must match 'Mortal Thor 011.cbz'.
        match_pattern = strip_year_token("{series_name} {issue_number} ({cover_year})")
        names = build_series_match_names("Thor", "mortal thor")
        regexes = [
            generate_filename_pattern(match_pattern, n, "11") for n in names
        ]
        assert any(r.match("Mortal Thor 011.cbz") for r in regexes)

    def test_series_name_alone_does_not_match_aliased_file(self):
        match_pattern = strip_year_token("{series_name} {issue_number} ({cover_year})")
        regex = generate_filename_pattern(match_pattern, "Thor", "11")
        assert not regex.match("Mortal Thor 011.cbz")

    def test_alias_does_not_steal_plain_match(self):
        match_pattern = strip_year_token("{series_name} {issue_number} ({cover_year})")
        names = build_series_match_names("Thor", "mortal thor")
        regexes = [
            generate_filename_pattern(match_pattern, n, "11") for n in names
        ]
        assert any(r.match("Thor 011.cbz") for r in regexes)


# ---- issue-number boundary ----------------------------------------------

class TestIssueNumberBoundary:
    """The issue number must be a whole number, never a fragment of a longer one.

    Regression: the compiled pattern had a trailing (?!\\d) but no leading
    boundary, and the literal space between the series and issue groups became
    ".+?". So issue #1 matched 'Nightwing 051 (2016).cbz' (".+?" ate " 05") and
    the series page showed issues 001-040 as owned, every one of them opening
    #51's file.
    """

    def _regex(self, number, name="Nightwing"):
        return generate_filename_pattern(
            "{series_name} {issue_number} ({volume_year})", name, number
        )

    def test_issue_1_does_not_match_051(self):
        assert not self._regex("1").match("Nightwing 051 (2016).cbz")

    def test_issue_1_does_not_match_101(self):
        assert not self._regex("1").match("Nightwing 101 (2016).cbz")

    def test_issue_10_does_not_match_110(self):
        assert not self._regex("10").match("Nightwing 110 (2016).cbz")

    def test_issue_0_does_not_match_100(self):
        assert not self._regex("0").match("Nightwing 100 (2016).cbz")

    def test_issue_1_still_matches_its_own_file(self):
        assert self._regex("1").match("Nightwing 001 (2016).cbz")
        assert self._regex("1").match("Nightwing 1 (2016).cbz")

    def test_issue_51_still_matches_051(self):
        assert self._regex("51").match("Nightwing 051 (2016).cbz")

    def test_issue_10_still_matches_010(self):
        assert self._regex("10").match("Nightwing 010 (2016).cbz")

    def test_volume_token_in_filename_still_matches(self):
        # The separator must still absorb a "v4" volume token, digits and all.
        assert self._regex("1").match("Nightwing v4 001 (2016).cbz")

    def test_digits_in_series_name_still_match(self):
        assert self._regex("44", "Spider-Man 2099").match(
            "Spider-Man 2099 044 (1992).cbz"
        )
        assert self._regex("1", "Top 10").match("Top 10 001 (1999).cbz")

    def test_series_name_digits_are_not_read_as_the_issue(self):
        assert not self._regex("2099", "Spider-Man 2099").match(
            "Spider-Man 2099 044 (1992).cbz"
        )
        assert not self._regex("1", "Top 10").match("Top 10 010 (1999).cbz")

    def test_whole_issue_does_not_claim_point_issue_file(self):
        assert not self._regex("1").match("Nightwing 001.1 (2016).cbz")

    def test_point_issue_matches_its_own_file(self):
        assert self._regex("1.1").match("Nightwing 001.1 (2016).cbz")

    def test_dot_between_name_and_number_still_matches(self):
        # The leading guard rejects the "1" of "051" without rejecting a dot
        # used as a name/number separator.
        assert self._regex("1").match("Nightwing.001 (2016).cbz")

    def test_no_separator_filename_still_matches(self):
        # Guards the ".+?" -> ".*?" change: the separator may be empty.
        assert self._regex("1").match("Nightwing001 (2016).cbz")


class TestIssueNumberBoundaryWithoutYear:
    """Same boundary rules on the year-stripped (wanted-matching) pattern,
    where the trailing ".*" makes over-matching easier."""

    def _regex(self, number):
        return generate_filename_pattern(
            strip_year_token("{series_name} {issue_number} ({volume_year})"),
            "Nightwing", number,
        )

    def test_issue_1_does_not_match_051(self):
        assert not self._regex("1").match("Nightwing 051.cbz")

    def test_issue_10_does_not_match_110(self):
        assert not self._regex("10").match("Nightwing 110.cbz")

    def test_issue_1_does_not_claim_point_issue_file(self):
        assert not self._regex("1").match("Nightwing 001.5.cbz")

    def test_point_issue_matches_its_own_file(self):
        assert self._regex("1.5").match("Nightwing 001.5.cbz")

    def test_plain_file_still_matches(self):
        assert self._regex("1").match("Nightwing 001.cbz")
        assert self._regex("1").match("Nightwing 001 - The Dawn.cbz")


class TestNegativeIssueNumbers:
    """Marvel's 1997 "Flashback" month shipped as issue -1.

    Regression: the minus was treated as noise, so the compiled pattern looked
    for zeros in front of the sign ("0*-1") and never matched
    "Amazing Spider-Man -001 (1997).cbz" — the issue stayed on the wanted page
    forever — while the pattern for #1 cheerfully claimed that same file.
    """

    def _regex(self, number, name="Amazing Spider-Man", strict_gap=False):
        return generate_filename_pattern(
            "{series_name} {issue_number} ({volume_year})", name, number,
            strict_gap=strict_gap,
        )

    @pytest.mark.parametrize("number", ["-1", "-01", "-001"])
    def test_minus_one_matches_its_padded_file(self, number):
        assert self._regex(number).match("Amazing Spider-Man -001 (1997).cbz")

    def test_minus_one_matches_the_unpadded_file(self):
        assert self._regex("-1").match("Amazing Spider-Man -1 (1997).cbz")

    @pytest.mark.parametrize("strict_gap", [False, True])
    def test_minus_one_matches_under_both_gap_modes(self, strict_gap):
        # The wanted/move matcher runs with strict_gap=True; the sign must
        # survive the letters-banned gap too.
        assert self._regex("-1", strict_gap=strict_gap).match(
            "Amazing Spider-Man -001 (1997).cbz"
        )

    def test_issue_one_does_not_claim_the_minus_one_file(self):
        assert not self._regex("1").match("Amazing Spider-Man -001 (1997).cbz")

    def test_minus_one_does_not_claim_issue_ones_file(self):
        assert not self._regex("-1").match("Amazing Spider-Man 001 (1963).cbz")

    def test_issue_one_keeps_a_dash_separator_file(self):
        # " - 001" is a separator (space after the dash), not a sign.
        assert self._regex("1").match("Amazing Spider-Man - 001 (1963).cbz")

    def test_issue_one_keeps_a_glued_dash_file(self):
        # "Man-001" — the dash belongs to the word before it.
        assert self._regex("1").match("Amazing Spider-Man-001 (1963).cbz")

    def test_minus_one_does_not_read_a_glued_dash_as_its_sign(self):
        assert not self._regex("-1").match("Amazing Spider-Man-001 (1963).cbz")

    def test_minus_one_does_not_match_minus_eleven(self):
        assert not self._regex("-1").match("Amazing Spider-Man -011 (1997).cbz")

    def test_hyphenated_series_name_still_matches(self):
        assert self._regex("1").match("Amazing Spider-Man 001 (1963).cbz")


class TestNormalizeIssueNumber:
    """issue_match_key is the shared equality form (ComicInfo compares)."""

    @pytest.mark.parametrize("value,expected", [
        ("1", "1"),
        ("001", "1"),
        ("007", "7"),
        ("0", "0"),
        ("000", "0"),
        ("", "0"),
        (None, "0"),
        ("1.MU", "1.MU"),
        ("001.1", "1.1"),
        ("-1", "-1"),
        ("-01", "-1"),
        ("-001", "-1"),
        ("−1", "-1"),   # Unicode minus
        ("–1", "-1"),   # en dash
        (" -1 ", "-1"),
    ])
    def test_normalizes(self, value, expected):
        assert issue_match_key(value) == expected

    def test_padded_and_unpadded_negatives_compare_equal(self):
        assert issue_match_key("-01") == issue_match_key("-1")

    def test_negative_never_equals_its_positive(self):
        assert issue_match_key("-1") != issue_match_key("1")


class TestNamesOtherPublicationType:
    """helpers.collection.names_other_publication_type.

    "Nightwing 2022 Annual Annual 001 (2023).cbz" was being matched as
    Nightwing #1: every matching tier tolerates arbitrary text between the
    series name and the issue number, and an annual restarts at 1.
    """

    def test_annual_is_other_publication_for_the_main_series(self):
        assert names_other_publication_type(
            "Nightwing 2022 Annual Annual 001 (2023).cbz", "Nightwing"
        )

    def test_annual_series_keeps_its_own_annual(self):
        assert not names_other_publication_type(
            "Nightwing 2022 Annual Annual 001 (2023).cbz", "Nightwing 2022 Annual"
        )

    def test_plain_issue_is_not_flagged(self):
        assert not names_other_publication_type(
            "Nightwing 001 (2016).cbz", "Nightwing"
        )

    def test_release_tags_do_not_trip_the_check(self):
        # Only the text before the first "(" is considered, so scene tags that
        # happen to carry a format word can't disqualify a real issue file.
        assert not names_other_publication_type(
            "Nightwing 001 (2016) (Digital) (Deluxe-Empire).cbz", "Nightwing"
        )

    def test_tpb_is_other_publication(self):
        assert names_other_publication_type(
            "Nightwing TPB Vol 01 (2017).cbz", "Nightwing"
        )

    def test_epic_collection_is_other_publication(self):
        # #792: "Alpha Flight Epic Collection 003" was Alpha Flight #3.
        assert names_other_publication_type(
            "Alpha Flight Epic Collection 003 (2020).cbz", "Alpha Flight"
        )
        assert not names_other_publication_type(
            "Alpha Flight Epic Collection 003 (2020).cbz", "Alpha Flight Epic Collection"
        )

    def test_plural_form_is_detected(self):
        assert names_other_publication_type(
            "Nightwing Annuals 001 (2023).cbz", "Nightwing"
        )

    def test_issue_title_adjective_is_not_flagged(self):
        # "absolute"/"deluxe"/"prestige" live in the GetComics VARIANT_TYPES
        # list but are ordinary issue-title words ("Absolute Power"). Flagging
        # them would report an owned issue as missing and re-download it.
        assert not names_other_publication_type(
            "Nightwing 117 - Absolute Power (2024).cbz", "Nightwing"
        )

    def test_keyword_inside_a_word_is_not_a_match(self):
        # Whole-word only: "Annualized" must not disqualify the file.
        assert not names_other_publication_type(
            "Nightwing Annualized 001 (2023).cbz", "Nightwing"
        )


class TestFormatAfterYear:
    """helpers.collection.names_other_format_after_year (#857).

    "Series (2019) Volume 01 TPB" is another manager's name for a trade. The
    format word follows the first group, where names_other_publication_type
    does not look. It counts only when no issue number precedes the group:
    after a number, the same text is the issue's title.
    """

    @pytest.mark.parametrize("filename,series", [
        ("Symbiote Spider-Man (2019) Volume 01 TPB.cbz", "Symbiote Spider-Man"),
        ("What If - Age of Ultron (2014) Volume 01 TPB.cbr", "What If? Age of Ultron"),
        ("Venom - First Host (2018) Volume 01 TPB.cbz", "Venom: First Host"),
        ("Batman (2016) Annual 001.cbz", "Batman"),
        # The number in the series name is not an issue number.
        ("Spider-Man 2099 (1992) Volume 01 TPB.cbz", "Spider-Man 2099"),
        ("Symbiote Spider-Man [2019] TPB (Digital).cbz", "Symbiote Spider-Man"),
        # A volume marker or an ordinal opening the tail is not an issue number.
        ("Batman (2016) v2 TPB.cbz", "Batman"),
        ("Batman (2016) 1st Annual.cbz", "Batman"),
    ])
    def test_format_label_after_the_year(self, filename, series):
        assert names_other_format_after_year(filename, series)

    @pytest.mark.parametrize("filename,series", [
        # Title text after the issue number and year.
        ("Nightwing 001 (2016) - Annual Checkup.cbz", "Nightwing"),
        ("Batman 050 (2018) Wedding Annual tie-in.cbz", "Batman"),
        # Release tags live in groups and are never read.
        ("Nightwing 001 (2016) (Digital) (TPB-Empire).cbz", "Nightwing"),
        ("Nightwing (2016) (TPB-Empire).cbz", "Nightwing"),
        # No format word.
        ("Nightwing (2016) Volume 001.cbz", "Nightwing"),
        # No group: names_other_publication_type's ground.
        ("Nightwing TPB Vol 01.cbz", "Nightwing"),
        # The series is the format.
        ("Batman TPB (2019) Volume 01 TPB.cbz", "Batman TPB"),
        ("Batman (2016) Annualized 001.cbz", "Batman"),
        # A rename pattern with the year first: the number opens the text
        # after the group, and what follows it is the issue's title.
        ("Batman (2016) #058 - Annual Checkup.cbz", "Batman"),
        ("Batman (2016) 058 - The Omnibus Job.cbz", "Batman"),
        ("Batman (2016) - 058 - Hardcover Heroes.cbz", "Batman"),
        ("Batman (2016) Issue 058 - Annual Checkup.cbz", "Batman"),
        ("Amazing Spider-Man (1963) #-1 - Giant-Size Flashback.cbz", "Amazing Spider-Man"),
    ])
    def test_not_a_format_label(self, filename, series):
        assert not names_other_format_after_year(filename, series)

    @pytest.mark.parametrize("text,expected", [
        ("#058 - Annual Checkup", True),
        (" 058", True),
        (" - 058 - Title", True),
        (" Issue 12", True),
        (" #-1", True),
        (" 078.BEY", True),
        (" Volume 01 TPB", False),
        (" v2 TPB", False),
        (" 1st Annual", False),
        (" Annual 001", False),
        (" One-Shot", False),
        ("", False),
        (None, False),
    ])
    def test_leads_with_issue_number(self, text, expected):
        from core.filename_parse import leads_with_issue_number

        assert leads_with_issue_number(text) is expected


class TestStrictGap:
    """The spin-off guard is opt-in, so only the move path changes.

    generate_filename_pattern also backs match_issues_to_collection, which only
    paints owned/missing and runs on files the user has already filed. Keeping
    the default loose confines the behaviour change to the one caller that
    moves and renames files.
    """

    PATTERN = "{series_name} {issue_number}"
    SPINOFF = "Teenage Mutant Ninja Turtles - Nightwatcher 003.cbz"
    SERIES = "Teenage Mutant Ninja Turtles"

    def test_default_still_allows_a_subtitle_in_the_gap(self):
        regex = generate_filename_pattern(self.PATTERN, self.SERIES, "3")
        assert regex.match(self.SPINOFF)

    def test_strict_gap_rejects_a_subtitle_in_the_gap(self):
        regex = generate_filename_pattern(
            self.PATTERN, self.SERIES, "3", strict_gap=True
        )
        assert not regex.match(self.SPINOFF)

    def test_strict_gap_keeps_the_issue_as_group_one(self):
        # The gap must not introduce a capture group -- callers read group 1
        # as the issue number.
        regex = generate_filename_pattern(
            self.PATTERN, self.SERIES, "3", strict_gap=True
        )
        assert regex.match("Teenage Mutant Ninja Turtles 003 (2024).cbz").group(1) == "003"

    def test_strict_gap_does_not_blow_up_on_a_long_non_match(self):
        # The alternatives are mutually exclusive, so a failed lazy match
        # cannot backtrack exponentially.
        regex = generate_filename_pattern(
            self.PATTERN, self.SERIES, "3", strict_gap=True
        )
        assert not regex.match(self.SERIES + " " + "- x " * 60 + ".cbz")


class TestPageCountIsNotTheIssue:
    """#807: "Green Lantern V3 - 80 Page Giant 001" was filed as #80.

    A format name that starts with a number gets past the letter-free gap, and
    the tail after the number is a wildcard. The number of a "<n> Page Giant"
    is a page count.
    """

    PATTERN = "{series_name} {issue_number}"
    SERIES = "Green Lantern"

    def _strict(self, series, number):
        return generate_filename_pattern(self.PATTERN, series, number, strict_gap=True)

    @pytest.mark.parametrize("filename", [
        "Green Lantern V3 - 80 Page Giant 001 (1998).cbz",
        "Green Lantern 80-Page Giant 002 (1999).cbz",
        "Green Lantern 80 Page Giant 003.cbz",
        "Green Lantern - 80_Page_Giant 001.cbz",
    ])
    def test_the_page_count_is_not_issue_80(self, filename):
        assert not self._strict(self.SERIES, "80").match(filename)

    def test_the_giant_is_not_its_own_number_either(self):
        # Letters sit between the series name and "001", so the gap refuses it.
        for number in ("1", "2", "3"):
            assert not self._strict(self.SERIES, number).match(
                f"Green Lantern V3 - 80 Page Giant 00{number} (1998).cbz"
            )

    def test_super_spectacular_is_a_page_count_too(self):
        assert not self._strict("Batman", "100").match(
            "Batman 100 Page Super Spectacular 001 (1971).cbz"
        )

    def test_the_real_issue_80_still_matches(self):
        regex = self._strict(self.SERIES, "80")
        assert regex.match("Green Lantern 080 (1997).cbz")
        assert regex.match("Green Lantern V3 080 (1997).cbz")
        assert regex.match("Green Lantern 080 - Page One (1997).cbz")

    def test_a_giant_that_is_a_regular_issue_still_matches(self):
        # Superman #183 IS an 80 Page Giant; the marker follows the number.
        assert self._strict("Superman", "183").match(
            "Superman 183 - 80 Page Giant (1966).cbz"
        )

    def test_the_giant_series_keeps_its_own_files(self):
        assert self._strict("Green Lantern 80-Page Giant", "1").match(
            "Green Lantern 80-Page Giant 001 (1998).cbz"
        )

    def test_the_loose_matcher_is_unchanged(self):
        # Collection status stays as it was, so no cached match is purged.
        regex = generate_filename_pattern(self.PATTERN, self.SERIES, "80")
        assert regex.match("Green Lantern V3 - 80 Page Giant 001 (1998).cbz")


class TestVolumeNumberIsNotTheIssue:
    """#807: "Green Lantern V3 045" matched #3 as well as #45, because the gap
    took the "V" and left its digit to be read as the issue number."""

    PATTERN = "{series_name} {issue_number}"

    def _strict(self, series, number):
        return generate_filename_pattern(self.PATTERN, series, number, strict_gap=True)

    @pytest.mark.parametrize("series, number, filename", [
        ("Green Lantern", "3", "Green Lantern V3 045 (1993).cbz"),
        ("Batman", "2", "Batman v2 012.cbz"),
        ("Batman", "3", "Batman Vol. 3 - 050 (2018).cbz"),
        ("Batman", "3", "Batman Volume 3 #50.cbz"),
        ("X-Men", "2", "X-Men v2_012 (1992).cbz"),
    ])
    def test_the_volume_is_not_the_issue_when_an_issue_follows(
        self, series, number, filename
    ):
        assert not self._strict(series, number).match(filename)

    @pytest.mark.parametrize("series, number, filename", [
        ("Green Lantern", "45", "Green Lantern V3 045 (1993).cbz"),
        ("Batman", "12", "Batman v2 012.cbz"),
        ("Batman", "50", "Batman Vol. 3 - 050 (2018).cbz"),
        ("Batman", "50", "Batman Volume 3 #50.cbz"),
        ("Batman", "3", "Batman v3 003 (2016).cbz"),
        ("Batman", "5", "Batman No. 5.cbz"),
    ])
    def test_the_issue_after_the_volume_still_matches(self, series, number, filename):
        assert self._strict(series, number).match(filename)

    @pytest.mark.parametrize("series, number, filename", [
        ("Saga", "7", "Saga v07 (2015).cbz"),
        ("Saga", "7", "Saga v07 2015.cbz"),
        ("Saga", "7", "Saga v07.cbz"),
        ("Absolute Flash", "2", "Absolute Flash V02 - Of Two Worlds 2025.cbz"),
        ("Saga", "3", "Saga Vol. 3 (2014) (Digital).cbz"),
    ])
    def test_a_collected_volume_is_still_the_number(self, series, number, filename):
        assert self._strict(series, number).match(filename)

    def test_the_loose_matcher_is_unchanged(self):
        regex = generate_filename_pattern(self.PATTERN, "Batman", "2")
        assert regex.match("Batman v2 012.cbz")


class TestCopySuffixIsNotTheIssue:
    """#859: a second copy saved as "Series 058 (2010) (1).cbz" was filed as
    #1. The gap took a lone "(", ran over the file's own number and stopped
    inside the suffix."""

    PATTERN = "{series_name} {issue_number}"
    MASM = "Marvel Adventures Spider-Man"

    def _strict(self, series, number, pattern=None):
        return generate_filename_pattern(
            pattern or self.PATTERN, series, number, strict_gap=True
        )

    @pytest.mark.parametrize("series, number, filename", [
        (MASM, "1", "Marvel Adventures Spider-Man 058 (2010) (1).cbz"),
        (MASM, "1", "Marvel Adventures Spider-Man 058 (1).cbz"),
        ("Batman", "2", "Batman 012 (2010) (2).cbz"),
        ("Batman", "2", "Batman 012 [2].cbz"),
        ("Batman", "3", "Batman #012 (2010) (Digital) (3).cbz"),
        # The same hole, without a copy: the year group is not the issue.
        ("Batman", "2010", "Batman 012 (2010).cbz"),
        ("Batman", "2", "Batman 012 (2 covers).cbz"),
    ])
    def test_a_number_inside_a_later_group_is_not_the_issue(
        self, series, number, filename
    ):
        assert not self._strict(series, number).match(filename)

    @pytest.mark.parametrize("series, number, filename", [
        (MASM, "58", "Marvel Adventures Spider-Man 058 (2010) (1).cbz"),
        (MASM, "58", "Marvel Adventures Spider-Man 058 (1).cbz"),
        ("Batman", "12", "Batman 012 (2010) (2).cbz"),
        ("Batman", "1", "Batman 001 (2016) (1).cbz"),
        # A whole group before the number is still crossed.
        ("Batman", "12", "Batman (2016) 012.cbz"),
        ("Batman", "12", "Batman [2016] (Digital) #012.cbz"),
    ])
    def test_the_files_own_number_still_matches(self, series, number, filename):
        assert self._strict(series, number).match(filename)

    @pytest.mark.parametrize("pattern", [
        "{series_name} ({issue_number})",
        "{series_name} (#{issue_number}) ({volume_year})",
    ])
    def test_a_pattern_that_brackets_the_number_still_matches(self, pattern):
        pattern = pattern.replace(" ({volume_year})", "")
        assert self._strict("Batman", "12", pattern).match("Batman (012).cbz")
        assert self._strict("Batman", "12", pattern).match("Batman (#012) (2016).cbz")
        assert not self._strict("Batman", "13", pattern).match("Batman (012).cbz")

    def test_the_loose_matcher_is_unchanged(self):
        regex = generate_filename_pattern(self.PATTERN, "Batman", "2")
        assert regex.match("Batman 012 (2010) (2).cbz")
        loose = generate_filename_pattern("{series_name} ({issue_number})", "Batman", "12")
        assert loose.match("Batman 012).cbz")


class TestFilenameContradictsIssue:
    """helpers.collection.filename_contradicts_issue (#807)."""

    def test_the_giant_filed_as_80_contradicts(self):
        assert filename_contradicts_issue(
            "Green Lantern V3 - 80 Page Giant 001 (1998).cbz", "80", ["Green Lantern"]
        )

    def test_the_matching_issue_does_not(self):
        assert not filename_contradicts_issue(
            "Green Lantern 080 (1997).cbz", "80", ["Green Lantern"]
        )

    def test_padding_is_not_a_disagreement(self):
        assert not filename_contradicts_issue("Batman 005.cbz", "5", ["Batman"])

    def test_a_name_with_no_number_is_not_a_contradiction(self):
        assert not filename_contradicts_issue("scan.cbz", "5", ["Batman"])

    def test_a_number_inside_the_series_name_is_not_the_issue(self):
        assert not filename_contradicts_issue(
            "Spider-Man 2099 005 (1993).cbz", "5", ["Spider-Man 2099"]
        )

    def test_a_collected_volume_marker_counts_as_the_number(self):
        assert not filename_contradicts_issue(
            "Absolute Flash V02 - Of Two Worlds 2025.cbz", "2", ["Absolute Flash"]
        )

    def test_the_sign_is_part_of_the_number(self):
        assert filename_contradicts_issue(
            "Spider-Man -1 (1997).cbz", "1", ["Spider-Man"]
        )
        assert not filename_contradicts_issue(
            "Spider-Man -1 (1997).cbz", "-1", ["Spider-Man"]
        )

    def test_a_suffixed_issue_agrees_with_itself(self):
        assert not filename_contradicts_issue(
            "Amazing Spider-Man 078.BEY (2022).cbz", "78.BEY", ["Amazing Spider-Man"]
        )


class TestLiteralSeparatorBetweenSeriesAndIssue:
    """The pattern's own separator must not become a hard requirement.

    "{series_name} #{issue_number}" is a common configured pattern, and only
    the exact ") (" boundary used to be relaxed into the flexible gap, so the
    "#" was compiled as a literal. Every file named without one -- including
    the ones CLU's own renamer produces when the custom pattern can't be
    filled -- then failed to match, and a downloaded issue sat in TARGET
    forever while the series page kept reporting it missing.
    """

    SERIES = "Adventure Time: Quadruple Feature"
    FILE = "Adventure Time - Quadruple Feature 001 (2026).cbz"

    @pytest.mark.parametrize("pattern", [
        "{series_name} #{issue_number}",
        "{series_name} {issue_number}",
        "{series_name} - {issue_number}",
        "{series_name}_{issue_number}",
        "{series_name}{issue_number}",
    ])
    @pytest.mark.parametrize("strict", [False, True])
    def test_separator_is_not_required_literally(self, pattern, strict):
        regex = generate_filename_pattern(
            pattern, self.SERIES, "1", strict_gap=strict
        )
        assert regex.match(self.FILE)

    def test_hash_in_the_file_still_matches(self):
        regex = generate_filename_pattern(
            "{series_name} #{issue_number}", self.SERIES, "1", strict_gap=True
        )
        assert regex.match("Adventure Time - Quadruple Feature #001 (2026).cbz")

    def test_relaxing_the_separator_keeps_the_spinoff_guard(self):
        # The gap is still _STRICT_GAP, so a subtitle between the series and
        # the issue is rejected however the pattern spells its separator.
        regex = generate_filename_pattern(
            "{series_name} #{issue_number}",
            "Teenage Mutant Ninja Turtles",
            "3",
            strict_gap=True,
        )
        assert not regex.match(
            "Teenage Mutant Ninja Turtles - Nightwatcher 003.cbz"
        )

    def test_relaxing_the_separator_adds_no_capture_group(self):
        regex = generate_filename_pattern(
            "{series_name} #{issue_number}", self.SERIES, "1", strict_gap=True
        )
        assert regex.match(self.FILE).group(1) == "001"

    def test_issue_before_series_keeps_its_anchor(self):
        # "{issue_number} - {series_name}" must not have its leading literal
        # turned into a wildcard, which would unanchor the whole match.
        regex = generate_filename_pattern(
            "#{issue_number} - {series_name}", "Batman", "1"
        )
        assert not regex.match("Detective Comics 900 - #001 - Batman.cbz")


class TestDownloadNamedAfterTheHost:
    """#780: a download keeps the host's filename, not CLU's series name.

    Each row is a real file that stayed in TARGET, with its issue still wanted,
    until it was downloaded again. The matcher feeding the move is the strict
    one, so every case runs with strict_gap=True.
    """

    PATTERN = "{series_name} {issue_number}"

    def _regex(self, series, number):
        return generate_filename_pattern(
            self.PATTERN, series, number, strict_gap=True
        )

    @pytest.mark.parametrize("series, number, filename", [
        # "The" only in the filename; the reverse already worked.
        ("Totally Awesome Hulk", "17", "The Totally Awesome Hulk 017 (2017).cbz"),
        ("The Ultimates", "1", "Ultimates 001 (2002).cbz"),
        # "!" / "?" in the series name, absent from the file.
        ("Vampyrates!", "3", "Vampyrates 003 (2026).cbz"),
        ("Venom War: It's Jeff!", "1", "Venom War - Its Jeff 001 (2025).cbz"),
        ("What If...?", "5", "What If 005 (2023).cbz"),
        # ...and the mirror: present in the file, absent from the name.
        ("Vampyrates", "3", "Vampyrates! 003 (2026).cbz"),
        # GetComics writes the possessive with a space in front.
        ("Marvel's Avengers: Endgame Prelude", "3",
         "Marvel 's Avengers - Endgame Prelude 003 (2019).cbz"),
        ("Worlds Finest", "2", "World 's Finest 002.cbz"),
    ])
    def test_is_matched(self, series, number, filename):
        assert self._regex(series, number).match(filename)

    def test_the_needs_a_separator_after_it(self):
        assert not self._regex("ater", "1").match("Theater 001.cbz")

    def test_a_space_without_an_apostrophe_is_not_a_possessive(self):
        assert not self._regex("Marvels Avengers", "1").match(
            "Marvel s Avengers 001.cbz"
        )

    def test_added_article_does_not_open_the_spinoff_guard(self):
        assert not self._regex("Totally Awesome Hulk", "17").match(
            "The Totally Awesome Hulk - Planet Hulk 017 (2017).cbz"
        )

    def test_another_series_is_still_another_series(self):
        assert not self._regex("Totally Awesome Hulk", "17").match(
            "The Incredible Hulk 017 (2017).cbz"
        )

    def test_a_name_of_only_punctuation_does_not_match_everything(self):
        # Flattened to nothing it would compile to an empty series pattern and
        # claim every file with the right issue number.
        regex = self._regex("!!!", "1")
        assert not regex.match("Batman 001.cbz")
        assert regex.match("!!! 001.cbz")


def _match_pattern(pattern):
    """The pattern as process_incoming_wanted_issues hands it to the matcher."""
    return strip_empty_groups(
        strip_month_token(strip_title_token(strip_year_token(pattern)))
    )


VOLUME_PATTERNS = [
    "{series_name} {volume_number} #{issue_number} ({volume_year})",
    "{series_name} {volume_number} {issue_number} ({volume_year})",
    "{series_name} #{issue_number} V{volume_number} ({volume_year})",
    "{series_name} {issue_number} ({volume_number}) ({volume_year})",
    "{series_name} - {volume_number} - {issue_number}",
]


class TestVolumeTokenIsOptional:
    """#861: {volume_number} compiled to a required bare number, a form the
    renamer never writes ("v01", or nothing when the volume is unknown), so
    every download renamed under such a pattern stayed in TARGET and was
    downloaded again."""

    PATTERN = "{series_name} {volume_number} #{issue_number}"

    @pytest.mark.parametrize("strict", [True, False])
    @pytest.mark.parametrize("filename", [
        "Hello Darkness #010 (2025).cbz",       # renamer, volume unknown
        "Hello Darkness v01 #010 (2025).cbz",   # renamer, volume known
        "Hello Darkness 1 #010 (2025).cbz",
        "Hello Darkness Vol. 1 #010 (2025).cbz",
        "Hello Darkness 010 (2025).cbz",
    ])
    def test_the_reported_names_match(self, filename, strict):
        regex = generate_filename_pattern(
            self.PATTERN, "Hello Darkness", "10", strict_gap=strict
        )
        assert regex.match(filename)
        assert _no_placeholder_leak(regex)

    @pytest.mark.parametrize("pattern", VOLUME_PATTERNS)
    @pytest.mark.parametrize("filename", [
        "Hello Darkness #011 (2025).cbz",
        "Hello Darkness v01 #011 (2025).cbz",
        "Hello Darkness v10 #011 (2025).cbz",
        "Goodbye Darkness v01 #010 (2025).cbz",
    ])
    def test_another_issue_or_series_is_refused(self, pattern, filename):
        regex = generate_filename_pattern(
            _match_pattern(pattern), "Hello Darkness", "10", strict_gap=True
        )
        assert not regex.match(filename)

    def test_a_spin_off_is_still_refused(self):
        regex = generate_filename_pattern(
            self.PATTERN, "TMNT", "3", strict_gap=True
        )
        assert not regex.match("TMNT v01 - Nightwatcher 003 (2024).cbz")

    # The #807 tables again, under a pattern that carries the token.
    @pytest.mark.parametrize("series, number, filename", [
        ("Green Lantern", "3", "Green Lantern V3 045 (1993).cbz"),
        ("Batman", "2", "Batman v2 012.cbz"),
        ("Batman", "3", "Batman Vol. 3 - 050 (2018).cbz"),
        ("Batman", "3", "Batman Volume 3 #50.cbz"),
        ("X-Men", "2", "X-Men v2_012 (1992).cbz"),
    ])
    def test_the_volume_is_still_not_the_issue(self, series, number, filename):
        regex = generate_filename_pattern(
            self.PATTERN, series, number, strict_gap=True
        )
        assert not regex.match(filename)

    @pytest.mark.parametrize("series, number, filename", [
        ("Green Lantern", "45", "Green Lantern V3 045 (1993).cbz"),
        ("Batman", "12", "Batman v2 012.cbz"),
        ("Batman", "50", "Batman Vol. 3 - 050 (2018).cbz"),
        ("Batman", "50", "Batman Volume 3 #50.cbz"),
        ("Batman", "3", "Batman v3 003 (2016).cbz"),
        ("Saga", "7", "Saga v07 (2015).cbz"),
        ("Saga", "7", "Saga v07.cbz"),
        ("Absolute Flash", "2", "Absolute Flash V02 - Of Two Worlds 2025.cbz"),
    ])
    def test_the_issue_and_the_collected_volume_still_match(
        self, series, number, filename
    ):
        regex = generate_filename_pattern(
            self.PATTERN, series, number, strict_gap=True
        )
        assert regex.match(filename)


class TestRenamerOutputRoundTrips:
    """Whatever the renamer writes for a pattern, the filing matcher built
    from that same pattern must accept. A token the two read differently
    strands every download (#861, and the separator fix before it)."""

    PATTERNS = VOLUME_PATTERNS + [
        "{series_name} {issue_number} ({volume_year})",
        "{series_name} #{issue_number} ({volume_year})",
        "{series_name} - {issue_number} ({issue_month_M}, {issue_year})",
        "{series_name} #{issue_number} [{issue_month_m}-{issue_year}]",
        "{series_name} {issue_number} - {issue_title} ({volume_year})",
        "{series_name} {volume_number} #{issue_number} - {issue_title} ({issue_year})",
    ]

    VALUES = [
        {},
        {"volume_number": "v01"},
        {"volume_number": "v2"},
        {"issue_title": "The Dawn"},
        {"volume_number": "v01", "issue_title": "The Dawn",
         "issue_month_M": "July", "issue_month_m": "07", "issue_year": "2025"},
    ]

    @pytest.mark.parametrize("pattern", PATTERNS)
    @pytest.mark.parametrize("extra", VALUES)
    def test_the_matcher_accepts_the_renamers_name(self, pattern, extra):
        from cbz_ops.rename import apply_custom_pattern

        values = {"series_name": "Hello Darkness", "issue_number": "010",
                  "year": "2025"}
        values.update(extra)
        name = apply_custom_pattern(values, pattern)
        assert name, "the renamer produced nothing for this pattern"

        regex = generate_filename_pattern(
            _match_pattern(pattern), "Hello Darkness", "10", strict_gap=True
        )
        assert regex.match(name + ".cbz"), (name, regex.pattern)

        other = generate_filename_pattern(
            _match_pattern(pattern), "Hello Darkness", "11", strict_gap=True
        )
        assert not other.match(name + ".cbz"), (name, other.pattern)
