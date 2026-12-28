import time
import logging
import shutil
import os
import sys
import threading # Added for in-flight processing guard
import zipfile
import re # Added for _is_temporary_download_file
import math # Added for format_size
from watchdog.observers.polling import PollingObserver
from watchdog.events import FileSystemEventHandler
from cbz_ops.rename import rename_file, clean_directory_name
from cbz_ops.single_file import convert_to_cbz
from core.config import load_config, get_watch_dir, get_target_dir
from core.settings import get_bool, get_int, get_list
from helpers import is_hidden, extract_rar_with_unar, match_parent_permissions, mislabelled_cbz_format
from helpers.unwrap import (
    classify_release_folder, unwrap_release, MULTIPART_ARCHIVE, COMIC_EXTS,
    ARCHIVE_EXTS, classify_archive,
    PACKED_COMICS, COMIC_ARCHIVE, UNKNOWN_ARCHIVE,
)
from core.download_utils import (
    is_temporary_download_file, is_reapable_temp_file,
    ORPHAN_MIN_AGE_SECONDS,
)
from core.app_logging import MONITOR_LOG
from core.database import init_db
# monitor.py is a separate process, but it shares the one SQLite file, so the
# worklist is a plain import -- a download that will not unpack is exactly the
# kind of damaged file /library-health exists to surface.
from core.problem_files import (
    record_problem, clear_problem, SOURCE_UNPACK, SOURCE_CONVERT, CLASS_PDF_FAILED,
    CLASS_RELEASE_UNWRAP_FAILED, CLASS_RELEASE_UNWRAP_PARTIAL,
)

load_config()

# Initialize database
init_db()

# No setting is read into a module constant here. They used to be, and the main
# loop's cleanup/reconcile schedule was built from them once, so changing the
# cleanup toggle or either interval in Settings did nothing until the monitor
# restarted. Everything is read per call through core.settings (a 5s snapshot,
# so a change made in the web process is seen within seconds).

# Logging setup - MONITOR_LOG imported from app_logging
monitor_logger = logging.getLogger("monitor_logger")
monitor_logger.setLevel(logging.INFO)
# Only add handler if not already added (prevents duplicate handlers)
if not monitor_logger.handlers:
    monitor_handler = logging.FileHandler(MONITOR_LOG)
    monitor_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    monitor_logger.addHandler(monitor_handler)

# Comics that are not zips and are converted to .cbz in WATCH when AUTOCONVERT
# is on. Both go through convert_to_cbz's extraction ladder (unrar, 7z, unar).
CONVERTIBLE_COMIC_EXTS = (".cbr", ".cb7")


def strip_comic_extension(name):
    """Drop a trailing comic extension from a *directory* name.

    Download clients name a job folder after the release/file they were asked
    for, so a completed download can arrive as a directory called
    "Heavy Metal 5.cbz". Left alone that extension leaks into TARGET as a
    ".cbz" folder and blocks the trailing-issue-number strip below.
    """
    stem, ext = os.path.splitext(name or "")
    if stem and ext.lower() in COMIC_EXTS:
        return stem
    return name


# Conversion scratch directories written by cbz_ops next to the file being
# converted: ".temp_<name>" today, bare "temp_<name>" from older CLU versions and
# from conversions that died before their rmtree. Their contents are extracted
# pages, not downloads -- moving them both litters TARGET with loose images and
# strip-mines the CBZ still being assembled from them.
_SCRATCH_DIR_RE = re.compile(r"^\.?temp_", re.IGNORECASE)


def is_scratch_dir(name):
    """True if *name* is a conversion scratch directory (hidden or legacy)."""
    return bool(_SCRATCH_DIR_RE.match(os.path.basename(name or "")))


