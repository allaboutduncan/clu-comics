---
paths:
  - "core/series_names.py"
  - "core/filename_parse.py"
  - "helpers/collection.py"
  - "models/cbl.py"
  - "models/getcomics.py"
---

# Series-name matching: who decides what

"Series matching is wrong" names one of **three systems that share almost no
code**. Find out which before changing anything.

| System | Question | Entry point |
|--------|----------|-------------|
| Pre-download scorer | Is this *post title* the wanted issue? | `models/getcomics.score_getcomics_result` |
| Filing matcher | Is this *file in TARGET* the wanted issue? | `helpers/collection.match_wanted_issues_to_files` |
| Reading-list matcher | Which *indexed file* is this list entry? | `models/cbl.CBLLoader.match_file` |

### The filing rules live in `core/series_names.py`

The filing matcher has two tiers, a filename regex
(`generate_filename_pattern`) and a ComicInfo name comparison
(`_comicinfo_series_matches`). They used to carry a character table each and
disagreed: a leading "The" was dropped from either side in the ComicInfo tier
but was optional in the regex only when the *series name* had it. A download
named `The Totally Awesome Hulk 017 (2017).cbz` could never be filed under
`Totally Awesome Hulk`; it stayed in TARGET, the issue stayed wanted, and it
was downloaded again (#780).

Both tiers now read one table. `helpers/collection.py` keeps `_word_regex`,
`_norm_series_text`, `_LEADING_ARTICLE`, `_SERIES_SEP_RE` and `_APOS_CLASS` as
**aliases** (`models/cbl.py` imports one of them), and
`tests/unit/test_series_names.py` asserts they are the same objects. **A new
filing relaxation is one edit in `core/series_names.py`, never at a call site.**

| Difference | Filing rule |
|------------|-------------|
| Leading "The" | Optional in both directions in the regex. The name comparison also drops `a`/`an`; the regex does not, because it is the tier that moves files and only "The" has a report behind it. |
| `:` vs ` - ` vs space, `/`, `_`, `,`, `;`, Unicode dashes | All one separator. |
| `!` and anything in `FILENAME_ILLEGAL_CHARS` | Never required (`NEVER_REQUIRED`). Derived from the sanitizer's list, so a character CLU strips from names can never be demanded of one. |
| Apostrophes | Optional both ways, and may have a space in front (`Marvel 's`, a GetComics quirk). The space is allowed only *with* the apostrophe. |
| `&` | The word "and". The regex then makes it optional (`OPTIONAL_WORDS`) and absorbs the character; the name comparison treats `&` and `and` as equal but never drops the word. The scorer accepts "Batman and Robin #5" for "Batman & Robin", and filing used to refuse that file. |
| `+` | A separator, like `/`. The scorer reads `/`, `+` and `&` as one crossover separator. |
| `and`, `the`, `of`, `or`, `vs`, `versus` mid-name | Optional in the regex only (`OPTIONAL_WORDS`). Do not use it for the name comparison: there the leftover is the whole question. |
| `(...)` and `[...]` | Kept. `_BENIGN_SERIES_EXTRA` reads them. |

Things that look arbitrary and are not:

- **A name made only of punctuation stays a literal** (`!!!`). Flattened, it
  compiles to an empty series pattern that claims every file with the right
  issue number.
- **A name made only of optional words stays a literal too** (`&`, `And`).
  Every word optional is the same empty pattern by another route.
- **`match_issues_to_collection`'s ComicInfo tier is a raw substring test, and
  tightening it changes little.** Its last tier (4c) asks only whether the
  filename names another series outright (below), so most of what 4b refused
  4c would take. That matcher is loose *about the series* by design; the one
  that moves files is `match_wanted_issues_to_files`.
- **4c refuses a file whose name gives another series (#919).** `Amazing
  Spider-Man Annual 006` in the Spectacular Spider-Man Annual folder was that
  series' #6, read as owned, and bulk metadata then tagged and renamed it.
  `core/match_guards.py` decides: the name the file carries
  (`filename_parse.series_name_in_filename`) must be foreign to every *home
  name*: the series name, the folder's own name, and the name most of the
  folder's files carry (two files, or the only name there). The comparison is
  `same_series_loosely`: one squashed label inside the other, or an
  initialism (`ASM`). It is deliberately looser than the filing rule. A
  library that calls a series something else must not read as missing and be
  downloaded again, so only a file that disagrees with the provider, the
  folder *and* its neighbours is held back. A name with no series (`001.cbz`)
  is never foreign. 4a and 4b are not asked: the pattern carries the series
  name and a tag outranks the filename. Shipped a purge
  (`collection_status_foreign_series_purge`).
- **A `<Number>` with no `<Series>` does not outrank the filename's number
  (#919).** 4b accepted an empty series, so a stray number matched in any
  folder. It still matches a name no number is read from.
- **The scan lists files in a fixed order, shortest name first**, so of two
  files naming one issue the one without a copy suffix wins on every
  filesystem. `scan_findings` reports what the view cannot show: a file that
  names an issue another file holds, a foreign file, and a file matched by
  tags to an issue its name does not give (the #792 rule stands; it is just no
  longer silent). One WARNING per series, only when the findings change
  (`_scan_findings_seen`): a folder with a spare file and a missing issue is
  re-scanned on every view. A file that simply matches no issue is not a
  finding. Not on Library Health.
- **4c is not loose about the number (#792, #795).** It used to search each
  filename for the wanted number anywhere, so `Batman 400 - Knightfall Part 1`
  was also #1 and `Spider-Man 2099 005` was also #2099; those issues read as
  owned and were never searched. It now reads each file once
  (`fallback_issue_numbers` → `filename_parse.issue_numbers`) and compares.
  The series name is skipped when the file starts with it, which is what
  keeps `2099`, `X-23` and `New 52` out. The tiers run as **passes** (every
  issue through 4a, then 4b, then 4c), so a precise claim anywhere beats a
  loose one. 4c never claims, and skips a claimed file unless it names a range
  (`001-006`). A ComicInfo `<Number>` for this series that names another issue
  refuses the filename.
- **A volume marker is the number only for a collected series**
  (`is_collected_series`: a format word in the name, or half the issue names
  start "Vol. N"). `Series V02 - Title 2026` is volume 2 there; `Batman v2 012`
  is #12 and `Batman v2 (2011)` is nothing. A spelled-out `Volume 003` is read
  on any series, but only when the name carries no other number.
- **On a collected series the issue position still outranks the marker
  (#880).** The collected reading took the first marker anywhere, so
  `Gambit - Hath No Fury 001 (2005) - Volume 2` (a one-book ComicVine trade
  volume whose issue #1 is titled "Volume 2") was volume 2. 4c had reported
  those missing since #795; once 4a asked the same reading (#879) it refused
  its own hits too, and 195 owned trades in one library became wanted. The
  marker yields when a number sits before the first group and either the
  marker comes after the group, or that number follows the marker directly
  and is not a year (`Squirrel Girl V2 001 (2015)` is #1, the #807 rule).
  `Saga v07 (2015)`, `Saga v07 2015 (Digital)`, `Series V02 - Title 2026` and
  `All-New Doop (2014) Volume 01 TPB` are still the volume. The fix is in
  `filename_parse.issue_numbers`, not at 4a: comparing 4a against the
  non-collected reading leaves 4c wrong for installs with no rename pattern.
  Not covered: `Series 022 - Title, Volume 4 (2026)` still reads 4. Shipped a
  purge (`collection_status_collected_issue_position_purge`).
- **A format word after the year disqualifies a file only when no number
  comes before the year (#857).** `Symbiote Spider-Man (2019) Volume 01 TPB`
  in the five-issue series' folder was #1: `names_other_publication_type`
  stops at the first `(`, and the spelled-out `Volume 01` was read.
  `names_other_format_after_year` reads the unbracketed text after the first
  group, and only when the text before it names no issue. Testing the whole
  name instead would refuse `Nightwing 001 (2016) - Annual Checkup`, an owned
  issue that would then be downloaded again. The scan asks it before any tier
  (the trade is tagged `<Number>1` too) and **never of a collected series**:
  ComicVine's one-book `All-New Doop` trade volume is correctly
  `All-New Doop (2014) Volume 01 TPB`. Scan only; the filing and reading-list
  matchers already refuse these names. Shipped a purge
  (`collection_status_format_after_year_purge`).
- **"No number before the year" is not enough, and it shipped that way.** A
  rename pattern with the year first writes `Batman (2016) #058 - Annual
  Checkup`, and every such issue with a format word in its title read as
  missing on both pages, tags or not (the check runs before the ComicInfo
  tier). The number may sit on either side of the group:
  `filename_parse.leads_with_issue_number` asks whether the text after it
  *opens* with one. `Volume 01`, `v2` and `1st` do not count, so the trade is
  still refused. The scan also **does not ask it of a one-issue series**
  (`Series (1988) One-Shot` is that issue), and `is_collected_series` reads a
  spelled-out `Volume One`. Shipped a second purge
  (`collection_status_format_word_fix_purge`): `collection_status` heals on a
  series view, `wanted_issues` only when it is empty.
- **The scan's ComicInfo series test is punctuation-blind as well as raw**
  (`_comicinfo_names_this_series`, `ascii_words` on both sides). Still a
  substring test, still loose by design; it only stops `Batman - The Dark
  Knight` failing against `Batman: The Dark Knight`.
- **4a's gap is a wildcard, so it refuses a number that follows "of"**
  (`X 012 of 6` is not #6). That check is in the scan, not in
  `generate_filename_pattern`, which the filing matcher shares.
- **4a also refuses a file that names a different issue in the issue
  position.** With a pattern that puts a title after the number
  (`{series_name} #{issue_number} - {issue_title} ({year})`) the wildcard gap
  ran over the file's own number: `Absolute Batman #22 - The Straw Man, Part 4
  - The Crooked House (2026)` fitted #4, #4 claimed it, and #22 read as
  missing whatever its tags said (4b skips a claimed file). 4a now asks the
  same reading 4c uses (`fallback_issue_numbers`) and skips on positive
  disagreement only: a name no number is read from, or a range, is still the
  pattern's. Scan only; the filing matcher's strict gap cannot cross letters.
  Shipped a purge (`collection_status_title_part_number_purge`).
- **#792 shipped a purge** (`collection_status_issue_position_purge`): it
  removes matches.
- **The word gap is derived from `_SEPARATOR_BODY`, never listed by hand.**
  `_WORD_GAP` (what may sit between two words of the name in a *filename*) was
  a second hand-written class with no `,` and no `;`. Both split the name into
  words, so a file carrying the name's own punctuation could not match it:
  `Patsy Walker, A.K.A. Hellcat! 001` was never filed (#793). A separator added
  to the table is now absorbable in filenames without a second edit, and
  `TestSeparatorsInFilenames` checks every one.
- **Making "The" optional both ways lets `Flash` and `The Flash` claim one
  file.** That was already true in the other direction. The year ranking in
  `match_wanted_issues_to_files` (`wanted_year_fit`) decides; do not add a
  second tie-break.
- **The spin-off guard is `_STRICT_GAP`, not the name.** Nothing here may allow
  letters between the series name and the issue number.
- **No `collection_status` purge shipped with #780.** The change only adds
  matches and the affected files were in TARGET, not in series folders. A
  matcher change that *removes* matches still needs the purge marker and forced
  re-match.

### Reading a name or number out of a filename: the first group is the anchor

`core/filename_parse.py` holds the one rule the filename parsers share. In
`Series NNN (YYYY) - Title` the issue number is the last token before the
**first** `(...)`/`[...]` group and everything after it is title text. Parsers
used to strip the groups and then guess by position, which read `1950` as the
issue of `Detective Comics 156 (1937) - Batmobile of 1950` (#778) and kept
`497 - Knightfall, Part` in a series name (#790).

- **Never cut at "the first number followed by a dash".** That was #790's
  suggested regex. It turns `Spider-Man 2099 - Dark Genesis 001` into
  `Spider-Man`, and a too-short derived name claims more files.
- **A sign counts only when glued to the digits and preceded by whitespace,
  `#` or `Issue `** (`SIGN_CLASS`, aliased by `helpers/collection.py`).
  `Black Cat - 001` is issue 1.
- On it so far: `models.providers.base.extract_issue_number`,
  `helpers.collection.get_series_name_from_files`,
  `routes.metadata.extract_series_name_from_filename` and the library scan's
  last tier (`filename_parse.issue_numbers`, its own table `NAMED` in the
  corpus test because it also takes the series name).
  `tests/unit/test_filename_corpus.py` is one table of filenames with a column
  per parser; a parser moved onto the module gets a column.
- **A metadata lookup with no cvinfo reads the name through
  `routes.metadata.series_issue_year_from_filename`** (series from
  `extract_series_name_from_filename`, issue from `extract_issue_number`).
  The ComicVine search route and the GCD directory search carried a pattern
  list each, and eight sites pasted `extract_series_name_from_folder`'s
  regexes. Single-file, batch and bulk now share the functions; do not add a
  pattern list to a route.
- **Strip exactly one trailing number.** A second strip takes the `2099` out
  of `Spider-Man 2099 001`.
- **Not candidates:** `extract_comic_values` and `get_renamed_filename`
  (`cbz_ops/rename.py`) decide filenames on disk, so a change re-renames
  libraries. The module is import-free so `monitor.py` can reach it.

### Normalisations with one definition

These are not filing rules; each is an expression that had been pasted.

- **`core.series_names.ascii_words`** — lower-case, every run of non-`a-z0-9`
  as one space. `library_health._norm_text`, `bulk_metadata._normalize_series`
  (after its year strip), `gcd.normalize_title` and
  `collection._normalize_for_keywords` call it. It drops accents, so Inducks
  is not on it, and it flattens brackets, so the filing comparison
  (`norm_series_text`) is not either.
- **`getcomics._norm_series_key`** is the stored key; `_normalize_alias` is the
  same key with `""` for an empty name. Two pasted copies skipped `.strip()`,
  so aliases never attached to a series whose normalized name ends in a dash
  (`Batman - Vol 3`). The alias-CSV writer in `update_series_aliases` still
  has its own expression: it normalises what the user typed and is stored.
- **`routes.metadata.comicvine_search_term` and `_same_title`.** `_same_title`
  is case and outer whitespace only, on purpose: every caller uses it to take
  a result without asking the user.

`tests/mocked/test_series_normaliser_dedupe.py` asserts the callers agree and
that the expressions are not pasted again.

### Issue numbers: seven functions, none interchangeable

Two of these were both called `normalize_issue_number` and gave different
answers, so a caller importing the wrong one compared values that could never
be equal. They are renamed, not merged: a merge changes which files an issue
claims. `tests/unit/test_issue_number_keys.py` tabulates where the two keys
differ.

| Function | Answers | Notes |
|----------|---------|-------|
| `core.database.issue_identity_key` | "Same issue?" for the reading-list matcher | Lowercases, drops a leading `#` and a trailing `.`, empty → `""` |
| `helpers.collection.issue_match_key` | "Same issue?" for the collection and TARGET matchers | Folds unicode dashes to `-`, keeps case (callers lowercase), empty → `"0"` |
| `models.providers.base._normalize_issue_number` | The number a filename names, for a provider lookup | Keeps `13A` and `80.BEY`; output of `extract_issue_number` |
| `models.inducks._normalize_issue_number` | INDUCKS' own padding (`0007` vs `3200`) | Private to that provider |
| `core.download_utils.issue_number_to_int` | Is this issue inside a downloaded range pack? | `None` for anything that is not a whole number; never use it to de-duplicate |
| `cbz_ops.rename._pad_issue_number` | The number as written into a filename | Formatting, not comparison; width from `load_issue_pad_width()` |
| `routes.metadata._issue_sort_key`, and the local one in `routes/series.py` | Display order | Sorting only |

### What is deliberately not shared

- **The scorer's keys are stored.** `_norm_series_key` is `series_norm_norm` in
  `getcomics_urls`, `_slugify_entry_title` is part of `getcomics_urls.url`, and
  `_normalize_alias` keys `getcomics_series_aliases`. Changing one orphans rows
  on every install. They are not candidates for this module.
- **The scorer accepts "The" both ways when searching**
  (`_score_series_match`), then treats a swapped "The" with leftover text as a
  different series. The filing matcher has to accept at least what the scorer
  downloads, or the file is stranded; that is the invariant to check when
  either side changes.
- **The reading-list matcher has no folder to anchor it** and searches the
  whole `file_index`, so it needs a year and its own first-issue-token rule. It
  shares `_LEADING_ARTICLE`, `_APOS_CLASS` and `series_names_compatible` and
  nothing else. Its filename tier reads an apostrophe two ways, as a word break
  and as nothing: the first matches GetComics' `Marvel 's`, the second matches
  `Worlds Finest` for `World's Finest`. Keep both.
- **Metron's "confident match" compares words in order** (`ascii_words`), not
  as a set: it picks a series without asking, and `Superman/Batman` is not
  `Batman/Superman`.

### Why a download is matched by name at all

The sweep knows which issue it queued, but the filename is chosen inside
`api.py` (`Content-Disposition`, else the URL basename; `dest_filename` is
ignored on the GetComics-direct and PixelDrain paths), `api.py` is not to be
edited, and `process_incoming_wanted_issues` is called with no arguments.
`download_run_items` records series, issue and `download_id` but no path.
Usenet, DC++ and manual grabs arrive under the release's own name with no run
record. So every source converges on the filename, and the matcher is the one
place a fix covers all of them.
