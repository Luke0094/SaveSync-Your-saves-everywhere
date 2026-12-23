"""
SaveSync - Filesystem Watcher
Watches game save directories in real-time. If a path doesn't exist yet,
watches the nearest existing parent and triggers once the expected folder
is created — then switches to watching the folder itself.
"""
import errno
import logging
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Callable, List, Dict, Set, Optional, Sequence

from PySide6.QtCore import QObject, Signal, Slot
from core.constants import (SAVE_FOLDER_HINTS as _DEFAULT_HINTS,
                            SKIP_FILENAME_STEMS, is_chromium_internal_dir,
                            strip_version_tokens)

logger = logging.getLogger(__name__)

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileSystemEvent
    WATCHDOG_AVAILABLE = True
except ImportError:
    WATCHDOG_AVAILABLE = False
    logger.warning("watchdog not installed - real-time save detection disabled")

from core import is_relative_to as _is_relative_to_compat


# Quiet games settle quickly; busy writers (many files in a short burst)
# get a longer coalesce window so one backup absorbs the whole save wave.
#
# The BASE is the user's ``save_scan_debounce`` setting, which until now was
# declared, validated and saved in config.json and read by nobody — these two
# constants were hard-coded and the setting had no effect at all. Defaults
# match what was hard-coded (5 s / 8 s), so anyone who has never touched it
# gets byte-identical timing.
_DEBOUNCE_SEC = 5.0
# Not a second setting: the busy window is derived from the base, keeping the
# +3 s the pair has always had. Collapsing the two into one number would lose
# the coalescing the busy path exists for.
_DEBOUNCE_BUSY_EXTRA_SEC = 3.0
_DEBOUNCE_SEC_BUSY = _DEBOUNCE_SEC + _DEBOUNCE_BUSY_EXTRA_SEC
_BUSY_PENDING_THRESHOLD = 8


def _debounce_seconds() -> tuple[float, float]:
    """``(quiet, busy)`` coalesce windows, from the user's setting.

    Read per use rather than cached at import: the setting is changeable
    while the app runs, and a watcher armed for a session that may last
    hours would otherwise hold whatever the value was at startup.
    """
    try:
        from core.config_manager import get_config
        base = float(get_config().get("save_scan_debounce", _DEBOUNCE_SEC))
    except Exception:
        base = _DEBOUNCE_SEC
    # Same bounds the config validator enforces, applied again here so a
    # value that reached the file some other way still cannot arm a timer
    # for zero seconds (a backup per keystroke) or for minutes.
    base = max(1.0, min(30.0, base))
    return base, base + _DEBOUNCE_BUSY_EXTRA_SEC
_MAX_CACHE_SIZE = 50000  # Cap on _BACKED_UP_FILES / _KNOWN_FILES to prevent memory leaks

# Words too generic to identify WHICH game a common-root (AppData/…) event
# belongs to — excluded from the broadened install-identity filter in
# _CommonRootSaveHandler so a term like "game" or "save" can't match every
# other app's data. (A game's own NAME words are still used as-is.)
_GENERIC_IDENTITY_TERMS = frozenset({
    "game", "games", "data", "save", "saves", "savedata", "app", "application",
    "launcher", "start", "main", "run", "play", "player", "client", "engine",
    "bin", "win", "win32", "win64", "x86", "x64", "release", "debug", "build",
    "dist", "content", "assets", "www", "temp", "cache", "common", "default",
})


class _BoundedSet:
    """Set-like container with a max size and FIFO eviction."""

    def __init__(self, maxsize: int = _MAX_CACHE_SIZE):
        self._maxsize = maxsize
        self._data: OrderedDict[str, None] = OrderedDict()

    def add(self, item: str) -> None:
        if item in self._data:
            return
        self._data[item] = None
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def discard(self, item: str) -> None:
        self._data.pop(item, None)

    def difference_update(self, other) -> None:
        for item in other:
            self._data.pop(item, None)

    def __contains__(self, item: str) -> bool:
        return item in self._data

    def __iter__(self):
        return iter(self._data)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


def _is_subpath(file_key: str, parent: Path) -> bool:
    """Check if file_key is under parent directory."""
    try:
        return _is_relative_to_compat(Path(file_key).resolve(), parent)
    except (ValueError, OSError):
        return False


def _norm_key(p) -> str:
    """Canonical string key for the path caches.

    Two watch handlers can see the same file under different spellings — the
    per-path watch on a confirmed save_path vs the broad common-root walk,
    or simply Windows' case-insensitive filenames. Keyed raw, the same save
    then lands in the pending / discovered / backed-up sets twice: a doubled
    "detected" log, an inflated file count, and a missed _BACKED_UP_FILES
    hit that lets an already-handled file churn again.

    normcase + normpath is a pure string fold — no filesystem access, so it
    is cheap enough to run on every event — and collapses case (on Windows),
    separator direction, and redundant "." / ".." / "//" segments. On
    case-sensitive Linux only the separator/segment cleanup applies.
    """
    return os.path.normcase(os.path.normpath(str(p)))

# File extensions to ignore (not save files)
_IGNORE_EXTENSIONS = frozenset({
    ".tmp", ".temp", ".log", ".cache", ".bak", ".old",
    ".exe", ".dll", ".so", ".dylib",  # Executables/libraries
    ".mp3", ".wav", ".ogg", ".flac",  # Audio files
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tga",  # Images
    ".mp4", ".avi", ".mkv", ".webm",  # Videos
    ".pdf", ".txt", ".md", ".rtf",  # Documents
    ".zip", ".rar", ".7z", ".tar", ".gz",  # Archives
    ".ttf", ".otf", ".woff", ".woff2",  # Fonts
    ".shader", ".fx", ".hlsl", ".glsl",  # Shaders
    ".info", ".html", ".htm", ".dat", ".bin",  # Detection-excluded formats
})


def _is_ignored_file(path: Path) -> bool:
    """True if *path* must never be treated as a save-file candidate by live
    tracking — either its extension is in _IGNORE_EXTENSIONS or its filename
    stem (without extension) matches SKIP_FILENAME_STEMS (e.g. "log"/"logs",
    whatever the extension — "log.dat", "log.json", extension-less "log")."""
    return path.suffix.lower() in _IGNORE_EXTENSIONS or path.stem.lower() in SKIP_FILENAME_STEMS

# Maximum file size for save files (100MB - reasonable for save files)
_MAX_SAVE_FILE_SIZE = 100 * 1024 * 1024  # 100 MB

# Lock for thread-safe access to module-level caches
_CACHE_LOCK = threading.Lock()

# watch_game calls currently setting a game up, guarded by _CACHE_LOCK.
#
# prune_watcher_caches decides whether the heavy per-file indices may be
# dropped by asking "is anything being watched", and a watch does not become
# visible in _watcher._handlers until partway through watch_game — AFTER
# _learn_save_patterns has already filled _SEED_PATTERNS/_SAVE_PATTERNS for
# it. Between those two points the answer is "nothing is watched" while a
# game is in fact arming, and a prune landing there would wipe the patterns
# just learned and leave _KNOWN_FILES empty, so every file that already
# existed would look newly created to the session about to start.
#
# Today every caller of both runs on the GUI thread, so that window cannot
# actually open — this is the structure being made to match what the
# docstring already claims, not a live failure. It stops mattering which
# thread a future sweep runs on.
_WATCH_ARMING = 0

# Persistent memory of files that have been backed up (never forget)
_BACKED_UP_FILES = _BoundedSet()    # Files that have been backed up at least once
# Cache for pending files waiting to be backed up, keyed by game_id
_PENDING_FILES: dict[str, set[str]] = {}    # game_id → set of file paths
# Cache for known files (existing files at startup)
_KNOWN_FILES = _BoundedSet()         # Files that existed when monitoring started
# Index of known files grouped by parent directory for O(1) lookup.
# Maps directory path (str) → set of full file paths (str).
_KNOWN_FILES_BY_DIR: Dict[str, Set[str]] = {}
# Pattern database for save file naming conventions
_SAVE_PATTERNS: Dict[str, List[re.Pattern]] = {}  # game_id → list of patterns
_MAX_PATTERN_ENTRIES = 500
# Seed patterns discovered through file movement/creation
_SEED_PATTERNS: Dict[str, Set[str]] = {}  # directory_path → set of patterns
# Files discovered as save files through movement/creation
_DISCOVERED_SAVE_FILES = _BoundedSet()
# Of those, the ones that LOOK like saves (a save name, a save-like folder, a learned pattern): the PRIORITY of a proposal, not a condition
# of it - see _SaveHandler.on_created.
_SAVE_LIKE_FILES = _BoundedSet()

# ── Temporal correlation (unattributed → claimed) ───────────────────────────
# A game may write a save to a profile folder whose name shares NOTHING with
# its library identity (e.g. Ren'Py's Roaming/RenPy/<save_directory> uses the
# INTERNAL title). The name pre-filter of _CommonRootSaveHandler rightly
# drops such events for attribution — but instead of discarding them, they
# are buffered here and CLAIMED for a game when an attributed save event of
# that game lands within a tight window of the same instant: the (near-)
# simultaneous double-write IS the association. The window is deliberately
# narrow — a same-game double write is milliseconds apart, while two
# unrelated processes writing save-like files in the same couple of seconds
# is rare; save-LIKE events get the full window, weaker candidates a
# stricter one.
from collections import deque as _deque
_UNATTRIBUTED_EVENTS: "_deque" = _deque(maxlen=64)   # (ts, file_key, strong)
_LAST_ANCHOR_TS: Dict[str, float] = {}               # game_id → last attributed ts
_CLAIMED_EVENTS = _BoundedSet()                      # file_key già reclamati
_CORR_DEFAULT_WINDOW_MS = 1000
_CORR_WEAK_RATIO = 0.4   # weaker candidates get a stricter slice of the window
_CORR_WEAK_CAP = 2       # max weak claims per anchor sweep


def prune_watcher_caches() -> int:
    """Trim memory held by watcher file indices and correlation buffers.

    Returns how many entries were actually dropped, so a caller sweeping on
    a timer can tell a useful pass from a barren one and stop repeating it.

    This is what the idle trimmer and the Panoramica refresh button call, and
    it used to clear three caches out of seven — every per-FILE index was
    left alone, which is where all the memory actually is.

    Those indices fill from watching the COMMON save roots (AppData,
    LocalLow, Documents…) for a game with no confirmed paths yet: the seed
    walks those trees and remembers every file it saw, tens of thousands of
    path strings across four bounded sets capped at 50 000 EACH. None of it
    was ever released, because unwatch_game's cleanup only removes keys
    under the game's own save_paths — and a game being watched via the
    common roots has none. So a play session added tens of megabytes that
    stayed for the life of the process.

    The per-file indices are NOT pure caches — _KNOWN_FILES is "what existed
    before the game ran", and dropping it mid-session makes every existing
    file look newly created. So they are only cleared when nothing is being
    watched, which is exactly the idle case this runs in. While a game IS
    watched the file indices are kept and only the rebuildable buffers go.
    """
    with _CACHE_LOCK:
        # Read INSIDE the lock, together with the clearing it gates. Read
        # outside it, this answered for a moment that no longer existed by
        # the time the caches went — see _WATCH_ARMING.
        try:
            w = _watcher
            watching = bool(_WATCH_ARMING > 0
                            or (w is not None and w._handlers))
        except Exception:
            watching = True      # unsure → keep the semantic state
        # Always safe: rebuilt on the next event, or bounded scratch space.
        dropped = len(_UNATTRIBUTED_EVENTS) + len(_LAST_ANCHOR_TS)
        _UNATTRIBUTED_EVENTS.clear()
        _LAST_ANCHOR_TS.clear()
        _CORR_SKIP_DIR_NAMES.clear()
        _EXCL_TOKENS_CACHE["ts"] = 0.0
        _EXCL_TOKENS_CACHE["tokens"] = set()
        _EXCL_TOKENS_CACHE["user_tokens"] = set()
        if watching:
            return dropped
        # Idle: no handler can be relying on any of this.
        dropped += (len(_KNOWN_FILES_BY_DIR) + len(_PENDING_FILES)
                    + len(_KNOWN_FILES._data) + len(_BACKED_UP_FILES._data)
                    + len(_DISCOVERED_SAVE_FILES._data)
                    + len(_CLAIMED_EVENTS._data)
                    + len(_SEED_PATTERNS) + len(_SAVE_PATTERNS))
        _KNOWN_FILES_BY_DIR.clear()
        _PENDING_FILES.clear()
        _KNOWN_FILES.clear()
        _BACKED_UP_FILES.clear()
        _DISCOVERED_SAVE_FILES.clear()
        _SAVE_LIKE_FILES.clear()
        _CLAIMED_EVENTS.clear()
        _SEED_PATTERNS.clear()
        _SAVE_PATTERNS.clear()
        _SaveHandler._hints_cache = None
        _SaveHandler._hints_initialized = False
        return dropped

# Only a real WRITE moves the correlation clock. This has to be enforced
# explicitly, twice over, because neither check is sufficient alone:
#
#  - by event type, because a deletion or a rename away is not "the game
#    saved" and must not open a window;
#  - by mtime, because watchdog on Windows subscribes ReadDirectoryChangesW
#    to LAST_ACCESS, ATTRIBUTES and SECURITY as well as LAST_WRITE, and maps
#    every one of them onto FileModifiedEvent. A plain read of a save file,
#    an antivirus scan or an archive-bit flip is therefore indistinguishable
#    from the game writing — unless the file's modification time is checked
#    to have actually moved.
_CORR_WRITE_EVENT_TYPES = frozenset({"created", "modified", "moved"})

