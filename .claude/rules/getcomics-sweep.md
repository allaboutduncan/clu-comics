---
paths:
  - "app.py"
  - "routes/downloads.py"
  - "models/getcomics.py"
  - "core/download_utils.py"
  - "core/app_state.py"
  - "models/mega.py"
  - "models/usenet.py"
  - "models/dcpp.py"
  - "models/download_sources.py"
  - "core/wanted_reading_lists.py"
---

# GetComics sweep, split posts and scoring

### Scoped Missing-Issue Checks

`app.scheduled_getcomics_download` is one body serving two callers: the nightly
sweep, and the "Check for Missing Issues" button on a series page
(`only_series_id=<id>`). The scoped run differs in three ways, all asserted in
`tests/unit/test_series_scoped_getcomics_run.py` because app.py cannot be
imported in tests:

- It narrows `mapped_series` to the one id.
- It **ignores the series' Monitor toggle.** That toggle exists to keep the
  *unattended* sweep off a series; clicking the button is an explicit request.
- It **must not call `update_last_getcomics_run()`** — that stamp belongs to the
  schedule, and moving it would make the nightly sweep look as though it had
  already run.

The scope parameter is `only_series_id`, not `series_id`, because the per-series
loop rebinds `series_id` to the series it is processing — a parameter of that
name is shadowed at the first iteration and the scoping silently lost.

Progress goes through the operations registry (`core/app_state.py`), so the run
shows up in the header indicator like any other background job. Pages that
follow an operation they started poll **`/api/operation/<op_id>`**, never
`/api/operations`: the latter *clears* the pending notification queue as a side
effect, so it can only ever have the one poller in `base.html`. The sweep
registers its own `op_id` when the caller supplies none, so the cron job and
`/api/run-getcomics-now` are visible too — a run that can last hours used to be
invisible unless it came from the per-series button.

#### One sweep per scope, and a ceiling on what one sweep may queue

**Every de-duplication the sweep does is in a local.** `queued_download_urls`
and `downloaded_ranges` die with the call, so a second concurrent sweep starts
with both empty and re-queues everything the first is still working through.
Nothing prevented that: one reported run took **9,408 s (2h37m)** — long enough
for the nightly cron to fire on top of it — and `/api/run-getcomics-now` had no
in-progress check at all.

`core.app_state` holds the claims (**not** app.py, so the routes can ask without
importing app). The key comes from `getcomics_sweep_scope(only_series_id)`:
`"all"` for a full sweep, `"series:<id>"` for a scoped run.

- **A full sweep does not block the per-series button.** Clicking it is an
  explicit request about one series, and making the user wait out a sweep with
  hours left is worse than the single duplicate it can cost. Two runs over the
  *same* scope are what must never overlap.
- **A dry run neither claims nor blocks.** The simulation queues nothing.
- **The claim is released in a `finally`**, or one failed sweep locks its scope
  for the life of the process.
- Both routes answer **409** rather than starting a run the sweep would
  immediately stand down from.

`MAX_DOWNLOADS_PER_SWEEP` is a blast-radius limit, not a throughput limit: a run
that goes wrong goes wrong for its whole length, and the reported sweep queued
203 downloads of which a handful of files accounted for most. Hitting it stops
the run; the rest is picked up next time.

> **A mapped-series issue now carries a queue stamp, like a reading-list entry.**
> `wanted_queue_log(series_id, issue_number)` and `QUEUE_COOLDOWN_DAYS` (shared
> with `core.wanted_reading_lists` — one cooldown, not two knobs meaning the
> same thing). Normally an issue *is* filed back by
> `process_incoming_wanted_issues` and stops being wanted, so the stamp only
> bites when that did not happen: a dead mirror, a provider rate-limiting every
> request, an archive that will not unpack. Those are exactly the runs that
> re-queued the same issue nightly.
>
> It is **its own table**, not a column on `wanted_issues`:
> `refresh_wanted_cache_background` opens by wiping that table, which would
> throw the stamp away precisely when it is needed. It is keyed on
> `issue_number`, not `issue_id` — the id is a provider's, the number is what
> the search and the filing match on. It is **sweep-only**: a queued issue is
> still missing, so it keeps showing on the Wanted page, and the scoped run
> ignores the cooldown the same way it ignores the Monitor toggle. A stamp that
> cannot be read or parsed lets the issue through — pinning an issue off the
> list forever is far worse than one extra search.