class DownloadCompleteHandler(FileSystemEventHandler):
    def __init__(self, directory, target_directory, ignored_extensions):
        """
        Store initial values. We'll refresh them on each event
        to get updated config values.
        """
        self.directory = directory
        self.target_directory = target_directory
        self.ignored_extensions = set(ext.lower() for ext in ignored_extensions)
        # Starting values only; reload_settings() refreshes them on every
        # event and sweep.
        self.autoconvert = get_bool("AUTOCONVERT")
        self.subdirectories = get_bool("READ_SUBDIRECTORIES")
        self.move_directories = get_bool("MOVE_DIRECTORY")
        self.consolidate_directories = get_bool("CONSOLIDATE_DIRECTORIES")
        self.auto_rename_monitor = get_bool("AUTO_RENAME_MONITOR")
        self.auto_cleanup = get_bool("AUTO_CLEANUP_ORPHAN_FILES")
        self.cleanup_interval_hours = get_int("CLEANUP_INTERVAL_HOURS")
        self.reconcile_interval_minutes = get_int("RECONCILE_INTERVAL_MINUTES")
        self._initial_dir_file_counts = {}

        # Guard so the periodic reconciliation sweep (main thread) and live
        # watchdog callbacks (observer thread) never process the same file at
        # once, which would cause a double-move or spurious errors.
        self._processing_lock = threading.Lock()
        self._in_flight = set()

        # Release folders currently being unwrapped (multipart/hybrid). Guards
        # the per-file loop from moving the obfuscated archive parts of a release
        # while its folder-level unwrap is mid-flight. Same lock as _in_flight.
        self._in_flight_dirs = set()
        # Multipart release folders on cooldown, as (parts fingerprint, failures,
        # retry_at); see _report_unwrap_failure. Failed unwraps back off; partial
        # ones get a long skip. In-memory (cleared on restart), and a changed
        # part set lifts the cooldown, so a release the user fixes is retried.
        self._failed_unwraps = {}

        # Files whose processing failed, as abspath -> (fingerprint, failures,
        # retry_at). A failure usually keeps failing for the same reason -- a
        # source the container may read but not unlink, an archive with a
        # damaged member -- and nothing else remembers: _in_flight is cleared in
        # a finally, and _failed_unwraps covers only multipart release folders.
        # Without this, the 30s poll and the 5-minute reconcile sweep retry
        # forever; one locked download produced 28 identical ERROR lines in 20
        # minutes, and 23 corrupt zips were re-extracted 22 times each in two
        # hours, each pass depositing another copy of their comics in TARGET.
        # This covers *every* processing failure, not just moves -- the unpack
        # path was the gap. In-memory, so a restart retries everything.
        self._failed_files = {}

        # Last settings line announced, so reload_settings only speaks up when
        # something actually changed.
        self._last_settings_summary = None


    def reload_settings(self):
        ###
        # Re-reads the stored settings (a short-TTL cache, so a change made
        # in the web process is seen within a few seconds).
        ###
        self.directory = get_watch_dir() or "/downloads/temp"
        self.target_directory = get_target_dir() or "/downloads/processed"

        self.ignored_extensions = set(ext.lower() for ext in get_list("IGNORED_EXTENSIONS"))

        self.autoconvert = get_bool("AUTOCONVERT")
        self.subdirectories = get_bool("READ_SUBDIRECTORIES")
        self.move_directories = get_bool("MOVE_DIRECTORY")
        self.consolidate_directories = get_bool("CONSOLIDATE_DIRECTORIES")
        self.auto_rename_monitor = get_bool("AUTO_RENAME_MONITOR")
        self.auto_cleanup = get_bool("AUTO_CLEANUP_ORPHAN_FILES")
        self.cleanup_interval_hours = get_int("CLEANUP_INTERVAL_HOURS")
        self.reconcile_interval_minutes = get_int("RECONCILE_INTERVAL_MINUTES")

        summary = (
            f"Directory: {self.directory}, Target: {self.target_directory}, "
            f"Ignored: {self.ignored_extensions}, autoconvert: {self.autoconvert}, "
            f"subdirectories: {self.subdirectories}, move_directories: {self.move_directories}, "
            f"consolidate_directories: {self.consolidate_directories}, "
            f"auto_cleanup: {self.auto_cleanup}, "
            f"cleanup_interval: {self.cleanup_interval_hours}h, "
            f"reconcile_interval: {self.reconcile_interval_minutes}m"
        )
        # Announced only when something actually changed. This runs on every
        # file event and every sweep, so the banner plus its dump was 770 lines
        # of one reported two-hour log while saying the same thing 385 times.
        if summary != self._last_settings_summary:
            monitor_logger.info("********************// Config Reloaded //********************")
            monitor_logger.info(summary)
            self._last_settings_summary = summary
        else:
            monitor_logger.debug(summary)


    def unzip_file(self, zip_filename):
        """Unzip *zip_filename* beside itself. Returns True only if it worked.

        The extraction is **staged**. ``extractall`` writes members in order and
        raises on the first damaged one, so extracting straight into WATCH left
        the earlier members on disk *and* the zip in place: the next reconcile
        sweep extracted the same partial payload again, and every pass moved
        another copy of those comics into TARGET. One report reached
        ``Moon Knight V3 (v1998) #002 (19).cbz`` that way. Staging into a hidden
        scratch dir (which the sweep prunes, like every dot-name) means a
        half-extracted archive contributes nothing at all.
        """
        if not os.path.isfile(zip_filename):
            monitor_logger.warning(f"Zip not found, nothing to extract: {zip_filename}")
            return False

        # Extract into the zip's own folder (not the global watch root), so a zip
        # sitting in a subfolder unpacks beside itself rather than at WATCH root.
        extract_dir = os.path.dirname(zip_filename) or self.directory
        staging = os.path.join(
            extract_dir, f".clu_unzip_{os.path.basename(zip_filename)}"
        )
        shutil.rmtree(staging, ignore_errors=True)

        try:
            os.makedirs(staging, exist_ok=True)
            with zipfile.ZipFile(zip_filename, 'r') as zip_ref:
                zip_ref.extractall(staging)
            self._promote_staged(staging, extract_dir)
        except Exception as e:
            monitor_logger.error(f"Failed to extract {zip_filename}: {e}")
            record_problem(zip_filename, SOURCE_UNPACK, exc=e)
            return False
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        monitor_logger.info(f"Successfully extracted {zip_filename} into {extract_dir}")
        clear_problem(zip_filename, SOURCE_UNPACK)

        # Delete the zip file after extraction if it still exists
        if os.path.exists(zip_filename):
            try:
                os.remove(zip_filename)
                monitor_logger.info(f"Deleted zip file: {zip_filename}")
            except Exception as e:
                monitor_logger.error(f"Error deleting {zip_filename}: {e}")
        else:
            monitor_logger.info(f"Zip file {zip_filename} not found during deletion; it may have been already removed.")
        return True


    @staticmethod
    def _promote_staged(staging, dest_dir):
        """Move everything under *staging* into *dest_dir*.

        Same filesystem, so each entry is a rename. A name already taken in
        *dest_dir* is given a unique one rather than overwritten — a second
        archive of the same release must not clobber the first.
        """
        for entry in os.listdir(staging):
            src = os.path.join(staging, entry)
            dst = get_unique_filepath(os.path.join(dest_dir, entry))
            os.replace(src, dst)


    def _unwrap_staging_root(self):
        """Hidden work root under WATCH for multipart extraction scratch space."""
        return os.path.join(self.directory, ".clu_unwrap")


    def _release_parts_stable(self, folder_path):
        """True once every archive part in the release folder is size-stable, so
        we don't unwrap while parts are still being written by the download client."""
        try:
            from helpers.unwrap import is_archive_part
            for entry in os.listdir(folder_path):
                p = os.path.join(folder_path, entry)
                if os.path.isfile(p) and not is_hidden(p) and is_archive_part(entry):
                    if not self._is_download_complete(p):
                        return False
            return True
        except OSError:
            return False


    def _cleanup_release_cruft(self, folder_path):
        """Delete archive parts and release cruft (.nfo/.diz/.sfv/file_id.diz)
        from a successfully-unwrapped release folder. Staged comics are left."""
        from helpers.unwrap import is_archive_part, CRUFT_EXTS
        try:
            entries = os.listdir(folder_path)
        except OSError:
            return
        for entry in entries:
            p = os.path.join(folder_path, entry)
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(entry)[1].lower()
            if is_archive_part(entry) or ext in CRUFT_EXTS or entry.lower() == "file_id.diz":
                try:
                    os.remove(p)
                    monitor_logger.info(f"Removed release cruft: {p}")
                except OSError as e:
                    monitor_logger.error(f"Error removing {p}: {e}")


    def _handoff_unwrapped(self, staged_path):
        """Feed a comic staged by the unwrapper into the normal per-file
        pipeline (PDF/CBR -> CBZ, rename, move to TARGET).

        It used to convert a PDF itself, which made this the only route on
        which a PDF was converted at all, and its failure path recorded
        nothing: the PDF stayed in the folder and the next sweep moved it to
        TARGET raw (#834). The conversion lives in ``_process_file`` now, and
        a failure is backed off here exactly as ``_handle_file_if_complete``
        backs one off.
        """
        key = os.path.abspath(staged_path)
        with self._processing_lock:
            if key in self._in_flight:
                return
            self._in_flight.add(key)
        try:
            if self._process_file(staged_path) is False:
                self._record_processing_failure(key, staged_path)
        finally:
            with self._processing_lock:
                self._in_flight.discard(key)


    def _maybe_unwrap_release_folder(self, folder_path):
        """If ``folder_path`` is a Hybrid/Multipart release, unwrap it recursively
        and hand the emerged comic(s) to the pipeline. Returns True if the folder
        was claimed as a multipart release (so the caller prunes it from the
        per-file walk), False to let normal per-file processing handle it.
        """
        folder_abs = os.path.abspath(folder_path)
        watch_abs = os.path.abspath(self.directory)
        # Only operate on real subfolders of WATCH; never the watch root itself.
        if folder_abs == watch_abs or not folder_abs.startswith(watch_abs + os.sep):
            return False
        if is_hidden(folder_abs) or not os.path.isdir(folder_abs):
            return False

        if classify_release_folder(folder_abs) != MULTIPART_ARCHIVE:
            return False

        # Cooldown: a folder that recently failed/partially unwrapped is left
        # pruned (claimed) but not retried until its skip window elapses.
        if self._unwrap_backoff_active(folder_abs):
            monitor_logger.debug(f"Unwrap on cooldown, skipping: {folder_abs}")
            return True

        # Claim the folder so the sweep and a live event don't unwrap it twice.
        with self._processing_lock:
            if folder_abs in self._in_flight_dirs:
                return True
            self._in_flight_dirs.add(folder_abs)

        try:
            if not self._release_parts_stable(folder_abs):
                monitor_logger.info(f"Release parts still arriving, deferring unwrap: {folder_abs}")
                return True

            monitor_logger.info(f"Unwrapping multipart release: {folder_abs}")
            result = unwrap_release(folder_abs, self._unwrap_staging_root())

            try:
                if not result.comics:
                    # Nothing emerged — keep the source intact, back off, and
                    # put the folder on the Library Health page (#844).
                    self._report_unwrap_failure(
                        folder_abs, CLASS_RELEASE_UNWRAP_FAILED,
                        f"No comic could be extracted from this release "
                        f"({result.reason}). A volume may be missing or damaged.",
                    )
                    return True

                # Stage every emerged comic into the release folder under the
                # cleaned release name, then process each. Staging all first keeps
                # the folder non-empty until the last hand-off prunes it.
                folder_name = strip_comic_extension(os.path.basename(folder_abs))
                base = clean_directory_name(folder_name) or folder_name
                staged = []
                for idx, comic in enumerate(result.comics):
                    c_ext = os.path.splitext(comic)[1]
                    name = f"{base}{c_ext}" if len(result.comics) == 1 else f"{base} ({idx + 1}){c_ext}"
                    dest = get_unique_filepath(os.path.join(folder_abs, name))
                    try:
                        shutil.move(comic, dest)
                        from helpers import match_parent_permissions
                        match_parent_permissions(dest)
                        staged.append(dest)
                    except Exception as e:
                        monitor_logger.error(f"Failed to stage unwrapped comic {comic}: {e}")

                if not staged:
                    self._report_unwrap_failure(
                        folder_abs, CLASS_RELEASE_UNWRAP_FAILED,
                        "The release was extracted, but its comic could not be "
                        "moved out of the scratch folder.",
                    )
                    return True

                if result.partial:
                    # Some parts failed to extract: hand off what we got but keep
                    # the source parts for manual recovery, and don't re-hand-off.
                    self._report_unwrap_failure(
                        folder_abs, CLASS_RELEASE_UNWRAP_PARTIAL,
                        "Some archive parts of this release could not be "
                        "extracted. What did come out was processed; the "
                        "parts were kept.",
                        delay=24 * 3600,
                    )
                else:
                    self._cleanup_release_cruft(folder_abs)
                    self._failed_unwraps.pop(folder_abs, None)
                    clear_problem(folder_abs, SOURCE_UNPACK)

                for s in staged:
                    self._handoff_unwrapped(s)
                return True
            finally:
                # Always remove the extraction scratch dir.
                if result.work_dir and os.path.isdir(result.work_dir):
                    shutil.rmtree(result.work_dir, ignore_errors=True)
        except Exception as e:
            monitor_logger.error(f"Error unwrapping release {folder_abs}: {e}")
            self._report_unwrap_failure(
                folder_abs, CLASS_RELEASE_UNWRAP_FAILED,
                f"The release could not be unwrapped: {e}",
            )
            return True
        finally:
            with self._processing_lock:
                self._in_flight_dirs.discard(folder_abs)


    @staticmethod
    def _release_fingerprint(folder_path):
        """(name, size, mtime) of every archive part in a release folder.

        Parts only: a comic staged by a partial unwrap comes and goes, and must
        not read as "the release changed". A missing volume arriving does.
        """
        from helpers.unwrap import is_archive_part
        parts = []
        try:
            for entry in os.listdir(folder_path):
                if not is_archive_part(entry):
                    continue
                try:
                    st = os.stat(os.path.join(folder_path, entry))
                except OSError:
                    continue
                parts.append((entry, st.st_size, st.st_mtime))
        except OSError:
            return None
        return tuple(sorted(parts))

    def _unwrap_backoff_active(self, folder_abs):
        """True when this release last failed, is unchanged, and is cooling down."""
        entry = self._failed_unwraps.get(folder_abs)
        if not entry:
            return False
        fingerprint, _failures, retry_at = entry
        if self._release_fingerprint(folder_abs) != fingerprint:
            # A part arrived or was replaced: new content, new attempt.
            del self._failed_unwraps[folder_abs]
            return False
        return time.time() < retry_at

    def _report_unwrap_failure(self, folder_abs, error_class, message, delay=None):
        """Back a failed release off and list it on Library Health.

        A release that cannot be extracted (a missing first volume, say) cannot
        fix itself, and the orphan sweep never removes it. It used to be
        re-extracted every cooldown for as long as it sat in WATCH, with one
        WARNING per attempt and nothing on any page (#844). Now the retry backs
        off, a changed part set earns a fresh attempt at once, the WARNING is
        logged on the first failure only, and the folder gets a
        ``SOURCE_UNPACK`` row, which a later success clears.
        """
        previous = self._failed_unwraps.get(folder_abs)
        failures = (previous[1] + 1) if previous else 1
        if delay is None:
            base = max(self.reconcile_interval_minutes, 5) * 60
            delay = min(base * (2 ** (failures - 1)), ORPHAN_MIN_AGE_SECONDS)
        self._failed_unwraps[folder_abs] = (
            self._release_fingerprint(folder_abs), failures, time.time() + delay
        )
        log = monitor_logger.warning if failures == 1 else monitor_logger.debug
        log(
            f"Release not unwrapped ({error_class}): {message} Keeping the "
            f"source and retrying in {delay // 60:.0f}m; see the Library "
            f"Health page: {folder_abs}"
        )
        record_problem(
            folder_abs, SOURCE_UNPACK, error_class=error_class, error_message=message
        )


    def on_created(self, event):
        # Refresh settings on every event
        self.reload_settings()

        if not event.is_directory:
            self._handle_file_if_complete(event.src_path)
            monitor_logger.info(f"File created: {event.src_path}")
        else:
            monitor_logger.info(f"Directory created: {event.src_path}")
            if self._maybe_unwrap_release_folder(event.src_path):
                return
            self._scan_directory(event.src_path)


    def on_modified(self, event):
        self.reload_settings()

        if not event.is_directory:
            self._handle_file_if_complete(event.src_path)
            monitor_logger.info(f"File Modified: {event.src_path}")


    def on_moved(self, event):
        self.reload_settings()

        if not event.is_directory:
            self._handle_file_if_complete(event.dest_path)
            monitor_logger.info(f"File Moved: {event.dest_path}")
        else:
            monitor_logger.info(f"Directory Moved: {event.dest_path}")
            if self._maybe_unwrap_release_folder(event.dest_path):
                return
            self._scan_directory(event.dest_path)


    def _scan_directory(self, directory):
        for root, dirs, files in os.walk(directory):
            # Skip hidden directories from being traversed.
            dirs[:] = [d for d in dirs
                       if not is_hidden(os.path.join(root, d)) and not is_scratch_dir(d)]
            for file in files:
                file_path = os.path.join(root, file)
                # Skip hidden files.
                if is_hidden(file_path):
                    continue
                self._handle_file_if_complete(file_path)
                monitor_logger.info(f"Scanning directory - found file: {file_path}")


    def _is_in_ignored_dir(self, filepath):
        """True when any folder between WATCH and *filepath* is hidden or a
        conversion scratch dir.

        ``is_hidden()`` only inspects a basename, and PollingObserver snapshots
        hidden directories too -- so without this check a live ``on_created`` for
        "WATCH/.temp_Foo/page001.jpg" (or "WATCH/.clu_unwrap/...") reaches the
        code below, where the page's own name looks perfectly ordinary, and gets
        moved to TARGET. The ``dirs[:]`` prunes in the walks only protect the
        sweep path, never the live-event path.
        """
        try:
            rel = os.path.relpath(os.path.abspath(filepath),
                                  os.path.abspath(self.directory))
        except ValueError:
            # Different drive on Windows -- not under WATCH, nothing to prune.
            return False
        parts = rel.split(os.sep)
        if parts and parts[0] == os.pardir:
            return False
        # Rebuild each ancestor as a real path: is_hidden() stats the path on
        # Windows and only guards AttributeError, so a bare component name would
        # raise FileNotFoundError.
        current = os.path.abspath(self.directory)
        for part in parts[:-1]:
            current = os.path.join(current, part)
            if is_scratch_dir(part) or is_hidden(current):
                return True
        return False


    def _handle_file_if_complete(self, filepath):
        # Skip anything living under a hidden or conversion-scratch folder.
        if self._is_in_ignored_dir(filepath):
            monitor_logger.debug(f"Skipping file under ignored directory: {filepath}")
            return

        # Skip hidden files.
        if is_hidden(filepath):
            monitor_logger.info(f"Skipping hidden file: {filepath}")
            return

        _, extension = os.path.splitext(filepath)
        extension = extension.lower()

        # Skip files that live under a release folder currently being unwrapped —
        # its archive parts must not be moved/unzipped individually by this loop.
        key_abs = os.path.abspath(filepath)
        with self._processing_lock:
            for d in self._in_flight_dirs:
                if key_abs == d or key_abs.startswith(d + os.sep):
                    monitor_logger.debug(f"Skipping file under in-flight unwrap dir: {filepath}")
                    return

        # Check if this is a temporary download file that should be ignored
        if self._is_temporary_download_file(filepath, extension):
            monitor_logger.info(f"Ignoring temporary download file: {filepath}")
            return

        # If the extension is in the ignored list, ignore it -- unless it is an
        # archive. Unpacking is unconditional, and .zip/.rar are on the shipped
        # IGNORED_EXTENSIONS list precisely because they are not comics to move:
        # honouring the list here would mean the monitor never opens one.
        if extension in self.ignored_extensions:
            if extension in ARCHIVE_EXTS:
                monitor_logger.info(f"Archive detected, claiming for unpack: {filepath}")
            else:
                monitor_logger.info(f"Ignoring file with extension '{extension}': {filepath}")
                return

        # Claim the file so the reconciliation sweep and a live watchdog event
        # can't process it concurrently. Skip if another thread already holds it.
        key = os.path.abspath(filepath)

        # A previous pass over this exact content failed. Checked here, before
        # the 5-second stability wait and before the file is opened at all, so a
        # damaged archive costs nothing per sweep instead of being re-extracted
        # every five minutes for as long as it sits in WATCH.
        if self._processing_backoff_active(key, filepath):
            return

        with self._processing_lock:
            if key in self._in_flight:
                monitor_logger.debug(f"Already processing, skipping: {filepath}")
                return
            self._in_flight.add(key)

        try:
            if self._is_download_complete(filepath):
                outcome = self._process_file(filepath)
                if outcome is True:
                    monitor_logger.info(f"File Download Complete: {filepath}")
                elif outcome is False:
                    # Only a real failure earns a backoff. "Nothing to do"
                    # (None) is neither a completion to announce nor a failure
                    # to hold against the file.
                    self._record_processing_failure(key, filepath)
            elif not os.path.exists(filepath):
                # File vanished during the stability check — almost always because
                # api.py renamed it in place (e.g. to its " (1)" form). Expected;
                # the renamed file gets picked up by its own event or the next
                # reconciliation sweep.
                monitor_logger.debug(f"File changed/renamed during stability check; will retry: {filepath}")
            else:
                monitor_logger.info(f"File not yet complete: {filepath}")
        finally:
            with self._processing_lock:
                self._in_flight.discard(key)

    def _is_temporary_download_file(self, filepath, extension):
        """Whether *filepath* is an in-progress download rather than a comic.

        Thin wrapper over core.download_utils.is_temporary_download_file, which
        is the single copy -- routes/files.py's /cleanup-orphan-files used to
        carry a byte-identical duplicate, and the two drifted: neither learned
        about ".dctmp". *extension* is accepted for the existing call signature
        and unused, because the check is on the whole name -- a partial wears
        its real extension too ("X.cbr.dctmp", "X.zip.0.crdownload").
        """
        return is_temporary_download_file(filepath)

    def cleanup_orphan_files(self):
        """
        Clean up orphan temporary files in the WATCH directory.
        This should be called periodically or on startup.

        A temp file is only orphaned once it has stopped growing. This sweep had
        no age check at all and ran hourly, so it deleted downloads that were
        still running -- 64 MB and 32 MB mid-transfer in one reported case. The
        writer keeps filling its now-unlinked handle and then fails at the final
        rename with ENOENT, which is a *retryable* failure, so the download is
        re-queued under a fresh name and killed again an hour later. That is how
        one pack was fetched sixteen times over.

        The monitor is a separate process from api.py and cannot see
        ``download_progress``, so mtime is the only evidence available here.
        """
        try:
            monitor_logger.info(f"Starting cleanup of orphan files in: {self.directory}")

            if not os.path.exists(self.directory):
                monitor_logger.info("Watch directory does not exist, skipping cleanup")
                return

            cleaned_count = 0
            total_size_cleaned = 0
            active_count = 0
            cutoff = time.time() - ORPHAN_MIN_AGE_SECONDS

            for root, dirs, files in os.walk(self.directory):
                # Skip hidden directories and conversion scratch dirs
                dirs[:] = [d for d in dirs
                           if not is_hidden(os.path.join(root, d)) and not is_scratch_dir(d)]
                
                for file in files:
                    file_path = os.path.join(root, file)
                    
                    # Skip hidden files
                    if is_hidden(file_path):
                        continue
                    
                    # Check if this is a temporary download file WE may delete.
                    # is_reapable_temp_file, not _is_temporary_download_file:
                    # an AirDC++ .dctmp is a file we must never process AND must
                    # never delete -- it is another client's live queue state.
                    if is_reapable_temp_file(file_path):
                        try:
                            # Still being written to: leave it for the download
                            # that owns it. A missing file is already gone.
                            try:
                                if os.path.getmtime(file_path) > cutoff:
                                    active_count += 1
                                    continue
                            except FileNotFoundError:
                                continue

                            file_size = os.path.getsize(file_path)
                            os.remove(file_path)
                            cleaned_count += 1
                            total_size_cleaned += file_size
                            monitor_logger.info(f"Cleaned up orphan file: {file_path} ({format_size(file_size)})")
                        except Exception as e:
                            monitor_logger.error(f"Error cleaning up orphan file {file_path}: {e}")
            
            if active_count:
                monitor_logger.info(
                    f"Cleanup skipped {active_count} temp file(s) modified in the "
                    f"last {ORPHAN_MIN_AGE_SECONDS // 60} minutes — still downloading"
                )

            if cleaned_count > 0:
                monitor_logger.info(f"Cleanup completed: {cleaned_count} files removed, {format_size(total_size_cleaned)} freed")
            else:
                monitor_logger.info("No orphan files found during cleanup")

        except Exception as e:
            monitor_logger.error(f"Error during orphan file cleanup: {e}")


    def reconcile_directory(self):
        """Safety-net sweep: re-scan WATCH and process any comic file stranded
        by a missed watchdog event.

        The monitor otherwise relies solely on live watchdog events plus a
        one-time startup scan, so a file that misses its event (observer poll
        coalescing, api.py's in-place rename firing during the stability check,
        a transient move error, or a restart gap) would sit in WATCH forever.
        This periodic sweep drains those files.

        Idempotent and safe to run alongside live events: each file is claimed
        via the in-flight lock in ``_handle_file_if_complete``, so the sweep and
        the observer thread never move the same file at once. Temporary/ignored/
        hidden files are filtered there too, and only size-stable files are
        moved, so re-driving the whole directory is harmless.
        """
        try:
            self.reload_settings()
            if not os.path.isdir(self.directory):
                monitor_logger.debug(f"Reconciliation skipped, directory missing: {self.directory}")
                return

            monitor_logger.info(f"Running reconciliation sweep of: {self.directory}")
            for root, dirs, files in os.walk(self.directory):
                # Skip hidden directories and conversion scratch dirs.
                dirs[:] = [d for d in dirs
                           if not is_hidden(os.path.join(root, d)) and not is_scratch_dir(d)]
                # Offer each subfolder to the multipart unwrapper first; prune any
                # it claims so the per-file loop never sees the obfuscated parts.
                kept = []
                for d in dirs:
                    if self._maybe_unwrap_release_folder(os.path.join(root, d)):
                        continue
                    kept.append(d)
                dirs[:] = kept
                # Sorted, so a .cbr is handled before a .cbz of the same name
                # and still finds it beside itself (_cbr_to_comic). ext4 lists
                # in hash order: taken first, the .cbz was moved away and the
                # .cbr converted into a second "<name> (1).cbz".
                for file in sorted(files):
                    file_path = os.path.join(root, file)
                    if is_hidden(file_path):
                        continue
                    self._handle_file_if_complete(file_path)
        except Exception as e:
            monitor_logger.error(f"Error during reconciliation sweep: {e}")


    def _rename_file(self, filepath):
        # Skip renaming if the file is hidden.
        if is_hidden(filepath):
            monitor_logger.info(f"Skipping renaming for hidden file: {filepath}")
            return None

        try:
            new_filepath = rename_file(filepath)
            if new_filepath:
                monitor_logger.info(f"Renamed File: {new_filepath}")
            return new_filepath
        except Exception as e:
            monitor_logger.info(f"Error renaming file {filepath}: {e}")
            # RENAME_FAILED, not None: the caller logs "No rename needed" for a
            # falsy return, which is a lie when the rename actually raised, and
            # it is the only line distinguishing the two in the log.
            return RENAME_FAILED


    def _process_archive(self, filepath):
        """Open a loose ``.zip``/``.rar`` that landed in WATCH.

        Unpacking is unconditional -- there is no setting for it -- but it is
        content-aware, because the two archive shapes need opposite handling:

        * a *pack* of ready comics is extracted beside itself and deleted;
        * an archive of page images IS the comic, so it is turned into a ``.cbz``
          rather than exploded into loose page images the pipeline would then
          move to TARGET one at a time.

        An archive we cannot read falls back to a blind extraction, so nothing is
        ever stranded in WATCH.

        Returns True when the archive was dealt with. A False return is what
        stops the 5-minute reconcile sweep re-opening a damaged archive forever.
        """
        ext = os.path.splitext(filepath)[1].lower()

        # If this archive is one part of a multipart/hybrid release, hand the
        # whole folder to the unwrapper instead of opening the lone obfuscated
        # part (closes the race where a part's file event fires before the
        # folder-level pre-pass claims it).
        parent = os.path.dirname(os.path.abspath(filepath))
        if (parent != os.path.abspath(self.directory)
                and self._maybe_unwrap_release_folder(parent)):
            return True

        kind = classify_archive(filepath)
        monitor_logger.info(f"Archive {filepath} classified as {kind}")

        if kind == COMIC_ARCHIVE:
            comic = self._archive_to_comic(filepath, ext)
            if not comic:
                record_problem(
                    filepath, SOURCE_UNPACK,
                    error_class="ArchiveToComicFailed",
                    error_message="The archive holds page images but could not "
                                  "be turned into a .cbz",
                )
                return False
            # The comic is a brand-new path in WATCH, so its own rename/create
            # event can land while we are still processing it. Claim it under the
            # same lock _handle_file_if_complete uses or both threads move it.
            key = os.path.abspath(comic)
            with self._processing_lock:
                if key in self._in_flight:
                    return True
                self._in_flight.add(key)
            try:
                self._process_file(comic)
            finally:
                with self._processing_lock:
                    self._in_flight.discard(key)
            clear_problem(filepath, SOURCE_UNPACK)
            return True

        # PACKED_COMICS and UNKNOWN_ARCHIVE both extract; whatever emerges comes
        # back through the normal per-file path via its own event or the sweep.
        if ext == ".zip":
            return self.unzip_file(filepath)
        return self._unrar_file(filepath)


    def _archive_to_comic(self, filepath, ext):
        """Turn a pages-inside archive into a ``.cbz``. Returns the new path."""
        if ext == ".zip":
            # A zip of pages already *is* a cbz -- rename rather than repack.
            target = get_unique_filepath(os.path.splitext(filepath)[0] + ".cbz")
            try:
                os.rename(filepath, target)
                match_parent_permissions(target)
                monitor_logger.info(f"Archive of pages renamed to comic: {target}")
                return target
            except Exception as e:
                monitor_logger.error(f"Error renaming {filepath} to {target}: {e}")
                return None

        cbz_path = os.path.splitext(filepath)[0] + ".cbz"
        try:
            converted = convert_to_cbz(filepath)
        except Exception as e:
            monitor_logger.error(f"Error converting {filepath} to CBZ: {e}")
            return None
        # The return value, not os.path.exists: a conversion that wrote a
        # complete CBZ and then failed leaves the source archive in place, and
        # handing the CBZ on from here would put both into TARGET.
        if converted:
            match_parent_permissions(cbz_path)
            monitor_logger.info(f"Archive of pages converted to comic: {cbz_path}")
            return cbz_path
        monitor_logger.error(f"Conversion failed for: {filepath}")
        return None


    def _pdf_to_comic(self, filepath):
        """Convert a PDF in WATCH to a sibling ``.cbz``. Returns the new path,
        or None when the conversion failed and the PDF is still there.

        Done here, before the move, rather than in TARGET as for a ``.cbr``:
        a PDF that will not convert must stay out of TARGET, where the wanted
        sweep would file it into the library as it is.
        """
        cbz_path = os.path.splitext(filepath)[0] + ".cbz"
        if os.path.exists(cbz_path):
            # Its own comic, on its way to TARGET. Not a damaged PDF, so no
            # Library Health row: the backoff retries once the name is free.
            monitor_logger.warning(
                f"'{cbz_path}' already exists; converting '{filepath}' later"
            )
            return None

        monitor_logger.info(f"Converting PDF to CBZ: {filepath}")
        try:
            from cbz_ops.pdf import process_pdf_file
            converted = process_pdf_file(filepath)
            error = None
        except Exception as e:
            converted, error = False, e
        # The return value, not os.path.exists(cbz_path) -- see _archive_to_comic.
        if not converted:
            monitor_logger.error(
                f"PDF conversion failed for '{filepath}'"
                f"{f': {error}' if error else ''}; leaving it in WATCH. "
                f"See the Library Health page."
            )
            record_problem(
                filepath, SOURCE_CONVERT,
                error_class=CLASS_PDF_FAILED,
                error_message=(
                    f"The PDF could not be converted to CBZ: {error}" if error
                    else "The PDF could not be converted to CBZ"
                ),
            )
            return None
        clear_problem(filepath, SOURCE_CONVERT)
        match_parent_permissions(cbz_path)
        monitor_logger.info(f"PDF converted to comic: {cbz_path}")
        return cbz_path


    def _process_new_watch_path(self, path):
        """Run ``_process_file`` on a path this handler just created in WATCH.

        A conversion or relabel leaves a brand-new WATCH entry, so the observer
        can raise its own event for it while we are still working. Claim it
        under the lock ``_handle_file_if_complete`` uses, or two threads move
        one file.
        """
        key = os.path.abspath(path)
        with self._processing_lock:
            if key in self._in_flight:
                return True
            self._in_flight.add(key)
        try:
            return self._process_file(path)
        finally:
            with self._processing_lock:
                self._in_flight.discard(key)

    def _relabel_mislabelled_cbz(self, filepath):
        """Rename a RAR or 7-Zip archive named ``.cbz`` to ``.cbr``, in WATCH.

        Returns the new path, or None when the file is a real CBZ, was left
        alone, or could not be renamed. Every decision used to be made on the
        name, and such a file reached the library as a "CBZ" nothing could
        preview, tag or edit. A RAR is always relabelled (that is its right
        label). A 7z only when it will be converted: ``.cbr`` would be one
        more wrong label for it.
        """
        real_format = mislabelled_cbz_format(filepath)
        if not real_format:
            return None
        if real_format != 'rar' and not self.autoconvert:
            monitor_logger.warning(
                f"'{filepath}' is a {real_format} archive named .cbz and "
                f"auto-conversion is disabled; Rebuild it to make it a real CBZ."
            )
            return None
        relabelled = get_unique_filepath(os.path.splitext(filepath)[0] + '.cbr')
        try:
            os.replace(filepath, relabelled)
        except OSError as e:
            monitor_logger.error(
                f"'{filepath}' is a {real_format} archive named .cbz and "
                f"could not be renamed to .cbr: {e}"
            )
            return None
        monitor_logger.warning(
            f"'{os.path.basename(filepath)}' is a {real_format} archive "
            f"named .cbz; renamed to '{os.path.basename(relabelled)}'"
        )
        return relabelled

    def _cbr_to_comic(self, filepath):
        """Convert a ``.cbr`` or ``.cb7`` in WATCH to a sibling ``.cbz``.
        Returns the new path, or None when it was not converted and the source
        is still there.

        Unlike a PDF, a ``.cbr`` that will not convert is still a comic, so
        None is not a failure to the caller: the file is moved to TARGET under
        its own name, as it always was. The same goes for a ``.cb7``.
        """
        cbz_path = os.path.splitext(filepath)[0] + ".cbz"
        ext = os.path.splitext(filepath)[1].lower()
        if os.path.exists(cbz_path):
            # Its own comic on its way to TARGET, or the leftover of an
            # earlier failed conversion. Never overwritten.
            monitor_logger.info(f"CBZ already exists, skipping conversion: {cbz_path}")
            return None
        try:
            if os.path.getsize(filepath) == 0:
                monitor_logger.warning(f"Skipping conversion — file is empty: {filepath}")
                return None
        except OSError:
            return None

        monitor_logger.info(
            f"Converting {ext[1:].upper()} to CBZ before the move: {filepath}"
        )
        try:
            converted = convert_to_cbz(filepath)
            error = None
        except Exception as e:
            converted, error = False, e
        # The return value, NOT os.path.exists(cbz_path). A conversion can
        # write a complete CBZ and still fail afterwards, and when it does
        # convert_to_cbz deliberately leaves the source .cbr in place. Testing
        # the filesystem reported those as "Converted to" while app.log
        # recorded "Failed to convert" a second earlier.
        if converted:
            match_parent_permissions(cbz_path)
            monitor_logger.info(f"Converted to: {cbz_path}")
            return cbz_path

        # convert_to_cbz listed the failure against the WATCH path, which the
        # .cbr is about to leave. TARGET is not the library and holds no rows.
        clear_problem(filepath, SOURCE_CONVERT)
        leftover = (
            f" It left '{cbz_path}' behind, which is moved as its own file."
            if os.path.exists(cbz_path) else ""
        )
        monitor_logger.error(
            f"Conversion failed for '{filepath}'"
            f"{f': {error}' if error else ''}; moving the {ext} as it is."
            f"{leftover}"
        )
        return None


    def _unrar_file(self, filepath):
        """Extract a ``.rar`` beside itself, deleting it only once that worked.

        Returns True only on a complete extraction. A rar that yields some
        members and loses others is a failure here for the same reason a
        half-extracted zip is: the archive stays in WATCH, and a pass that
        "half worked" every five minutes is how duplicates accumulate.

        Staged like ``unzip_file``, and for one more reason: the extractor
        discards a partial attempt by emptying the directory it was given, and
        that directory used to be WATCH itself.
        """
        extract_dir = os.path.dirname(filepath) or self.directory
        staging = os.path.join(
            extract_dir, f".clu_unrar_{os.path.basename(filepath)}"
        )
        shutil.rmtree(staging, ignore_errors=True)
        try:
            os.makedirs(staging, exist_ok=True)
            ok, missing = extract_rar_with_unar(filepath, staging)
            if ok:
                self._promote_staged(staging, extract_dir)
        except Exception as e:
            monitor_logger.error(f"Error extracting {filepath}: {e}")
            record_problem(filepath, SOURCE_UNPACK, exc=e)
            return False
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        if not ok:
            if missing:
                monitor_logger.error(
                    f"{missing} file(s) failed to extract from {filepath}; "
                    f"leaving it in place"
                )
                record_problem(
                    filepath, SOURCE_UNPACK,
                    error_class="RarExtractPartial",
                    error_message=f"{missing} file(s) could not be extracted",
                )
            else:
                monitor_logger.error(f"Could not extract {filepath}; leaving it in place")
                record_problem(
                    filepath, SOURCE_UNPACK,
                    error_class="RarExtractFailed",
                    error_message="No tool could extract this archive",
                )
            return False
        monitor_logger.info(f"Successfully extracted {filepath} into {extract_dir}")
        clear_problem(filepath, SOURCE_UNPACK)
        try:
            os.remove(filepath)
            monitor_logger.info(f"Deleted archive: {filepath}")
        except Exception as e:
            monitor_logger.error(f"Error deleting {filepath}: {e}")
        return True


    def _process_file(self, filepath):
        """Rename and move one WATCH file, or unpack it if it is an archive.

        Returns True when the file was dealt with. The caller needs that answer:
        it used to log "File Download Complete" unconditionally, on the line
        after a swallowed failure, and nothing recorded the failure at all -- so
        a damaged archive was retried by every sweep for as long as it sat in
        WATCH. Same rule as ``convert_to_cbz``: the operation reports its own
        outcome, and a filesystem test is a different question.
        """
        try:
            monitor_logger.info(f"Processing file: {filepath}")

            # Archives are always opened; how depends on what is inside them.
            extension = os.path.splitext(filepath)[1].lower()
            if extension in ARCHIVE_EXTS:
                return self._process_archive(filepath)

            # Old-style volumes (".r00") and release cruft (".nfo") are not in
            # ARCHIVE_EXTS, but their own file event must still hand the folder
            # to the unwrapper, or each part is moved to TARGET on its own. A
            # folder already being unwrapped is skipped: its output comes here.
            parent = os.path.dirname(os.path.abspath(filepath))
            if (parent != os.path.abspath(self.directory)
                    and parent not in self._in_flight_dirs
                    and self._maybe_unwrap_release_folder(parent)):
                return True

            # A PDF is converted whichever way it got here: dropped loose,
            # extracted from a pack, or staged by the unwrapper. Only that
            # last route converted one before, so every other PDF was renamed
            # and moved to TARGET as a .pdf (#834).
            if extension == ".pdf" and self.autoconvert:
                comic = self._pdf_to_comic(filepath)
                if not comic:
                    return False
                return self._process_new_watch_path(comic)

            # A RAR or 7-Zip archive named .cbz gets its real label here, in
            # WATCH, so the CBR step below converts it before anything reaches
            # TARGET.
            if extension == ".cbz":
                relabelled = self._relabel_mislabelled_cbz(filepath)
                if relabelled:
                    # The .cbz name is free again, and the conversion below
                    # normally writes its result back to it. Give up our claim
                    # on that name, or the converted comic would be answered
                    # "already being processed" by our own caller's claim and
                    # sit in WATCH until the next sweep.
                    with self._processing_lock:
                        self._in_flight.discard(os.path.abspath(filepath))
                    return self._process_new_watch_path(relabelled)

            # A .cbr is converted here, before the move (#870). It used to be
            # moved to TARGET first and converted there, and WATCH reads as
            # empty from the moment of that move: the wanted sweep api.py
            # starts on "WATCH is empty" filed the .cbr into the library
            # mid-conversion and the .cbz was written into TARGET afterwards,
            # where nothing ever claimed it. While the conversion runs the
            # .cbr is still in WATCH, so that sweep waits for it.
            #
            # A .cb7 takes the same step (#915): the conversion ladder ends in
            # 7z and unar, which read it. It used to be moved to TARGET as it
            # was, with nothing in the log, while the same archive named .cbz
            # was converted by the relabel above.
            if extension in CONVERTIBLE_COMIC_EXTS:
                if self.autoconvert:
                    comic = self._cbr_to_comic(filepath)
                    if comic:
                        return self._process_new_watch_path(comic)
                    # Not converted: the file goes on as it is, below.
                elif extension == ".cb7":
                    # A .cbr is read everywhere in CLU; a .cb7 is read by
                    # nothing here and by few readers, so say it went through.
                    monitor_logger.warning(
                        f"'{filepath}' is a 7-Zip comic (.cb7) and "
                        f"auto-conversion is disabled; moving it unconverted. "
                        f"Most readers do not open .cb7."
                    )

            if self.auto_rename_monitor:
                renamed_filepath = self._rename_file(filepath)
                if renamed_filepath is RENAME_FAILED:
                    # Move it under its existing name -- a name we could not
                    # improve is no reason to strand the file in WATCH.
                    monitor_logger.warning(f"Rename failed, moving as-is: {filepath}")
                    return self._move_file(filepath)
                if not renamed_filepath or renamed_filepath == filepath:
                    monitor_logger.info(f"No rename needed for: {filepath}")
                    return self._move_file(filepath)
                monitor_logger.info(f"Renamed file: {renamed_filepath}")
                # The rename created a brand-new WATCH entry, so the observer
                # can raise its own event and drive a second, concurrent
                # _handle_file_if_complete keyed on a path never claimed here.
                # The archive branch above already re-claims for this reason;
                # this one did not, and two threads moving one file is how a
                # rename target collected " (1)" suffixes.
                key = os.path.abspath(renamed_filepath)
                with self._processing_lock:
                    if key in self._in_flight:
                        return True
                    self._in_flight.add(key)
                try:
                    return self._move_file(renamed_filepath)
                finally:
                    with self._processing_lock:
                        self._in_flight.discard(key)

            monitor_logger.info(f"Auto-rename disabled, moving file as-is: {filepath}")
            return self._move_file(filepath)

        except Exception as e:
            monitor_logger.error(f"Error processing {filepath}: {e}")
            return False


    @staticmethod
    def _file_fingerprint(filepath):
        """(mtime, size) of *filepath*, or None if it cannot be stated.

        A file that changed since it last failed deserves a fresh attempt, so
        the backoff is keyed on content rather than on the path alone. The file
        that failed is often the one about to become valid -- a re-downloaded
        archive lands at the same path -- and a path-only key would hold the
        good copy back for the whole cooldown.
        """
        try:
            st = os.stat(filepath)
            return (st.st_mtime, st.st_size)
        except OSError:
            return None

    def _processing_backoff_active(self, key, filepath):
        """True when *filepath* last failed and its cooldown has not expired."""
        entry = self._failed_files.get(key)
        if not entry:
            return False
        fingerprint, _failures, retry_at = entry
        if self._file_fingerprint(filepath) != fingerprint:
            # The file changed -- new content, new attempt.
            del self._failed_files[key]
            return False
        if time.time() >= retry_at:
            return False
        monitor_logger.debug(
            f"Processing backoff active until {retry_at:.0f}, skipping: {filepath}"
        )
        return True

    def _record_processing_failure(self, key, filepath):
        """Back the next attempt off exponentially, capped at the orphan grace period."""
        previous = self._failed_files.get(key)
        failures = (previous[1] + 1) if previous else 1
        base = max(self.reconcile_interval_minutes, 1) * 60
        delay = min(base * (2 ** (failures - 1)), ORPHAN_MIN_AGE_SECONDS)
        self._failed_files[key] = (
            self._file_fingerprint(filepath), failures, time.time() + delay
        )
        if failures == 1:
            monitor_logger.warning(
                f"Processing failed; retrying in {delay // 60:.0f}m and backing "
                f"off on further failures: {filepath}"
            )

    def _move_file(self, filepath):
        """
        Moves the file from its source location to the target directory,
        Conversion is not done here: a ``.cbr`` or PDF is converted in WATCH,
        by ``_process_file``, before it gets this far.
        If move_directories is True, the file is renamed based on its original
        sub-directory structure (flattening the hierarchy).

        Returns True when the file was moved, False when the move failed and
        should be backed off, and ``None`` when there was nothing to do -- the
        file is gone, hidden, still downloading, or already in a cooldown. The
        three cases are genuinely different to the caller: only False earns a
        backoff entry, and only True earns a "File Download Complete" line.
        """

        if not os.path.exists(filepath):
            monitor_logger.info(f"File not found for moving: {filepath}")
            self._failed_files.pop(os.path.abspath(filepath), None)
            return None

        # A previous move failed and its cooldown has not expired. Checked before
        # the stability wait and before any copy is attempted, so a source we
        # cannot unlink stops costing a full copy into TARGET every sweep.
        move_key = os.path.abspath(filepath)
        if self._processing_backoff_active(move_key, filepath):
            return None

        # Skip moving hidden files.
        if is_hidden(filepath):
            monitor_logger.info(f"Skipping moving hidden file: {filepath}")
            return None

        # Wait for file download completion.
        monitor_logger.info(f"Waiting for '{filepath}' to finish downloading before moving...")
        if not _wait_for_download_completion(filepath):
            monitor_logger.warning(f"File not yet complete: {filepath}")
            return None  # Exit early; do not move an incomplete file

        target_path = None

        # Consolidate single-file directories into a series folder
        if self.consolidate_directories:
            source_dir = os.path.dirname(filepath)
            watch_dir = os.path.abspath(self.directory)
            abs_source_dir = os.path.abspath(source_dir)

            # Only consolidate if file is in a subdirectory of the watch folder
            if abs_source_dir != watch_dir:
                # Cache the original file count when we first see this directory
                if abs_source_dir not in self._initial_dir_file_counts:
                    try:
                        dir_files = [f for f in os.listdir(source_dir)
                                    if os.path.isfile(os.path.join(source_dir, f))]
                        self._initial_dir_file_counts[abs_source_dir] = len(dir_files)
                    except Exception:
                        self._initial_dir_file_counts[abs_source_dir] = 0

                original_count = self._initial_dir_file_counts.get(abs_source_dir, 0)

                if original_count == 1:
                    # Derive series name from directory name
                    dir_name = strip_comic_extension(os.path.basename(abs_source_dir))
                    series_name = re.sub(r'\s*\([^)]*\)', '', dir_name)  # Strip parenthetical groups
                    series_name = re.sub(r'\s+\d+\s*$', '', series_name)  # Strip trailing issue number
                    series_name = series_name.strip()

                    if series_name:
                        filename = os.path.basename(filepath)
                        target_path = os.path.join(self.target_directory, series_name, filename)
                        monitor_logger.info(
                            f"Consolidating: '{dir_name}' -> series folder '{series_name}'"
                        )

        if target_path is None:
            if self.move_directories:
                # Calculate the relative path from the source directory.
                rel_path = os.path.relpath(filepath, self.directory)
                # Build the target path preserving the sub-directory structure.
                target_path = os.path.join(self.target_directory, rel_path)
            else:
                # If not moving directories, keep the original filename.
                filename = os.path.basename(filepath)
                target_path = os.path.join(self.target_directory, filename)

        # Apply cleaning to the directory portion of target_path
        # This cleans the folder names (as per our directory cleaning rules)
        target_dir = os.path.dirname(target_path)
        cleaned_target_dir = clean_directory_name(target_dir)
        # Never let a sub-folder of TARGET keep a comic extension (a download
        # client's job folder named after the requested file).
        if os.path.abspath(cleaned_target_dir) != os.path.abspath(self.target_directory):
            parent, leaf = os.path.split(cleaned_target_dir)
            stripped = strip_comic_extension(leaf)
            if stripped != leaf:
                cleaned_target_dir = os.path.join(parent, stripped)
        target_path = os.path.join(cleaned_target_dir, os.path.basename(target_path))

        try:
            # Ensure that the target sub-directory exists.
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            # Check if target file already exists and generate unique filename if needed
            original_target_path = target_path
            target_path = get_unique_filepath(target_path)

            if target_path != original_target_path:
                monitor_logger.warning(f"File already exists at destination. Using unique filename to prevent overwrite.")
                monitor_logger.info(f"Original target: {original_target_path}")
                monitor_logger.info(f"New target: {target_path}")

            move_download(filepath, target_path)
            monitor_logger.info(f"Moved file to: {target_path}")
            self._failed_files.pop(move_key, None)

            # Allow filesystem update
            time.sleep(1)

            # Nothing is converted or relabelled here. Both happen in WATCH,
            # in _process_file, before this move: a file that lands in TARGET
            # is finished, because the wanted sweep may file it at once (#870).

            # Make the moved file as accessible as its folder, so it stays
            # readable regardless of the download's original perms or whether
            # the container fell back to running as root.
            if os.path.exists(target_path):
                match_parent_permissions(target_path)
            else:
                monitor_logger.warning(f"File move verification failed: {target_path} not found.")

            moved = True

        except Exception as e:
            monitor_logger.error(f"Error moving file: {e}")
            self._record_processing_failure(move_key, filepath)
            # Allow filesystem update
            time.sleep(1)
            moved = False

        # Remove empty directories along the processed file's source path,
        # but only those in the chain up to the main watch folder.
        source_folder = os.path.dirname(filepath)
        watch_dir = os.path.abspath(self.directory)
        current_dir = os.path.abspath(source_folder)

        while current_dir != watch_dir:
            # Do not attempt to remove hidden directories.
            if is_hidden(current_dir):
                break
            try:
                # Only remove the directory if it's empty.
                if not os.listdir(current_dir):
                    os.rmdir(current_dir)
                    monitor_logger.info(f"Deleted empty sub-directory: {current_dir}")
                    self._initial_dir_file_counts.pop(os.path.abspath(current_dir), None)
                else:
                    # Stop if the directory contains any files or non-empty folders.
                    break
            except Exception as e:
                monitor_logger.error(f"Error removing directory {current_dir}: {e}")
                break
            # Move one level up in the directory hierarchy.
            current_dir = os.path.dirname(current_dir)

        return moved


    def _is_download_complete(self, filepath):
        try:
            initial_size = os.path.getsize(filepath)
            time.sleep(5)  # Adjust sleep time as needed
            final_size = os.path.getsize(filepath)
            return initial_size == final_size
        except (PermissionError, FileNotFoundError):
            return False