# Floor for the mtime freshness probe. Deliberately NOT the correlation
# window: this only answers "was this event backed by a real write?", while
# the window answers "how close to the anchor?". FAT32/exFAT store mtimes at
# 2-second granularity, so anything tighter would reject genuine writes on
# removable drives.
_CORR_MTIME_TOLERANCE_S = 2.0

_CORR_SETTINGS_CACHE: dict = {"ts": 0.0, "enabled": False,
                              "strong_s": _CORR_DEFAULT_WINDOW_MS / 1000.0,
                              "weak_s": _CORR_DEFAULT_WINDOW_MS / 1000.0 * _CORR_WEAK_RATIO}
_CORR_SETTINGS_TTL = 5.0


def correlation_settings() -> tuple:
    """(enabled, strong_window_s, weak_window_s) from the user's settings.

    Cached for a few seconds: this is consulted on every filesystem event,
    and a config read per event would put lock traffic on the watchdog
    thread. The TTL is short enough that toggling the option in Settings
    takes effect while the game is still running.
    """
    import time as _time
    now = _time.time()
    if now - _CORR_SETTINGS_CACHE["ts"] > _CORR_SETTINGS_TTL:
        enabled = False
        window_ms = _CORR_DEFAULT_WINDOW_MS
        try:
            from core.config_manager import get_config
            cfg = get_config()
            enabled = bool(cfg.get("save_correlation_enabled", False))
            window_ms = int(cfg.get("save_correlation_window_ms",
                                    _CORR_DEFAULT_WINDOW_MS))
        except Exception:
            pass
        strong = max(0.05, window_ms / 1000.0)
        _CORR_SETTINGS_CACHE.update({
            "ts": now, "enabled": enabled,
            "strong_s": strong, "weak_s": strong * _CORR_WEAK_RATIO,
        })
    return (_CORR_SETTINGS_CACHE["enabled"], _CORR_SETTINGS_CACHE["strong_s"],
            _CORR_SETTINGS_CACHE["weak_s"])


def _is_write_event(event) -> bool:
    """True for create/modify/move — the events that mean "this file changed".

    Excludes deletions and the read-only open/close events inotify emits.
    """
    return getattr(event, "event_type", "") in _CORR_WRITE_EVENT_TYPES


def _as_write_of_destination(event):
    """A rename into place - an atomic save: write a temp file, rename it over the save - is a write of the file that got the FINAL name. The
    handler only ever looked at an event's old path, which for a rename is the temp file that is already gone."""
    from types import SimpleNamespace
    return SimpleNamespace(src_path=event.dest_path, is_directory=False, event_type="modified")


def _has_fresh_write(src_path: str, now: float) -> bool:
    """True when *src_path* carries a modification time that just moved.

    The second half of the write test above. A file that vanished (a delete
    slipping through as a modify) fails here too, which is what stops the
    size-check OSError fallthrough in _unattributed_savelike_strength from
    scoring a deleted .sav as a strong candidate.
    """
    try:
        return (now - Path(src_path).stat().st_mtime) <= _CORR_MTIME_TOLERANCE_S
    except (OSError, ValueError):
        return False


_CORR_SKIP_DIR_NAMES: Set[str] = set()


def _corr_skip_dir_names() -> Set[str]:
    """Noise directory names (browsers, launchers, caches…) — lazy union of
    the detector and backup skip sets, resolved once at first use to avoid
    import-order coupling."""
    if not _CORR_SKIP_DIR_NAMES:
        try:
            from core.save_detector import _SKIP_DIRS
            from core.backup import _BACKUP_SKIP_DIRS
            _CORR_SKIP_DIR_NAMES.update(_SKIP_DIRS)
            _CORR_SKIP_DIR_NAMES.update(_BACKUP_SKIP_DIRS)
        except Exception:
            _CORR_SKIP_DIR_NAMES.update({"cache", "logs", "temp"})
    return _CORR_SKIP_DIR_NAMES


_EXCL_TOKENS_CACHE: dict = {"ts": 0.0, "tokens": set(), "user_tokens": set()}

# Common words that must NEVER become token evidence via a user-ignored
# process: ignoring "Game.exe" or "Launcher.exe" is legitimate, but the
# word must not veto every "GameData"/"LauncherStory" folder fragment.
# (Whole-component matches are unaffected — a folder literally named
# "game" still matches the full vocabulary.)
_USER_TOKEN_GUARD = frozenset({
    "game", "games", "launcher", "launch", "setup", "update", "updater",
    "install", "installer", "uninstall", "client", "server", "service",
    "services", "host", "tool", "tools", "app", "apps", "main", "start",
    "starter", "play", "player", "engine", "system", "windows", "save",
    "saves", "data", "config", "settings", "runtime", "helper", "web",
    "online", "cloud", "sync", "backup", "temp", "test", "demo", "beta",
    "alpha", "shell", "steam", "origin",
})


def _excluded_process_tokens() -> Set[str]:
    """Exclusion vocabulary for correlation candidates: the skip-dir names,
    the monitor's hardcoded system/updater/antivirus process stems, and the
    user's own ignored_processes from settings (stems). Cached 30s so the
    config read doesn't run per-event. The cache also keeps the SUBSET of
    user stems that qualify as token evidence (see _user_token_stems)."""
    import time as _time
    now = _time.time()
    if now - _EXCL_TOKENS_CACHE["ts"] > 30.0:
        tokens: Set[str] = set(_corr_skip_dir_names())
        user_tokens: Set[str] = set()
        try:
            from core.monitor import _SYSTEM_STEMS
            tokens.update(_SYSTEM_STEMS)
        except Exception:
            pass
        try:
            from core.config_manager import get_config
            for entry in get_config().get("ignored_processes", []):
                e = str(entry).strip()
                if not e:
                    continue
                if "/" in e or "\\" in e:
                    e = Path(e).stem
                stem = Path(e).stem.lower()
                if stem:
                    tokens.add(stem)
                    # Token-level evidence only for DISTINCTIVE user stems:
                    # the WHOLE stem (never its fragments), long enough to
                    # be a name and not a guarded common word.
                    if len(stem) >= 5 and stem not in _USER_TOKEN_GUARD \
                            and not stem.isdigit():
                        user_tokens.add(stem)
        except Exception:
            pass
        _EXCL_TOKENS_CACHE["tokens"] = tokens
        _EXCL_TOKENS_CACHE["user_tokens"] = user_tokens
        _EXCL_TOKENS_CACHE["ts"] = now
    return _EXCL_TOKENS_CACHE["tokens"]


def _user_token_stems() -> Set[str]:
    """User-ignored process stems that may act as token evidence — filled
    by _excluded_process_tokens() (same 30s cache)."""
    _excluded_process_tokens()
    return _EXCL_TOKENS_CACHE["user_tokens"]


def _component_tokens(name: str) -> Set[str]:
    """Identity tokens of one path component, resolved the same way generic
    exe stems are: CamelCase split + separator split, lowercased. This is
    what lets "BraveSoftware" / "Brave-Browser-Beta" match the excluded
    stem "brave" — the exact-component match alone never would."""
    from core.constants import CAMEL_SPLIT_RE
    out: Set[str] = {name.lower()}
    spaced = re.sub(CAMEL_SPLIT_RE, " ", name)
    for tok in re.split(r"[\s\-_.]+", spaced):
        tl = tok.lower()
        if len(tl) >= 4:            # short fragments ("e", "up") stay out
            out.add(tl)
    return out


# Token-level evidence is ALLOWLIST-based. The old approach used the full
# excluded-stems set minus a handful of "too generic" words — but any stem
# that happens to be an English word blocks legitimate games whose folder
# merely CONTAINS it: "Steamheart Saga"→"steam", "Brave Knight Tales"→
# "brave", "Discord Hearts"→"discord", "System Breakers"→"system"… A subtractive
# list can never keep up with that. Only DISTINCTIVE, non-dictionary
# vendor/product names may fire on a word-fragment of a folder name; every
# word-like stem (steam, brave, origin, discord, teams, slack, acrobat, …)
# is enforced at WHOLE-component level only (a folder literally named
# "Steam"/"Brave" is still the vendor dir and still blocks).
_TOKEN_BRAND_STEMS = frozenset({
    # Browsers / updaters
    "bravesoftware", "brave-browser", "msedge", "msedgewebview2",
    "msedgeupdate", "microsoftedgeupdate", "googleupdate", "crashpad_handler",
    # GPU vendors
    "nvsphelper64", "nvcontainer", "nvdisplay.container",
    "amdrsserv", "amddvr", "radeonsoft",
    # Launchers and their helpers
    "epicgameslauncher", "epicwebhelper", "epiconlineserviceshost",
    "epiconlineservicesuihelper", "epiconlineservicesinstallhelper",
    "goggalaxy", "eadesktop", "ubisoftconnect", "rockstargameslauncher",
    "bethesdalauncher", "itchio", "battlenet", "playnite",
    # Chat / media (distinct brand spellings only)
    "spotify", "telegram", "discordptb", "discordcanary",
    # OneDrive family (the bare "onedrive" is position-aware — see
    # _SYNC_ROOT_STEMS)
    "onedrive", "onedrivestandaloneupdater", "filecoauth",
    "microsoft.sharepoint",
    # Adobe services (NOT the word-like "acrobat")
    "acrord32", "acrotray", "acrocef", "adobecollabsync", "adobearm",
    "adobeipcbroker", "armsvc",
    "savesync",
})


# Sync-folder names that are ALSO excluded process stems. The OneDrive
# CLIENT is an excluded process, but the OneDrive SYNC FOLDER is a supported
# save location (SAVE_FOLDER_HINTS ships "{USERPROFILE}/OneDrive/Documents/
# My Games") — the stem must not veto every save synced there. The veto is
# kept POSITION-AWARE instead: outside AppData/ProgramData the component is
# the user's sync root ("OneDrive", "OneDrive - Company") and is safe;
# under AppData/ProgramData it is the client's own app dir and stays vetoed.
_SYNC_ROOT_STEMS = frozenset({"onedrive"})


def _path_matches_excluded_process(parent: Path) -> bool:
    """True when any component of *parent* resolves to an excluded
    process/vendor name — WHOLE-component matches use the full vocabulary
    (hardcoded system stems, skip dirs, the user's ignored_processes);
    TOKEN-level matches (word-fragments of CamelCase/compound components)
    only ever fire on the curated brand allowlist, so a game folder that
    shares a dictionary word with an ignored process can never be blocked.
    DISTINCTIVE user-ignored stems (≥5 chars, common words guarded — see
    _user_token_stems) match as a CONTIGUOUS substring of a component
    instead: CamelCase splitting would shred "SuperDuperTool" into common
    fragments, while the contiguous full stem inside "SuperDuperTool-Cache"
    is unambiguous — and it is a name the user explicitly chose to veto."""
    excl = _excluded_process_tokens()
    token_excl = excl & _TOKEN_BRAND_STEMS
    user_stems = _user_token_stems()
    lower = [c.lower() for c in parent.parts]
    in_app_data = any(c in ("appdata", "programdata") for c in lower)
    for comp, cl in zip(parent.parts, lower):
        if not in_app_data and any(cl == s or cl.startswith(s + " ")
                                   for s in _SYNC_ROOT_STEMS):
            continue          # sync root, not the client process
        if cl in excl:
            return True
        if any(us in cl for us in user_stems):
            return True
        toks = _component_tokens(comp) & token_excl
        if toks and not in_app_data:
            toks -= _SYNC_ROOT_STEMS
        if toks:
            return True
    return False


def _unattributed_savelike_strength(file_path: Path) -> int:
    """0 = ignore, 1 = weak candidate, 2 = save-like (strong).

    Context-free version of the _SaveHandler heuristics (no learned
    patterns — the whole point is that no game context matched)."""
    try:
        if file_path.suffix.lower() in _IGNORE_EXTENSIONS:
            return 0
        if file_path.stem.lower() in SKIP_FILENAME_STEMS:
            return 0
        # Excluded processes/vendors (hardcoded + user settings), resolved
        # at TOKEN level like generic exe stems: a Brave WebStorage write
        # half a second after a game save must never be claimed.
        if _path_matches_excluded_process(file_path.parent):
            return 0
        try:
            if file_path.stat().st_size > _MAX_SAVE_FILE_SIZE:
                return 0
        except OSError:
            pass
        if file_path.suffix.lower() in ('.sav', '.save', '.backup'):
            return 2
        if _matches_common_save_patterns(file_path):
            return 2
        try:
            from core.save_detector import effective_save_hints
            hints = effective_save_hints()
        except Exception:
            hints = list(_DEFAULT_HINTS)
        parent_name = file_path.parent.name.lower()
        if any(h in parent_name for h in hints):
            return 2
        return 1
    except (OSError, ValueError):
        return 0


