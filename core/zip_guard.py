"""
SaveSync - Reading a backup archive without letting it unpack without bound,
or write what no save is.

A backup is not necessarily one this machine made: it can come down from the
cloud, arrive from a friend, or be an archive added by hand. A ZIP declares how
big each member unpacks to, and a crafted one - a "zip bomb" - packs gigabytes,
or petabytes, into a few kilobytes. Read whole into memory, the way a restore
read every member, it takes the program down, and the machine with it.

What SaveSync itself writes is bounded: create_backup refuses a backup over
``max_backup_size_mb``, and Settings caps that at 4096 MB. An archive that
unpacks to more is not a backup this program made, whatever the setting is
today - and the limit does not move with it, so lowering the setting never
locks out a backup made before.

check_archive() is asked before anything is unpacked; read_member() and
hash_member() then read in pieces and stop at what the member declared (the
zipfile module already does, failing the CRC after; this does not rely on it).

What is inside matters as much as how big it is: member_refusal() names the
members a restore must never write (see NEVER_RESTORED_EXTENSIONS).
"""
import hashlib
import os
import zipfile

# Files a restore never writes, whatever archive they come in, and a backup
# never takes: programs, and what Windows or a game engine runs as code. A save
# is data. One of these in a restore is how a crafted archive would run code of
# its own: a DLL the game loads from its own folder (winmm.dll, version.dll), a
# plugin RPG Maker runs (.js), a script Ren'Py compiles at launch (.rpy), a
# shortcut the player opens.
NEVER_RESTORED_EXTENSIONS = frozenset({
    # programs and libraries
    ".exe", ".dll", ".sys", ".drv", ".ocx", ".cpl", ".scr", ".com", ".pif",
    ".so", ".dylib", ".asi", ".xll", ".ax",
    # installers
    ".msi", ".msp", ".mst", ".appx", ".appxbundle", ".msix", ".msixbundle",
    ".appinstaller",
    # scripts
    ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js", ".jse",
    ".mjs", ".wsf", ".wsh", ".wsc", ".hta", ".sct", ".jar", ".class", ".sh",
    ".command", ".py", ".pyw", ".pyc", ".pyo", ".pyd",
    # engine code, and the archives that carry it
    ".rpy", ".rpyc", ".rpym", ".rpymc", ".rpyb", ".rpa", ".pck", ".pak",
    ".asar", ".love",
    # shortcuts and shell files that open something else
    ".lnk", ".url", ".website", ".scf", ".library-ms", ".searchconnector-ms",
    ".search-ms", ".settingcontent-ms", ".appref-ms", ".application",
    ".desktop", ".reg", ".inf", ".chm", ".msc",
    # documents that carry macros - the older formats too (macros live in .xls / .doc as much as in .xlsm, and a
    # .xlsb dropped in Excel's startup folder opens with every Excel)
    ".docm", ".dotm", ".xlsm", ".xltm", ".xlam", ".pptm", ".potm", ".ppam",
    ".xls", ".xlsb", ".xla", ".xlt", ".doc", ".dot", ".ppt", ".pot", ".pps", ".wll",
    # Kirikiri's scripts (TJS) and scenarios (KAG, which can run TJS): its saves are .ksd / .kdt
    ".tjs", ".ks",
})

# Engine files that are code under a data-looking name - refused by NAME, because their extension is also a save's
# (RPG Maker XP/VX/VX Ace keep their saves as SaveNN.rxdata / .rvdata / .rvdata2 too). Never a save, and none is in
# any backup SaveSync makes (measured over a real archive: 827 backups, 7310 files, not one).
_ENGINE_CODE_NAMES = frozenset({
    "scripts.rxdata", "scripts.rvdata", "scripts.rvdata2",   # RPG Maker XP / VX / VX Ace: the game's Ruby code
    "game.ini",                                              # RPG Maker / WOLF: says which DLL the game loads
})
# RPG Maker MV / MZ's database: data/*.json files whose event commands run script code. A folder called "data" is
# not refused as such - a game may keep its saves under one ("…/data/www/save/file1.rpgsave") - only these names in it.
_RPGMAKER_DATABASE_RE = None


