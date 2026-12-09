"""Reading one page out of a RAR archive when ``rarfile`` cannot.

The reader's page route (``routes/reading.py``) asks ``rarfile`` first. A solid
or damaged archive makes that return truncated bytes or raise, and then the
page comes from a command-line tool instead: single-entry extraction with
unrar, 7z and unar in turn, and as a last resort a full extraction that is
cached, because a solid archive has to be unpacked from the start for every
page.

This lived in app.py, which cannot be imported in tests, so the only tests it
had were AST assertions. Put new logic here, not in the route.

- ``_rar_cache`` is single-flight per archive with reference-counted eviction
  (``core/rar_extract_cache.py``): a page is read while its reference is held,
  so eviction cannot remove the folder mid-read.
- ``_is_valid_image_data`` is what makes each step fall through: a tool that
  exits 0 with half a JPEG has not produced the page.

The top half of the module is the one owner of *which entries are pages and in
what order* (``list_pages``, ``read_page``). The web reader, the OPDS page
stream and the token API all number pages through it, so page N is the same
image everywhere. That logic used to be pasted into three route bodies.
"""
import atexit
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from collections import OrderedDict

import rarfile

from core.app_logging import app_logger
from core.rar_extract_cache import RarExtractCache
from helpers.library import is_within_roots


def _find_extracted_file(directory, filename):
    """Walk *directory* and return the path of the first file matching *filename* (case-insensitive)."""
    target = filename.lower()
    for root, _dirs, files in os.walk(directory):
        for f in files:
            if f.lower() == target:
                full = os.path.join(root, f)
                # Path traversal guard (realpath, separator-bounded)
                if is_within_roots(full, [directory]):
                    return full
    return None


def _is_valid_image_data(data):
    """Check if image data appears complete (not truncated)."""
    if not data or len(data) < 10:
        return False
    # JPEG: must start with FF D8 and end with FF D9
    if data[:2] == b'\xff\xd8':
        return data[-2:] == b'\xff\xd9'
    # PNG: must start with PNG signature and end with IEND chunk
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return b'IEND' in data[-12:]
    # Other formats — assume valid if non-empty
    return True



def _try_full_extraction(tool_cmd, rar_path, tmp_dir):
    """Run a full-archive extraction with the given tool. Returns True if files were produced."""
    try:
        result = subprocess.run(tool_cmd, capture_output=True, timeout=120)
        has_files = any(os.scandir(tmp_dir))
        if has_files:
            tool_name = tool_cmd[0]
            if result.returncode != 0:
                app_logger.warning(
                    f"{tool_name} full extraction partial success (rc={result.returncode}) for {rar_path}"
                )
            else:
                app_logger.info(f"{tool_name} full extraction succeeded for {rar_path}")
            return True
    except FileNotFoundError:
        pass  # tool not installed
    except Exception as e:
        app_logger.warning(f"{tool_cmd[0]} full extraction failed for {rar_path}: {e}")
    return False


def _extract_full_rar_into(rar_path, dest_dir):
    """Extract the whole RAR into *dest_dir* (an empty folder the cache owns).

    Tries unrar first (proprietary, best solid-archive support), then 7z, then
    unar. Each attempt gets its own sub-folder, created and (on failure)
    removed here, so a discarded attempt never mixes with the next one.
    Returns True when an attempt produced files.
    """
    tools = [
        ["unrar", "x", "-y", "-o+", rar_path],       # unrar x -y -o+ archive.rar tmp_dir/
        ["7z", "x", f"-y", rar_path],                  # 7z x -y archive.rar -o{tmp_dir}
        ["unar", "-f", "-o", None, rar_path],           # unar -f -o tmp_dir archive.rar
    ]

    for attempt, tool_cmd in enumerate(tools):
        tmp_dir = os.path.join(dest_dir, f"attempt{attempt}")
        os.mkdir(tmp_dir)
        # Fix up output dir argument per tool
        tool_name = tool_cmd[0]
        if tool_name == "unrar":
            cmd = tool_cmd + [tmp_dir + "/"]
        elif tool_name == "7z":
            cmd = tool_cmd[:2] + [f"-o{tmp_dir}"] + tool_cmd[2:]
        else:  # unar
            cmd = tool_cmd.copy()
            cmd[3] = tmp_dir  # replace None placeholder

        if _try_full_extraction(cmd, rar_path, tmp_dir):
            return True
        shutil.rmtree(tmp_dir, ignore_errors=True)

    app_logger.error(f"All full extraction tools failed for {rar_path}")
    return False


_rar_cache = RarExtractCache(_extract_full_rar_into, max_entries=3)
atexit.register(_rar_cache.shutdown)


