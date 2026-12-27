## Unreleased

- Prevent Subscribe and Map from assigning a destination already mapped to
  a different series and overwriting its comic metadata files.
  A folder that no series is mapped to, but whose cvinfo or series.json
  names another series, asks before those files are replaced.