def _record_unattributed(src_path: str, game_id: str, inner_handler=None):
    """Buffer a name-filter-rejected event; claim it when this game's last
    ANCHOR falls within the correlation window.

    The anchor is any event on a game-scoped watch (install tree / known
    save paths) — INCLUDING files rejected as saves (logs, temp files):
    they still prove the game's process is writing at that instant, which
    is exactly the association we need. There is deliberately NO
    anchor-less claiming: a write with no game-linked anchor could belong
    to any process on the machine (an antivirus update, a background
    updater) and the filesystem event carries no writer identity, so
    "a game is running" alone is never enough evidence.

    Callers gate on the setting too, but the check is repeated here first so
    the opt-out holds for any caller and the disabled path costs no stat()."""
    import time as _time
    enabled, strong_s, weak_s = correlation_settings()
    if not enabled:
        return
    try:
        fp = Path(src_path)
    except (OSError, ValueError):
        return
    strength = _unattributed_savelike_strength(fp)
    if strength == 0:
        return
    now = _time.time()
    # The event said "modified"; the mtime has to agree. On Windows a read or
    # an attribute change is delivered as the very same event.
    if not _has_fresh_write(src_path, now):
        return
    file_key = _norm_key(fp)
    with _CACHE_LOCK:
        if file_key in _BACKED_UP_FILES or file_key in _CLAIMED_EVENTS:
            return
        _UNATTRIBUTED_EVENTS.append((now, file_key, strength == 2))
        anchor = _LAST_ANCHOR_TS.get(game_id, 0.0)
        window = strong_s if strength == 2 else weak_s
        should_claim = bool(anchor and (now - anchor) <= window)
    if should_claim:
        _claim_event_for_game(game_id, file_key,
                              f"Δ={(now - anchor) * 1000:.0f}ms from anchor")
        if inner_handler is not None:
            try:
                inner_handler.schedule_fire()
            except Exception:
                pass


def _claim_event_for_game(game_id: str, file_key: str, reason: str) -> bool:
    """Claim *file_key* for *game_id*. True when this call is what claimed it.

    The return value is what lets a caller count NEW claims correctly: the
    _CLAIMED_EVENTS check below is the single place that knows whether a
    claim was new, and it is inside the lock, so no caller can work it out
    from the outside without racing.
    """
    with _CACHE_LOCK:
        if file_key in _CLAIMED_EVENTS:
            return False
        _CLAIMED_EVENTS.add(file_key)
        # This is the correlation path (save_correlation_enabled, off by
        # default). It only has the case-folded key here, so the pending
        # entry is case-folded too — get_pending_save_paths will show that
        # one correlated folder lower-cased. Acceptable for an opt-in path;
        # path_identity dedup downstream is case-insensitive regardless.
        _PENDING_FILES.setdefault(game_id, set()).add(file_key)
        _DISCOVERED_SAVE_FILES.add(file_key)
    try:
        _add_seed_pattern(str(Path(file_key).parent), Path(file_key))
    except Exception:
        pass
    logger.info(f"Correlated save claimed for {game_id} ({reason}): {file_key}")
    return True


def _claim_correlated_for_anchor(game_id: str, anchor_ts: float) -> int:
    """A game-linked anchor event just landed: sweep the buffer for events
    whose timestamps fall inside the window, in BOTH directions. Returns
    the number of NEW claims.

    One entry per FILE, not per event. _UNATTRIBUTED_EVENTS is a buffer of
    events and does not deduplicate: a file written twice in quick succession
    before anything claimed it sits in there twice, and the same file can
    appear once as a strong match and once as a weak one. Counting the list
    lengths therefore overstated the answer, and the weak cap was applied to
    a list that could hold the same file more than once — so a run of repeat
    writes to one file could crowd genuinely different files out of the cap.
    Keeping the closest event per file fixes both, and the count comes from
    what _claim_event_for_game actually claimed rather than from what was
    offered to it.
    """
    _enabled, strong_s, weak_s = correlation_settings()
    best_strong: dict = {}      # file_key → smallest delta seen
    best_weak: dict = {}
    with _CACHE_LOCK:
        snapshot = list(_UNATTRIBUTED_EVENTS)
        already = {fk for _, fk, _s in snapshot if fk in _CLAIMED_EVENTS}
    for ts, file_key, is_strong in snapshot:
        if file_key in already:
            continue
        delta = abs(anchor_ts - ts)
        if is_strong and delta <= strong_s:
            if delta < best_strong.get(file_key, float("inf")):
                best_strong[file_key] = delta
        elif not is_strong and delta <= weak_s:
            if delta < best_weak.get(file_key, float("inf")):
                best_weak[file_key] = delta
    claimed = 0
    for file_key, delta in best_strong.items():
        if _claim_event_for_game(game_id, file_key,
                                 f"Δ={delta * 1000:.0f}ms from anchor"):
            claimed += 1
    # A file already taken as a strong match must not spend a weak slot too.
    weak_items = sorted((d, fk) for fk, d in best_weak.items()
                        if fk not in best_strong)
    for delta, file_key in weak_items[:_CORR_WEAK_CAP]:
        if _claim_event_for_game(game_id, file_key,
                                 f"Δ={delta * 1000:.0f}ms from anchor, weak"):  # i18n-ignore (log text)
            claimed += 1
    return claimed


def _extract_save_pattern(file_path: Path) -> str:
    """Extract a pattern from a save file name for comparison."""
    name = file_path.name.lower()
    
    # Remove common variations and normalize
    normalized = name
    # Order matters: apply specific patterns (dates, player, char) before generic \d+
    replacements = [
        (r'\d{4}[-_]?\d{2}[-_]?\d{2}', '{DATE}'),  # Replace dates YYYY-MM-DD
        (r'\d{8}', '{DATE}'),       # Replace compact dates YYYYMMDD
        (r'[a-zA-Z0-9_]+_player', '{PLAYER}'),  # Player names
        (r'player_[a-zA-Z0-9_]+', '{PLAYER}'),
        (r'[a-zA-Z0-9_]+_char', '{CHAR}'),      # Character names
        (r'char_[a-zA-Z0-9_]+', '{CHAR}'),
        (r'\d+', '{NUM}'),           # Replace remaining numbers last
    ]
    
    for pattern, replacement in replacements:
        normalized = re.sub(pattern, replacement, normalized)
    
    # Remove extra separators
    normalized = re.sub(r'[_\s]+', '_', normalized)
    normalized = normalized.strip('_')
    
    return normalized


def _is_similar_save_file(file_path: Path, known_patterns: Set[str], similarity_threshold: float = 0.4) -> bool:
    """Check if a file name is similar to known save patterns."""
    current_pattern = _extract_save_pattern(file_path)
    
    for known_pattern in known_patterns:
        # Direct string containment check for simple cases
        if known_pattern in current_pattern or current_pattern in known_pattern:
            return True
            
        # Similarity check based on pattern components
        current_parts = set(current_pattern.split('_'))
        known_parts = set(known_pattern.split('_'))
        
        if not current_parts or not known_parts:
            continue
            
        # Calculate Jaccard similarity
        intersection = len(current_parts & known_parts)
        union = len(current_parts | known_parts)
        similarity = intersection / union if union > 0 else 0
        
        if similarity >= similarity_threshold:
            return True
    
    return False


def _matches_common_save_patterns(file_path: Path) -> bool:
    """Check if file matches common save naming patterns."""
    name = file_path.name.lower()
    
    # Enhanced patterns for better detection
    enhanced_patterns = [
        # Numeric patterns
        r'^.*save.*\d+.*\.(sav|dat|save|bak)$',
        r'^.*slot.*\d+.*\.(sav|dat|save|bak)$',
        r'^.*profile.*\d+.*\.(sav|dat|save|bak)$',
        r'^\d{1,3}\.(sav|dat|save|bak)$',
        
        # Auto/quick save
        r'^.*auto.*save.*\.(sav|dat|save|bak)$',
        r'^.*quick.*save.*\.(sav|dat|save|bak)$',
        
        # Player/character
        r'^.*player.*\.(sav|dat|save|bak)$',
        r'^.*character.*\.(sav|dat|save|bak)$',
        r'^.*char.*\.(sav|dat|save|bak)$',
        
        # Chapter/level/stage
        r'^.*chapter.*\d+.*\.(sav|dat|save|bak)$',
        r'^.*level.*\d+.*\.(sav|dat|save|bak)$',
        r'^.*stage.*\d+.*\.(sav|dat|save|bak)$',
        
        # Generic save patterns
        r'^.*save.*\.(sav|dat|save|bak)$',
        r'^.*game.*\.(sav|dat|save|bak)$',
        r'^.*progress.*\.(sav|dat|save|bak)$',
        r'^.*backup.*\.(sav|dat|save|bak)$',
    ]
    
    for pattern in enhanced_patterns:
        if re.match(pattern, name, re.IGNORECASE):
            return True
    
    return False


def _add_seed_pattern(directory_path: str, file_path: Path):
    """Add a discovered save file pattern to the seed patterns for its directory."""
    directory_path = _norm_key(directory_path)
    pattern = _extract_save_pattern(file_path)

    with _CACHE_LOCK:
        if directory_path not in _SEED_PATTERNS:
            _SEED_PATTERNS[directory_path] = set()
        _SEED_PATTERNS[directory_path].add(pattern)
    logger.debug(f"Added seed pattern '{pattern}' for directory {directory_path}")


def _find_similar_files_in_directory(file_path: Path, seed_patterns: Set[str]) -> List[Path]:
    """Find files in the same directory that are similar to the seed patterns."""
    similar_files = []
    # Snapshot discovered files under lock to avoid data race
    with _CACHE_LOCK:
        discovered_snapshot = set(_DISCOVERED_SAVE_FILES)

    try:
        directory = file_path.parent
        for sibling_file in directory.iterdir():
            if not sibling_file.is_file():
                continue

            # Skip if it's the same file or already processed
            sibling_key = _norm_key(sibling_file)
            if sibling_key == _norm_key(file_path) or sibling_key in discovered_snapshot:
                continue
            
            # Check file extension/name and size
            if _is_ignored_file(sibling_file):
                continue
                
            try:
                file_size = sibling_file.stat().st_size
                if file_size > _MAX_SAVE_FILE_SIZE:
                    continue
            except OSError:
                continue
            
            # Check if similar to any seed pattern
            if _is_similar_save_file(sibling_file, seed_patterns):
                similar_files.append(sibling_file)
                logger.debug(f"Found similar file: {sibling_file.name}")
                
    except (OSError, PermissionError):
        pass
    
    return similar_files


def _scan_directory_for_seeded_saves(directory_path: str, new_save_file: Path):
    """Scan directory for additional save files based on newly discovered save file."""
    directory_path = _norm_key(directory_path)
    with _CACHE_LOCK:
        if directory_path not in _SEED_PATTERNS:
            return []
        seed_patterns = set(_SEED_PATTERNS[directory_path])  # snapshot
    similar_files = _find_similar_files_in_directory(new_save_file, seed_patterns)

    # Mark discovered files
    discovered_files = []
    with _CACHE_LOCK:
        for similar_file in similar_files:
            file_key = _norm_key(similar_file)
            if file_key not in _DISCOVERED_SAVE_FILES and file_key not in _BACKED_UP_FILES:
                _DISCOVERED_SAVE_FILES.add(file_key)
                discovered_files.append(similar_file)
                logger.info(f"Discovered additional save file: {similar_file.name}")
    
    return discovered_files


def _learn_save_patterns(game_id: str, save_paths: List[str]):
    """Learn save file patterns from existing files for a game."""
    patterns: Set[str] = set()
    
    for path_str in save_paths:
        path = Path(path_str)
        if not path.exists():
            continue
            
        try:
            # A save path can be one file (saves beside the game's program): rglob on a file yields nothing, and such a
            # game learned no pattern at all.
            for file_path in ([path] if path.is_file() else path.rglob("*")):
                if file_path.is_file():
                    if not _is_ignored_file(file_path):
                        try:
                            file_size = file_path.stat().st_size
                            if file_size <= _MAX_SAVE_FILE_SIZE:
                                pattern = _extract_save_pattern(file_path)
                                patterns.add(pattern)
                        except OSError:
                            pass
        except (OSError, PermissionError):
            pass
    
    # Convert to compiled regex patterns for faster matching
    compiled_patterns = []
    for pattern in patterns:
        # Split pattern on placeholders, escape literal parts, then reassemble
        # with regex equivalents for the placeholders.
        _PLACEHOLDER_RE = re.compile(r'(\{NUM\}|\{DATE\}|\{PLAYER\}|\{CHAR\})')
        _PLACEHOLDER_MAP = {
            '{NUM}': r'\d+',
            '{DATE}': r'(?:\d{4}[-_]?\d{2}[-_]?\d{2}|\d{8})',
            '{PLAYER}': r'[a-zA-Z0-9_]+',
            '{CHAR}': r'[a-zA-Z0-9_]+',
        }
        parts = _PLACEHOLDER_RE.split(pattern)
        regex_parts = []
        for part in parts:
            if part in _PLACEHOLDER_MAP:
                regex_parts.append(_PLACEHOLDER_MAP[part])
            else:
                regex_parts.append(re.escape(part))
        regex_pattern = f".*{''.join(regex_parts)}$"

        try:
            compiled_patterns.append(re.compile(regex_pattern, re.IGNORECASE))
        except re.error:
            # Skip invalid patterns
            continue
    
    with _CACHE_LOCK:
        _SAVE_PATTERNS[game_id] = compiled_patterns
        # Evict oldest entries if over capacity, but skip games that are
        # still actively watched (have pending files) to avoid silently
        # degrading save detection for running games.
        while len(_SAVE_PATTERNS) > _MAX_PATTERN_ENTRIES:
            evicted = False
            for candidate_key in list(_SAVE_PATTERNS):
                if candidate_key == game_id:
                    continue  # don't evict the entry we just added
                if candidate_key not in _PENDING_FILES:
                    del _SAVE_PATTERNS[candidate_key]
                    evicted = True
                    break
            if not evicted:
                break  # all entries are active, can't evict safely
    from core.library import get_library
    _entry = get_library().get_by_id(game_id)
    _name = _entry.name if _entry else game_id
    logger.info(f"Learned {len(compiled_patterns)} save patterns for {_name}")