def _extract_single_rar_entry(rar_path, entry_name):
    """Extract a single file from a RAR archive.

    Fallback chain:
    1. unrar single-entry (proprietary, handles solid archives)
    2. 7z single-entry
    3. unar single-entry
    4. Full-archive extraction (cached) + file lookup
    Each step validates image completeness before returning.
    """
    rar_path = os.path.realpath(rar_path)
    from helpers.library import is_allowed_path
    if not is_allowed_path(rar_path):
        app_logger.error(f"Path not in allowed directory: {rar_path}")
        return None

    safe_name = os.path.basename(entry_name)
    if not safe_name:
        app_logger.error(f"Invalid RAR entry name: {entry_name}")
        return None

    # --- Attempts 1-3: single-entry extraction with each tool ---
    single_tools = [
        ["unrar", "e", "-y", "-o+"],  # unrar e -y -o+ archive entry dest/
        ["7z", "e", "-y"],             # 7z e -y -o{dir} archive entry
        ["unar", "-f", "-o"],          # unar -f -o dir archive entry
    ]
    for tool_cmd in single_tools:
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                tool_name = tool_cmd[0]
                if tool_name == "unrar":
                    cmd = tool_cmd + [rar_path, entry_name, tmp_dir + "/"]
                elif tool_name == "7z":
                    cmd = tool_cmd + [f"-o{tmp_dir}", rar_path, entry_name]
                else:  # unar
                    cmd = tool_cmd + [tmp_dir, rar_path, entry_name]

                result = subprocess.run(cmd, capture_output=True, timeout=60)
                found = _find_extracted_file(tmp_dir, safe_name)
                if found:
                    with open(found, "rb") as f:
                        data = f.read()
                    if _is_valid_image_data(data):
                        return data
                    app_logger.warning(f"{tool_name} extracted truncated data for {entry_name}")
        except FileNotFoundError:
            continue  # tool not installed
        except Exception as e:
            app_logger.warning(f"{tool_cmd[0]} single-entry extraction failed for {entry_name}: {e}")

    # --- Attempt 4: full-archive extraction (cached) ---
    app_logger.info(
        f"Single-entry extraction failed for {entry_name}, trying full archive extraction"
    )
    # The folder stays in place for the whole block: the cache holds a
    # reference until it exits, so eviction cannot remove it mid-read.
    with _rar_cache.acquire(rar_path) as cache_dir:
        found = _find_extracted_file(cache_dir, safe_name) if cache_dir else None
        if found:
            try:
                with open(found, "rb") as f:
                    data = f.read()
                if _is_valid_image_data(data):
                    return data
                app_logger.warning(f"Full extraction produced truncated data for {entry_name}")
            except Exception as e:
                app_logger.error(f"Failed to read extracted file {found}: {e}")

    app_logger.error(f"All extraction methods failed for {entry_name} in {rar_path}")
    return None


# ---------------------------------------------------------------------------
# Pages: which archive entries are pages, in what order, and reading one
# ---------------------------------------------------------------------------

PAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
PAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}
ZIP_EXTENSIONS = (".cbz", ".zip")
RAR_EXTENSIONS = (".cbr",)

MIN_PAGE_WIDTH = 64
MAX_PAGE_WIDTH = 4096
RESIZED_JPEG_QUALITY = 85

# How long a client may reuse a served page. Private because pages are
# access-checked per user, and short because the URL does not change when the
# comic is rewritten.
PAGE_MAX_AGE = 300


class UnsupportedFormat(Exception):
    """The file is not an archive type pages can be read from."""


class PageOutOfRange(Exception):
    """The requested page index is not a page of this comic."""


class PageUnreadable(Exception):
    """The page exists but no reader could produce its bytes."""


def natural_sort_key(name):
    """Sort key that orders ``2.jpg`` before ``10.jpg``."""
    return [
        int(text) if text.isdigit() else text.lower()
        for text in re.split("([0-9]+)", name)
    ]


def is_page_name(name):
    """True for an archive entry that is a page.

    Not a page: anything that is not an image, macOS resource forks under
    ``__MACOSX``, and dot-files.
    """
    if not name.lower().endswith(PAGE_EXTENSIONS):
        return False
    if name.startswith("__MACOSX"):
        return False
    return not os.path.basename(name).startswith(".")


def sort_page_names(names):
    """The pages among *names*, in reading order."""
    return sorted((n for n in names if is_page_name(n)), key=natural_sort_key)


def _archive_kind(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in ZIP_EXTENSIONS:
        return "zip"
    if ext in RAR_EXTENSIONS:
        return "rar"
    raise UnsupportedFormat(ext)


def is_supported(path):
    """True when pages can be read from *path* (by extension)."""
    try:
        _archive_kind(path)
    except UnsupportedFormat:
        return False
    return True


def _open_archive(path, kind):
    if kind == "zip":
        return zipfile.ZipFile(path, "r")
    return rarfile.RarFile(path, "r")


# Page listings, keyed on the path and invalidated by mtime and size. A client
# streaming a comic asks for one page per request, and a reader app prefetches
# several at once; without this every request re-reads the archive's directory.
# In-process, so it relies on gunicorn's single worker like the other caches.
_LISTING_CACHE_SIZE = 64
_listing_cache = OrderedDict()
_listing_lock = threading.Lock()


def _stat_key(path):
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size)