def _wait_for_download_completion(filepath, wait_time=2.0, retries=20):
    """
    Waits until a file is fully downloaded before proceeding.
    - Checks for stable file size.
    - Ensures any ".part" or ".tmp" files are gone.
    - Retries several times with a delay before confirming the file is complete.
    """
    if not os.path.exists(filepath):
        return False

    previous_size = -1
    for _ in range(retries):
        if not os.path.exists(filepath):  # Ensure file hasn't disappeared
            return False

        current_size = os.path.getsize(filepath)
        if current_size == previous_size:
            return True  # File size is stable, assume complete

        previous_size = current_size
        time.sleep(wait_time)

    return False

def format_size(size_bytes):
    """Helper function to format file sizes in human-readable format"""
    if size_bytes == 0:
        return "0B"

    size_names = ["B", "KB", "MB", "GB", "TB"]
    i = int(math.floor(math.log(size_bytes, 1024)))
    p = math.pow(1024, i)
    s = round(size_bytes / p, 2)
    return f"{s} {size_names[i]}"

# Returned by _rename_file when the rename raised, as opposed to when no rename
# was needed. Both used to be None, so a permission error on the source logged
# the reassuring "No rename needed for: ..." instead.
RENAME_FAILED = object()


def move_download(src, dst):
    """Move *src* to *dst*, never leaving a partial copy at *dst*.

    ``shutil.move`` falls back to ``copy2()`` + ``os.unlink()`` on ANY OSError
    from ``os.rename``, not just EXDEV. When the source is readable but not
    removable -- a download client holding the file open, a CIFS/NFS mount, a
    read-only source -- the copy SUCCEEDS, the unlink fails, and a full copy is
    left at *dst* with nothing but an ERROR naming the *source* in the log.
    ``get_unique_filepath`` then picks ``dst " (1)"`` on the next sweep, ``" (2)"``
    on the one after, without bound: 28 copies of one still-downloading comic
    landed in TARGET that way.

    Callers pass ``get_unique_filepath``'s output, so *dst* did not exist a
    moment ago. The ``src`` half of the test is what makes the cleanup provably
    ours rather than a guess: if the move raised and *src* is still there, the
    move did not complete, so anything now at *dst* was created by this call.
    """
    try:
        shutil.move(src, dst)
    except Exception:
        if os.path.exists(src) and os.path.exists(dst):
            try:
                os.remove(dst)
                monitor_logger.warning(f"Removed partial copy left at: {dst}")
            except OSError as cleanup_err:
                monitor_logger.error(
                    f"Could not remove partial copy {dst}: {cleanup_err}")
        raise