> **A pack is held by itself, in `pack_queue_log`.** Only the issue that queued
> a pack is stamped, so one that never lands was queued again each night for the
> next issue in its range. Stamping the whole range instead would hide single
> issues that can be found. The key is `pack_queue_key` (post address and part
> label), the window is `QUEUE_COOLDOWN_DAYS`, and a scoped run ignores it. A
> held pack is passed over like any unusable fallback, so the next fallback and
> the lower-priority sources still get their turn.

> **Fallbacks are tried in order** (`rank_fallbacks`, at most
> `MAX_FALLBACKS_TRIED`) until one has a usable part, in the sweep and in the
> simulation. The best-scoring row can be a deleted post in the scrape index.

#### The release gate is store date, else cover date (#910)

`core.download_utils.issue_release_date(issue)` is the one rule, used by the
sweep and by the simulation. The gate used to be `store_date` alone, and an
issue without one was counted as `skipped_unreleased` every night: on one
library that was 2,422 issues, almost all old books ComicVine and Metron have
no store date for, shown as missing on the Pull List and never searched.

- **An issue with neither date is not searched**, and is counted as
  `skipped_no_date`, never as unreleased. An undated row is an unscheduled
  solicitation as often as an old book. (`get_wanted_issues` and the Pull List
  still show it as missing.)
- **Only the date part is compared.** A stored "2026-12-27 00:00:00" sorts
  after today's "2026-12-27".
- `issue_year` comes from the same date, so a store-date-less issue is
  searched with its cover year, not the volume's start year.

Tests: `tests/unit/test_sweep_release_date.py`.

### Split GetComics Posts

