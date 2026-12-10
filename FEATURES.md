# CLU Features

A complete reference for **Comic Library Utilities (CLU)** — the self-hosted comic library manager for CBZ, CBR and PDF collections. For install steps see the [README](README.md); for step-by-step guides see [clucomics.org](https://clucomics.org).

**Contents**

- [Library Browsing & Collection Views](#library-browsing--collection-views)
- [Built-In Reader & Reading Tracking](#built-in-reader--reading-tracking)
- [Reading Lists](#reading-lists)
- [Directory Operations](#directory-operations)
- [Single-File & CBZ Operations](#single-file--cbz-operations)
- [Metadata & ComicInfo.xml](#metadata--comicinfoxml)
- [Pull List, Releases & Wanted](#pull-list-releases--wanted)
- [Downloads](#downloads)
- [File Management](#file-management)
- [Folder Monitoring](#folder-monitoring)
- [Insights, Timeline & CLU Wrapped](#insights-timeline--clu-wrapped)
- [AI Recommendations](#ai-recommendations)
- [Multi-User Accounts & Permissions](#multi-user-accounts--permissions)
- [API & Integrations](#api--integrations)
- [Administration](#administration)

---

## Library Browsing & Collection Views

Browse a digital comic collection the way you would in a comic server, without leaving CLU.

- **Browse Library** — paginated grid of your collection with server-side paging, a per-page setting that persists, and a card size picker.
- **Publisher and series pages** — drill from publisher, to series, to individual issues, with per-issue actions available inline.
- **Metadata browser** — browse the collection by the metadata in your ComicInfo.xml files rather than by folder structure.
- **Folder thumbnails** — auto-generated cover thumbnails for folders, cached to a dedicated `/cache` volume.
- **Favorites** — mark publishers, series and individual issues as favorites.
- **Want to Read / On the Stack** — queue up what you plan to read next, straight from a folder or series.
- **Search** — search across the indexed library by filename and metadata.

📖 [Collection docs](https://clucomics.org/features/collection/) · [Publishers](https://clucomics.org/features/collection/publishers/) · [Series](https://clucomics.org/features/collection/series/) · [Issues](https://clucomics.org/features/collection/issues/)

## Built-In Reader & Reading Tracking

CLU includes a browser-based comic reader, so a CLU install is usable on its own without a separate comic server.

- **Page-by-page web reader** for CBZ files.
- **Resume where you left off** — reading positions are saved per user and restored when you reopen an issue.
- **Mark as read** and automatic completion tracking.
- **Continue Reading** and **On the Stack** views surface what is in progress.
- Reading history feeds the [Insights, Timeline and Wrapped](#insights-timeline--clu-wrapped) features.

📖 [Reading docs](https://clucomics.org/features/collection/reading/)

## Reading Lists

Track curated runs, story arcs and crossovers, and see which issues you already own.

- **Import CBL files** (the Comic Book List format used by ComicRack and friends).
- **Bulk import from a GitHub tree** — pull in an entire collection of reading-order lists at once.
- **Import story arcs from Metron and ComicVine** by arc.
- **Create lists manually**, tag them, and drag-and-drop to reorder entries.
- **Map entries to local files** so a list shows what you have and what is missing.
- **Export**, bulk delete, per-list thumbnails, and scheduled sync to keep imported lists current.

📖 [Reading lists docs](https://clucomics.org/features/collection/reading-lists/)

## Directory Operations

Bulk operations that run across a whole folder — the core of what CLU was built for.

- **Convert CBR to CBZ** — batch convert RAR-based comics using `unar`, which handles archives many Python-only tools fail on.
- **Convert Entire Library to CBZ** — one operation across every mapped library.
- **Convert PDF to CBZ** — extract PDF pages into a CBZ, with a JPEG or WebP output choice.
- **Rename All Files** — apply a consistent naming pattern with regex-based volume and issue extraction, configurable issue-number zero-padding, and space/special-character replacement.
- **Smart Rename** with exclude terms for text you never want carried into filenames.
- **Clean Files** — strip `__MACOSX` folders, remove leading `.`, `_` and `._` characters, drop unwanted file extensions, and normalize page filenames to zero-padded numbering.
- **Rebuild All Files** — rewrite archive structure so every file in a directory is consistent.
- **Missing Issue Check** — find gaps in a series based on the issues present on disk.
- **Enhance Images** — batch contrast, brightness and sharpening adjustments.
- **Update ComicInfo.xml** — batch field updates across every file in a directory.

📖 [Directory features docs](https://clucomics.org/features/directory-features/) · [Convert](https://clucomics.org/features/directory-features/convert/) · [Rename](https://clucomics.org/features/directory-features/rename/) · [PDF to CBZ](https://clucomics.org/features/directory-features/pdf/) · [Missing issues](https://clucomics.org/features/directory-features/missing/)

## Single-File & CBZ Operations

A full CBZ editor in the browser — no unzipping, no image editor, no re-zipping.

- **Edit CBZ** — rename pages, drag-and-drop to reorder, add images, delete images, all in a GUI.
- **Crop cover** — left, center, right or freeform crop, with an optional blurred fill.
- **Remove first image** — drop scan-group covers and ads in one click.
- **Add blank image** at the end of a file.
- **Split file** — break a multi-issue CBZ (a trade or a pack) into individual issues.
- **Combine CBZ** — merge multiple files into one.
- **Single-file rebuild / convert** — CBR to CBZ for one file with live progress reporting.
- **Enhance images** — contrast, brightness and blur adjustments for a single file.
- **Read date** — set or correct an issue's read date.
- **Delete file**, with a trash can and restore manifest so deletions are recoverable.

📖 [Single-file features docs](https://clucomics.org/features/single-file-features/) · [Edit CBZ](https://clucomics.org/features/single-file-features/edit/) · [Crop cover](https://clucomics.org/features/single-file-features/crop/) · [Split file](https://clucomics.org/features/file-management/split/)

## Metadata & ComicInfo.xml

CLU is a comic metadata editor as well as a file tool. Metadata is written to `ComicInfo.xml` inside each CBZ, which is what Komga, Kavita, ComicRack and most readers read.

**Supported metadata providers**

| Provider | Notes |
| --- | --- |
| **Metron** | Primary comic metadata source, including series, story arcs and weekly releases |
| **ComicVine** | Via the ComicVine API, or from a local offline SQLite database |
| **Grand Comics Database (GCD)** | Optional local SQLite database with fuzzy title matching |
| **GCD API** | Hosted GCD access |
| **[INDUCKS](docs/inducks-provider.md)** | Optional local SQLite database of Disney comics worldwide |
| **AniList** | Manga metadata |
| **MangaDex** | Manga metadata |
| **MangaUpdates** | Manga metadata |
| **Bedetheque** | Bandes dessinées / European comics metadata |

**Metadata tooling**

- **Source Wall** — a spreadsheet-style bulk review and edit surface. Stage pending edits across many issues, see what changed, and commit when you are happy. Can rename files after a successful fetch.
- **Bulk metadata** — run a provider match across a directory, review the proposed changes in a modal, then apply.
- **Metadata history with bulk revert** — every batch is logged and can be rolled back.
- **Create ComicInfo.xml when missing**, and a missing-XML view with rescan.
- **Batch field updates** — set or clear specific ComicInfo fields across many files in parallel.
- **Write from database** — push metadata already indexed in CLU back into the files.
- **Creator credit backfill** — Metron often finishes an issue record hours after the comic ships, so a file tagged on release morning can land with no creators at all. After each series sync (or on demand from Schedules) CLU asks Metron which issues have been edited since the last check, matches them against your library, and fills the credits in — keeping the tags the file already has. Files of any age are covered, not just recent ones.
- Provider-ID stripping from credits, and clickable Writer / Penciller / Character links in the issue info modal.
- Editor credits from every provider, including Metron's spelled-out editorial roles (Assistant Editor, Group Editor, Editor In Chief).

📖 [Metadata provider settings](https://clucomics.org/features/app-settings/metadata/) · [Source Wall](https://clucomics.org/features/collection/source-wall/) · [ComicInfo.xml options](https://clucomics.org/features/file-management/comicinfo/) · [Local databases](https://clucomics.org/features/local-databases/)

## Pull List, Releases & Wanted

Track ongoing series and new weekly comic releases.

- **Pull List** — subscribe to series, with status color-coding, filtering, a Monitored flag with bulk multi-select toggling, and export/import.
- **Releases** — weekly comic releases from Metron, with a publisher filter.
- **Wanted** — issues you are missing, reconciled against what is actually on disk, with per-issue delete and re-mark-wanted.
- **Weekly Packs** — track and grab weekly release packs, with tri-state availability and a scheduler that backfills oldest-first.
- **Series Search** — find missing issues of series you already own.
- **Publishers** — publisher list synced from Metron, with filtering.
- **Create/Update series.json** — from any folder menu (File Manager, collection grid) or the series page, pick Metron, ComicVine or Auto (library provider order). A missing description is filled from the next provider; an existing cvinfo is reused, never re-asked. The default provider is set under Settings → Metadata Providers.
- **Automap (Scan Library)** — match your existing folders to series automatically using sidecar files, with Mylar-compatible `series.json` support. Ended series default to Monitor off.
- **Import from Mylar3** — upload Mylar's `mylar.db` and `config.ini` (or drop them in `/cache/mylar_import/`) to bring its watchlist onto the Pull List, with Paused series unmonitored and Skipped/Archived issue marks carried over, plus its SABnzbd/NZBGet client, Newznab indexers and ComicVine key. A series Metron doesn't carry is built from the issue list Mylar already holds, so it costs no ComicVine requests. Everything is previewed first, and settings CLU already has are only replaced when you tick them.

📖 [Pull list docs](https://clucomics.org/features/pull-list/) · [Releases](https://clucomics.org/features/pull-list/releases/) · [Wanted](https://clucomics.org/features/pull-list/wanted/) · [Weekly packs](https://clucomics.org/features/pull-list/weekly/) · [Automap](https://clucomics.org/features/pull-list/automap/)

## Downloads

CLU can search and retrieve comics from several sources and file the results into your library. Source order is configurable, so CLU tries your preferred source first.

- **GetComics.org** — search and download, with a tuned scoring system that decides whether a search result really matches the issue you want (accept / fallback / reject), user-defined series aliases, and Cloudflare challenge handling through a built-in FlareSolverr that starts only when a mirror shows a challenge (no second container; it listens on loopback only, port set by `FLARESOLVERR_PORT`, see the README). A dry-run simulation tool lets you test scoring against your Wanted list before enabling automation.
- **Usenet** — Newznab-compatible indexers with **SABnzbd** and **NZBGet** as download clients. The Status page shows live stage (downloading, verifying, repairing, extracting, moving), percentage and bytes.
- **DC++ / AirDC++** — a third source, which survives a CLU restart mid-transfer.
- **MEGA** and **Pixeldrain** mirrors are supported for links that use them.
- **Download source priority** — configure which source is tried first.
- **Browser extension** — a "Send to CLU" extension for one-click sends from a browser.
- **Auto-download schedules** — run searches on a schedule against your Wanted list and pull list.
- **Status page** — live progress, plus Recent Downloads reconciled against real state with Interrupted, Cancelled and Failed badges.

📖 [File downloads docs](https://clucomics.org/features/file-downloads/) · [Usenet setup](https://clucomics.org/features/usenet/setup/) · [Indexers](https://clucomics.org/features/usenet/indexers/) · [Source priority](https://clucomics.org/features/usenet/source-priority/) · [Browser extension](https://clucomics.org/features/file-downloads/setup/)

## File Management

A file manager built for comic libraries, usable entirely over the web.

- **Source and destination browsing** side by side.
- **Drag and drop** to move files and directories between them.
- **Rename** directories and files, including bulk rename across a directory and "remove text from all filenames".
- **Delete** directories or files, with the trash can and restore manifest.
- **Upload** files, including PDFs, directly into a library.
- **Cleanup** — remove empty folders left behind after moves.
- Permission handling for `PUID`, `PGID` and `UMASK`, so files created by CLU stay readable by your comic server.

📖 [File management docs](https://clucomics.org/features/file-management/) · [Move](https://clucomics.org/features/file-management/move/) · [Rename](https://clucomics.org/features/file-management/rename/)

## Folder Monitoring

Point CLU at a downloads folder and let it file new comics automatically.

- **Auto-rename** new arrivals using your naming pattern.
- **Auto-convert to CBZ** as files land.
- **Always unpacks archives** dropped in the watch folder — ZIP and RAR, including hybrid and multipart releases. An archive of pages becomes a CBZ; a pack of comics is extracted.
- **Process sub-directories** and move them into the target library.
- **Custom naming patterns** for the destination.
- **Empty-folder cleanup** in the target after a move.
- A debounced file watcher feeds a background metadata scanner that keeps the file index current.

Turn it on under **Settings → File Processing → Folder Monitoring**; the change applies without a restart. (The old `MONITOR=yes` environment variable is no longer read.)

📖 [Folder monitoring docs](https://clucomics.org/features/folder-monitoring/) · [Setup](https://clucomics.org/features/folder-monitoring/setup/)

## Insights, Timeline & CLU Wrapped

- **Insights** — collection size, file counts, disk usage, publisher and series breakdowns, reading stats by year, and favorite writers, artists and characters.
- **Reading goal and streaks** — set a yearly goal and see your pace against it on a dial, with current and longest streaks, this week against last, the last five weeks by series, and what you have open now.
- **Reading clock** — when you read, by hour of day and by weekday, built from reading sessions recorded in the CLU reader. Click a day to see its sittings on a 24-hour ruler.
- **Constellation** — a graph of the characters (or creators) in what you read, sized by appearances and joined when they share an issue.
- **Timeline** — a full chronological history of everything you have read, filterable by year and month.
- **CLU Wrapped** — a full-screen, tap-through recap of your year *or* month: totals, goal, streaks, time and pages, top series, creators and characters, your reading clock and a reading personality. Pick a style (your theme, Comic Panels, Halftone, Newsprint or Neon), add text or emoji to any slide, and download them all to share.
- **Insights API** — exposes the same numbers for dashboards such as [gethomepage.dev](https://gethomepage.dev/), with per-user bearer-token support.

📖 [Insights docs](https://clucomics.org/features/insights/) · [Timeline](https://clucomics.org/features/insights/timeline/) · [Insights API](https://clucomics.org/features/insights/api/)

## AI Recommendations

Optional AI-powered reading recommendations based on your library and reading history.

- Supports **OpenAI**, **Anthropic** and **Google Gemini** (via its OpenAI-compatible endpoint).
- Configured under **Settings → Personalization → Recommendation Service**.
- Entirely optional — CLU works fully without an AI key.

📖 [Personalization settings](https://clucomics.org/features/app-settings/personalization/)

## Multi-User Accounts & Permissions

- **Three roles** — Reader, Clerk and Store Owner — enforced by a central path-and-method policy, so mutating requests default to Clerk and reads to Reader.
- **A password means login.** A fresh install runs unauthenticated in implicit-owner mode: anyone who can reach it is the Store Owner. As soon as the Store Owner (or any account) has a password, CLU asks for it, even while it is the only account; creating more accounts always means login. Existing `CLU_USERNAME` / `CLU_PASSWORD` credentials are migrated into a hashed owner account.
- **Once login is on, every client needs credentials.** The browser is sent to the login page, OPDS reading apps must send the username and password (HTTP Basic Auth) or an API token, and `/api/v1` clients need an API token. The browser extension's `POST /download` stays credential-free by design.
- **Forgotten owner password.** Another Store Owner can reset it from Settings → Users. If there is none, use shell access to the container to clear the first owner's password, running as your `PUID:PGID` so the database files keep their owner: `docker exec -u PUID:PGID comic-utils sqlite3 /config/comic_utils.db "UPDATE users SET password_hash = NULL, needs_setup = 1 WHERE id = (SELECT id FROM users WHERE role = 'owner' ORDER BY id LIMIT 1);"` (use your own IDs and container name), then restart the container. With no other accounts that returns CLU to unauthenticated mode, and **Settings → Users → Needs setup** sets a new password. With other accounts, set `CLU_USERNAME` and `CLU_PASSWORD` before that restart: on startup CLU gives them to an owner that has no password (remove them again afterwards if you do not want the env login gate).
- **Per-library and per-folder access grants** with nested inheritance and default-deny for new accounts. Enforced at listing *and* path-resolution level, so a hand-typed URL to a folder a user cannot see returns 403 — across browse, search, thumbnails, covers, the reader, downloads, the metadata browser, OPDS and the token API.
- **Per-user data isolation** — reading history, reading positions, Want to Read, On the Stack, favorites, reading lists, Insights, Timeline and Wrapped are all scoped to the individual user.
- **Per-user theme and dashboard layout.**

## API & Integrations

- **`/api/v1`** — a token-authenticated external API for companion reading apps: publishers, series, issues, favorites, to-read, recent, issue detail (including the ComicInfo summary), cover, download, page-by-page reading (`/issue/<id>/pages` and `/issue/<id>/page/<n>`, with an optional `max_width`), reading progress (including a `progress/since` delta sync) and mark-read.
- **`/api/v1/docs`** — the API documents itself in-app.
- **Per-user API tokens** — created and revoked from My Account, stored hashed and shown only once.
- **OPDS feeds** — a catalog at `/opds` for third-party comic reader apps, with library and folder scoping per user. Whenever login is on (any account has a password) an app signs in with HTTP Basic Auth or with a per-user API token sent as `Authorization: Bearer <token>`, so it never has to store the account password.
- **OPDS browsing by publisher and series** — alongside the folder tree, reader apps can browse Publishers → Series → Issues built from each comic's ComicInfo. Issues are listed in issue order and show the series and number, year, publisher, writers and summary. This view covers tagged CBZ files; untagged files, CBR, PDF and EPUB are reached through the folder tree.
- **OPDS reading lists** — every reading list is available in a reader app, with your own read count, and opens to its issues in reading order. Issues that are not in your library are left out.
- **OPDS Want to Read and On the Stack** — a reader app shows the same two lists as the dashboard: the issues and folders you marked Want to Read, and On the Stack, the next unread issue of each series you subscribe to and each reading list you bookmarked. Both are per user.
- **OPDS search** — reader apps with a search box (OpenSearch) can search the library by file name, series or title, limited to what the signed-in user may see. Large folders and result lists are split into pages the app loads as you scroll.
- **OPDS page streaming (OPDS-PSE 1.2)** — apps that support it (Panels, Chunky, KyBook and others) open an issue straight away and fetch only the page on screen, at a width that fits the device, instead of downloading the whole file first. CBR files are decoded on the server, so they open on devices with no RAR support. Each issue reports the page you last reached in CLU. Reading in an OPDS app does not move that position: apps fetch pages ahead of the one on screen, so CLU cannot tell which pages were read.
- **Komga reading sync** — pull reading history and in-progress books from a [Komga](https://komga.org/) server.
- **Kavita reading sync** — pull reading history and in-progress books from a [Kavita](https://www.kavitareader.com/) server (0.9 or newer), per user. The owner sets the server and schedule in Settings; each user adds their own Kavita auth key (Kavita: User Settings → Manage Auth Keys) under My Account → Kavita. The sync only adds: anything already read in CLU, and any position further along in CLU, is left as it is.
- **`/health`** — a health endpoint for container orchestration and uptime monitoring.

## Administration

- **Schedules** — scheduled jobs for file-index rebuilds, reading-list sync, GetComics runs and the scrape index.
- **Library health scan** (opt-in, Library Health page) — a rolling, resumable background pass that hashes and CRC-checks comics in small batches, flags `.cbr` files sitting beside their `.cbz`, lists library folders left empty or holding only `cvinfo`/`series.json` (with their own filter and a quick **Scan empty folders** button), and finds exact and likely duplicates for review. A coverage bar says how much of the library has been checked, and a health score shows beside Library Health in the File Manager menu. Off by default because it reads every comic; nothing is deleted without you choosing which copy to keep.
- **Database tools** — backup, restore and download the SQLite database from the UI, with corruption detection and a salvage tool. The database lives in `/config`, so it persists across container updates.
- **Logs** — an in-app log viewer with a polled tail, plus separate application and folder-monitoring logs.
- **Debug package export** — bundle logs and config with secrets redacted, for bug reports.
- **Active Operations indicator** in the navbar, plus a version-update badge and an in-app Restart button.
- **26 Bootswatch themes** and a configurable dashboard layout editor.

📖 [App settings docs](https://clucomics.org/features/app-settings/) · [Database](https://clucomics.org/features/app-settings/database/) · [Schedules](https://clucomics.org/features/app-settings/schedules/) · [Logs](https://clucomics.org/features/app-settings/logs/)

---

**Related:** [README](README.md) · [Full documentation](https://clucomics.org) · [FAQ](https://clucomics.org/frequently-asked-questions/) · [Discord](https://discord.gg/ndDhpvrgBa)