def _cached_listing(path):
    try:
        key = _stat_key(path)
    except OSError:
        return None, None
    with _listing_lock:
        hit = _listing_cache.get(path)
        if hit and hit[0] == key:
            _listing_cache.move_to_end(path)
            return key, hit[1]
    return key, None


def _store_listing(path, key, names):
    if key is None:
        return
    with _listing_lock:
        _listing_cache[path] = (key, names)
        _listing_cache.move_to_end(path)
        while len(_listing_cache) > _LISTING_CACHE_SIZE:
            _listing_cache.popitem(last=False)


def _listing(path, archive):
    """Page names of an already-open *archive*, through the cache."""
    key, names = _cached_listing(path)
    if names is None:
        names = tuple(sort_page_names(archive.namelist()))
        _store_listing(path, key, names)
    return names


def list_pages(path):
    """Entry names of the pages of *path*, in reading order.

    Raises ``UnsupportedFormat`` for a type with no reader, and whatever the
    archive library raises for a damaged file.
    """
    kind = _archive_kind(path)
    key, names = _cached_listing(path)
    if names is not None:
        return names
    archive = _open_archive(path, kind)
    try:
        names = tuple(sort_page_names(archive.namelist()))
    finally:
        archive.close()
    _store_listing(path, key, names)
    return names


def page_count(path):
    """Number of pages in *path*. Raises like ``list_pages``."""
    return len(list_pages(path))


def page_entries(path):
    """``[{"index", "name", "size"}]`` for every page, in reading order.

    ``size`` is the uncompressed byte size the archive records. Raises like
    ``list_pages``.
    """
    kind = _archive_kind(path)
    archive = _open_archive(path, kind)
    try:
        entries = []
        for index, name in enumerate(_listing(path, archive)):
            info = archive.getinfo(name)
            size = info.file_size if hasattr(info, "file_size") else info.compress_size
            entries.append({"index": index, "name": name, "size": size})
        return entries
    finally:
        archive.close()


def read_page(path, index):
    """``(bytes, mimetype)`` of page *index* (zero-based) of *path*.

    A ``.cbr`` is read with ``rarfile`` first; truncated data or an error falls
    back to the command-line tools, after the archive is closed so a tool never
    opens a file this process still holds.

    Raises ``UnsupportedFormat``, ``PageOutOfRange``, ``PageUnreadable``, and
    whatever the archive library raises for a damaged file.
    """
    kind = _archive_kind(path)
    archive = _open_archive(path, kind)
    try:
        names = _listing(path, archive)
        if index < 0 or index >= len(names):
            raise PageOutOfRange(index)
        name = names[index]
        if kind == "zip":
            data = archive.read(name)
        else:
            data = None
            try:
                data = archive.read(name)
                if not _is_valid_image_data(data):
                    app_logger.warning(
                        f"rarfile returned truncated data for {name} from {path}"
                    )
                    data = None
            except Exception as exc:
                app_logger.warning(
                    f"rarfile failed to read {name} from {path} "
                    f"({type(exc).__name__}), falling back to subprocess extraction"
                )
    finally:
        archive.close()

    if data is None:
        data = _extract_single_rar_entry(path, name)
        if data is None:
            raise PageUnreadable(name)

    mimetype = PAGE_MIME_TYPES.get(os.path.splitext(name)[1].lower(), "image/jpeg")
    return data, mimetype


def clamp_width(raw):
    """A requested maximum width as an int within bounds, or None for "as is"."""
    try:
        width = int(raw)
    except (TypeError, ValueError):
        return None
    if width <= 0:
        return None
    return max(MIN_PAGE_WIDTH, min(MAX_PAGE_WIDTH, width))


def fit_page(data, mimetype, max_width=None, allowed_types=None):
    """Shrink a page to *max_width* and/or re-encode it to an allowed type.

    The original bytes come back untouched unless the image is wider than
    *max_width* or its type is not in *allowed_types*; a page is never
    enlarged. A changed page is a JPEG. An image Pillow cannot decode is
    returned as it is: a client is better served by the original than by an
    error.
    """
    must_convert = bool(allowed_types) and mimetype not in allowed_types
    if not max_width and not must_convert:
        return data, mimetype

    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            too_wide = bool(max_width) and img.width > max_width
            if not too_wide and not must_convert:
                return data, mimetype
            if too_wide:
                height = max(1, round(img.height * max_width / img.width))
                # Lets the JPEG decoder downscale while decoding.
                img.draft("RGB", (max_width, height))
                img = img.resize((max_width, height), Image.LANCZOS)
            if img.mode != "RGB":
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=RESIZED_JPEG_QUALITY)
            return buf.getvalue(), "image/jpeg"
    except Exception as exc:
        app_logger.debug(f"Could not resize page ({type(exc).__name__}: {exc})")
        return data, mimetype