def get_unique_filepath(target_path):
    """
    Generate a unique filepath by appending (1), (2), etc. if the file already exists.
    This prevents files from being overwritten during the move operation.

    Args:
        target_path: The desired target path for the file

    Returns:
        A unique filepath that doesn't exist yet
    """
    if not os.path.exists(target_path):
        return target_path

    # Split the path into directory, filename, and extension
    directory = os.path.dirname(target_path)
    filename = os.path.basename(target_path)
    name, ext = os.path.splitext(filename)

    # Keep incrementing the counter until we find a unique name
    counter = 1
    while True:
        new_name = f"{name} ({counter}){ext}"
        new_path = os.path.join(directory, new_name)
        if not os.path.exists(new_path):
            return new_path
        counter += 1


# ---------------------------------------------------------------------------
# Process lifecycle
#
# core.monitor_supervisor runs this script while the monitor_enabled setting is
# on. The monitor governs itself rather than relying on being killed: it exits
# when the setting goes off, exits when its parent changes (the gunicorn worker
# it belonged to was killed and respawned -- an orphan has nobody left to kill
# it), and refuses to start while another monitor holds the lock. Two monitors
# on one WATCH race each other's moves; that used to happen on every worker
# respawn.
# ---------------------------------------------------------------------------

# How often the main loop re-checks the setting, its parent and WATCH. The
# setting is cached for core.settings.CACHE_TTL, so faster buys nothing.
LIFECYCLE_CHECK_SECONDS = 5


