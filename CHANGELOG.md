## Unreleased

- GetComics Auto-Download now finds a range pack for an issue in the middle
  of its range (#558). The sitemap and scrape index dropped every range pack,
  and the live search finds one only for an issue number in its title, so
  "Supergirl Vol. 4 #1 – 80" was found for #1 and #80 but never for #2–#79.
  The best range pack those indexes hold for the issue is now kept as the
  fallback; a single issue the live search finds still wins over it, the
  pack is not used when the live search could not be completed (it is
  recorded as a failed search and tried again), and it is still only
  downloaded with Download Packs on.
  The other missing issues a queued pack covers are now held off for the
  same 7 days as the issue that queued it, so a pack that never lands in
  the library is not queued again night after night, once per issue. The
  covered ranges are kept per series rather than per name, so a pack for
  "Supergirl" Vol. 4 no longer hides a missing Vol. 7 issue. Reading-list
  entries have no series, so their ranges are kept per series name and the
  year the volume began (CBL's Volume, or the year of a Metron or ComicVine
  import). An entry without that year is not skipped by range; within one
  run, one that resolves to a file already queued is still skipped as a
  duplicate.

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
