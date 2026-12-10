# OPDS: mark an issue read when it is finished in a reader app

## Intent

Someone who reads an issue to the end in an OPDS app should find it marked read
in CLU, as if they had finished it in CLU's own reader. OPDS has no way for an
app to report progress, so completion is inferred from page-stream fetches.

This reverses, for completion only, the #890 rule that a streamed page records
nothing. Position is still never inferred (decided 2026-12-10: skipped for now).

## Goals

- An issue streamed to its finish line is marked read for the requesting user.
- The finish line is the web reader's (`hasFinishedCurrentComic` in
  `static/js/reader.js`): 10 pages or more, the second-to-last page; fewer, the
  last page. Because apps fetch ahead, this fires a few pages early. That is
  wanted: trailing pages are often ads and letters.
- An app caching a whole issue for offline reading does not mark it read.

## Non-goals

- No reading position, resume prompt or `pse:lastRead` change.
- No Metron scrobble for an inferred read.
- No reading session or time-spent figure invented from fetches.

## Anti-goals

- Marking issues read that nobody read (bulk caching, cover/first-page probes).
- A database write, or an archive read beyond the page itself, on every fetch.

## Approaches

1. **Finish line plus a bulk-grab check (chosen).** Mark read when a page at or
   past the finish line is streamed, unless the fetches look like a bulk grab.
   Misses a reader who opens two pages from the end and closes at once.
2. **Finish line only.** Most eager, no pacing logic, but an offline-caching
   app silently marks everything it caches. Rejected for that.
3. **Write fetches into `reading_positions`.** Rejected earlier: prefetch would
   move bookmarks and feed the guess back to the app.

Chosen by the user: option 1, erring eager.

## Design

- **`core/opds_completion.py`** (new, no Flask imports, unit-testable):
  an in-memory tracker keyed `(user_id, path)` holding first-fetch time, the
  set of distinct pages fetched and a "decided" flag. `note_fetch(user_id,
  path, page, page_count, now)` returns True exactly once, when:
  - `page` (zero-based) is at or past the finish line for `page_count`, and
  - the fetches are not a bulk grab. As built (changed after the branch
    review): of the last 6 pages up to the fetched one, ordered by when each
    last arrived, at least 2 gaps are 4s or longer. The first version divided
    time since the first fetch by pages fetched, which counted idle time as
    reading: three pages read and an offline grab an hour later was a read.
    And
  - it has not already returned True for this key.
  A failed pace test is not final: a later finish-line fetch re-tests it.
  `retry(user_id, path)` hands a finish back when the read could not be
  written.
  Entries expire after a few hours and the map is size-capped; a lock guards
  it (8 gunicorn threads; the single worker is what makes in-memory valid).
- **`routes/opds.py` `stream`**: after a page is read successfully, if the
  setting is on, call `note_fetch`. On True, and only if the issue is not
  already read for this user, do the web reader's bookkeeping: `mark_issue_read`
  with the ComicInfo credits (`.cbz` only, as `/api/mark-comic-read` does),
  `clear_stats_cache_prefix` for the user, `delete_reading_position`. A failure
  here is logged and never fails the page response. One INFO line per issue
  marked; nothing logged per fetch.
- **Setting**: `OPDS_MARK_READ` in `SETTINGS_SCHEMA` (bool, default on), read
  per call, with a toggle on the config page next to the other OPDS/reader
  options.
- **Already-read issues are left alone**, so a re-read does not move `read_at`.
- **Implicit-owner mode** uses the same resolved user id as every other OPDS
  read.

## Left to the builder

- Exact pace constant, expiry and cap.
- Whether the ComicInfo-credits lookup is shared with `/api/mark-comic-read`
  through a small helper (preferred) or repeated.
- Where the toggle sits on the config page.

## Tests and docs

- `tests/unit/test_opds_completion.py`: finish line for short and long issues,
  bulk grab not marked, paced read marked once, late re-test after a failed
  pace test, expiry, per-user isolation.
- `tests/routes/test_opds_streaming.py`: paced stream marks read and clears the
  bookmark; bulk stream does not; setting off does nothing; already-read
  untouched; a mark failure still serves the page.
- `.claude/rules/opds.md`: replace "Fetching a page records nothing" with the
  new rule and its reasons. `tests/unit/test_settings.py` covers the new key.
