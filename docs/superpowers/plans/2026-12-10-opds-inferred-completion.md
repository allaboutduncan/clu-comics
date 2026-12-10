# OPDS Inferred Completion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Mark an issue read for the requesting user when an OPDS reader app streams it to the finish line at a reading pace.

**Architecture:** A pure in-memory tracker in `core/opds_completion.py` decides, per `(user_id, path)`, when a stream fetch means "finished". `routes/opds.py` `stream` calls it after serving a page and, on a yes, does the web reader's mark-read bookkeeping. A schema setting turns it off.

**Tech Stack:** Flask blueprint, SQLite via `core.database`, pytest (`pytest -n auto -q`).

**Spec:** `docs/superpowers/specs/2026-12-10-opds-inferred-completion-design.md`

## Global Constraints

- Finish line is the web reader's (`hasFinishedCurrentComic`, `static/js/reader.js:335`): `page_count >= 10` → zero-based index `page_count - 2`; otherwise `page_count - 1`.
- No reading position, reading session, time spent or Metron scrobble is written for an inferred read.
- No database access and no extra archive read on a fetch that does not cross the finish line.
- A failure while marking never changes the page response.
- Logging: one INFO line per issue marked; nothing per fetch.
- Settings are read per call through `core.settings.get_bool`; never into a module constant.
- Do not edit `api.py`. New DB code uses `db_conn()` or existing helpers. Never a function-local import of a name the function reads earlier.
- Start on a branch (`opds-inferred-completion`), not `main`. Commit steps below are the plan's; ask the user before the first commit if they have not said to commit.
- Before finishing: `pytest -n auto -q` at 100% pass.

## Review Focus

1. **Two threads fetch finish-line pages at once** (apps fetch in parallel): the issue is marked once. → Task 1 test `test_concurrent_finish_returns_true_once`.
2. **Unknown page count** (`page_count` 0 or None): never marks, never raises. → Task 1 test `test_no_page_count_never_marks`.
3. **A `.cbr` (no ComicInfo reader)**: marked read with empty credits, no error. → Task 2 test `test_credits_for_a_non_zip_are_empty`, Task 3 covers via helper.
4. **Bulk grab then a real read hours later**: the earlier grab's entry has expired, so the real read is judged on its own fetches. → Task 1 test `test_expired_entry_starts_fresh`.
5. **App re-requests the same page** (retries, width changes): repeats do not count as extra distinct pages and do not stall the pace test. → Task 1 test `test_repeat_fetches_count_once`.

---

### Task 1: The tracker

**Files:**
- Create: `core/opds_completion.py`
- Test: `tests/unit/test_opds_completion.py`

**Interfaces:**
- Produces:
  - `MIN_SECONDS_PER_PAGE = 2.0`, `ENTRY_TTL_SECONDS = 6 * 3600`, `MAX_ENTRIES = 2000` (module constants; tests patch them)
  - `finish_index(page_count) -> int | None` — zero-based finish-line page; `None` when `page_count` is falsy or < 1
  - `note_fetch(user_id, path, page, page_count, now=None) -> bool` — `now` defaults to `time.monotonic()`. True exactly once per live entry
  - `reset()` — clears the map (tests)

- [ ] **Step 1: Write the failing tests**

```python
from core import opds_completion as oc

@pytest.fixture(autouse=True)
def _clean():
    oc.reset(); yield; oc.reset()

def test_finish_index():
    assert oc.finish_index(22) == 20
    assert oc.finish_index(10) == 8
    assert oc.finish_index(9) == 8
    assert oc.finish_index(1) == 0
    assert oc.finish_index(0) is None and oc.finish_index(None) is None

def test_paced_read_marks_once():
    for p in range(21):                      # pages 0..20, 10s apart
        got = oc.note_fetch(1, "/a.cbz", p, 22, now=p * 10.0)
        assert got is (p == 20)
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=300.0) is False

def test_bulk_grab_is_not_marked():
    assert not any(oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1) for p in range(22))

def test_failed_pace_is_retested_on_a_later_finish_fetch():
    for p in range(22):
        oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1)
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=120.0) is True   # 120s / 22 pages

def test_before_the_finish_line_never_marks():
    assert not any(oc.note_fetch(1, "/a.cbz", p, 22, now=p * 60.0) for p in range(20))

def test_repeat_fetches_count_once():
    for _ in range(50):
        oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    assert oc.note_fetch(1, "/a.cbz", 20, 22, now=5.0) is True     # 2 distinct pages, 5s

def test_users_and_paths_are_separate():
    oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    assert oc.note_fetch(2, "/a.cbz", 20, 22, now=100.0) is False  # user 2: 1 page, 0s elapsed
    assert oc.note_fetch(1, "/b.cbz", 20, 22, now=100.0) is False

def test_no_page_count_never_marks():
    assert oc.note_fetch(1, "/a.cbz", 5, 0, now=0.0) is False
    assert oc.note_fetch(1, "/a.cbz", 5, None, now=99.0) is False

def test_expired_entry_starts_fresh():
    for p in range(22):
        oc.note_fetch(1, "/a.cbz", p, 22, now=p * 0.1)
    later = oc.ENTRY_TTL_SECONDS + 10.0
    assert oc.note_fetch(1, "/a.cbz", 21, 22, now=later) is False  # fresh entry, 0s elapsed

def test_map_is_capped(monkeypatch):
    monkeypatch.setattr(oc, "MAX_ENTRIES", 3)
    for i in range(10):
        oc.note_fetch(1, f"/{i}.cbz", 0, 22, now=float(i))
    assert len(oc._entries) <= 3

def test_concurrent_finish_returns_true_once():
    oc.note_fetch(1, "/a.cbz", 0, 22, now=0.0)
    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(lambda p: oc.note_fetch(1, "/a.cbz", p, 22, now=100.0), [20, 21] * 8))
    assert got.count(True) == 1
```