class _SaveHandler(FileSystemEventHandler if WATCHDOG_AVAILABLE else object):
    """Debounced file event handler."""

    _hints_cache: list | None = None
    _hints_cache_time: float = 0.0
    _HINTS_CACHE_TTL: float = 30.0  # re-read config every 30 seconds

    # Initialize hints cache once at class level; refreshed every _HINTS_CACHE_TTL seconds.
    _hints_initialized = False

    def __init__(self, game_id: str, on_change: Callable[[str], None]):
        if WATCHDOG_AVAILABLE:
            super().__init__()
        self._game_id   = game_id
        self._on_change = on_change
        import time as _time
        self._session_start = _time.time()        # a handler is made for each game session (SaveWatcher._watch_game_inner)
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        # cancel() cannot stop a Timer that has already begun _fire_all_pending;
        # these flags serialize in-flight fires and re-arm debounce if events
        # arrived during one (avoids two _on_change calls for the same batch).
        self._firing = False
        self._rearm_after_fire = False
        # Pre-initialize hints cache on first handler creation (avoids
        # doing config I/O on every file-system event).
        with _CACHE_LOCK:
            if not _SaveHandler._hints_initialized:
                import time as _time
                if _SaveHandler._hints_cache is None:
                    try:
                        from core.save_detector import effective_save_hints
                        _SaveHandler._hints_cache = effective_save_hints()
                    except Exception:
                        _SaveHandler._hints_cache = list(_DEFAULT_HINTS)
                    _SaveHandler._hints_cache_time = _time.time()
                _SaveHandler._hints_initialized = True

    def on_any_event(self, event: "FileSystemEvent"):
        if event.is_directory:
            return
        # The trigger is a WRITE: a file created, modified or renamed into place - nothing else. Not a read (the game loading its save, a
        # backup tool, a virus scanner: inotify reports opens and closes-without-writing, and they were treated as the game saving - the
        # proposal and its provisional backups started at the first LOAD), and not a deletion.
        _kind = getattr(event, "event_type", "")
        if _kind not in _CORR_WRITE_EVENT_TYPES:
            return
        _polled = bool(getattr(event, "polled", False))              # seen by a poll of a mount inotify is blind to (_PollingFallback)
        if _kind == "moved" and getattr(event, "dest_path", ""):
            event = _as_write_of_destination(event)

        # Reject anything under a path the user has explicitly excluded,
        # before any other processing. This is the one place every watch
        # for this game funnels through — the per-path watch on confirmed
        # save_paths AND the broad-discovery watches on common roots / the
        # install tree — so checking here covers all of them, regardless
        # of which watch actually triggered the event. Excluded paths were
        # previously only filtered at backup-creation time (create_backup's
        # excluded_paths arg), which is too late: the excluded folder's own
        # write activity was still triggering detection, debounce, and a
        # backup attempt every time, even though its files never ended up
        # in the resulting archive. Checked fresh from the library each
        # time (not cached at handler creation) so a change to the
        # exclusion list takes effect immediately, mid-session.
        try:
            from core.library import get_library
            _entry = get_library().get_by_id(self._game_id)
            if _entry is not None and _entry.excluded_save_paths:
                _changed = Path(event.src_path).resolve()
                for _excl in _entry.excluded_save_paths:
                    try:
                        _excl_p = Path(_excl).resolve()
                    except (OSError, ValueError):
                        continue
                    if _changed == _excl_p or _is_relative_to_compat(_changed, _excl_p):
                        return
        except Exception:
            pass   # exclusion check is best-effort — never block a real event on it

        # A folder the user trashed in the save-confirmation panel (or in
        # Add/Edit Game) is a different, harder answer than the soft untick
        # above, and used to be honoured only when candidates were PROPOSED —
        # so its writes still counted as detections, queued the folder for
        # provisional backups and kept it in the pending list. Dropped here,
        # with everything else the watcher funnels through this handler.
        #
        # EXACT, not "anything underneath": a candidate is the folder a file
        # sits in (see get_pending_save_paths), so a file is rejected when it
        # IS a rejected path or sits directly in one. A save folder inside a
        # rejected main folder is a different path and stays detectable.
        try:
            from core.save_detector import is_rejected_save_path
            if (is_rejected_save_path(self._game_id, event.src_path)
                    or is_rejected_save_path(self._game_id,
                                             os.path.dirname(event.src_path))):
                return
        except Exception:
            pass   # best-effort, like the check above

        # A folder that is never a save location (Ren'Py's "sync" mirror of its save folder):
        # the shared skip-list already keeps it out of every scan, but a write in it used to
        # arrive here as any other and become "the folder a save was written in" - proposed
        # in the confirmation panel next to the real one. Dropped with everything else the
        # watcher funnels through this handler. Recognised by where it is
        # (<Ren'Py data folder>/<game>/sync), not by its name: a "sync" folder anywhere else
        # is not excluded.
        try:
            from core.save_detector import is_never_save_location
            if is_never_save_location(event.src_path):
                return
        except Exception:
            pass   # best-effort, like the checks above

        # Correlation ANCHOR — set BEFORE any rejection below. This handler
        # only receives game-linked events (game-scoped watches, or common
        # -root events that passed the name filter), so even a file we then
        # reject as a save (a log, a temp file) proves the game's process
        # is writing at this instant. That timestamp is what lets a
        # simultaneous save-like write in an unrelated-named profile folder
        # be claimed — the association the name filters can't provide.
        #
        # It must, however, be an actual write. Anchoring on every event
        # regardless of type left the window permanently open during a long
        # session: a running game touches its own tree constantly, and reads,
        # attribute changes and deletions all arrive as FileModifiedEvent —
        # so any unrelated save-like write anywhere on the machine correlated.
        # Off by default; the guards are ordered so that costs one dict
        # lookup and no stat() when it is.
        if correlation_settings()[0] and _is_write_event(event):
            import time as _time
            _anchor_now = _time.time()
            if _has_fresh_write(event.src_path, _anchor_now):
                with _CACHE_LOCK:
                    _LAST_ANCHOR_TS[self._game_id] = _anchor_now
                try:
                    if _claim_correlated_for_anchor(self._game_id, _anchor_now):
                        # Claims must surface even when THIS event goes on to
                        # be rejected (the log itself is not a save — the
                        # claimed profile write is).
                        self.schedule_fire()
                except Exception as _corr_err:
                    logger.debug(f"Correlation sweep failed: {_corr_err}")

        # Ignore files with non-save extensions/filenames
        try:
            file_path = Path(event.src_path)
            # SaveSync's OWN write-in-progress temp file (see
            # save_editor.write_without_backup: "<name>.savesync-tmp") —
            # never a save file, and reacting to it is actively dangerous:
            # Path.suffix only ever returns the LAST dot-segment, so
            # "SaveData01.sav.savesync-tmp" has suffix ".savesync-tmp", not
            # ".tmp" — _IGNORE_EXTENSIONS already lists ".tmp"/".temp" for
            # exactly this reason, it just never matched. Checked on the
            # full name, ahead of that suffix lookup, because this is the
            # one case worth a guaranteed match rather than one more entry
            # a compound suffix can slip past. Missing this is what let the
            # watcher open this file on its own thread the instant it was
            # created, racing write_without_backup's own tmp.replace() a
            # few milliseconds later on the GUI thread — a real "Access is
            # denied" on the replace, self-inflicted, seen live in
            # savesync.log.
            if file_path.name.endswith(".savesync-tmp"):
                return
            # Chromium/CEF/Electron's OWN internal bookkeeping, inside a
            # "User Data" browser-profile tree many games embed for an
            # overlay, launcher or in-game UI — "Stability", "Crashpad",
            # some of it transient, which otherwise reads exactly like a
            # save the watcher noticed appear and disappear. NOT a check on
            # the whole "User Data" tree: a game's own real save data can
            # (and does) sit right inside it, under its profile folder —
            # see is_chromium_internal_dir's own docstring.
            if is_chromium_internal_dir(file_path):
                return
            file_ext = file_path.suffix.lower()
            if file_ext in _IGNORE_EXTENSIONS or file_path.stem.lower() in SKIP_FILENAME_STEMS:
                return
                
            # Check file size — on transient OSError (file locked during write),
            # skip the size check and let the debounce timer handle it on next event
            try:
                file_size = file_path.stat().st_size
                if file_size > _MAX_SAVE_FILE_SIZE:
                    logger.debug(f"Ignoring large file {file_path.name}: {file_size/1024/1024:.1f}MB")
                    return
            except OSError:
                # File temporarily inaccessible — don't block watchdog thread.
                # The debounce timer will fire and re-check existence later.
                pass
            
            # Check if file was already backed up
            file_key = _norm_key(file_path)
            with _CACHE_LOCK:
                if file_key in _BACKED_UP_FILES:
                    logger.debug(f"File {file_path.name} already backed up, skipping")
                    return
            
            # TIME is the evidence, and it is the time of a WRITE: the file's modification time has just moved, and not before this session began.
            # Not a read, an access, a permission change, nor an old file an event brought up (a move, a restore, a sync tool): none of those is
            # the game saving. Without it, nothing - whatever the file is called. (The name only ever tied the event to the game.)
            import time as _time
            try:
                _mtime = file_path.stat().st_mtime
            except OSError:
                return
            # (A polled event arrives seconds after the write, so "just now" cannot hold; what the poll saw is that the modification time or
            # size CHANGED since its last look, which a read never does. What is left to rule out is a file that was already old.)
            _stale = (_mtime < self._session_start - _CORR_MTIME_TOLERANCE_S) if _polled else \
                     ((_time.time() - _mtime) > _CORR_MTIME_TOLERANCE_S or _mtime < self._session_start - _CORR_MTIME_TOLERANCE_S)
            if _stale:
                logger.debug(f"File {file_path.name} was not written just now, during this session: ignored")
                return

            # Enhanced detection: Check if this looks like a save file
            is_save_file = False
            
            # 1. Check against learned patterns for this game
            with _CACHE_LOCK:
                _game_patterns = list(_SAVE_PATTERNS.get(self._game_id, []))
            for pattern in _game_patterns:
                if pattern.match(file_path.name):
                    is_save_file = True
                    logger.debug(f"File {file_path.name} matches learned pattern")
                    break
            
            # 2. Check against common save patterns
            if not is_save_file:
                if _matches_common_save_patterns(file_path):
                    is_save_file = True
                    logger.debug(f"File {file_path.name} matches common save pattern")
            
            # 3. Check similarity to known save files in the same directories
            if not is_save_file:
                # Get known patterns from the same directory (filter by string prefix
                # to avoid O(n) Path construction for every known file)
                known_patterns = set()
                try:
                    parent_str = _norm_key(file_path.parent)
                    # Use the per-directory index for O(1) lookup instead of
                    # iterating the entire _KNOWN_FILES set on every event.
                    with _CACHE_LOCK:
                        dir_files = list(_KNOWN_FILES_BY_DIR.get(parent_str, ()))
                    for known_file in dir_files:
                        pattern = _extract_save_pattern(Path(known_file))
                        known_patterns.add(pattern)

                    if known_patterns and _is_similar_save_file(file_path, known_patterns):
                        is_save_file = True
                        logger.debug(f"File {file_path.name} is similar to known save files")
                except Exception:
                    pass
            
            # 4. NEW: Check against seed patterns from discovered save files
            if not is_save_file:
                directory_path = _norm_key(file_path.parent)
                with _CACHE_LOCK:
                    seed_snapshot = set(_SEED_PATTERNS.get(directory_path, set()))
                if seed_snapshot and _is_similar_save_file(file_path, seed_snapshot):
                    is_save_file = True
                    logger.debug(f"File {file_path.name} matches seed pattern from discovered saves")
            
            # 5. If still not identified as save file, apply heuristics
            if not is_save_file:
                # Check if it's in a save-like directory structure
                parent_name = file_path.parent.name.lower()
                import time as _time
                now = _time.time()
                with _CACHE_LOCK:
                    if _SaveHandler._hints_cache is None or (now - _SaveHandler._hints_cache_time) > _SaveHandler._HINTS_CACHE_TTL:
                        try:
                            from core.save_detector import effective_save_hints
                            _SaveHandler._hints_cache = effective_save_hints()
                        except Exception:
                            _SaveHandler._hints_cache = list(_DEFAULT_HINTS)
                        _SaveHandler._hints_cache_time = now
                    _hints = list(_SaveHandler._hints_cache)
                if any(hint in parent_name for hint in _hints):
                    is_save_file = True
                    logger.debug(f"File {file_path.name} is in save-like directory: {parent_name}")
                
                # Check if it has save-like extension (.dat removed: it's a
                # detection-excluded format, see constants.DETECTION_SKIP_EXTENSIONS)
                save_extensions = {'.sav', '.save', '.backup'}
                if file_ext in save_extensions:
                    is_save_file = True
                    logger.debug(f"File {file_path.name} has save-like extension: {file_ext}")
            
            # Looking like a save (the tests above: the file's name, its folder's, a pattern learned from this game's own saves) is the
            # CONDITION. For a while it was only a priority, with "written during the session" as the evidence - and timing alone proposed
            # whatever else got written: crash-report envelopes, a mod loader's config, lock files, a shader cache. A write tied to a game
            # by its timing alone is the temporal correlation's job (opt-in, Settings); a file the game's process holds open is the
            # open-file poll's. This handler goes by names.
            if not is_save_file:
                logger.debug(f"File {file_path.name} was written during the session, but nothing about it looks like a save: not proposed")  # i18n-ignore (log text)
                return
            save_like = True
            
            # NEW: Add to seed patterns and scan for similar files
            directory_path = _norm_key(file_path.parent)
            if save_like:
                _add_seed_pattern(directory_path, file_path)       # (only what looks like a save teaches the patterns)
            
            # Scan for additional similar files in the same directory
            additional_saves = _scan_directory_for_seeded_saves(directory_path, file_path) if save_like else []
            
            # Add the original file and any discovered files to pending
            # Note: files are added to _BACKED_UP_FILES only after backup succeeds
            # (in _fire_all_pending), not here, to avoid marking files as backed up
            # if the backup later fails.
            with _CACHE_LOCK:
                pend = _PENDING_FILES.setdefault(self._game_id, set())
                # _PENDING_FILES keeps the path as the OS spelled it — it feeds
                # the confirmation panel via get_pending_save_paths, which
                # should show real folder names. The dedup/known sets key off
                # the case-folded form (file_key). Keep one spelling per file:
                # the two watches (confirmed path + common-root scan) can each
                # report it, and first-seen wins so the result is stable.
                if not any(_norm_key(e) == file_key for e in pend):
                    pend.add(str(file_path))
                # Autosave-heavy games (Ren'Py, RPG Maker) rewrite the same
                # file every few seconds. Announce a save the first time it is
                # seen; after that it is just noise — the discovery already
                # happened and the periodic backup timer owns the rest.
                first_sight = file_key not in _DISCOVERED_SAVE_FILES
                _DISCOVERED_SAVE_FILES.add(file_key)
                if save_like:
                    _SAVE_LIKE_FILES.add(file_key)
                if first_sight:
                    logger.info(f"Save file detected: {file_path.name}")
                else:
                    logger.debug(f"Save file touched again: {file_path.name}")

                # Queue any siblings the seed scan turned up. They were already
                # added to _DISCOVERED_SAVE_FILES and logged inside
                # _scan_directory_for_seeded_saves — here they just join the
                # pending set (real spelling, one per file, as above).
                for additional_file in additional_saves:
                    ak = _norm_key(additional_file)
                    if not any(_norm_key(e) == ak for e in pend):
                        pend.add(str(additional_file))
            
        except (ValueError, OSError):
            return

        self.schedule_fire()

    def schedule_fire(self):
        """(Re)arm the debounced backup trigger for all pending files."""
        with self._lock:
            if self._firing:
                # A previous debounce is already inside _fire_all_pending;
                # cancel() cannot stop it. Ask it to re-arm when it finishes
                # instead of stacking a second Timer that would race it.
                self._rearm_after_fire = True
                return
            if self._timer:
                self._timer.cancel()
            with _CACHE_LOCK:
                pending_n = len(_PENDING_FILES.get(self._game_id, set()))
            _quiet, _busy = _debounce_seconds()
            delay = _busy if pending_n >= _BUSY_PENDING_THRESHOLD else _quiet
            self._timer = threading.Timer(delay, self._fire_all_pending)
            self._timer.daemon = True
            self._timer.start()

    def _fire_all_pending(self):
        """Backup ALL pending files for this game and clear pending cache."""
        with self._lock:
            self._timer = None
            if self._firing:
                # Overlapping Timer that cancel() could not stop — fold into
                # a single trailing re-arm rather than a second _on_change.
                self._rearm_after_fire = True
                return
            self._firing = True
            self._rearm_after_fire = False
        try:
            with _CACHE_LOCK:
                my_pending = _PENDING_FILES.get(self._game_id, set())
                if not my_pending:
                    return
                # Snapshot the pending files but keep them in _PENDING_FILES.
                # They will only be removed after backup succeeds (via
                # mark_game_files_backed_up) or on next successful fire.
                pending_snapshot = set(my_pending)

            # File I/O outside the lock to avoid blocking other threads
            pending_files = []
            for file_key in pending_snapshot:
                try:
                    file_path = Path(file_key)
                    if file_path.exists():
                        pending_files.append(str(file_path))
                except (OSError, ValueError):
                    pass

            if pending_files:
                # The callback's normal job is discovery — surface changed
                # folders for the confirmation panel and start the in-game
                # backup timer. Routine backups run on the configured
                # interval in _ingame_backup_tick, NOT per filesystem event
                # (only the opt-in "backup_during_game" adds a reactive one).
                # Kept at debug so an autosave-heavy game does not fill the log.
                uniq = {os.path.normcase(f) for f in pending_files}
                logger.debug(
                    f"Save activity settled for {self._game_id}: "
                    f"{len(uniq)} file(s) changed — notifying")
                try:
                    self._on_change(self._game_id)
                    # The callback is asynchronous (queued to the Qt event loop).
                    # Files remain in _PENDING_FILES until a backup completes
                    # and mark_game_files_backed_up() moves them to _BACKED_UP_FILES.
                    # On failure, they stay pending and will be retried on next event.
                except Exception as e:
                    logger.warning(f"Discovery callback failed for {self._game_id}, "
                                   f"files will be retried: {e}")
        finally:
            with self._lock:
                self._firing = False
                rearm = self._rearm_after_fire
                self._rearm_after_fire = False
            if rearm:
                self.schedule_fire()

    def cancel(self):
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._rearm_after_fire = False