def monitor_lock_path():
    from core.config import CONFIG_DIR
    return os.path.join(CONFIG_DIR, "monitor.lock")


def acquire_single_instance_lock(path=None):
    """Hold the monitor lock for the life of the process, or exit.

    Returns the open lock handle (kept referenced by the caller -- closing it
    drops the lock). Exits with EXIT_ALREADY_RUNNING when another monitor holds
    it, which the supervisor treats as "retry shortly", not as a crash. A lock
    that cannot be taken at all fails open, like core.db_lock.
    """
    from core.db_lock import try_hold_lock, LOCK_BUSY, LOCK_UNAVAILABLE
    from core.monitor_supervisor import EXIT_ALREADY_RUNNING

    status, handle = try_hold_lock(path or monitor_lock_path())
    if status == LOCK_BUSY:
        monitor_logger.info("Another monitor is already running; exiting.")
        sys.exit(EXIT_ALREADY_RUNNING)
    if status == LOCK_UNAVAILABLE:
        monitor_logger.warning("Could not take the monitor lock; continuing without it.")
    return handle


def exit_reason(start_ppid, getppid=os.getppid):
    """Why the monitor should stop now, or None to keep running.

    A setting that cannot be read is *not* a reason: peek_setting returns None
    for that, and treating it as "off" would stop the monitor on every
    transient "database is locked".
    """
    from core.settings import peek_setting
    if peek_setting("MONITOR_ENABLED") is False:
        return "Folder Monitoring was switched off"
    if getppid() != start_ppid:
        return "the process that started the monitor has exited"
    return None


