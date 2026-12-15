"""The Guided Setup's partial settings save (``/api/setup/settings``).

The one partial save for plain settings, shared by the Guided Setup and the
Settings page (``/config``). The old per-tab saves
(``/api/config/file-processing``, ``/download-api``, ``/system-perf``) reset
every field the body leaves out, so a page that shows a few fields at a time
cannot use them. The wizard collects a handful of fields per step, and each
Settings section saves only its own fields, both through here. This is a
whitelist: an absent key is left alone, an unknown key or a wrong type is
refused.

Settings that are records or carry their own checks keep their own routes,
and both pages use those: WATCH/TARGET and the monitor switch
(``routes/folder_monitor.py``), provider credentials, download clients and
indexers, notifications, Komga/Kavita, single sign-on and the site defaults.

Each entry is ``wizard key -> (type, read, write[, validate])``. Most are
schema settings; ``auto_metadata_on_move``, ``timezone``,
``download_source_priority`` and ``download_packs`` predate the schema and
keep their own accessors. ``validate(value)`` returns an error message or
None, and runs after the type check. Later wizard steps extend
``WIZARD_SETTINGS`` rather than adding routes.
"""

from core.settings import SETTINGS_SCHEMA, get_setting, set_setting


def _schema(key, validate=None):
    return (SETTINGS_SCHEMA[key].type,
            lambda: get_setting(key),
            lambda value: set_setting(key, value),
            validate)


def _clean(value):
    """What ``app.sanitize_config_value`` did: one line, no surrounding spaces.

    Applied on write, not refused, so a stray space typed into a list field
    saves as the old per-tab saves saved it.
    """
    return value.replace("\n", "").replace("\r", "").strip()


def _schema_text(key):
    """A free-text schema setting (lists of extensions, terms, folders)."""
    return ("str", lambda: get_setting(key),
            lambda value: set_setting(key, _clean(value)))


def _pref(name, typ, default, category, validate=None, normalise=None, after=None):
    """A ``user_preferences`` key outside the schema.

    ``normalise`` maps the sent value to the stored one; ``after`` runs once
    the write landed (a cache to drop, a logger to re-level).
    """
    def read():
        from core.database import get_user_preference
        value = get_user_preference(name, default=default)
        if typ == "bool":
            return bool(value)
        if typ == "int":
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        return value

    def write(value):
        from core.database import set_user_preference
        stored = normalise(value) if normalise else value
        ok = bool(set_user_preference(name, stored, category=category))
        if ok and after:
            after()
        return ok

    return (typ, read, write, validate)


def _one_of(*allowed):
    def validate(value):
        return None if value in allowed else f"must be one of: {', '.join(allowed)}"
    return validate


def _not_negative(value):
    return None if value >= 0 else "must be 0 or more"


def _hidden_directories():
    """``hidden_directories``: stored as a list, sent comma-separated."""
    def read():
        from core.database import get_user_preference
        dirs = get_user_preference("hidden_directories", default=["@eaDir"])
        if isinstance(dirs, str):
            dirs = dirs.split(",")
        return ", ".join(d.strip() for d in (dirs or []) if isinstance(d, str) and d.strip())

    def write(value):
        from core.database import set_user_preference
        from helpers import reload_hidden_directories
        dirs = [d.strip() for d in _clean(value).split(",") if d.strip()]
        ok = bool(set_user_preference("hidden_directories", dirs, category="file_processing"))
        reload_hidden_directories()
        return ok

    return ("str", read, write)


def _replacement(value):
    """A filename-cleanup replacement must not put a hostile character back."""
    from core.filename_chars import invalid_replacement_chars

    bad = invalid_replacement_chars(value)
    return f"cannot contain these characters: {' '.join(bad)}" if bad else None


def _char_map():
    """``rename_char_replacements``: ``{character: replacement}``."""
    from core.filename_chars import MAX_REPLACEMENT_LEN, PREF_KEY, load_char_map, normalise_char_map

    def validate(value):
        for ch, replacement in value.items():
            if not isinstance(replacement, str):
                return f"replacement for '{ch}' must be text"
            error = _replacement(replacement)
            if error:
                return f"replacement for '{ch}' {error}"
            if len(replacement) > MAX_REPLACEMENT_LEN:
                return f"replacement for '{ch}' is longer than {MAX_REPLACEMENT_LEN} characters"
        return None

    def write(value):
        from core.database import set_user_preference
        return bool(set_user_preference(PREF_KEY, normalise_char_map(value),
                                        category="file_processing"))

    return ("dict", load_char_map, write, validate)


def _debug_logging():
    """``ENABLE_DEBUG_LOGGING``, which also re-levels the app logger now."""
    def write(value):
        import logging
        from core.app_logging import app_logger
        ok = set_setting("ENABLE_DEBUG_LOGGING", value)
        if ok:
            app_logger.setLevel(logging.DEBUG if value else logging.INFO)
        return ok

    return ("bool", lambda: get_setting("ENABLE_DEBUG_LOGGING"), write)


def _positive(value):
    return None if value > 0 else "must be greater than 0"


