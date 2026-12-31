## Unreleased

- GetComics Auto-Download now finds a range pack for an issue in the middle
  of its range (#558). The sitemap and scrape index dropped every range pack,
  and the live search finds one only for an issue number in its title, so
  "Supergirl Vol. 4 #1 – 80" was found for #1 and #80 but never for #2–#79.
  Indexed packs are considered alongside live results, using the wanted
  series and its aliases; a single issue still wins. When the live search
  fails, indexed packs are held back so the issue can be tried again.
  With Download Packs off, an indexed pack is left out, so it cannot stand in
  the way of a post that has the issue as its own part.
  If the best pack's post is gone or has no part for the issue, the next best
  is tried.
  A pack that was queued is not queued again for 7 days, whichever issue
  finds it, so one that never arrives is not downloaded every night.
  A pack that starts at #1 more than a year after the wanted volume began is
  taken for a later volume's and rejected. Reading-list entries from a CBL are
  searched with the volume's start year, not the issue's own year.
  A pack's advertised range skips other issues of the same volume for
  this sweep only. If the file never arrives or an issue is missing from it,
  those issues can be searched again the next night. Reading-list entries
  without a volume start year are checked individually to avoid skipping
  another volume. If they resolve to the same file, only the actual
  submission counts toward the sweep's download limit.

- GetComics Auto-Download no longer skips an issue that has a cover date but
  no store date (#910). It was counted as "not released yet" every night, so
  most back-catalogue gaps were shown as missing and never searched for. The
  sweep now uses the store date, or the cover date when there is none. An
  issue with neither date is still not searched and is reported separately
  as "no release date known".
  **The first sweeps after upgrading will search for many more issues** on a
  library with old gaps. A run still queues at most its per-run limit and
  picks up the rest on later nights.

- Prevent Subscribe and Map from assigning a destination already mapped to
  a different series and overwriting its comic metadata files.
  A folder that no series is mapped to, but whose cvinfo or series.json
  names another series, asks before those files are replaced.