def current_watch():
    """(WATCH, recursive) as the observer should be scheduled right now."""
    return (get_watch_dir() or "/downloads/temp", get_bool("READ_SUBDIRECTORIES"))


def reschedule_if_changed(observer, event_handler, scheduled):
    """Point the observer at WATCH again if WATCH or recursion changed.

    The observer used to be scheduled once on the startup WATCH, so changing
    the folder in Settings did nothing until a container restart -- the
    onboarding flow sets WATCH and enables monitoring in one pass. Returns the
    (watch, recursive) pair now in effect.
    """
    wanted = current_watch()
    if wanted == scheduled:
        return scheduled
    watch, recursive = wanted
    try:
        os.makedirs(watch, exist_ok=True)
        observer.unschedule_all()
        observer.schedule(event_handler, watch, recursive=recursive)
    except Exception as e:
        # Keep the old schedule; the next check tries again.
        monitor_logger.error(f"Could not start watching {watch}: {e}")
        return scheduled
    monitor_logger.info(
        f"Now watching {watch} (sub-directories: {recursive}); was {scheduled[0]}"
    )
    # Drain anything already sitting in the new folder.
    event_handler.reconcile_directory()
    return wanted


# "The settings store could not be read" -- distinct from None, which is "off".
_UNKNOWN = object()