def _auto_metadata_on_move():
    from core.config import PREF_AUTO_METADATA_ON_MOVE, is_auto_metadata_on_move_enabled

    def write(value):
        from core.database import set_user_preference
        return bool(set_user_preference(PREF_AUTO_METADATA_ON_MOVE, bool(value),
                                        category="metadata"))

    return ("bool", is_auto_metadata_on_move_enabled, write)


def _timezone():
    """The ``timezone`` pref: "UTC" or a signed hour offset ("-5", "5.5").

    Not a schema setting (``NON_SCHEMA_INI_KEYS``). The Settings page saves it
    through ``/api/config/system-perf``, which resets eight other settings
    the body leaves out and stores whatever it is sent; here a value
    ``core.user_time`` would silently read as UTC is refused instead.
    """
    from core.database import get_user_preference, set_user_preference

    def read():
        return str(get_user_preference("timezone", default="UTC") or "UTC")

    def write(value):
        return bool(set_user_preference("timezone", value, category="personalization"))

    return ("str", read, write, _valid_timezone)


def _valid_timezone(value):
    from core.user_time import parse_offset_hours

    text = value.strip()
    if text == "UTC":
        return None
    try:
        hours = float(text)
    except ValueError:
        return 'must be "UTC" or an hour offset such as "-5" or "5.5"'
    if text != value or parse_offset_hours(text) != hours:
        return "must be an offset between -12 and 14 hours"
    return None


def _comma_list(value, allowed):
    """Error for a comma-separated subset of ``allowed``: non-empty, no repeats."""
    names = [n.strip() for n in value.split(",")]
    if not value.strip() or any(not n for n in names):
        return "must name at least one, separated by commas"
    unknown = [n for n in names if n not in allowed]
    if unknown:
        return f"has unknown entries: {', '.join(unknown)} (choose from {', '.join(allowed)})"
    if len(set(names)) != len(names):
        return "names an entry twice"
    if ",".join(names) != value:
        return "must have no spaces"
    return None


def _source_priority():
    """``download_source_priority``: the order Auto-download tries sources in.

    A source runs only if it is in this list, so it is also the on/off switch
    for Usenet and DC++. Stored as a JSON list (as the Settings page writes
    it); the wizard reads and writes it comma-separated. The Settings route
    for it is the generic ``/api/preferences/<key>`` in app.py, which writes
    it for the owner only (``core.settings.PREFERENCE_WRITE_ROLES``).
    """
    from models.download_sources import KNOWN_SOURCES

    def read():
        from models.download_sources import get_source_priority
        return ",".join(get_source_priority())

    def write(value):
        import json
        from core.database import set_user_preference
        return bool(set_user_preference("download_source_priority",
                                        json.dumps(value.split(",")), category="downloads"))

    return ("str", read, write, lambda value: _comma_list(value, KNOWN_SOURCES))


def _provider_priority(value):
    # Lazy: models.getcomics is a heavy import, and it owns the provider keys.
    from models.getcomics import PROVIDER_LABELS
    return _comma_list(value, tuple(PROVIDER_LABELS))


def _single_line(value):
    if value != value.strip() or "\n" in value or "\r" in value:
        return "must be a single line with no surrounding spaces"
    return None


def _download_packs():
    from core.config import PREF_DOWNLOAD_PACKS, is_download_packs_enabled

    def write(value):
        from core.database import set_user_preference
        return bool(set_user_preference(PREF_DOWNLOAD_PACKS, bool(value), category="downloads"))

    return ("bool", is_download_packs_enabled, write)


