"""Copy a damaged database's raw files into a ZIP, from a separate process.

Run as a script by ``core.database._quarantine_corrupt_db``; never import it to
do the work in-process. POSIX drops every ``fcntl`` lock a process holds on a
file when it closes any descriptor on that file, so reading the live database
with ``open()`` inside the app silently releases SQLite's own locks. A child
process has none of those locks to lose.

Standard library only: it runs under ``python -I``, without the app on its path.

stdin:  JSON ``{"db": path, "dest": zip path, "known_hash": md5 or ""}``
stdout: JSON ``{"hash": md5, "written": bool}``
"""
import hashlib
import json
import os
import sys
import zipfile


def _md5(path):
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    job = json.load(sys.stdin)
    db_path, dest = job["db"], job["dest"]

    digest = _md5(db_path)
    if digest == job["known_hash"]:
        print(json.dumps({"hash": digest, "written": False}))
        return

    # The parent removes a leftover .partial if this process dies.
    partial = dest + ".partial"
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(db_path, "comic_utils.db")
        for suffix in ("-wal", "-shm"):
            try:
                zf.write(db_path + suffix, "comic_utils.db" + suffix)
            except OSError:
                pass
    os.replace(partial, dest)
    print(json.dumps({"hash": digest, "written": True}))


if __name__ == "__main__":
    main()