class _PendingPathHandler(FileSystemEventHandler if WATCHDOG_AVAILABLE else object):
    """
    Watches the nearest existing parent directory waiting for a specific
    subdirectory to appear. Once the target path is created, calls on_created.
    """

    def __init__(self, target: Path, on_created: Callable[[Path], None]):
        if WATCHDOG_AVAILABLE:
            super().__init__()
        self._target     = target
        self._on_created = on_created
        self._fired      = False
        self._fire_lock  = threading.Lock()

    def on_created(self, event: "FileSystemEvent"):
        should_fire = False
        with self._fire_lock:
            if self._fired:
                return
            try:
                created = Path(event.src_path)
                if (created == self._target or _is_relative_to_compat(created, self._target)) and self._target.exists():
                    self._fired = True
                    should_fire = True
            except Exception:
                return
        if should_fire:
            self._on_created(self._target)

    def on_modified(self, event: "FileSystemEvent"):
        # Some OS/fs combos fire modified instead of created
        self.on_created(event)


# First-level XDG dirs that host many engine saves. Recursing into these is
# far cheaper than watching all of ~/.local/share or ~/.config. "Steam" is
# intentionally omitted — that tree is huge; Proton prefixes are added
# per-appid instead.
_LINUX_ENGINE_TOP_DIRS = frozenset({
    "godot", "unity3d", "epic", "epicgameslauncher", "renpy",
})


def _linux_xdg_data_home() -> Path:
    return Path(os.getenv("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))


def _linux_xdg_config_home() -> Path:
    return Path(os.getenv("XDG_CONFIG_HOME", str(Path.home() / ".config")))


def _is_linux_broad_xdg_root(root: Path) -> bool:
    """True for the whole XDG data/config homes (inotify hot spots)."""
    try:
        resolved = root.resolve()
        return resolved in (
            _linux_xdg_data_home().resolve(),
            _linux_xdg_config_home().resolve(),
        )
    except OSError:
        return False


def _name_matches_identity(name: str, identity_parts: Sequence[str]) -> bool:
    low = name.lower()
    return any(part in low for part in identity_parts if len(part) > 2)


def _linux_scoped_common_watch_specs(
    root: Path, identity_parts: Sequence[str],
) -> list[tuple[Path, bool]]:
    """Watch specs ``(path, recursive)`` under a Linux common root.

    Broad XDG homes (``~/.local/share``, ``~/.config``) must not be recursed
    wholesale: inotify needs one wd per subdirectory and often hits
    ``fs.inotify.max_user_watches``. Instead:

    - recursive on known engine tops + name-matching first/second-level dirs
    - non-recursive on the XDG home and on other first-level dirs (cheap) so
      a late-created ``Company/Game`` folder can still be adopted
    - if nothing recursive matches, fall back to full-root recursive

    Narrow roots (``.renpy``, Proton prefix, …) → ``[(root, True)]``.
    """
    if not _is_linux_broad_xdg_root(root):
        return [(root, True)]

    parts = [p for p in identity_parts if len(p) > 2]
    specs: list[tuple[Path, bool]] = []
    seen: set[tuple[str, bool]] = set()

    def _add(p: Path, recursive: bool) -> None:
        try:
            key = (str(p.resolve()), recursive)
        except OSError:
            key = (str(p), recursive)
        if key in seen:
            return
        try:
            if not p.is_dir():
                return
        except OSError:
            return
        seen.add(key)
        specs.append((p, recursive))

    try:
        children = list(root.iterdir())
    except OSError as e:
        logger.debug("Could not list common-root %s: %s", root, e)
        return [(root, True)]

    recursive_hits = 0
    for child in children:
        if not child.is_dir():
            continue
        name_l = child.name.lower()
        if name_l in _LINUX_ENGINE_TOP_DIRS or _name_matches_identity(
            child.name, parts,
        ):
            _add(child, True)
            recursive_hits += 1
            continue
        # Company (or other) top-level: shallow probe + any matching product.
        _add(child, False)
        if not parts:
            continue
        try:
            subs = child.iterdir()
        except OSError:
            continue
        for sub in subs:
            if sub.is_dir() and _name_matches_identity(sub.name, parts):
                _add(sub, True)
                recursive_hits += 1

    if recursive_hits == 0:
        logger.info(
            "Linux common-root watch: no engine/name match under %s — "
            "falling back to full recursive watch (may hit inotify limits)",
            root,
        )
        return [(root, True)]

    # Non-recursive on the XDG home itself for brand-new top-level folders.
    _add(root, False)
    return specs


def _log_watch_schedule_failure(path: Path, err: BaseException, *, kind: str) -> None:
    """Surface inotify exhaustion; keep other schedule errors quieter."""
    en = getattr(err, "errno", None)
    msg = str(err).lower()
    inotify_pressure = (
        en in (errno.ENOSPC, errno.EMFILE)
        or "inotify" in msg
        or "no space left" in msg
        or "too many" in msg
    )
    if inotify_pressure:
        logger.warning(
            "Could not watch %s (%s): %s — on Linux, raise "
            "fs.inotify.max_user_watches if this persists",
            path, kind, err,
        )
    else:
        logger.debug("Could not watch %s (%s): %s", path, kind, err)


def _get_common_save_roots(appid: str = "", pid: int = 0, exe_path: str = "") -> list[Path]:
    """Return OS-specific common save-data roots to watch for games with no
    configured save_paths. These cover engines (Godot, Unity, etc.) that write
    saves to AppData or similar locations without leaving persistent file handles
    (which the open-file tracker would miss).

    *appid* adds the game's own Proton prefix, where a Windows game running
    under Proton actually writes — no XDG root covers it. Only that one game's
    prefix, and only while it is running: watching every prefix on the machine
    would burn one recursive inotify watch per installed Proton game, and
    Linux caps those per user."""
    import platform as _plat
    roots: list[Path] = []
    system = _plat.system()
    if system == "Windows":
        for env_var in ("APPDATA", "LOCALAPPDATA"):
            v = os.environ.get(env_var)
            if v:
                p = Path(v)
                if p.exists():
                    roots.append(p)
        profile = os.environ.get("USERPROFILE")
        if profile:
            for rel in ("AppData/LocalLow", "Documents", "Saved Games"):
                p = Path(profile) / rel
                if p.exists():
                    roots.append(p)
    elif system == "Linux":
        home = Path.home()
        # Honour XDG_* like save_detector. Broad data/config homes are scoped
        # further in watch_game (see _linux_scoped_common_watch_dirs).
        # ".renpy" is Ren'Py's engine data dir on Unix — not under XDG data.
        for p in (_linux_xdg_data_home(), _linux_xdg_config_home(), home / ".renpy"):
            if p.exists():
                roots.append(p)
        if appid or pid or exe_path:
            try:
                from core.save_detector import compat_prefix_roots
                # This game's own prefix only: from its appid, or - for a game with none - from the running process / the place its exe sits.
                roots.extend(compat_prefix_roots(str(appid or ""), pid=pid, exe_path=exe_path, own_only=True))
            except Exception as e:
                logger.debug(f"Could not add the Wine/Proton prefix of {appid or pid or exe_path}: {e}")
    elif system == "Darwin":
        home = Path.home()
        # macOS Ren'Py uses ~/.renpy and/or ~/Library/RenPy — neither is under
        # ~/Library/Application Support, so list them explicitly.
        for rel in ("Library/Application Support", "Documents", ".renpy", "Library/RenPy"):  # i18n-ignore (folder name)
            p = home / rel
            if p.exists():
                roots.append(p)
    return roots


class _XdgRootGrowthHandler:
    """Non-recursive watch on a broad XDG home: pick up new top-level dirs.

    When a matching / engine folder appears while the game is running, the
    callback schedules a scoped recursive watch on it.
    """

    def __init__(
        self,
        identity_parts: Sequence[str],
        on_new_dir: Callable[[Path], None],
    ):
        self._parts = [p for p in identity_parts if len(p) > 2]
        self._on_new_dir = on_new_dir

    def dispatch(self, event):
        self.on_any_event(event)

    def on_any_event(self, event):
        if not getattr(event, "is_directory", False):
            return
        ev = getattr(event, "event_type", "") or ""
        # created / moved into the XDG home
        if ev not in ("created", "moved", "moved_to"):
            return
        path_str = getattr(event, "dest_path", None) or getattr(
            event, "src_path", None,
        )
        if not path_str:
            return
        path = Path(path_str)
        try:
            if not path.is_dir():
                return
        except OSError:
            return
        name_l = path.name.lower()
        if name_l in _LINUX_ENGINE_TOP_DIRS or _name_matches_identity(
            path.name, self._parts,
        ):
            self._on_new_dir(path)


# ── Which game a path names (the common-root filter) ────────────────────────
# A name's words used to be looked for as plain SUBSTRINGS of the whole path,
# down to three letters. "The", "and", "Twin" and "NTR" then matched
# "Theme6.ogg_", "Wasteland.png_", "MicrosoftWindows" and "sentry" - and a
# game's live tracking proposed Discord's caches, a RAR extraction and
# Windows' certificate cache. Words are now compared as WORDS.
_IDENTITY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "onto", "over", "under",
    "you", "your", "our", "his", "her", "its", "their", "are", "was", "not",
    "but", "all", "any", "off", "out", "per", "via", "von", "der", "die",
    "das", "les", "des", "del", "una", "uno",
})
_IDENTITY_WORD_RE = re.compile(r"[^\W_]+")
# A word this long names the game on its own ("Lumora", "Rumora", "RJ00000000"); a shorter one ("Moon", "Girl")
# only together with another word of the name.
_IDENTITY_SINGLE_MIN = 5
# Consecutive words of the name written together in one folder name ("MoonWing", "bluemoonvale-1234": a Ren'Py
# save_directory) - at least this long.
_IDENTITY_COMPOUND_MIN = 6