- [ ] **Step 2: Run** `pytest tests/unit/test_opds_completion.py -q` — expect import failure.

- [ ] **Step 3: Implement `core/opds_completion.py`**

One module-level `threading.Lock` and a dict `_entries: {(user_id, path): entry}` where an entry holds `first` (time of first fetch), `last` (time of latest fetch), `pages` (set of ints) and `done` (bool). In `note_fetch`, under the lock: drop the entry if `now - last > ENTRY_TTL_SECONDS`; create if absent; add the page; if over `MAX_ENTRIES` evict the entries with the oldest `last`. Pace test: `(now - first) / len(pages) >= MIN_SECONDS_PER_PAGE`. Return True and set `done` only when not `done`, `page >= finish_index(page_count)` and the pace test passes. Read the constants at call time so tests can patch them. Module docstring states the rule and why it relies on gunicorn's single worker.

- [ ] **Step 4: Run** `pytest tests/unit/test_opds_completion.py -q` — expect all pass.

- [ ] **Step 5: Commit** `core/opds_completion.py`, `tests/unit/test_opds_completion.py` — "OPDS: tracker that infers a finished issue from stream fetches".

---

### Task 2: Shared ComicInfo credits helper

`/api/mark-comic-read` (`routes/reading.py:188-205`) reads the credits inline. The stream needs the same, so move it.

**Files:**
- Modify: `core/comicinfo.py` (add the helper)
- Modify: `routes/reading.py:188-205` (call it)
- Test: `tests/unit/test_comicinfo_read_credits.py` (new)

**Interfaces:**
- Produces: `core.comicinfo.read_credits(path) -> tuple[dict, dict | None]` — first item always has exactly the keys `writer`, `penciller`, `characters`, `publisher` (strings, `""` when absent), ready to `**` into `mark_issue_read`; second is the raw ComicInfo dict or `None`. Reads only an existing `.cbz`/`.zip`; any error is logged as a warning and yields empty credits.

- [ ] **Step 1: Write the failing tests**

```python
def test_credits_come_from_comicinfo(tmp_path):   # build a cbz with a ComicInfo.xml
    credits, info = read_credits(path)
    assert credits == {"writer": "Ann Nocenti", "penciller": "John Romita Jr.",
                       "characters": "Daredevil", "publisher": "Marvel"}
    assert info["Number"] == "250"

def test_credits_for_a_non_zip_are_empty(tmp_path):      # a .cbr path
    assert read_credits(cbr) == ({"writer": "", "penciller": "", "characters": "", "publisher": ""}, None)

def test_credits_for_a_missing_or_damaged_file_are_empty(tmp_path):
    ...same expected value for a missing path and for a .cbz of junk bytes
```

- [ ] **Step 2: Run** `pytest tests/unit/test_comicinfo_read_credits.py -q` — expect failure.
- [ ] **Step 3: Implement `read_credits`** and replace the inline block in `api_mark_comic_read` with `credits, comic_info = read_credits(comic_path)` and `mark_issue_read(comic_path, read_at, page_count, time_spent, **credits)`. The Metron scrobble below still uses `comic_info`.
- [ ] **Step 4: Run** `pytest tests/unit/test_comicinfo_read_credits.py tests/routes/test_reading_routes.py -q` — expect all pass.
- [ ] **Step 5: Commit** — "Share the ComicInfo credits lookup used when marking an issue read".

---

### Task 3: Setting, stream wiring, rule file

**Files:**
- Modify: `core/settings.py` (`SETTINGS_SCHEMA`)
- Modify: `routes/opds.py` (`stream`, line ~1084; module docstring lines ~36-39)
- Modify: `app.py:6257` area, `app.py:6566` area, `templates/config.html:953` area and `:2698` area (toggle, mirroring `flaresolverrEnabled`)
- Modify: `.claude/rules/opds.md` ("Fetching a page records nothing" bullet)
- Test: `tests/routes/test_opds_streaming.py`, `tests/unit/test_opds_mark_read_wiring.py` (new)