A GetComics post can hold several downloads (a `<li>` per range, sometimes next
to the post's own buttons). Queue through `get_download_parts()` /
`get_result_parts()`, never `get_download_links()` — it returns only the first
part, which is how #542 fetched Supergirl #1–15 for every issue in #1–80.
Automated downloads take one part via `select_parts_for_issue()` and record that
part's range, not the post title's; a range part is a pack, so it is taken only
with Download Packs on (see **Range Pack Handling**). A manual grab does the same when the search
modal passes the issue (only for a scored result list); every part is queued
only when there is no issue to go by.

#### Paragraph-block parts (#901)

The other split layout has no `<li>`: each download is a
`<strong>Title</strong><br><strong>Language :</strong> … Size :` paragraph
followed by its own buttons ("Marvel's Voices Infinity Comic #96 – 100" is a
#96 block then a #97 – 100 block). Read whole, the page gave every issue the
first block's file. `_heading_blocks` walks `strong` and `a` in document order
(GetComics never closes its button `<p>`s, so do not rely on nesting); two or
more blocks are parts, ahead of any `<li>` parts and in place of the single
main download. One block is the ordinary post and stays unsplit.

- **Read Online is not a download.** It is `aio-red` like DOWNLOAD NOW
  (`_is_read_online_button`), and counting it shifted the Top-10 pairing.
- **Variant 2 of the indexer and `_enumerate_page_entries` share
  `_strong_title_entries`**: heading blocks first, the old title/button zip
  only when there are fewer than two. The post's own heading paragraph is no
  longer an entry.
- **A stale `#fragment` on a split post resolves through the labelled parts**,
  not its stored link: rows indexed before #901 stored the first block's link
  under the post's range title. Only when every part's label names one series
  (`_parts_name_one_series`), because `select_parts_for_issue` picks by issue
  number alone and a listing page holds Batman #23 next to Star Wars #23.

Tests: `TestParagraphBlockParts`, `TestParagraphBlockIndexEntries`,
`TestStaleBlockPostEntry` in `tests/mocked/test_getcomics_split_posts.py`.

#### A `#fragment` link is one comic on a listing page, not a post

A GetComics *listing* page (a weekly update, a Top-10 collection) holds many
unrelated comics. `getcomics_urls.url` is UNIQUE, so the scrape index stores one
row per comic keyed **`<page url>#<entry slug>`** (`_slugify_entry_title`). HTTP
drops the fragment, so fetching such a link returns the whole page — and
returning its first part hands back **a different comic**. That is how 20 wanted
Star Wars issues each downloaded the page's first entry, "Star Wars - Jedi
Knights 010": 20 copies, 1.19 GB, in 106 seconds.

- **`get_download_parts()` is fragment-aware and must stay so.** Given an entry
  slug it returns *that* entry's links (via `_enumerate_page_entries`, which
  mirrors the three layouts the indexer reads, so entry→links cannot drift from
  entry→slug). If the entry is gone it falls back to the row's stored
  `download_url` and otherwise returns **no links**. It must **never** fall
  through to the page-wide read — a download of the wrong comic under the right
  name is far worse than no download.
- **`_slugify_entry_title` is written into `getcomics_urls.url`.** Every slug
  already on every install came out of it, so the truncation lengths and the
  issue-number prefix are load-bearing. Do not tidy it.
- **A slug matching two entries counts as no match.** Both collapsed into one row
  under `INSERT OR REPLACE`, so the page cannot say which one the index kept;
  picking the first is a coin toss between two comics.
- `#canonical` is the migration marker for a single-comic page indexed before
  entry keys existed. It names the page, not an entry.
- **The sweep also keys a per-run `queued_download_urls` on the resolved
  download URL**, as a backstop — *not* on the page URL, because a legitimately
  split post serves several different parts from one page (#542) and taking a
  different part per issue is correct. `downloaded_ranges` cannot cover this
  case: it records only a labelled split part or a `range fallback` tier, and
  the incident was an unlabelled ACCEPT part. A suppressed duplicate does not consume the sweep's download
  cap and does not fall through to another provider. An individually matched
  file can still stamp its issue. A pack title or label is not a receipt for
  every issue in the file: only the entry that actually queued the pack is
  stamped, and the range hint expires with the sweep. Reading-list entries
  without a trusted volume year still get their own search and parts
  resolution: a previous response may have omitted a currently usable part.
  A repeated resolved URL costs no queue slot.

#### The sitemap index: one row per page, one visit per page

Two bugs lived here, and both reported themselves as a network problem.

- **`build_sitemap_index` built its rows without `url`**, which is `TEXT NOT
  NULL`. Every `executemany` raised `NOT NULL constraint failed`, the per-page
  `except` swallowed it, and the weekly job logged `⚠️ Sitemap index rebuild
  returned 0 URLs — check network access`. On a fresh database it failed even
  earlier: `_migrate_from_old_tables` drops `getcomics_sitemap_pages` and
  nothing recreated it, so the first query raised `no such table`.
  `_ensure_urls_table` now recreates it — it holds nothing but HTTP cache
  hints, so losing it costs one unconditional refetch.
- **A sitemap row is keyed by the page URL**, and a scraped *entry* by
  `<page>#<slug>`, so the two never collide. The write is an **upsert, not
  `INSERT OR REPLACE`**: a single-comic page carries its title, issue number
  and `download_url` on that very row, and REPLACE deletes the row before
  re-inserting it, so a weekly refresh would throw away everything the scraper
  learned. `COALESCE` keeps what is there and fills only what is blank.
- **`lookup_series_urls` de-duplicates `full_url`.** It returns one row per
  *entry*, and a listing page holds many entries sharing one page — while the
  caller scrapes `full_url`. In the reported log all 20 candidate slots went to
  three distinct pages (8×, 7×, 5×), *per issue searched*, each behind a
  2-permit/1s rate limiter. That is most of the 9,408 s sweep, and the page
  actually holding the issue never got a slot.
  `scrape_and_score_candidate` already scores every entry on a page and returns
  the right one's links, so one visit is enough.

`_norm_series_key()` is the single copy of the expression stored in, and matched
against, `series_norm_norm`. Every writer has to agree with
`lookup_series_urls`'s `WHERE series_norm_norm = ?`; a row that disagrees is
indexed and then never found, which is what the sitemap insert also did.

#### The scrape index is a prefilter, never a verdict

`series_norm` says which series a row was *filed under*, not which series it
is. `search_getcomics_for_issue` indexes its live results with
`index_live_results(urls, series_norm=<the searched name>)`, and a search for
"52" returns every DC "New 52" collection: 458 of 473 rows under `52` were
Batgirl, Green Lantern and Batman trades (#777).

- **`try_scrape_index` scores every row it returns.** It used to have a first
  tier that matched the tag plus an issue number or range and returned a fixed
  50 without reading the title. The sweep re-scores whatever comes back, so
  that was probably not a wrong download — but an index hit is returned
  *instead of* searching live, so the real issue was never looked for, behind a
  log line saying ACCEPT. `_best_accepted_row` makes the same
  `score_getcomics_result` + `accept_result` call the sweep makes, and a range
  row is a FALLBACK there like anywhere else.
- **An entry is filed under the series its own title names**
  (`_entry_series_key`). The `series_norm` passed to `_scrape_url_to_index` is
  a hint for the whole page — the sitemap slug's guess or the searched name —
  and is kept only when the title opens with it (whole words,
  punctuation-blind, leading article ignored). `parse_result_title().name` is
  not a usable key: it keeps subtitles and empty parentheses.
- **`repair_series_tags()` re-files the old rows once**
  (`getcomics_series_tags_repaired_v1`), from the sweep and the scrape-index
  build, each in its own `try`. Not from `_ensure_urls_table`: request threads
  call that and the repair reads the whole table.
- `scrape_sitemap.py` calls the app's indexer. It carried a private copy that
  stamped the tag on every entry and slugified entry keys its own way.

Tests: `tests/mocked/test_getcomics_scrape_index_series.py`.

#### A rate-limited provider is stood down, not asked again

`core.download_utils` holds a per-provider cooldown
(`note_provider_rate_limited` / `provider_rate_limited` /
`clear_provider_cooldown`). The auto-retry policy backs off **one download**,
which is the wrong unit when a provider throttles the whole client: every queued
item hits the same wall and each schedules its own 60/300/900 s retries. A
reported log has 35 consecutive `MEGA download failed: Too many requests` against
just **4 distinct files**, 35 stack traces, and not one success.

- `models.mega.RATE_LIMIT_CODES` is the allowlist (-3, -4, -6, -14, -16) and
  raises `MegaRateLimited`. "File not found" and "Expired link" are about the
  file, not the client, and must stay out of it.
- `MegaRateLimited` subclasses `Exception` so every existing handler still
  works — which is why **its handler must come before the generic one**, or the
  cooldown never gets set.
- `select_download_url` moves a cooling provider to the **back**, not out: when
  it is the only link the post offers it is still better than nothing, and the
  downloader refuses it on arrival anyway.
- In memory and per-process, like the queue it guards. A cooldown lost on
  restart costs one wasted request; one that outlives the outage would strand a
  provider that has long since recovered.

#### A search that could not be asked is not "no results" (#914)

getcomics.org answers a burst of live searches with HTTP 429.
`search_getcomics` logged that and returned `[]`, and the sweep recorded the
issue as `no_results` (or `no_match`, when only some query variants got
through): 194 and 121 issues in one reported run, every night.

- **Every live-search request takes its turn at one pacer**
  (`models.getcomics._search_pacer`, `core/search_pacer.py`). The old
  `time.sleep(rate_limit)` sat inside each of three workers and spaced nothing
  across them. The pacer starts at one request a second, doubles its spacing
  on a 429 (cap 8s) and recovers after 20 clean responses. `rate_limit=` on
  `search_getcomics_for_issue` is ignored. The sitemap candidate scrapes and
  the background indexer still pace themselves; the report had 429s on `?s=`
  URLs only.
- **A 429, a 5xx and a dropped connection are retried** (`_fetch_search_page`,
  `SEARCH_MAX_ATTEMPTS`), after `Retry-After` when sent (capped), else
  `SEARCH_BACKOFF_SECONDS`. The wait is a hold on the pacer, so the other
  workers wait too. A challenge page that FlareSolverr could not clear is not
  retried.
- **Spent retries on a 429 stand the search down** for
  `SEARCH_COOLDOWN_SECONDS` through the provider cooldown
  (`SEARCH_PROVIDER`). Searches during it send nothing and fail at once, or a
  throttled sweep would spend a minute of backoff on each remaining issue. One
  WARNING on the transition; the per-search lines are DEBUG.
- **The answer says whether it was asked.** `search_getcomics` and the live
  tier of `search_getcomics_for_issue` return `SearchResults`, a list with
  `failed`, `rate_limited`, `failed_queries` and `total_queries`. The sweep and
  the simulation read it with `search_failure_detail(results)` **before**
  `results or []`, which swaps an empty answer for a plain list. Tests that
  mock the search with a plain list read as "not failed".
- **`OUTCOME_SEARCH_FAILED` replaces both `no_results` and `no_match`** when
  any query failed: a query that never ran may be the one that held the issue.
  It is not counted in "Not found" (`ITEM_FILTERS`, the `not_found` tally); it
  has its own chip and filter and stays in "Still missing". Nothing is stamped,
  so the next sweep searches again. The fallback sources still run.
- `/api/getcomics/search` answers 503 for a failed empty search, so the modal
  shows an error and not "no results".
- `tests/conftest.py` stubs `SearchPacer.wait_turn` and clears the cooldown
  around every test; `@pytest.mark.real_pacing` opts back in.

Tests: `tests/unit/test_search_pacer.py`,
`tests/mocked/test_getcomics_search_rate_limit.py`, and the `search_failed`
cases in `tests/unit/test_download_run_hooks.py`,
`tests/integration/test_download_runs.py`,
`tests/routes/test_downloads_simulation.py` and
`tests/routes/test_downloads_routes.py`.

## GetComics Search Scoring System

The GetComics download detection uses a scoring system in `models/getcomics.py` (`score_getcomics_result`) to match search results against wanted issues.

### A Result Needs Evidence for the Issue

A title that names neither the wanted issue nor a range holding it is capped
below `ACCEPT_THRESHOLD` in `score_comic`, whatever else it scores (#729).
"Empyre" used to reach 45 on series name + tightness and was a "direct match"
for every missing issue of Empyre. The cap is in `score_comic` because the
sweep, its year-refined pass, the simulation, the sitemap candidates and the
scrape-index tier have no shared call site. Usenet and DC++ additionally
require `issue_matched` themselves and get no exception.

- **The one exception is `_is_unnumbered_oneshot`**: wanted issue is #1, the
  title carries the issue's or the volume's year, and the title is nothing but
  the series name and that year. Each condition closes a way the bug got in;
  do not relax one to rescue a single title.
- **`_strip_site_suffix` removes the trailing " – GetComics" and nothing
  else.** `scrape_and_score_candidate` used to cut at the *first* dash, so
  "Astonishing X-Men – Infinity Comic #5 – 7" was scored as "Astonishing
  X-Men" and a pack "#1 – 80" as issue #1. That, not the scorer, manufactured
  the bare titles. The scrape indexer still has its own first-dash split; its
  titles feed `_slugify_entry_title`, so it was left alone and its rows are
  held back by the cap.
- **Only text before the issue marker names the series** (`_score_remaining`).
  "Green Lantern Corps #0 – 37 + Annual" is not Green Lantern: a keyword after
  the number is an add-on to the run. A range under another series' name is
  rejected outright, like an arc. A leading "Vol. N" is a volume marker, not
  other-series text.

Tests: `tests/mocked/test_getcomics_issue_evidence.py`.

### Range Pack Handling

Ranges are handled differently based on whether they're same-series or different-series:

| Scenario | Result | Score |
|----------|--------|-------|
| Same-series range ending on target (e.g., "Batman #1-12" searching for #12) | FALLBACK | 39 |
| Same-series range containing target (e.g., "Batman #1-12" searching for #5) | FALLBACK | 39 |
| Different-series range ending on target (e.g., "Court of Owls #1-5" searching for #5) | REJECT | -100 |
| Different-series range containing target (e.g., "Court of Owls #1-5" searching for #3) | REJECT | -100 |
| Same-series range with annuals added on (e.g., "Batman #1-50 + Annuals" searching for #50) | FALLBACK | 20 |
| Annual-series range containing target (e.g., "Batman Annual #1-5" searching regular #2) | REJECT | -100 |
| Range naming another volume (e.g., "Wolverine Vol. 2 #1-189" searching Vol. 3 #2) | REJECT | -100 |
| Range dated outside the wanted run (e.g., "30 Days of Night #1-6 (2017-2018)" for the 2012 series) | REJECT | -100 |

Same-series ranges get FALLBACK because the issues ARE the main series issues. Arc/different-series ranges get REJECT because arcs have their own internal issue numbering separate from the main series — and so do annuals and quarterlies. A publication type joined to an issue run by `+`/`&` is an add-on to that run, not a sub-series (`_is_publication_addon`).

> **FALLBACK is a score, not a download.** Automated downloads take a pack only
> when **Download Packs** is on (`download_packs` in `user_preferences`, off by
> default, read through `core.config.is_download_packs_enabled()`). A pack is
> anything covering more than one issue, decided by
> `models.getcomics.is_pack_download()` on the part that would be downloaded:
> a range post, or a range part of a split post. A split post's single-issue
> part is *not* a pack even when the post title is a range (Ginseng Roots #11 in
> "#1-12"). The gate is repeated in four places with no shared choke point:
> the sweep (`app.scheduled_getcomics_download`), the simulation
> (`routes/downloads._run_wanted_simulation`) and both
> `try_download_for_issue` (`models/usenet.py`, `models/dcpp.py`). A skipped
> pack reports `status: "pack_skipped"` and records no range. Manual grabs are
> never gated: the search window marks packs, so picking one is a choice.

### Wrong Results the Gate Rejects (#730)

All of these are in `score_comic`, for the same reason as the issue-evidence
cap: there is no shared call site. Tests:
`tests/mocked/test_getcomics_wrong_result_gates.py`.

- **A penalised pack is not a fallback.** `FALLBACK_MIN` is 0, so the -40
  volume mismatch was cancelled by name + range points and landed on exactly
  0: one wanted Wolverine Vol. 3 issue queued the 189-issue Vol. 2 pack. A
  range that names another volume, or whose date fits neither the issue nor
  the volume (`_score_year`'s `year_mismatch`), is -100. A single issue keeps
  the plain penalty.
- **A pack's `(2001-2008)` span matches any issue year inside it**
  (`_year_in_title_span`), not only its two ends. Without that the rule above
  would reject every long run for a mid-run issue on the reading-list path,
  which has no volume year. With no volume year a pack dated one year off is
  penalised but kept (cover date against store date).
- **A pack whose span opens before the wanted volume began is -100** (#858,
  `_span_starts_before_volume`). The span rule above made "Marvel Adventures –
  Spider-Man #1 – 61 (2005-2010)" a year match for the 2010 series' #1, tying
  with the real pack, because one run ended the year the next began. It asks
  nothing about "#1": a run cannot predate its own series. One year of
  tolerance, range titles only, and only with a volume year, so the
  reading-list path is untouched.
- **The best FALLBACK wins** (`better_fallback`, used by the sweep, the
  simulation, Usenet and DC++). All four kept the first one, so a pack that
  barely qualified beat a clean one later in the list.
- **An undated title is capped below ACCEPT for a back-catalogue issue**
  (`_is_undated_back_issue`: wanted year older than last year). "Amazing
  Fantasy #15" scored 75 for the 2004 series and was the 2012 reprint. Undated
  posts are listing entries for new releases, so a current issue still
  downloads; an issue with no known year is never held back. The year is read
  from the text after the series name, so "Spider-Man 2099" is not a date.
- **A number between the name and the issue marker is part of the name**
  (`_NAME_NUMBER` in `_score_remaining`): "Spider-Man 2099 #1" is not
  Spider-Man. It runs before the pure-range test, which reads "2099 #1
  (2015)" as nothing but numbers. A leading number equal to the wanted issue's
  or volume's year is a date ("Flash Gordon 2024 #1").
- **A `:` subtitle is an arc, like a dash** (`_classify_remaining`). "Empyre –
  Captain America #1 – 3" was already -100 and "Empyre: Avengers #1 – 3" was a
  fallback. A series whose own name holds the colon matches whole first.
- **A title that names an issue is that issue** (`_named_issue`: an explicit
  `#N`, else a bare number opening the text after the series name). The
  standalone-number tier of `_score_issue` searches the whole title, so
  "Filthy Lambs 001 (2026) (2 covers)" was downloaded as #2, and the mismatch
  penalty never ran because the issue already counted as matched. The
  standalone tier is now skipped when the named issue is another number; a
  range is exempt. Tests: `TestNumberAfterTheIssueIsNotTheIssue`.
- **Fan-made, unofficial and bootleg editions are -100** (`_UNOFFICIAL_MARKER`),
  read from the text after the series name.
- Not covered: a limit on pack size.

### An Undated Title Never Beats the Dated Release (#876)

Wanted ComicTitle (2026) #5, a Usenet result set held `ComicTitle 05` and
`ComicTitle 005 [2026] [Digital] [F] [Shan-Empire]`. The undated one scored 65,
the real release 60, and another volume's #5 was filed and tagged as the 2026
issue. The back-catalogue cap above does not help: the wanted issue is current.
Tests: `tests/mocked/test_getcomics_undated_release.py`.

- **No year costs 10 in both branches of `_score_year`.** It cost 10 with only
  an issue year and nothing once a volume year was known, which is every
  mapped series. It stays a penalty, not a cap: GetComics lists new releases
  undated and those must still download.
- **Bracketed groups after the year group are release tags, not title words**
  (`_strip_release_tags`, tightness only). Only groups *after* a group holding
  a year: text outside brackets and a group before the year still count, so a
  wrong year is still an extra word and is not rescued by its tags. The
  volume's start year is an expected word like the issue's.
- **`search_criteria` converts years to int** (`_as_year`). A year passed as
  `"2026"` never equalled one read from a title and lost the +20.
- **Usenet and DC++ pick their ACCEPT with `better_accept`**: a result with
  `year_matched` beats one without, whatever the scores. That is the
  guarantee; the two scoring fixes only make the scores agree with it most of
  the time. `year_matched` is on `ComicScore` and reached through
  `score_result()`, which `score_getcomics_result` wraps. The GetComics sweep
  and the simulation do not use it: they have the year-refined second search
  for an ambiguous result set.

### A Collected Series Needs a Collected Title (#730)

A trade/hardcover series has "issues" that are volumes. "Laura Kinney –
Wolverine #2 (2025)", the single, scored 95 for volume 2 of the trade series,
and the real volume ("… Vol. 2 – My So-Called Perfect Life (TPB)") scored -40,
so the series could only ever download the wrong thing.

- **`collected_series` is asked of the series, never guessed from the title**:
  `helpers.collection.is_collected_series(series_name, issues)`, the filer's
  own test, computed once per series by the sweep and the simulation and
  passed down to `score_getcomics_result`, `search_getcomics_for_issue` (the
  scrape-index and sitemap tiers answer *instead of* a live search, so they
  must reject the single too), Usenet and DC++. `None` means not known and
  scores as single issues: reading-list items and the manual search.
- **`score_comic` dispatches.** `_score_collected_title` reads a title with a
  collected marker ("Vol. N", "vN", "Book N", or a format word); everything
  else goes to `_score_issue_title`, and for a collected series a result that
  matched an issue number or a range there is -100. The unnumbered one-shot
  rule is the only way through without a marker.
- **The volume number is the issue number**, and a format word with no number
  is only ever #1, with the wanted year. Text between the series name and the
  marker is another book; the subtitle after it is ignored. A run of volumes
  ("Vol. 1 – 9") is refused: nothing downstream can split it.
- **`is_collected_series` also counts an issue named only for its format**
  ("TPB", "TPB/HC"), which is how ComicVine names a one-volume trade's only
  issue. The filer shares the function, so such a series now reads a `v01`
  filename marker as the number too. That only adds matches.
- **And an issue Metron named for its series** (#856): Metron's issue name is
  the series, the series type's format, the year and the number ("The Power
  Fantasy TPB (2025) #3"), and the stored series name carries no format. The
  series scored as singles, so the 2024 single #3 was downloaded as trade
  volume 3 and downloaded again when deleted. The format must sit directly
  before the "(year) #n" that ends the name (`_SERIES_FORMAT_ISSUE_NAME`); a
  single there is "Series (2024) #3". No series type is stored, which is why
  this reads the name. A single already filed as a volume still reads as
  owned: nothing in its name says otherwise, so the user deletes it.
- DC++'s `_normalize_hub_title` drops the `vN` token before scoring, so a
  collected series finds nothing there rather than the single. Not fixed.

### Variant Keywords

Every keyword also matches its plural ("Annuals", "TPBs", "Quarterlies",
"Omnibuses"): build patterns with `_keyword_pattern()`, never `re.escape(kw)`
alone and **never a hand-rolled `s?`**. That spelling silently covers the
regular plurals and misses "omnibuses" and "galleries", which is worse than
missing all of them — the keyword still matches in the places that *do* know
the plural, so the pack is scored as a matched variant while
`parse_result_title` fails to flag it as a format, and the range-pack rejection
in `score_comic` never fires. "Batman Omnibuses #1-3" then becomes a fallback
for regular Batman #2.

### Sub-series Detection

1. **Variants** (Annual, TPB, Quarterly, etc.): Publication variants, penalized unless the variant keyword is in `SEARCH_VARIANTS` config
2. **Arcs** (Batman - Court of Owls): Story arcs with dash notation ("-"), always penalized - arc issue numbering is different from main series
3. **Sequels** (Season Two, Volume 3, Book 4, Part X, Chapter X): Sequel keywords from `SEQUEL_KEYWORDS` config, detected as arc-type sub-series
4. **Different Series** (Batman Inc, Flash Gordon): Series with remaining text that isn't variant, arc, or sequel, penalized

### "The" Prefix Handling

The swap logic allows matching "The Flash" with "Flash" for series flexibility. However, if a search uses "The " prefix and the result doesn't (or vice versa), it's treated as a different series to prevent false matches.

### `&` Is the Word "and" in the Loose Match

`_strip_loose_prefix` retries a series holding `&` with it spelled "and". Each
strict form in `_score_series_match` normalizes one kind of punctuation, and
the loose key turned `&` into a space but kept the word, so "Deadpool &
Wolverine: WWIII" scored 0 against "Deadpool and Wolverine – WWIII #2 (2024)".
Only the series is respelled: a title's "and" is never dropped against a
series that has no `&`.

### Crossover Detection

Crossover keywords (`CROSSOVER_KEYWORDS` config) identify mashup/crossover series names where a year-like number is followed by a crossover separator:

```
meets, vs, versus, x-over, crossover
```

Examples: "Batman '66 Meets Steed and Mrs Peel", "Batman 1984 Meets Spider-Man". When the remaining text after the series name starts with a year-like number followed by a crossover keyword, the result is marked as a different series (not a variant of the base series).