WIZARD_SETTINGS = {
    # Metadata
    "xml_year": _schema("XML_YEAR"),
    "xml_markdown": _schema("XML_MARKDOWN"),
    "xml_list": _schema("XML_LIST"),
    "auto_metadata_on_move": _auto_metadata_on_move(),
    # Folder Monitoring. WATCH/TARGET and the monitor switch have their own
    # partial saves (/api/config/folder-paths, /api/config/folder-monitor).
    "autoconvert": _schema("AUTOCONVERT"),
    "auto_rename_monitor": _schema("AUTO_RENAME_MONITOR"),
    "enable_custom_rename": _schema("ENABLE_CUSTOM_RENAME"),
    "custom_rename_pattern": _schema("CUSTOM_RENAME_PATTERN"),
    "trash_enabled": _schema("TRASH_ENABLED"),
    "trash_max_size_mb": _schema("TRASH_MAX_SIZE_MB", _positive),
    # Downloads. Clients and indexers have their own routes
    # (/api/download-clients, /api/indexers).
    "download_source_priority": _source_priority(),
    "pixeldrain_api_key": _schema("PIXELDRAIN_API_KEY", _single_line),
    "download_provider_priority": _schema("DOWNLOAD_PROVIDER_PRIORITY", _provider_priority),
    "download_packs": _download_packs(),
    # Schedules
    "timezone": _timezone(),

    # ---- The Settings page's sections (templates/config.html) ----
    # Files > Folder Monitoring
    "read_subdirectories": _schema("READ_SUBDIRECTORIES"),
    "move_directory": _schema("MOVE_DIRECTORY"),
    "consolidate_directories": _schema("CONSOLIDATE_DIRECTORIES"),
    "ignored_extensions": _schema_text("IGNORED_EXTENSIONS"),
    "auto_cleanup_orphan_files": _schema("AUTO_CLEANUP_ORPHAN_FILES"),
    "cleanup_interval_hours": _schema("CLEANUP_INTERVAL_HOURS", _positive),
    # Files > File Processing
    "convert_subdirectories": _schema("CONVERT_SUBDIRECTORIES"),
    "pdf_image_format": _pref("pdf_image_format", "str", "jpeg", "file_processing",
                              _one_of("jpeg", "webp")),
    "skipped_files": _schema_text("SKIPPED_FILES"),
    "deleted_files": _schema_text("DELETED_FILES"),
    "hidden_directories": _hidden_directories(),
    "auto_folder_thumbnails": _pref("auto_folder_thumbnails", "bool", True, "file_processing"),
    # ComicVine auto-move (models.comicvine.auto_move_file); its folder pattern
    # is custom_move_pattern, in Naming & Rename.
    "enable_auto_move": _schema("ENABLE_AUTO_MOVE"),
    # Files > Naming & Rename
    "enable_auto_rename": _schema("ENABLE_AUTO_RENAME"),
    "issue_pad_width": _pref("issue_pad_width", "str", "3", "file_processing",
                             _one_of("none", "3", "4")),
    "custom_move_pattern": _schema("CUSTOM_MOVE_PATTERN"),
    "smart_rename_preview_enabled": _pref("smart_rename_preview_enabled", "bool", True,
                                          "file_processing"),
    "smart_rename_recursive": _pref("smart_rename_recursive", "bool", True, "file_processing"),
    "smart_rename_exclude_terms": _pref("smart_rename_exclude_terms", "str", "Annual,Special",
                                        "file_processing", normalise=_clean),
    "rename_clean_spaces_enabled": _pref("rename_clean_spaces_enabled", "bool", False,
                                         "file_processing"),
    "rename_clean_spaces_mode": _pref("rename_clean_spaces_mode", "str", "replace",
                                      "file_processing", _one_of("remove", "replace")),
    "rename_clean_spaces_replacement": _pref("rename_clean_spaces_replacement", "str", "_",
                                             "file_processing", _replacement),
    "rename_char_replacements": _char_map(),
    # Files > Trash Can
    "trash_dir": _schema_text("TRASH_DIR"),
    # Library > Metadata Rules
    "date_check_mode": _pref("date_check_mode", "str", "off", "metadata",
                             _one_of("off", "log", "enforce")),
    "date_check_tolerance_years": _pref("date_check_tolerance_years", "int", 2, "metadata",
                                        _not_negative),
    # Library > Missing Issues
    "ignored_terms": _schema_text("IGNORED_TERMS"),
    "ignored_files": _schema_text("IGNORED_FILES"),
    # Downloads > Direct Downloads
    "custom_headers": _schema("HEADERS"),
    "flaresolverr_enabled": _schema("FLARESOLVERR_ENABLED"),
    "download_allow_private_hosts": _schema("DOWNLOAD_ALLOW_PRIVATE_HOSTS"),
    # Downloads > Search Variants
    "publication_types": _schema_text("PUBLICATION_TYPES"),
    "variant_types": _schema_text("VARIANT_TYPES"),
    "oneshot_folders": _schema_text("ONESHOT_FOLDERS"),
    # Integrations > API & OPDS
    "opds_mark_read": _schema("OPDS_MARK_READ"),
    # System > Performance
    "operation_timeout": _schema("OPERATION_TIMEOUT", _positive),
    "large_file_threshold": _schema("LARGE_FILE_THRESHOLD", _positive),
    # System > Logging
    "enable_debug_logging": _debug_logging(),
}


def _type_ok(typ, value):
    # bool is an int subclass; refuse it where an int is wanted, and vice versa.
    if typ == "bool":
        return isinstance(value, bool)
    if typ == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if typ == "dict":
        return isinstance(value, dict)
    return isinstance(value, str)


def read_wizard_settings():
    """``{wizard key: current value}`` for every whitelisted setting."""
    return {key: spec[1]() for key, spec in WIZARD_SETTINGS.items()}


def validate_wizard_settings(data):
    """Return an error message for the first bad key or value, else None."""
    for key, value in data.items():
        spec = WIZARD_SETTINGS.get(key)
        if spec is None:
            return f"Unknown setting: {key}"
        if not _type_ok(spec[0], value):
            return f"{key} must be a {spec[0]}"
        validate = spec[3] if len(spec) > 3 else None
        error = validate(value) if validate else None
        if error:
            return f"{key} {error}"
    return None


def save_wizard_settings(data):
    """Write the given keys (already validated). True when every write landed."""
    ok = True
    for key, value in data.items():
        ok = bool(WIZARD_SETTINGS[key][2](value)) and ok
    return ok
