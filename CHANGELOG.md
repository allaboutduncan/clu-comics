## Unreleased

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