def _identity_words(text: str) -> list:
    """The words of *text*: runs of letters and digits, lowercased (any script)."""
    return [w.lower() for w in _IDENTITY_WORD_RE.findall(text or "")]


def _path_component_words(component: str) -> set:
    """A folder or file name as words: split at every separator, and CamelCase split as well ("LumoraSaves")."""
    from core.constants import CAMEL_SPLIT_RE
    out: set = set()
    for w in _IDENTITY_WORD_RE.findall(component or ""):
        out.add(w.lower())
        for sub in re.sub(CAMEL_SPLIT_RE, " ", w).split():
            out.add(sub.lower())
    return out


class _GameIdentity:
    """Does a path name THIS game? Asked of the words of its folders, never of letters anywhere in it.

    *sequences* are the ways the game is written: the library name, the install folder, the exe stem. A path names
    the game when one of its words IS a distinctive word of one (five letters or more, or the only word it has -
    "Lumora", "Vexil"), when two different words of the name are words of the path ("Moon" + "Wing"), or when
    consecutive words of the name are written together inside one folder name. A word in a script with no
    separators (Japanese, Chinese) may stand anywhere inside a folder name, as before. Articles, conjunctions and
    the words that say nothing about which game it is (*is_generic*) never count.
    """

    def __init__(self, sequences, is_generic=None):
        self.single: set = set()
        self.minor: set = set()
        self.compounds: set = set()
        self.loose: set = set()
        for seq in sequences:
            words = [w for w in seq if w]

            def _counts(w: str) -> bool:
                return (w not in _IDENTITY_STOPWORDS and not w.isdigit()
                        and not (is_generic is not None and is_generic(w)))

            sig = [w for w in words if _counts(w)]
            for w in sig:
                if not w.isascii():
                    self.loose.add(w)
                elif len(w) >= _IDENTITY_SINGLE_MIN or (len(sig) == 1 and len(w) >= 3):
                    self.single.add(w)
                elif len(w) >= 3:
                    self.minor.add(w)
            sig_set = set(sig)
            for i in range(len(words)):
                acc = words[i]
                for j in range(i + 1, len(words)):
                    acc += words[j]
                    if len(acc) >= _IDENTITY_COMPOUND_MIN and sig_set.intersection(words[i:j + 1]):
                        self.compounds.add(acc)

    def __bool__(self) -> bool:
        return bool(self.single or self.minor or self.compounds or self.loose)

    def parts(self) -> list:
        """The words, for what only needs a hint of the name (choosing which Linux folders to watch)."""
        return sorted(self.single | self.minor | self.loose)

    def matches(self, components) -> bool:
        minor_hits: set = set()
        for comp in components:
            words = _path_component_words(comp)
            if words & self.single:
                return True
            if self.compounds:
                compact = "".join(_identity_words(comp))
                if any(c in compact for c in self.compounds):
                    return True
            if self.loose:
                low = comp.lower()
                if any(w in low for w in self.loose):
                    return True
            minor_hits |= words & self.minor
        return len(minor_hits) >= 2


class _CommonRootSaveHandler:
    """Filesystem-event handler for common save-root directories.

    Wraps a real _SaveHandler but adds a fast game-name pre-filter so the
    vast majority of events in AppData (which belong to OTHER applications)
    are discarded immediately without entering the heavier _SaveHandler logic.

    Used when a game has no configured save_paths — the watcher must scan
    broad root directories to find where the game writes its saves.
    """
    def __init__(self, game_id: str, game_name: str, on_change, extra_terms=None,
                 roots=None):
        self._inner = _SaveHandler(game_id, on_change)
        # How THIS game is written in a broad-root event path: the library
        # display name, and the install-folder name / exe stem (extra_terms) so
        # a roaming engine folder named after the install — e.g. Ren'Py's
        # AppData/RenPy/<save_directory> — is accepted even when its name
        # diverges from the display name (the exact case where the AppData
        # location used to be silently dropped).
        #
        # The exe stem and install folder count - unless they say nothing about
        # WHICH game ("electron", "bakinplayer", "RPG_RT", "game"): every game
        # built on that engine would then accept any AppData path holding the
        # word. The shared generic-stem vocabulary is the one that already
        # decides this for titles, so it decides here as well - for the term as
        # written and for each word of it.
        try:
            from core.exe_stems import stem_in
            from core.save_detector import GENERIC_EXE_STEMS as _generic_stems
        except Exception:
            stem_in, _generic_stems = None, frozenset()

        def _generic(word: str) -> bool:
            return word in _GENERIC_IDENTITY_TERMS or (
                stem_in is not None and stem_in(word, _generic_stems))

        sequences = []
        if game_name:
            sequences.append(_identity_words(game_name))
        for term in (extra_terms or []):
            if stem_in is not None and stem_in(str(term), _generic_stems):
                continue
            sequences.append(_identity_words(str(term)))
        self._identity = _GameIdentity(sequences, is_generic=_generic)
        # (The words alone, for what only needs a hint: which Linux folders get a watch - see _linux_scoped_common_watch_specs.)
        self._game_name_parts: list[str] = self._identity.parts()
        # The roots this handler watches: only what is BELOW one of them names anything ("AppData", "Local",
        # "Documents" and the user's own folder name are the same for every program).
        self._roots: list[str] = []
        for r in (roots or []):
            self.add_root(r)

    def add_root(self, root) -> None:
        try:
            key = _norm_key(root)
        except (TypeError, ValueError):
            return
        if key and key not in self._roots:
            self._roots.append(key)

    def _components_below_root(self, path: str) -> list:
        norm = os.path.normpath(path)
        key = os.path.normcase(norm)
        best = ""
        for r in self._roots:
            if key.startswith(r.rstrip("\\/") + os.sep) and len(r) > len(best):
                best = r.rstrip("\\/")
        if best:
            rel = norm[len(best) + 1:]
        else:
            rel = norm
            try:
                home = os.path.normcase(os.path.normpath(str(Path.home())))
                if key.startswith(home + os.sep):
                    rel = norm[len(home) + 1:]
            except (RuntimeError, OSError):
                pass
            rel = os.path.splitdrive(rel)[1]
        return [c for c in re.split(r"[\\/]+", rel) if c]

    def names_this_game(self, path: str) -> bool:
        return bool(self._identity) and self._identity.matches(self._components_below_root(path))

    def dispatch(self, event):       # watchdog calls this
        self.on_any_event(event)

    def on_any_event(self, event):
        if event.is_directory:
            return
        # The path has to name this game (its folders' WORDS - see _GameIdentity). A rename is judged by where the
        # file ends up, which is what the inner handler goes on to look at. A game with no name to go by gets nothing
        # from a broad root: everything there belongs to some program, and without a name nothing says which.
        _path = event.src_path
        if getattr(event, "event_type", "") == "moved" and getattr(event, "dest_path", ""):
            _path = event.dest_path
        if not self.names_this_game(_path):
            # No nominal link — but don't just discard it: buffer it for
            # TEMPORAL correlation. If this game saves in the same
            # instant (double-write engines), the event gets claimed.
            # Same two guards as the anchor side: opt-in, and only for
            # events that really are a create/modify/move.
            if correlation_settings()[0] and _is_write_event(event):
                _record_unattributed(event.src_path, self._inner._game_id,
                                     self._inner)
            return
        self._inner.on_any_event(event)

    def __getattr__(self, name):     # delegate watchdog protocol methods
        return getattr(self._inner, name)


# ── Mounts whose changes inotify never reports ───────────────────────────────────────────────────────────────────────────────────────────
# WSL2's Windows drives (/mnt/c) are a 9p mount. An inotify watch on them is ACCEPTED and then stays silent - not even for a write made by a
# Linux process (measured: on ext4 watchdog sees the create, modify and close of a file; on /mnt/c, nothing at all). A game folder there would be
# "watched" without ever reporting, and nobody should have to move their game to make SaveSync see it. Only 9p has been measured; another mount
# type does not belong in this list until it has been.
_INOTIFY_BLIND_FSTYPES = frozenset({"9p"})
_MOUNTS_CACHE: dict = {"ts": -1e9, "mounts": []}


def _mount_table() -> list:
    """[(mount point, fs type)] from /proc/self/mountinfo, longest mount point first; empty off Linux or when it cannot be read. Cached 30 s."""
    import time as _time
    now = _time.monotonic()
    if now - _MOUNTS_CACHE["ts"] < 30.0:
        return _MOUNTS_CACHE["mounts"]
    mounts: list = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as fh:
            for line in fh:
                head, sep, tail = line.partition(" - ")
                fields = head.split()
                if not sep or len(fields) < 5:
                    continue
                raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), os.fsencode(fields[4]))      # (" " is written \040)
                mounts.append((os.fsdecode(raw), tail.split(" ", 1)[0]))
    except (OSError, ValueError):
        mounts = []
    mounts.sort(key=lambda m: len(m[0]), reverse=True)
    _MOUNTS_CACHE.update({"ts": now, "mounts": mounts})
    return mounts


def _fs_type_of(path: str) -> str:
    """The file-system type of the mount that holds *path* ("" when unknown)."""
    mounts = _mount_table()
    if not mounts:
        return ""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return ""
    for mount_point, fs_type in mounts:
        if mount_point == "/" or real == mount_point or real.startswith(mount_point.rstrip("/") + "/"):
            return fs_type
    return ""


def _inotify_blind(path) -> bool:
    """True when *path* is on a mount that never reports file changes to inotify (_INOTIFY_BLIND_FSTYPES). Always False off Linux."""
    return _fs_type_of(str(path)) in _INOTIFY_BLIND_FSTYPES


class _PolledWatch:
    """One folder tree - or one folder that has yet to appear - looked at by _PollingFallback. Stands in for watchdog's ObservedWatch."""
    __slots__ = ("path", "recursive", "handler", "target", "snapshot", "dirs", "since", "due", "alive", "capped")

    def __init__(self, path: str, recursive: bool, handler, target: Optional[str] = None):
        import time as _time
        self.path, self.recursive, self.handler, self.target = path, recursive, handler, target
        self.snapshot: Optional[dict] = None      # {file path: (mtime_ns, size)} as of the last sweep; None until the first
        self.dirs: set = set()
        self.since = _time.time()                 # when the watch was asked for: a file written since then is a change even in the first sweep
        self.due = 0.0
        self.alive = True
        self.capped = False


