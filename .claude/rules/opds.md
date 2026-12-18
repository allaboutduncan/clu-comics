---
paths:
  - "routes/opds.py"
  - "templates/opds_feed.xml"
  - "core/comic_pages.py"
  - "core/issue_lookup.py"
  - "routes/reading.py"
  - "routes/api_v1.py"
---

# OPDS feeds, page streaming and the page helper

### OPDS

`routes/opds.py` serves OPDS 1.2 feeds with the Page Streaming Extension
(OPDS-PSE 1.2, #839). A reader app sends HTTP Basic or a per-user Bearer token
on every request and holds no session.

Things that look arbitrary and are not:

- **Every link in a feed points back under `/opds`.** `/opds` is the only
  prefix whose requests are authenticated by `_opds_auth`; everything else sits
  behind the session login gate (`routes/auth.py` `_EXEMPT_PREFIXES`). Feeds
  once linked to `/api/download`, `/api/thumbnail` and `/api/folder-thumbnail`,
  so with login required an app could browse and was then refused every
  download and cover. Nothing caught it, because the test app stubs those
  routes. `TestFeedLinksAreFetchable` follows the links with the credential
  that fetched the feed; keep a test of that shape for any new link.
- **Files are addressed by `file_index.id`, never by path**, through
  `core.issue_lookup.authorized_file_row`. A forbidden id is a 404, the same as
  an unknown one, and a directory row's id never resolves. A file on disk that
  is not indexed yet is listed by title with no links. Ids do not survive an
  index rebuild; that is fine because every feed is built fresh, but never
  store one.
- **Bearer is checked before Basic and uses the token API's throttle scope and
  key** (`SCOPE_TOKEN`, `token_account_key`), so a guessed token counts against
  the token and not against an account name. Implicit-owner mode asks for
  nothing, as before.
- **`{pageNumber}` is zero-based and `pse:lastRead` is one-based.** That is the
  spec, not a mistake, and one-based is also how `reading_positions` stores a
  position, so it is passed through unchanged (clamped to the page count).
- **The stream placeholders are appended after `url_for`.** `url_for` would
  percent-encode the braces a reader has to find. The template escapes the `&`.
- **A streamed page is JPEG, PNG or GIF.** The spec allows nothing else, so a
  WebP or BMP page is re-encoded (`PSE_IMAGE_TYPES`). `width` shrinks a wider
  page and never enlarges one; an unfilled `{maxWidth}` means "as it is".
- **Fetching a page records no position.** Reader apps fetch ahead of the page
  on screen, so a fetch does not say where the reader is, and a guessed
  position would be handed back to the app as `pse:lastRead`. Position is
  written only by CLU's reader and `PUT /api/v1/progress`.
- **Finishing an issue is inferred from the fetches** (`core/opds_completion.py`,
  called by `stream` through `_note_stream_fetch`), because OPDS gives an app
  no way to report it. Two tests, both needed: a page at or past the web
  reader's finish line was fetched (`hasFinishedCurrentComic` in `reader.js`:
  second-to-last page from 10 pages up, else the last), and the pages leading
  up to it arrived a page turn at a time (of the last `TAIL_PAGES`, ordered by
  when each last arrived, `REQUIRED_GAPS` gaps of `MIN_SECONDS_PER_PAGE` or
  more). Without the second, an app caching issues for offline reading marks
  every one of them read. **Only gaps between tail pages count, never time
  since the issue was opened**: the first version divided elapsed time by
  pages fetched, so three pages read and an offline grab an hour later was a
  read, and so was a jump to the last page. Two gaps, because one re-request
  after a grab makes one. Prefetching makes it fire a few pages early, which
  is wanted: the last pages are usually ads and letters. It errs toward
  missing a read (a resume inside the app's prefetch of the end, an app that
  pages from its own cache). A failed pace test is retried on a later fetch
  past the line.
  - It writes what the web reader writes for a finished comic (the read with
    its ComicInfo credits, the user's stats caches, the bookmark), and
    **nothing invented**: no reading session, no time spent, no Metron
    scrobble (a wrong one cannot be taken back).
  - An issue already read is left alone, so re-reading does not move its date.
  - The tracker is in memory (single worker), keyed on user and path, expires
    after `ENTRY_TTL_SECONDS` and is capped. A restart loses one issue's
    evidence.
  - The tracker reports a finish once, so `_note_stream_fetch` hands it back
    (`opds_completion.retry`) when the read could not be written: a busy
    database must not lose a finished issue. `mark_issue_read` logs the INFO
    line; the route adds none.
  - It runs after the page is read and never fails the response. The
    `OPDS_MARK_READ` setting (on by default, Settings > OPDS Reader Apps)
    turns it off.
- **`pse:count` is required on every stream link, so the count is stored**
  (`file_index.page_count`, NULL until counted). A feed counts the files that
  have none inside a time budget (`PAGE_COUNT_BUDGET_SECONDS`): pages are
  counted with no connection open and written in one short transaction. Files
  past the budget are listed without a stream link and counted by a later
  request. Nothing clears the count when a comic is rewritten; instead every
  route that lists an archive's pages corrects it (`note_page_count`), and the
  stream always validates against the real listing, so a stale count costs one
  404 and never a wrong page.
- **Feeds are paged** (`OPDS_PAGE_SIZE`, `?page=` from 1, `rel="next"` /
  `"previous"` / `"first"`, plus the `opensearch:` totals). The list is cut to
  one page *before* ids, page counts and positions are looked up, so paging is
  also what bounds the archive opens of a first listing. Page 1 carries no
  `page` argument, so it has one URL. A page past the end is an empty feed.
- **Search is the metadata browser's search** (`metadata_browse(axis='issue',
  filters={'search': q})`): file name, series and title, with folder grants
  applied in SQL, so nothing is dropped after the page is cut and the total is
  the user's own. It therefore lists `.cbz`/`.cbr` only, like that browser. A
  query under `MIN_SEARCH_LENGTH` is an empty feed, not an error. Every feed
  links to `/opds/opensearch.xml`; its `{searchTerms}` placeholder is appended
  after `url_for` for the same reason as the stream's.
- **Publishers, series and issues come from ComicInfo, not folders**
  (`/opds/publishers` → `/opds/series?publisher=` → `/opds/issues?series=`,
  all over `metadata_browse`, the query behind the web library). So they list
  `.cbz`/`.cbr` only, a CBR has no metadata until it is converted (the scanner
  reads zips), and series are grouped on `(ci_series, ci_publisher,
  ci_volume)`, so "Batman" 1940 and 2016 are two entries
  (`series_title`: `Batman (2016)` for a year, `Batman Vol. 3` otherwise).
  The series link carries all three, **the volume even when it is blank**: a
  blank `volume` lists the files that have none, and a missing one lists every
  volume (`'volume' in request.args`, never truthiness). `/library` and
  `/api/v1/library/issues` read it the same way. An issue entry is titled
  `Series #Number: Title` from the stored `<Number>` verbatim (a blank number
  is left out, never a bare `#`). Folder browse still lists everything and titles by file name.
  Search results use the same entry builder, so a tagged result is titled from
  its ComicInfo too.