def _positive_int(value):
    """``value`` as an int if it is a whole number above 0, else None."""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def cleanup_interval_seconds(enabled, hours):
    """Seconds between orphan-file cleanups, or None when cleanup is off.

    Off when Auto Cleanup is unticked *or* the interval is not a whole number
    of hours above 0. A stored 0 used to make the "interval elapsed" test true
    on every one-second tick, so the cleanup walked WATCH once a second.
    """
    if not enabled:
        return None
    hours = _positive_int(hours)
    return hours * 3600 if hours else None


def reconcile_interval_seconds(minutes):
    """Seconds between reconciliation sweeps, or None when they are off.

    0 (and anything negative or unreadable) disables the sweep, as it always
    has. The smallest real interval is one minute, so this can never spin.
    """
    minutes = _positive_int(minutes)
    return minutes * 60 if minutes else None


def read_periodic_intervals():
    """(cleanup, reconcile) intervals in seconds as currently stored.

    Either is None for "off", and _UNKNOWN when the settings store cannot be
    read: core.settings.get_* would hand back the defaults instead, which
    would switch a cleanup the user turned off back on during every
    "database is locked".
    """
    from core.settings import peek_setting
    enabled = peek_setting("AUTO_CLEANUP_ORPHAN_FILES")
    hours = peek_setting("CLEANUP_INTERVAL_HOURS")
    minutes = peek_setting("RECONCILE_INTERVAL_MINUTES")
    if enabled is None or hours is None:
        cleanup = _UNKNOWN
    else:
        cleanup = cleanup_interval_seconds(enabled, hours)
    reconcile = _UNKNOWN if minutes is None else reconcile_interval_seconds(minutes)
    return cleanup, reconcile