class _PollingFallback:
    """Looks at the watched trees by hand - listing them and comparing each file's modification time and size with the last time - for the
    mounts inotify is blind to. Hands the SAME handlers the same kind of event (created / modified, a directory created), flagged
    ``polled``: a change is noticed seconds after it happened, so the handler judges its time differently (see _SaveHandler.on_any_event).

    Cost is bounded because a stat on such a mount is slow (about 1 ms on WSL2's, some 200 times a local disk): names the handler would
    ignore are never stat'ed, a sweep covers at most MAX_ENTRIES (shallowest folders first), and the next sweep waits DUTY times as long as
    the last one took, so the polling never holds more than about a quarter of one thread."""
    MIN_INTERVAL_S = 3.0
    DUTY = 3.0
    MAX_ENTRIES = 20000

    def __init__(self):
        self._lock = threading.Lock()
        self._watches: list = []
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def schedule(self, handler, path: str, recursive: bool = True) -> "_PolledWatch":
        w = _PolledWatch(str(path), recursive, handler)
        self._add(w)
        return w

    def wait_for_folder(self, handler, target) -> "_PolledWatch":
        """A watch that fires ONE 'folder created' event when *target* exists (the polled counterpart of watching its nearest parent)."""
        w = _PolledWatch(str(target), False, handler, target=str(target))
        self._add(w)
        return w

    def _add(self, w: "_PolledWatch") -> None:
        with self._lock:
            self._watches.append(w)
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name="SaveSync-poll", daemon=True)
                self._thread.start()
        self._wake.set()

    def unschedule(self, w: "_PolledWatch") -> None:
        w.alive = False
        with self._lock:
            try:
                self._watches.remove(w)
            except ValueError:
                pass

    def count(self) -> int:
        with self._lock:
            return len(self._watches)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            for w in self._watches:
                w.alive = False
            self._watches.clear()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)

    def _run(self) -> None:
        import time as _time
        while not self._stop.is_set():
            now = _time.monotonic()
            with self._lock:
                todo = [w for w in self._watches if w.due <= now]
            for w in todo:
                if self._stop.is_set():
                    break
                started = _time.monotonic()
                try:
                    if w.target is not None:
                        self._check_folder(w)
                    else:
                        self._sweep(w)
                except Exception:
                    logger.debug("Polling %s failed", w.path, exc_info=True)
                took = _time.monotonic() - started
                w.due = _time.monotonic() + max(self.MIN_INTERVAL_S, self.DUTY * took)
            self._wake.wait(0.5)
            self._wake.clear()

    @staticmethod
    def _emit(w: "_PolledWatch", kind: str, path: str, is_directory: bool = False) -> None:
        from types import SimpleNamespace
        try:
            w.handler.dispatch(SimpleNamespace(event_type=kind, src_path=path, dest_path="", is_directory=is_directory, polled=True))
        except Exception:
            logger.debug("A polled event for %s was not handled", path, exc_info=True)

    def _check_folder(self, w: "_PolledWatch") -> None:
        if os.path.isdir(w.target):
            self.unschedule(w)
            self._emit(w, "created", w.target, is_directory=True)

    def _sweep(self, w: "_PolledWatch") -> None:
        import time as _time
        from collections import deque
        first = w.snapshot is None
        t0 = _time.monotonic()
        snap: dict = {}
        dirs: set = set()
        queue = deque([w.path])
        listed = 0
        while queue and w.alive and not self._stop.is_set():
            try:
                it = os.scandir(queue.popleft())
            except OSError:
                continue
            with it:
                for e in it:
                    listed += 1
                    if listed > self.MAX_ENTRIES:
                        if not w.capped:
                            w.capped = True
                            logger.info("Polling %s: more than %d entries - only the shallowest folders are looked at", w.path, self.MAX_ENTRIES)
                        queue.clear()
                        break
                    try:
                        if e.is_dir(follow_symlinks=False):
                            dirs.add(e.path)
                            if w.recursive:
                                queue.append(e.path)
                            continue
                        if _is_ignored_file(Path(e.name)):
                            continue                              # (the handler would drop it: not worth a slow stat)
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    snap[e.path] = (st.st_mtime_ns, st.st_size)
        if not w.alive or self._stop.is_set():
            return
        old, old_dirs, w.snapshot, w.dirs = (w.snapshot or {}), w.dirs, snap, dirs
        if first:
            logger.info("Polling %s: %d files looked at in %.1f s (every %.0f s or more)", w.path, len(snap), _time.monotonic() - t0, self.MIN_INTERVAL_S)
            floor_ns = int((w.since - _CORR_MTIME_TOLERANCE_S) * 1e9)
            changed = [(p, "modified") for p, sig in snap.items() if sig[0] >= floor_ns]       # (written since the watch was asked for)
        else:
            for d in sorted(dirs - old_dirs):
                self._emit(w, "created", d, is_directory=True)
            changed = [(p, "created" if p not in old else "modified") for p, sig in snap.items() if old.get(p) != sig]
        for p, kind in changed:
            if not w.alive:
                break
            self._emit(w, kind, p)


class SaveWatcher(QObject):
    save_changed     = Signal(str)   # game_id — save file modified
    folder_appeared  = Signal(str)   # game_id — watched folder now exists

    def __init__(self, parent=None):
        super().__init__(parent)
        self._observer: "Observer | None" = None
        self._handlers:  dict[str, _SaveHandler]         = {}  # game_id → handler
        self._root_ctx: dict[str, tuple] = {}          # game_id → (the common-root handler, identity words, growth handler)
        self._poller: Optional[_PollingFallback] = None  # for the mounts inotify is blind to (made when the first one is asked for)
        self._polled_roots_logged: set = set()
        self._watches:   dict[str, object]               = {}  # "game_id:path" → watch
        self._pending:   dict[str, dict[str, _PendingPathHandler]]  = {}  # game_id → {path: handler}
        self._pnd_watches: dict[str, dict[str, object]]             = {}  # game_id → {path: watch}
        self._available = WATCHDOG_AVAILABLE

    def start(self):
        if not self._available:
            logger.warning("SaveWatcher disabled (watchdog unavailable)")
            return
        self._observer = Observer()
        self._observer.start()
        logger.info("Filesystem watcher started")

    def _schedule(self, handler, path, recursive: bool):
        """The one place a watch is made: inotify, or - on a mount inotify never reports for - the polling fallback."""
        path = str(path)
        if _inotify_blind(path):
            if self._poller is None:
                self._poller = _PollingFallback()
            if path not in self._polled_roots_logged:
                self._polled_roots_logged.add(path)
                logger.info("Watching %s by polling: its mount (%s) never reports file changes, so changes show up a few seconds late",
                            path, _fs_type_of(path) or "?")
            return self._poller.schedule(handler, path, recursive)
        return self._observer.schedule(handler, path, recursive=recursive)

    def _unschedule(self, w) -> None:
        if isinstance(w, _PolledWatch):
            if self._poller is not None:
                self._poller.unschedule(w)
        elif self._observer is not None:
            self._observer.unschedule(w)

    def stop(self):
        if self._poller is not None:
            self._poller.stop()
            self._poller = None
            self._polled_roots_logged.clear()
        if self._observer:
            for h in list(self._handlers.values()):
                h.cancel()
            self._observer.stop()
            self._observer.join(timeout=3)
            if self._observer.is_alive():
                logger.warning("Filesystem observer did not stop within timeout, abandoning thread")
            self._observer = None
            self._handlers.clear()
            self._watches.clear()
            self._pending.clear()
            self._pnd_watches.clear()
        # Clear module-level caches to avoid stale state on restart
        with _CACHE_LOCK:
            _BACKED_UP_FILES.clear()
            _KNOWN_FILES.clear()
            _KNOWN_FILES_BY_DIR.clear()
            _PENDING_FILES.clear()
            _SEED_PATTERNS.clear()
            _DISCOVERED_SAVE_FILES.clear()
            _SAVE_LIKE_FILES.clear()
            _SAVE_PATTERNS.clear()
            _SaveHandler._hints_cache = None
            _SaveHandler._hints_initialized = False
        logger.info("Filesystem watcher stopped")

    def watch_game(self, game_id: str, save_paths: list[str], game_name: str = ""):
        if not self._available or not self._observer:
            return
        global _WATCH_ARMING
        # Claim "a watch is being set up" for the whole of this call. The
        # handler only lands in self._handlers further down, and the patterns
        # this game needs are learned before that — see _WATCH_ARMING.
        with _CACHE_LOCK:
            _WATCH_ARMING += 1
        try:
            self._watch_game_inner(game_id, save_paths, game_name)
        finally:
            with _CACHE_LOCK:
                _WATCH_ARMING -= 1

    def _watch_game_inner(self, game_id: str, save_paths: list[str],
                          game_name: str = ""):
        # Virtual registry entries can't be watched by watchdog — their
        # change detection runs in the live-tracking poll (last-write gate).
        from core.registry_saves import is_registry_path
        save_paths = [p for p in save_paths if not is_registry_path(p)]
        self.unwatch_game(game_id)

        # Learn patterns from existing files before starting to watch
        _learn_save_patterns(game_id, save_paths)

        handler = _SaveHandler(game_id, self._on_save_changed)
        self._handlers[game_id] = handler
        watched_any = False

        for path_str in save_paths:
            path = Path(path_str)
            if path.exists():
                try:
                    # File entries (e.g. Save1.rxdata beside the exe): watch
                    # the parent directory non-recursively — watchdog needs
                    # a directory, and recursing an install root would sweep
                    # the whole installation into event handling.
                    if path.is_file():
                        w = self._schedule(handler, path.parent, False)
                    else:
                        w = self._schedule(handler, path, True)
                    self._watches[f"{game_id}:{path_str}"] = w
                    watched_any = True
                    logger.debug(f"Watching: {path}")
                    self._initialize_backed_up_files(path)
                except Exception as e:
                    _log_watch_schedule_failure(path, e, kind="save-path")
            else:
                # Path doesn't exist yet — watch nearest existing parent
                self._watch_pending(game_id, path)
                watched_any = True  # pending counts as "being watched"

        # Broad discovery covers two blind spots that a single early hit must
        # not silence: (1) real save data can show up somewhere unrelated
        # entirely (AppData/Roaming, Documents, …) that a per-path watch
        # above never touches, and (2) a per-path watch on a FILE (like a
        # log sitting in the install root) only watches its parent
        # directory non-recursively — deliberately, so recursing an entire
        # install tree isn't the default — which means a save folder that
        # later appears a level or two below it (e.g. "<install>/game/
        # save/") is invisible to that watch. This used to run only when
        # save_paths was completely empty, so the very first hit (even a
        # single stray log file) permanently turned broad discovery off —
        # this is why detection looked inconsistent ("works sometimes, not
        # others"): it depended on which path happened to be found first,
        # not on anything time-related.
        #
        # Broad discovery now runs for the whole tracked session regardless
        # of confirmation state — confirming some paths doesn't mean every
        # other save location for this game has necessarily been found
        # yet, and live tracking should keep surfacing new candidates for
        # the user to review. What DOES change once the user has confirmed
        # at least one path is what happens with newly-discovered ones:
        # they're still reported (via save_changed → _pending_auto_scans),
        # but they no longer get auto-backed-up as "provisional" the way
        # they do before any confirmation — see _ingame_backup_tick.
        _install_dir: Optional[Path] = None
        try:
            from core.library import get_library
            _entry = get_library().get_by_id(game_id)
            if _entry is not None and _entry.exe_path:
                _p = Path(_entry.exe_path).parent
                if _p.exists():
                    _install_dir = _p
        except Exception:
            pass   # not in the library yet (mid add-game flow)

        if game_name:
            # OS-wide common roots (AppData/Roaming, Documents, …) — these are
            # shared by every other application too, so name-filtered. The
            # install-folder name and exe stem are passed as extra identity
            # terms so a roaming engine folder named after the install (e.g.
            # Ren'Py's save_directory) is not filtered out when its name
            # diverges from the library display name.
            _identity_extra: list[str] = []
            if _install_dir is not None:
                _identity_extra.append(strip_version_tokens(_install_dir.name))
            if _entry is not None and getattr(_entry, "exe_path", ""):
                _identity_extra.append(strip_version_tokens(Path(_entry.exe_path).stem))
            _appid = getattr(_entry, "appid", "") if _entry is not None else ""
            _pid = 0
            try:
                from core.monitor import get_monitor
                _pid = int(get_monitor().tracked_pid_for(game_id) or 0)
            except Exception:
                pass
            common_roots = _get_common_save_roots(
                _appid or "", pid=_pid, exe_path=(getattr(_entry, "exe_path", "") if _entry is not None else ""))
            root_handler = _CommonRootSaveHandler(
                game_id, game_name, self._on_save_changed, extra_terms=_identity_extra,
                roots=common_roots)
            identity_parts = list(root_handler._game_name_parts)
            growth = _XdgRootGrowthHandler(
                identity_parts,
                lambda p, gid=game_id, h=root_handler: (
                    self._schedule_common_root_target(
                        gid, p, h, recursive=True,
                    )
                ),
            )
            self._root_ctx[game_id] = (root_handler, identity_parts, growth)        # (for refresh_game_prefix)
            for root in common_roots:
                for target, recursive in _linux_scoped_common_watch_specs(
                    root, identity_parts,
                ):
                    handler_for_target = (
                        root_handler if recursive else growth
                    )
                    if self._schedule_common_root_target(
                        game_id, target, handler_for_target,
                        recursive=recursive,
                    ):
                        watched_any = True
                        logger.debug(
                            "Common-root watching %s for %r (recursive=%s)",
                            target, game_name, recursive,
                        )

            # The game's OWN install tree — recursive, no name-filter needed
            # (everything under it is already scoped to this one game).
            # Skipped if a confirmed save_path already covers it (exactly,
            # as an ancestor, OR as a descendant — a confirmed path nested
            # inside the install dir, e.g. <install>/game/saves, is the
            # common case, and without this direction the per-path watch
            # on it and this recursive install-tree watch both cover the
            # same subtree independently: every change inside fires twice).
            if _install_dir is not None:
                _install_str = str(_install_dir)
                already_covered = any(
                    _install_str == ps or _install_str.startswith(ps + os.sep)
                    or ps.startswith(_install_str + os.sep)
                    for ps in save_paths
                )
                key = f"{game_id}:__install__:{_install_str}"
                if key not in self._watches and not already_covered:
                    try:
                        w = self._schedule(handler, _install_str, True)
                        self._watches[key] = w
                        watched_any = True
                        logger.debug(f"Install-root watching {_install_dir} for {game_name!r}")
                    except Exception as e:
                        _log_watch_schedule_failure(
                            _install_dir, e, kind="install-root",
                        )

        if not watched_any:
            logger.debug(f"No existing save paths for {game_id}; watching for folder creation")

    def _initialize_backed_up_files(self, path: Path):
        """Scan existing files and mark them as already known/backed-up.

        Populates both:
        - ``_KNOWN_FILES`` — so similarity checks work correctly.
        - ``_BACKED_UP_FILES`` — so the watcher does NOT emit save_changed for
          files that already existed before monitoring started (i.e. files that
          were backed up in a previous session or unchanged since last exit).

        This prevents a spurious backup+sync immediately after the app starts
        or a game is detected, when no saves have actually changed.
        """
        found_files: list[str] = []
        try:
            # File entries baseline just themselves; directories recurse.
            iter_files = [path] if path.is_file() else path.rglob("*")
            for file_path in iter_files:
                if file_path.is_file():
                    if not _is_ignored_file(file_path):
                        try:
                            file_size = file_path.stat().st_size
                            if file_size <= _MAX_SAVE_FILE_SIZE:
                                # Same canonical key the event handlers use, so
                                # a file that existed at startup is recognised
                                # as already-baselined however the watch that
                                # later sees it spells the path.
                                found_files.append(_norm_key(file_path))
                        except OSError:
                            pass
        except (OSError, PermissionError):
            logger.debug(f"Could not scan existing files in {path}")

        with _CACHE_LOCK:
            for fp in found_files:
                _KNOWN_FILES.add(fp)
                # Mark as already backed-up so the watcher treats these files
                # as baseline — only NEW modifications will trigger save_changed.
                _BACKED_UP_FILES.add(fp)
                parent_dir = _norm_key(Path(fp).parent)
                _KNOWN_FILES_BY_DIR.setdefault(parent_dir, set()).add(fp)
        logger.info(
            f"Initialized watcher baseline: {len(found_files)} files in {path} "
            f"(marked as already backed-up)"
        )

    def _watch_pending(self, game_id: str, target: Path):
        """Watch for target directory to be created."""
        if not self._observer:
            return
        # Find nearest existing ancestor
        parent = target
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        if not parent.exists():
            logger.warning(f"Could not find existing parent for {target}")
            return

        def _on_folder_created(path: Path, gid=game_id, tgt=target):
            # Marshal to Qt main thread
            from PySide6.QtCore import QMetaObject, Qt, Q_ARG
            QMetaObject.invokeMethod(
                self, "_emit_folder_appeared",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, gid),
            )
            # Re-watch game with actual path now that it exists
            QMetaObject.invokeMethod(
                self, "_rewatch_game",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, gid),
            )

        pnd_handler = _PendingPathHandler(target, _on_folder_created)
        if game_id not in self._pending:
            self._pending[game_id] = {}
        self._pending[game_id][str(target)] = pnd_handler
        try:
            if _inotify_blind(parent):
                # (no events to wait on: look for the folder itself - one stat - instead of listing its nearest parent, which may be a whole install)
                if self._poller is None:
                    self._poller = _PollingFallback()
                w = self._poller.wait_for_folder(pnd_handler, target)
            else:
                w = self._observer.schedule(pnd_handler, str(parent), recursive=True)
            if game_id not in self._pnd_watches:
                self._pnd_watches[game_id] = {}
            self._pnd_watches[game_id][str(target)] = w
            logger.debug(f"Pending watch on {parent} for {target}")
        except Exception as e:
            logger.warning(f"Pending watch error: {e}")

    @Slot(str)
    def _rewatch_game(self, game_id: str):
        from core.library import get_library
        entry = get_library().get_by_id(game_id)
        if entry and entry.save_paths:
            self.watch_game(game_id, entry.save_paths)

    def _cleanup_game_caches(self, save_paths: list[str]):
        """Remove files from global caches when game is unwatched."""
        # Phase 1: snapshot cache keys under lock
        with _CACHE_LOCK:
            backed_snapshot = set(_BACKED_UP_FILES)
            known_snapshot = set(_KNOWN_FILES)
            pending_snapshot = {gid: set(files) for gid, files in _PENDING_FILES.items()}
            discovered_snapshot = set(_DISCOVERED_SAVE_FILES)

        # Phase 2: resolve paths and determine removals without holding the lock
        remove_backed: set = set()
        remove_known: set = set()
        remove_pending: dict[str, list] = {}
        remove_seed_keys: list[str] = []
        remove_discovered: set = set()

        from core.registry_saves import is_registry_path
        for path_str in save_paths:
            # Registry entries never enter these file caches (watch_game
            # filters them before anything is seeded) — resolving them
            # would only produce a bogus CWD-relative key.
            if is_registry_path(path_str):
                continue
            path = Path(path_str)
            try:
                resolved_path = path.resolve()
            except OSError:
                continue

            remove_backed.update(fk for fk in backed_snapshot if _is_subpath(fk, resolved_path))
            remove_known.update(fk for fk in known_snapshot if _is_subpath(fk, resolved_path))

            for gid, files in pending_snapshot.items():
                for file_key in files:
                    try:
                        if _is_relative_to_compat(Path(file_key).resolve(), resolved_path):
                            remove_pending.setdefault(gid, []).append(file_key)
                    except (ValueError, OSError):
                        pass

            remove_seed_keys.append(_norm_key(resolved_path))
            remove_seed_keys.append(_norm_key(path))

            for file_key in discovered_snapshot:
                try:
                    if _is_subpath(file_key, resolved_path):
                        remove_discovered.add(file_key)
                except (ValueError, OSError):
                    pass

        # Phase 3: re-acquire lock and apply removals
        with _CACHE_LOCK:
            _BACKED_UP_FILES.difference_update(remove_backed)
            _KNOWN_FILES.difference_update(remove_known)
            # Keep per-directory index in sync
            for fp in remove_known:
                parent_dir = _norm_key(Path(fp).parent)
                dir_set = _KNOWN_FILES_BY_DIR.get(parent_dir)
                if dir_set is not None:
                    dir_set.discard(fp)
                    if not dir_set:
                        del _KNOWN_FILES_BY_DIR[parent_dir]

            for gid, keys in remove_pending.items():
                if gid in _PENDING_FILES:
                    for file_key in keys:
                        _PENDING_FILES[gid].discard(file_key)
                    if not _PENDING_FILES[gid]:
                        del _PENDING_FILES[gid]

            for key in remove_seed_keys:
                _SEED_PATTERNS.pop(key, None)

            _DISCOVERED_SAVE_FILES.difference_update(remove_discovered)

    def _schedule_common_root_target(
        self,
        game_id: str,
        target: Path,
        handler,
        *,
        recursive: bool = True,
    ) -> bool:
        """Schedule a common-root (or XDG probe) watch. Returns True if added."""
        if not self._observer:
            return False
        kind = "recursive" if recursive else "shallow"
        key = f"{game_id}:__root__:{kind}:{target}"
        if key in self._watches:
            return False
        try:
            w = self._schedule(handler, target, recursive)
            self._watches[key] = w
            return True
        except Exception as e:
            _log_watch_schedule_failure(
                target, e, kind=f"common-root/{kind}",
            )
            return False

    def refresh_game_prefix(self, game_id: str, pid: int) -> None:
        """Watch the Wine/Proton prefix a RUNNING game uses, read from its own process. The process may not have been known when the watch was
        set up (watch_game runs at launch), and a game that has no Steam appid names its prefix in no other way. Safe to call again and again:
        a root already watched is not watched twice."""
        ctx = self._root_ctx.get(game_id)
        if ctx is None or not pid or not self._observer:
            return
        root_handler, identity_parts, growth = ctx
        try:
            from core.save_detector import game_prefix_dirs
            for root in game_prefix_dirs(pid=pid):
                root_handler.add_root(root)
                for target, recursive in _linux_scoped_common_watch_specs(root, identity_parts):
                    if self._schedule_common_root_target(game_id, target, root_handler if recursive else growth, recursive=recursive):
                        logger.info("Watching %s: the Wine/Proton prefix of %s, read from the running game", target, game_id)
        except Exception:
            logger.debug("could not watch the game's Wine/Proton prefix", exc_info=True)

    def unwatch_game(self, game_id: str):
        if not self._observer:
            return
        self._root_ctx.pop(game_id, None)
        h = self._handlers.pop(game_id, None)
        if h:
            h.cancel()
        for k in [k for k in self._watches if k.startswith(f"{game_id}:")]:
            try:
                self._unschedule(self._watches.pop(k))
            except Exception:
                pass
        self._pending.pop(game_id, {})
        pnd_w_dict = self._pnd_watches.pop(game_id, {})
        for pnd_w in pnd_w_dict.values():
            try:
                self._unschedule(pnd_w)
            except Exception:
                pass
        
        # Clean up global caches for this game's paths
        from core.library import get_library
        entry = get_library().get_by_id(game_id)
        if entry and entry.save_paths:
            self._cleanup_game_caches(entry.save_paths)
        
        # Clean up learned patterns
        with _CACHE_LOCK:
            _SAVE_PATTERNS.pop(game_id, None)
        logger.debug(f"Cleaned up patterns for game {game_id}")

    def update_game_paths(self, game_id: str, save_paths: list[str]):
        # A game is watched while it runs: watch_game at launch, unwatch_game at
        # exit. This is called on every library edit of the game's paths - and
        # the edit that confirms them is made in the panel that opens AFTER the
        # game closed, so it re-armed every common-root watch for a game no
        # longer running, until its next exit. Live tracking then proposed what
        # the rest of the machine wrote, for hours. Not running: nothing to watch.
        try:
            from core.monitor import get_monitor
            playing = get_monitor().is_playing(game_id)
        except Exception:
            playing = game_id in self._handlers
        if not playing:
            if game_id in self._handlers:
                self.unwatch_game(game_id)
            return
        # Preserve game_name so Linux XDG scoping / name filters stay active
        # when the library updates paths mid-session.
        name = ""
        try:
            from core.library import get_library
            entry = get_library().get_by_id(game_id)
            if entry is not None:
                name = entry.name or ""
        except Exception:
            pass
        self.watch_game(game_id, save_paths, game_name=name)

    # ── Thread → GUI marshallers ──────────────────────────────────────────────

    def _on_save_changed(self, game_id: str):
        from PySide6.QtCore import QMetaObject, Qt, Q_ARG
        QMetaObject.invokeMethod(
            self, "_emit_save_changed",
            Qt.ConnectionType.QueuedConnection,
            Q_ARG(str, game_id),
        )

    @Slot(str)
    def _emit_save_changed(self, game_id: str):
        self.save_changed.emit(game_id)

    @Slot(str)
    def _emit_folder_appeared(self, game_id: str):
        self.folder_appeared.emit(game_id)

    @property
    def is_available(self) -> bool:
        return self._available