**Interfaces:**
- Consumes: `opds_completion.note_fetch(user_id, path, page, page_count) -> bool`; `comicinfo.read_credits(path)`; `core.database.is_issue_read(path)`, `mark_issue_read(...)`, `delete_reading_position(path)`, `clear_stats_cache_prefix`, `current_user_id`.
- Produces: setting `"OPDS_MARK_READ": _s("opds_mark_read", _B, True, "system")`; config form field / JSON key `opdsMarkRead`.

- [ ] **Step 1: Write the failing route tests** in `tests/routes/test_opds_streaming.py`, new `class TestInferredCompletion`. The fixture issue has 3 pages, so its finish line is page index 2. Add an autouse fixture that calls `opds_completion.reset()`.

```python
def _read_all(self, client, users, lib):
    return [client.get(f"/opds/stream/{lib.issue_id}", headers=users.reader,
                       query_string={"page": p}) for p in range(3)]

def test_a_paced_read_marks_the_issue_read(...):
    monkeypatch.setattr(opds_completion, "MIN_SECONDS_PER_PAGE", 0)
    save_reading_position(lib.issue, 2, 3, user_id=users.reader_id)
    assert all(r.status_code == 200 for r in self._read_all(...))
    assert is_issue_read(lib.issue, user_id=users.reader_id)
    assert not is_issue_read(lib.issue, user_id=users.owner_id)
    assert get_reading_position(lib.issue, user_id=users.reader_id) is None

def test_a_bulk_grab_marks_nothing(...):            # default pace constant
    self._read_all(...); assert not is_issue_read(lib.issue, user_id=users.reader_id)

def test_stopping_short_marks_nothing(...):         # pace 0, pages 0 and 1 only

def test_the_setting_turns_it_off(...):             # pace 0, set_setting("OPDS_MARK_READ", False) + invalidate the settings cache

def test_an_issue_already_read_keeps_its_date(...): # mark_issue_read(read_at="2020-01-01T00:00:00"), pace 0, read all; read date unchanged

def test_a_marking_failure_still_serves_the_page(...):
    # pace 0, monkeypatch routes.opds.mark_issue_read to raise; every response is 200 with the page bytes
```

Rename `TestStream.test_fetching_pages_records_no_progress` to `test_fetching_pages_records_no_position` and keep its assertion (position stays None; default pace means nothing is marked either).

- [ ] **Step 2: Run** `pytest tests/routes/test_opds_streaming.py -q` — expect the new tests to fail.

- [ ] **Step 3: Add the setting** to `SETTINGS_SCHEMA` with a comment: on by default, OPDS has no progress report so completion is inferred.

- [ ] **Step 4: Wire `stream`.** Import the names at module top. After `read_page` and `note_page_count` succeed (page count taken from the same `comic_pages.page_count(path)` call, computed once), call a new module function `_note_stream_fetch(path, page, page_count)`:
  - return unless `get_bool("OPDS_MARK_READ")`;
  - return unless `opds_completion.note_fetch(current_user_id(), path, page, page_count)`;
  - return if `is_issue_read(path)`;
  - `credits, _ = read_credits(path)`; `mark_issue_read(path, page_count=page_count, **credits)`; `clear_stats_cache_prefix(f"u{current_user_id()}:")`; `delete_reading_position(path)`; one `app_logger.info` naming the path;
  - the whole body in `try/except Exception` that logs a warning and returns.
  Update the module docstring lines that say position/progress is written only by the reader and `PUT /api/v1/progress`: still true for position; completion is now also inferred here.

- [ ] **Step 5: Run** `pytest tests/routes/test_opds_streaming.py -q` — expect all pass.

- [ ] **Step 6: Config toggle.** Mirror `flaresolverrEnabled` at all four sites: checkbox `id="opdsMarkRead"` in `templates/config.html` labelled "Mark issues read when finished in an OPDS reader app" with help text "Inferred from the pages the app streams, so it can mark an issue a few pages early."; the save payload line; `if "opdsMarkRead" in data: set_setting("OPDS_MARK_READ", bool(...))` in `app.py`; `opdsMarkRead=st["OPDS_MARK_READ"]` in the render call. Add `tests/unit/test_opds_mark_read_wiring.py` asserting those four strings and the schema default, in the shape of `tests/unit/test_flaresolverr_wiring.py:117-129`.

- [ ] **Step 7: Rewrite the rule bullet** in `.claude/rules/opds.md`: a fetch still records no *position* (prefetch); *completion* is inferred by `core/opds_completion.py` at the web reader's finish line with the bulk-grab pace test, in memory (single worker), writes no session/time/scrobble, leaves an already-read issue alone, and is off with `OPDS_MARK_READ`. Add the two new test files to the Tests line.

- [ ] **Step 8: Run** `pytest tests/unit/test_opds_mark_read_wiring.py tests/unit/test_settings.py tests/unit/test_no_shadowed_local_imports.py tests/unit/test_db_write_connection_leaks.py tests/routes/test_opds_streaming.py -q`, then the full `pytest -n auto -q` — expect 100% pass.

- [ ] **Step 9: Commit** — "OPDS: mark an issue read when a reader app finishes it".