- **`file_index.ci_summary` follows `ci_provider`'s contract**: NULL = not read
  yet, `''` = read and there is none. The NULL puts an already-scanned comic
  into the idle id backfill (`get_files_needing_metronid_backfill`), so an
  existing library fills in on its own, one archive read per comic, at the
  scanner's lowest priority. `update_file_index_from_comicinfo` writes it with
  `COALESCE`: a dict that does not name a Summary says nothing about the one a
  merge kept in the archive. It is rendered as `<summary type="text">`, escaped
  by the template; never mark it safe.
- **On the Stack is `core.database.get_stack_items`**, the one merge of the
  two sources (subscribed series, bookmarked reading lists), de-duplicated by
  file and sorted most recently read first. `app.api_on_the_stack`, the test
  app's stand-in for it and `/opds/on-the-stack` all call it; the merge used to
  live in `app.py` with a hand-kept copy in `tests/routes/conftest.py`. Callers
  apply the user's folder grants themselves, on `file_path`. The feed is capped
  at `STACK_LIMIT`, like the web's full-page view.
- **Reading lists are shared, their contents are per viewer**
  (`/opds/reading-lists` → `/opds/reading-lists/<id>`). Every user sees every
  list, as on the Reading Lists page (`get_reading_lists_page`, newest first);
  the read count is the viewer's own. A list's feed follows the list's own
  order and leaves out an entry with no file (a reader app has nothing to
  open; the list's "N in library" count is where gaps show), an entry in a
  folder the user cannot read, and a second entry for the same file (two Atom
  entries would share an id). `manual_override_path` wins over
  `matched_file_path`, as everywhere else. A list's cover is the first of its
  covers the user may read, because `/opds/cover` would 404 on the others.
  Titles come from the list entry's series and number, not from ComicInfo. The
  feeds are read-only: no tags, sort options or bookmarking.
- **`/opds/to-read` is the Want to Read list** (issues and folders the user
  marked), and is titled that way. It does not list bookmarked reading lists;
  their next unread issue is on the stack.
- **The to-read feed applies folder grants.** A list can name something the
  user has since lost access to, and its name is not shown either. A library
  grant with no folder picks grants nothing.
- **`/opds/folder-art` shares its body with `/api/folder-thumbnail`**
  (`routes.collection._serve_folder_art`) so the confinement cannot drift, and
  first requires a library path: the shared check also admits WATCH, TARGET and
  the system temp directory.
- **`/opds/cover/<id>` only serves from `core/thumbnail_cache.py`.** A missing
  or stale thumbnail is regenerated in the request, because a reader app shows
  the image it is given and does not poll a placeholder as the web grid does.
  See `thumbnails.md` for the cache's own rules.

### The page helper

`core/comic_pages.py` is the one owner of *which archive entries are pages and
in what order* (`list_pages`, `read_page`, `page_entries`). The web reader
(`/api/read/...`), the OPDS stream and the token API (`/api/v1/issue/<id>/pages`
and `/page/<n>`) all number pages through it, so page N is the same image
everywhere. That logic used to be pasted into three route bodies, and the token
API's cover sorted differently from the reader.

- Listings are cached in process, keyed on the path and invalidated by mtime
  and size, so a prefetching client does not re-read the archive's directory
  per page. It relies on gunicorn's single worker.
- A `.cbr` page is read with `rarfile` first and falls back to the command-line
  tools; the archive is closed before a tool opens it.
- The web reader keeps answering a failure with `error.svg` and a 200 (it is an
  `<img>` src). OPDS and the token API answer with real status codes.
- `core/thumbnail_cache.py` still picks its cover with its own lexical sort.
  Changing it would change covers already cached on every install; leave it.

Tests: `tests/routes/test_opds_streaming.py`, `tests/unit/test_opds_completion.py`,
`tests/unit/test_opds_mark_read_wiring.py`, `tests/routes/test_opds_search.py`,
`tests/routes/test_opds_navigation.py`, `tests/routes/test_opds_user_lists.py`,
`tests/routes/test_opds_reading_lists.py`, `TestSummaryColumn` in
`tests/integration/test_database_file_index.py`, `tests/unit/test_comic_pages.py`,
`tests/routes/test_reader_page_routes.py`, `TestPages` in
`tests/routes/test_api_v1.py`.