def _is_rpgmaker_database(parts: list) -> bool:
    global _RPGMAKER_DATABASE_RE
    if len(parts) < 2 or parts[-2].lower() != "data":
        return False
    if _RPGMAKER_DATABASE_RE is None:
        import re as _re
        _RPGMAKER_DATABASE_RE = _re.compile(
            r"^(actors|animations|armors|classes|commonevents|enemies|items|mapinfos|map\d{3}|skills|states"
            r"|system|tilesets|troops|weapons)\.json$", _re.IGNORECASE)
    return bool(_RPGMAKER_DATABASE_RE.match(parts[-1]))

# Names Windows maps to devices, whatever extension follows ("nul.sav").
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", "conin$", "conout$"}
                          | {f"com{i}" for i in range(10)}
                          | {f"lpt{i}" for i in range(10)})


def suffix_of(name: str) -> str:
    """The extension Windows sees in *name*, lowercased. Windows drops trailing
    dots and spaces when it writes a name, so "winmm.dll." and "winmm.dll "
    are winmm.dll on disk - and a leading dot is an extension too (".lnk")."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1].rstrip(" .")
    return "." + base.rsplit(".", 1)[1].lower() if "." in base else ""


def is_never_restored(name: str) -> bool:
    """True for a file name of a type no backup takes and no restore writes."""
    return suffix_of(name) in NEVER_RESTORED_EXTENSIONS


def member_refusal(arc_name: str) -> str:
    """Why a restore must not write the archive member *arc_name*; "" when it may.
    Said for the log. Where the member would land is the caller's to check."""
    raw = (arc_name or "").replace("\\", "/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        return "no name"  # i18n-ignore (log text)
    if raw.startswith("/") or ".." in parts:
        return "a path out of the folder"  # i18n-ignore (log text)
    for p in parts:
        if ":" in p:
            # A drive ("C:") or an NTFS stream ("save.sav:evil.exe" - the
            # stream, or with "::$DATA" the file itself, written under a name
            # that hides it).
            return "a drive or a hidden stream in its name"  # i18n-ignore (log text)
        if any(ord(c) < 32 for c in p):
            return "control characters in its name"  # i18n-ignore (log text)
        base = p.rstrip(" .")
        if not base:
            return "a name Windows cannot keep"  # i18n-ignore (log text)
        if base.split(".", 1)[0].strip().lower() in _DEVICE_NAMES:
            return "a device name"  # i18n-ignore (log text)
    suffix = suffix_of(parts[-1])
    if suffix in NEVER_RESTORED_EXTENSIONS:
        return f"a program file ({suffix}), not a save"  # i18n-ignore (log text)
    if parts[-1].rstrip(" .").lower() in _ENGINE_CODE_NAMES or _is_rpgmaker_database(parts):
        return "the game engine's own code or configuration, not a save"  # i18n-ignore (log text)
    if [p.lower() for p in parts[-2:]] == ["tokens", "security_keys.txt"]:
        # Ren'Py's list of the save signers it trusts: a key added there makes
        # a save made by anyone load without Ren'Py's own warning about it.
        return "Ren'Py's list of trusted save signers"  # i18n-ignore (log text)
    return ""


def chain_refusal(chain: str) -> str:
    """Why *chain* - where a save folder sits relative to its game or to the user's folder ("www/save",
    "AppData/Roaming/Studio/Game") - must not be followed; "" when it may. A chain comes with backups from other
    PCs, a friend or an archive added by hand, and turns into a place files are written: one that climbs out
    ("../../"), names a drive ("C:"), a network share ("//server") or a hidden stream would send a restore's files
    anywhere. A chain only ever goes down, by plain folder names."""
    raw = (chain or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if raw.startswith("/") or raw.startswith("~"):
        return "an absolute path, not a chain"  # i18n-ignore (log text)
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part.strip() in ("..", "...") or part.rstrip(" .") == "":
            return "a way up out of the folder"  # i18n-ignore (log text)
        if ":" in part:
            return "a drive or a hidden stream"  # i18n-ignore (log text)
        if any(ord(c) < 32 for c in part):
            return "control characters"  # i18n-ignore (log text)
        if part.rstrip(" .").split(".", 1)[0].strip().lower() in _DEVICE_NAMES:
            return "a device name"  # i18n-ignore (log text)
    return ""


def inside(path, root) -> bool:
    """*path* is *root* or below it, by the names alone ("." and ".." worked out, links NOT followed): a Documents
    or Saved Games folder moved to another drive by a junction is still below the user's folder. Where a file is
    really written, the restore checks again with links followed."""
    try:
        p = os.path.normcase(os.path.abspath(str(path)))
        r = os.path.normcase(os.path.abspath(str(root))).rstrip("\\/")
    except (OSError, ValueError, TypeError):
        return False
    return p == r or p.startswith(r + os.sep)


def forbidden_destination(dest) -> bool:
    """True when *dest* is somewhere no save belongs and a written file does
    something on its own: Windows' folder, and the Start Menu (its Startup
    folder opens whatever is in it at every sign-in). Archives can say where
    their files go (a folder handed over by hand carries its chain), so this is
    asked of the place itself, after it is worked out."""
    roots = []
    for var in ("SystemRoot", "WINDIR"):
        if os.environ.get(var):
            roots.append(os.environ[var])
    for var in ("APPDATA", "PROGRAMDATA"):
        if os.environ.get(var):
            roots.append(os.path.join(os.environ[var], "Microsoft", "Windows", "Start Menu"))
    try:
        d = os.path.normcase(os.path.abspath(str(dest)))
    except (OSError, ValueError, TypeError):
        return True
    for r in roots:
        r = os.path.normcase(os.path.abspath(r))
        if d == r or d.startswith(r.rstrip("\\/") + os.sep):
            return True
    return _sensitive_in_profile(dest)


# Places in a user's own folder where a written file does something on its own - runs at sign-in, is loaded as
# configuration a program executes, or holds keys - and where no game keeps its saves. Matched as a run of folder
# names anywhere below the user's folder (so a Documents moved into OneDrive is covered too), case-insensitively.
# Never a whole tree a game uses: ~/.config/<game>, ~/.local/share/<game>, ~/Library/Application Support,
# ~/Library/Preferences (Unity's PlayerPrefs on macOS) and AppData stay restorable.
_SENSITIVE_RUNS = (
    (".ssh",), (".gnupg",), (".aws",), (".azure",), (".kube",), (".docker",),
    (".config", "autostart"), (".config", "systemd"), (".config", "environment.d"), (".config", "git"),
    (".config", "fish"), (".local", "bin"), (".local", "share", "applications"),
    ("library", "launchagents"), ("library", "launchdaemons"),
    ("xlstart",), ("microsoft", "word", "startup"), ("microsoft", "templates"), ("microsoft", "addins"),
    ("microsoft", "windowsapps"), ("windowspowershell",), ("documents", "powershell"),
    # VS Code's settings and tasks, where it keeps them - not any folder pair called Code/User
    ("appdata", "roaming", "code", "user"), (".config", "code", "user"), ("library", "application support", "code", "user"),
)


def _home_dirs() -> list:
    out = []
    for v in (os.path.expanduser("~"), os.environ.get("USERPROFILE"), os.environ.get("HOME")):
        if v:
            h = os.path.normcase(os.path.abspath(v))
            if h not in out:
                out.append(h)
    return out


def _sensitive_in_profile(dest) -> bool:
    """*dest* (a file a restore would write) is directly in a user's own folder (".gitconfig", ".bashrc",
    ".profile": read and acted on by the shell and by other programs - no game keeps a save loose there), or
    inside one of the _SENSITIVE_RUNS below it."""
    try:
        d = os.path.normcase(os.path.abspath(str(dest)))
    except (OSError, ValueError, TypeError):
        return True
    for home in _home_dirs():
        prefix = home.rstrip("\\/") + os.sep
        if not d.startswith(prefix):
            continue
        rel = [p.lower() for p in d[len(prefix):].replace("\\", "/").split("/") if p]
        if len(rel) <= 1:
            return True                     # a file directly in the user's folder
        folders = rel[:-1]
        for run in _SENSITIVE_RUNS:
            n = len(run)
            if any(tuple(folders[i:i + n]) == run for i in range(len(folders) - n + 1)):
                return True
    return False


def save_root_refused(path) -> bool:
    """*path* can never be a folder a restore lands in, nor a save path kept for a game: a drive's root, a user's own
    folder itself (everything of theirs is below it) or the folder that holds the users, or a place
    forbidden_destination refuses. A backup made elsewhere says where its saves go, and one that said "C:\\" or
    "C:\\Users\\<you>" would have let its files go anywhere below."""
    try:
        p = os.path.normcase(os.path.abspath(str(path)))
    except (OSError, ValueError, TypeError):
        return True
    if os.path.dirname(p.rstrip("\\/")) in ("", p.rstrip("\\/")) or p.rstrip("\\/").endswith(":"):
        return True                         # a drive / filesystem root
    for home in _home_dirs():
        if p.rstrip("\\/") in (home.rstrip("\\/"), os.path.dirname(home.rstrip("\\/"))):
            return True                     # the user's folder itself, or Users / home
    return forbidden_destination(os.path.join(p, "_"))     # (as the folder a file would be written into)

# The largest backup Settings allows (4096 MB), with room for the registry
# exports a backup carries beside the files.
MAX_TOTAL_BYTES = (4096 + 64) * 1024 * 1024
# Save folders hold hundreds of files, rarely thousands. Millions of tiny
# members are a bomb of another kind: one file created on disk per entry.
MAX_MEMBERS = 100_000
# How much bigger than its packed size an archive may unpack. Deflate packs at
# most about 1032:1 and real saves a few times to a few dozen; past 64 MB, over
# 200 times the packed size is not saves (it is what a bomb under the size cap
# looks like). Small archives are exempt: a few zero-filled slots can do it.
RATIO_FLOOR_BYTES = 64 * 1024 * 1024
MAX_RATIO = 200

_CHUNK = 1024 * 1024


class UnsafeArchive(zipfile.BadZipFile):
    """An archive refused before anything was unpacked from it (see the module notes)."""


def check_archive(zf: zipfile.ZipFile) -> None:
    """Raise UnsafeArchive when *zf* would unpack to more than a backup can hold,
    has more entries than one could, or expands far past what saves compress to.
    Reads only the archive's directory - nothing is decompressed."""
    infos = zf.infolist()
    if len(infos) > MAX_MEMBERS:
        raise UnsafeArchive(f"{len(infos)} entries, more than any backup holds ({MAX_MEMBERS})")  # i18n-ignore (log text)
    total = 0
    packed = 0
    for info in infos:
        if info.is_dir():
            continue
        if info.file_size < 0 or info.compress_size < 0:
            raise UnsafeArchive(f"{info.filename}: impossible sizes")  # i18n-ignore (log text)
        total += info.file_size
        packed += info.compress_size
        if total > MAX_TOTAL_BYTES:
            raise UnsafeArchive(
                f"unpacks to more than {MAX_TOTAL_BYTES // (1024 * 1024)} MB, "  # i18n-ignore (log text)
                f"more than any backup holds")  # i18n-ignore (log text)
    if total > RATIO_FLOOR_BYTES and total > MAX_RATIO * max(packed, 1):
        raise UnsafeArchive(
            f"unpacks to {total // (1024 * 1024)} MB from {max(packed, 1) // 1024} KB packed, "  # i18n-ignore (log text)
            f"over {MAX_RATIO} times: not saves")  # i18n-ignore (log text)


def _bounded_chunks(zf: zipfile.ZipFile, name):
    info = name if isinstance(name, zipfile.ZipInfo) else zf.getinfo(name)
    limit = min(info.file_size, MAX_TOTAL_BYTES)
    got = 0
    with zf.open(info) as f:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                return
            got += len(chunk)
            if got > limit:
                raise UnsafeArchive(f"{info.filename}: unpacks past its declared size")  # i18n-ignore (log text)
            yield chunk


def read_member(zf: zipfile.ZipFile, name) -> bytes:
    """One member's bytes, read in pieces and refused past its declared size.
    Use after check_archive(), in place of ``zf.read(name)``."""
    out = bytearray()
    for chunk in _bounded_chunks(zf, name):
        out += chunk
    return bytes(out)


def write_member(zf: zipfile.ZipFile, name, dest) -> int:
    """Stream one member into the file *dest* (a path), in bounded pieces - for a
    caller that only writes it out. Returns the bytes written. A refused member
    leaves a partial file behind: write to a temporary name and move it after."""
    written = 0
    with open(dest, "wb") as out:
        for chunk in _bounded_chunks(zf, name):
            out.write(chunk)
            written += len(chunk)
    return written


# ── When a save was last written, kept through the archive ───────────────────
#
# A ZIP entry's own date is local time with no zone, to two seconds: a backup made on one PC and restored on another
# in another zone, or across a daylight-saving change, came back hours off - and a restore wrote every file "now",
# so a save looked made at the moment it was put back. The entry also carries the standard "UT" extra field (0x5455:
# the modification time, UTC, to the second - what Info-ZIP and 7-Zip read and write), and a restore puts that time
# back on the file it writes; an entry without one gives its local date.

_UT_ID = 0x5455


def ut_extra(mtime: float) -> bytes:
    """The "UT" extra field for an entry modified at *mtime* (a POSIX timestamp)."""
    import struct
    stamp = max(0, min(int(mtime), 0xFFFFFFFF))
    return struct.pack("<HHBI", _UT_ID, 5, 1, stamp)


def member_mtime(info: zipfile.ZipInfo):
    """When the file of the entry *info* was last modified (a POSIX timestamp), or None when the archive does not
    say: its "UT" field first, else its own local date (1980-01-01, the format's zero, saying nothing)."""
    import struct
    import time
    extra = info.extra or b""
    i = 0
    while i + 4 <= len(extra):
        hid, size = struct.unpack("<HH", extra[i:i + 4])
        data = extra[i + 4:i + 4 + size]
        if hid == _UT_ID and len(data) >= 5 and data[0] & 1:
            return float(struct.unpack("<I", data[1:5])[0])
        i += 4 + size
    try:
        if tuple(info.date_time[:3]) <= (1980, 1, 1):
            return None
        return time.mktime(tuple(info.date_time) + (0, 0, -1))
    except (OverflowError, ValueError, TypeError):
        return None


def keep_mtime(path, info: zipfile.ZipInfo) -> None:
    """Give the file at *path*, just written from the entry *info*, the time the entry says the save was made."""
    when = member_mtime(info)
    if when is None:
        return
    try:
        os.utime(path, (when, when))
    except (OSError, ValueError, OverflowError):
        pass


def write_file(zf: zipfile.ZipFile, src, arc_name: str) -> None:
    """``zf.write(src, arc_name)`` with the file's exact modification time kept (the "UT" field, see above)."""
    import shutil
    # (a file dated before 1980 - the format's own zero - gets 1980 as its zip date, and its real time in "UT")
    info = zipfile.ZipInfo.from_file(src, arc_name, strict_timestamps=False)
    info.compress_type = zf.compression
    st = os.stat(src)
    info.extra = (info.extra or b"") + ut_extra(st.st_mtime)
    with open(src, "rb") as fh, zf.open(info, "w", force_zip64=st.st_size >= 2 ** 31 - 1) as out:
        shutil.copyfileobj(fh, out, _CHUNK)


def hash_member(zf: zipfile.ZipFile, name) -> str:
    """SHA-256 of one member, streamed - never the whole member in memory."""
    h = hashlib.sha256()
    for chunk in _bounded_chunks(zf, name):
        h.update(chunk)
    return h.hexdigest()