class IntervalSchedule:
    """Decides when a periodic job is due while its interval can change live.

    ``due(interval, now)`` is called on every tick with the interval just read
    from the settings (seconds, None for "off", _UNKNOWN for "could not read")
    and an injected clock, so it is tested without sleeping.

    * The job is due when ``interval`` seconds have passed since it last ran.
      It is marked as run *before* the caller runs it, so a job that raises
      waits a full interval rather than retrying on the next tick.
    * Changing the interval keeps the last-run time: lengthening it defers the
      next run, shortening it runs the job at most once now and then on the
      new interval -- never a burst.
    * Switching the job on starts the clock then, so it first runs one
      interval later rather than immediately.
    * An unreadable setting keeps whatever interval was in effect.
    * A change is logged once, at INFO, when the effective interval changes;
      the same value on the next tick says nothing.
    """

    def __init__(self, name, unit_seconds, unit_name, now):
        self.name = name
        self._unit_seconds = unit_seconds
        self._unit_name = unit_name
        self.last_run = now
        self.interval = _UNKNOWN  # nothing announced yet

    def describe(self, interval):
        if interval is None:
            return f"{self.name}: disabled"
        count = interval // self._unit_seconds
        return f"{self.name}: every {count} {self._unit_name}(s)"

    def due(self, interval, now):
        if interval is _UNKNOWN:
            interval = self.interval
            if interval is _UNKNOWN:
                return False
        elif interval != self.interval:
            if self.interval is None and interval is not None:
                # Off -> on: count the first interval from now.
                self.last_run = now
            self.interval = interval
            monitor_logger.info(self.describe(interval))
        if interval is None:
            return False
        if now < self.last_run:
            # The clock went backwards; restart the wait rather than stall.
            self.last_run = now
        if now - self.last_run >= interval:
            self.last_run = now
            return True
        return False


def main():
    lock_handle = acquire_single_instance_lock()  # noqa: F841 -- held for life
    start_ppid = os.getppid()

    monitor_logger.info("Monitor script started!")

    directory = get_watch_dir() or "/downloads/temp"
    os.makedirs(directory, exist_ok=True)

    event_handler = DownloadCompleteHandler(
        directory=directory,
        target_directory=get_target_dir() or "/downloads/processed",
        ignored_extensions=get_list("IGNORED_EXTENSIONS"),
    )
    # Logs the configuration once; later calls log it again only on a change.
    event_handler.reload_settings()

    clock = time.monotonic
    cleanup_schedule = IntervalSchedule("Periodic orphan-file cleanup", 3600, "hour", clock())
    reconcile_schedule = IntervalSchedule("Reconciliation sweep", 60, "minute", clock())
    cleanup_interval, reconcile_interval = read_periodic_intervals()
    # Announce both schedules now; the startup runs below count as their
    # first run.
    cleanup_schedule.due(cleanup_interval, clock())
    reconcile_schedule.due(reconcile_interval, clock())

    # Initial cleanup of orphan files in WATCH, when periodic cleanup is on.
    if cleanup_schedule.interval not in (None, _UNKNOWN):
        monitor_logger.info("Performing initial cleanup of orphan files...")
        event_handler.cleanup_orphan_files()
    else:
        monitor_logger.info("Auto cleanup disabled, skipping initial cleanup")

    # Initial scan — drain anything already sitting in WATCH at startup.
    monitor_logger.info("Performing initial startup scan...")
    event_handler.reconcile_directory()

    observer = PollingObserver(timeout=30)
    scheduled = current_watch()
    observer.schedule(event_handler, scheduled[0], recursive=scheduled[1])
    observer.start()

    last_lifecycle_check = clock()

    try:
        while True:
            time.sleep(1)

            current_time = clock()

            if current_time - last_lifecycle_check >= LIFECYCLE_CHECK_SECONDS:
                last_lifecycle_check = current_time
                reason = exit_reason(start_ppid)
                if reason:
                    monitor_logger.info(f"Monitor stopping: {reason}")
                    break
                scheduled = reschedule_if_changed(observer, event_handler, scheduled)

            # Read per tick (a cached snapshot), so toggling cleanup or changing
            # either interval in Settings applies without a restart.
            cleanup_interval, reconcile_interval = read_periodic_intervals()

            if cleanup_schedule.due(cleanup_interval, current_time):
                monitor_logger.info("Running periodic cleanup of orphan files...")
                event_handler.cleanup_orphan_files()

            # Periodic reconciliation sweep so files that missed their watchdog
            # event get moved instead of being stranded.
            if reconcile_schedule.due(reconcile_interval, current_time):
                event_handler.reconcile_directory()

    except KeyboardInterrupt:
        pass
    observer.stop()
    observer.join()


if __name__ == "__main__":
    main()