_watcher: SaveWatcher | None = None
_watcher_lock = threading.Lock()


def get_save_watcher() -> SaveWatcher:
    global _watcher
    if _watcher is None:
        with _watcher_lock:
            if _watcher is None:
                _watcher = SaveWatcher()
    return _watcher


def mark_game_files_backed_up(game_id: str) -> None:
    """Move a game's pending files to the backed-up set.

    Called by the UI layer after a backup has actually succeeded, so the
    watcher no longer re-queues these files on the next change event.
    """
    with _CACHE_LOCK:
        pending = _PENDING_FILES.pop(game_id, set())
        for fp in pending:
            # _PENDING_FILES holds real spellings; _BACKED_UP_FILES is keyed
            # by the case-folded form the change handler checks against.
            _BACKED_UP_FILES.add(_norm_key(fp))


def get_pending_save_paths(game_id: str, exe_dir: str = "") -> list[str]:
    """Live-tracking discoveries for *game_id*, as confirmation-panel paths.

    Every file the watchdog has classified as a save (i.e. one actually
    modified or created since the game launched) is reported as its
    CONTAINING FOLDER, so all sibling save slots come with it — this is how
    live tracking *surfaces* a save directory (e.g. a Ren'Py ``game/saves``)
    with nothing hardcoded. The exception: when that folder is itself a
    watched ROOT — the game's install dir, or an OS save root such as
    Documents / Saved Games / AppData — proposing the whole tree would be
    catastrophic, so it degrades to the individual file. Read-only: unlike
    mark_game_files_backed_up() it never pops the queue.
    """
    roots: set[str] = set()
    for r in _get_common_save_roots():
        roots.add(os.path.normcase(os.path.normpath(str(r))))
    if exe_dir:
        roots.add(os.path.normcase(os.path.normpath(exe_dir)))
    with _CACHE_LOCK:
        files = list(_PENDING_FILES.get(game_id, set()))
    out: list[str] = []
    seen: set[str] = set()
    save_like: set[str] = set()                  # the candidates that hold a file that looks like a save
    for fp in files:
        parent = os.path.dirname(fp)
        # Normal case → the containing save folder; folder is a watched root
        # → keep the individual file (never propose a whole root as a save dir).
        cand = parent if (parent and os.path.normcase(os.path.normpath(parent)) not in roots) else fp
        key = os.path.normcase(os.path.normpath(cand))
        if _norm_key(fp) in _SAVE_LIKE_FILES:
            save_like.add(key)
        if key not in seen:
            seen.add(key)
            out.append(cand)
            if cand is fp:
                # A single file, because its folder is a root: one slot of a numbered save set brings the
                # rest of the set along (Save06.rvdata2 written → Save01, Save02... too), as its folder would
                # have - see core.save_detector.save_set_siblings.
                try:
                    from core.save_detector import save_set_siblings
                    for sib in save_set_siblings(fp):
                        sib_key = os.path.normcase(os.path.normpath(sib))
                        if sib_key not in seen:
                            seen.add(sib_key)
                            out.append(sib)
                            if key in save_like:
                                save_like.add(sib_key)
                except Exception:
                    pass
    # PRIORITY: folders that hold something that looks like a save come first (the sort is stable: the rest keep the order they came in).
    out.sort(key=lambda p: os.path.normcase(os.path.normpath(p)) not in save_like)
    # Files queued before the user rejected their folder (it can happen
    # mid-session) are still in the pending set; they must not be proposed.
    try:
        from core.save_detector import is_rejected_save_path
        out = [p for p in out if not is_rejected_save_path(game_id, p)]
    except Exception:
        pass
    # ...nor a folder that is never a save location (see on_any_event), whenever it got in.
    try:
        from core.save_detector import is_never_save_location
        out = [p for p in out if not is_never_save_location(p)]
    except Exception:
        pass
    return out
