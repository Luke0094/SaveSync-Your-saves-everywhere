"""SaveSync — which engine a game was built with.

Only used to answer questions where the engine changes the right answer. The
first of those is ``.dat``: Unity games routinely save into one, while RPG
Maker ships its entire game database as ``.dat``/``.rvdata`` files that are
engine data and never a save. Excluding the extension outright is right for
one and wrong for the other, so the engine has to be known first.

Detection reads the INSTALL folder, never the save folder: an engine leaves
its fingerprints next to its executable, and a save folder in AppData looks
much the same whoever wrote it.
"""
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# How far up from the executable to look. Many games ship the exe in a
# subfolder ("Game/Binaries/Win64/Game.exe"), so the markers can sit a level
# or two above it.
_MAX_UP = 3
# Directory entries are listed once per folder; a game folder with thousands
# of files should not turn a yes/no question into a directory walk. That cap
# is right for the ROUTINE callers (rendering a library full of cards, one
# lookup per game) but wrong for the one that only runs when a save is being
# opened: a rare, deliberate, single-folder action where a marker missed
# because it sat past entry 400 — in filesystem order, not alphabetical —
# means a real save comes back "unsupported" instead of just costing an
# extra moment. See detect_engine's thorough parameter.
_MAX_ENTRIES = 400
_MAX_ENTRIES_THOROUGH = 20_000

RPGMAKER = "rpgmaker"
UNITY = "unity"
UNREAL = "unreal"
RENPY = "renpy"
GODOT = "godot"
GAMEMAKER = "gamemaker"
TYRANO = "tyrano"
BAKIN = "bakin"
SRPGSTUDIO = "srpgstudio"
ALICESOFT = "alicesoft"
ARTEMIS = "artemis"
WOLFRPG = "wolfrpg"
TADS = "tads"
JAVA = "java"
WEBGL = "webgl"
AI5WIN = "ai5win"
FLYINGSHINE = "flyingshine"
# Not engines but packaging: a Chromium runtime with a game's HTML and
# JavaScript inside it. They are the answer only when nothing more particular
# is — see _engine_of_folder.
NWJS = "nwjs"
ELECTRON = "electron"
# Not engines at all — save SHAPES that show up across many different real
# engines (see core.save_editor.registry.ENGINE_PREFERENCES). detect_engine()
# never produces either: they exist only to be named directly from "Open
# as…" (ui/pages/cheats_page.py), for a file whose shape a person already
# recognises but nothing pointed at automatically.
PROTOBUF = "protobuf"
KNOWN_HEADER = "known_header"

# Extensions each engine genuinely WRITES SAVES into, and which therefore
# must not be excluded from detection for a game built with it. One table so
# the answer to "why is this file offered / not offered?" is a single line to
# read, and a single line to change.
#
# These are engine conventions, not something SaveSync measures: the entries
# say what an engine's own save API produces by default, and what its
# communities overwhelmingly ship. Add to a row when a real game proves it.
_ENGINE_SAVE_EXTENSIONS = {
    # BinaryFormatter / custom binary writers land in .dat or .bin; the same
    # engine's build artefacts live in <Game>_Data, not in a save folder.
    UNITY:     {".dat", ".bin"},
    # FileAccess.store_var writes an opaque binary blob, named .dat or .bin
    # by convention (Godot itself imposes no extension on user:// files).
    GODOT:     {".dat", ".bin"},
    # buffer_save / ds_map_secure_save default to .dat in the sandbox folder.
    GAMEMAKER: {".dat"},
    # Ren'Py writes .save, Unreal writes .sav — neither is on the skip list,
    # so neither needs an exception. Listed to say so out loud.
    RENPY:     set(),
    UNREAL:    set(),
    # The opposite case, and the reason this table exists: RPG Maker ships
    # its game DATABASE as .dat/.rvdata. Excluding it here is correct.
    RPGMAKER:  set(),
    # Artemis writes EVERY save as a .dat — the slots, the data kept across
    # playthroughs and the settings alike — so for this engine the extension
    # has to come off the skip list, or none of its saves is ever detected.
    # This is the same case as Unity's .dat above, and the reason the table
    # exists at all.
    ARTEMIS:    {".dat"},
    # Wolf RPG Editor writes SaveData*.sav under Save/ — .sav is not skipped,
    # so no exception is needed. Listed so the engine is present in the table.
    WOLFRPG:    set(),
    # Classic TADS 3 state files use .t3v; TADS 2 uses .sav. Neither extension
    # is on the skip list. JSON beside a TAD-kit install is also common.
    TADS:       {".t3v"},
    # Desktop Java titles often land progress in .dat / .bin under the user
    # profile; .json is already kept.
    JAVA:       {".dat", ".bin"},
    # Browser / NW-packaged WebGL games typically write .json (and sometimes
    # .dat via idbfs exports). Unity WebGL is the same family for detection.
    WEBGL:      {".dat", ".bin"},
    # The rest save into extensions nothing skips: TyranoScript, AliceSoft
    # and SRPG Studio write .sav, Bakin .sgs. Listed to say so, as Ren'Py and
    # Unreal are above.
    TYRANO:     set(),
    BAKIN:      set(),
    SRPGSTUDIO: set(),
    ALICESOFT:  set(),
    # AI5WIN names its saves FLAG00, FLAG10... with no extension at all, which nothing skips: what makes them
    # saves is their name (_ENGINE_SAVE_NAMES below), not an exception here.
    AI5WIN:     set(),
    # FlyingShine's engine (cc-eng.exe) keeps the game in .pd archives and writes everything of the player's beside
    # the program as .dat - the slots, the slots' screen, the text already read, the extras, the player's settings -
    # so for it .dat is a save, as for Artemis.
    FLYINGSHINE: {".dat"},
    # A wrapper says nothing about what the game inside it saves into, and
    # .dat next to a Chromium runtime is as often the runtime's own as it is
    # a save. Unknown is the conservative side and this is the same case.
    NWJS:       set(),
    ELECTRON:   set(),
}

# The folder an engine really saves into, when that folder's NAME is one the
# detector otherwise throws away. The companion to the table above: that one
# says which extensions are saves for an engine, this one says which folders
# are — same question, same shape, same reason for existing.
#
# "data" is skipped everywhere because for most engines it is the game's own
# content; for TyranoScript it IS the whole game. Bakin puts the player's
# saves in data/savedata, so no single rule can be right for both, and the
# engine is what tells them apart.
_ENGINE_SAVE_DIRS = {
    BAKIN: (("data", "savedata"),),
}

# Saves an engine writes beside its program under names of its own: no extension tells them from the files around
# them (an extensionless FLAG10, a .dat beside data archives), the whole name does - and only in a game of that
# engine, where nothing else is called that. The third table of the three, same question again: which files are
# this engine's saves.
_ENGINE_SAVE_NAMES = {
    AI5WIN: re.compile(r"flag\d\d", re.IGNORECASE),
    # (system.dat is the player's settings - text speed, volumes - written by the game like the rest)
    FLYINGSHINE: re.compile(r"(?:play3r\d{3}|sav3|globa[12]|omak[34]|system)\.dat", re.IGNORECASE),
}


_LABELS = {
    RPGMAKER: "RPG Maker",
    UNITY: "Unity",
    UNREAL: "Unreal Engine",
    RENPY: "Ren'Py",
    GODOT: "Godot",
    GAMEMAKER: "GameMaker",
    TYRANO: "TyranoScript",
    BAKIN: "RPG Developer Bakin",
    SRPGSTUDIO: "SRPG Studio",
    ALICESOFT: "AliceSoft System",  # i18n-ignore (engine / format name, an identifier)
    ARTEMIS: "Artemis",
    WOLFRPG: "Wolf RPG Editor",
    TADS: "TADS",
    JAVA: "Java",
    WEBGL: "WebGL",
    NWJS: "NW.js",
    ELECTRON: "Electron",
    PROTOBUF: "Protocol Buffers",
    KNOWN_HEADER: "Known save header",  # i18n-ignore (engine / format name, an identifier)
    AI5WIN: "AI5WIN",
    FLYINGSHINE: "FlyingShine",
}

_cache: dict = {}


def label(engine: str) -> str:
    return _LABELS.get(engine, "")


def _names(folder: Path, thorough: bool = False) -> tuple:
    """(lowercased names, lowercased suffixes) of one folder, bounded —
    generously so when *thorough* (see detect_engine)."""
    names, suffixes = set(), set()
    cap = _MAX_ENTRIES_THOROUGH if thorough else _MAX_ENTRIES
    try:
        for i, child in enumerate(folder.iterdir()):
            if i >= cap:
                break
            names.add(child.name.lower())
            if child.is_file():
                suffixes.add(child.suffix.lower())
    except OSError:
        pass
    return names, suffixes


# The engine core script RPG Maker ships in its js/ tree, whichever
# generation wrote it: rpg_core.js (MV), rmmz_core.js (MZ), and whatever the
# next one calls its own. See _engine_of_folder.
_RPGMAKER_CORE_JS = re.compile(r"(?:rpg|rm[a-z0-9]{0,4})_core\.js")


def _engine_of_folder(folder: Path, thorough: bool = False) -> str:
    names, suffixes = _names(folder, thorough=thorough)
    if not names:
        return ""

    # Ren'Py: its own runtime folder sits beside the exe.
    if "renpy" in names and ("lib" in names or "game" in names):
        return RENPY
    # RPG Maker MV/MZ ship a www/ (or js/) tree with the engine core in it.
    #
    # Matched by SHAPE rather than by a list of the two filenames that exist
    # today. Each generation renames this file — MV's "rpg_core.js" became
    # MZ's "rmmz_core.js" — so a fixed pair stops recognising RPG Maker the
    # day the next one ships, and the games that engine writes are among the
    # most common there are. The pattern stays tight enough that it cannot
    # claim an unrelated script: an "rm" or "rpg" prefix, a short generation
    # tag, and "_core.js".
    for js in (folder / "www" / "js", folder / "js"):
        try:
            if js.is_dir() and any(_RPGMAKER_CORE_JS.fullmatch(f.name.lower())
                                   for f in js.iterdir()):
                return RPGMAKER
        except OSError:
            pass
    # RPG Maker XP/VX/VX Ace: the RGSS runtime, and Data/*.rvdata*. A published game often has neither at the
    # top: its data packed into Game.rgss3a / .rgss2a / .rgssad, and the runtime in System/ (Game.ini:
    # "Library=System\RGSS301.dll") or in the RTP installed on the machine.
    if any(n.startswith("rgss") for n in names):
        return RPGMAKER
    if {".rgss3a", ".rgss2a", ".rgssad"} & suffixes:
        return RPGMAKER
    # RPG Maker MV/MZ packed into its executable (Enigma Virtual Box and the like): no www/js left on disk, only
    # the saves the game writes beside it - .rpgsave (MV) and .rmmzsave (MZ) are its own and nobody else's.
    if any(n.endswith(".exe") for n in names):
        for saves in (folder / "www" / "save", folder / "save"):
            try:
                if saves.is_dir() and any(f.suffix.lower() in (".rpgsave", ".rmmzsave") for f in saves.iterdir()):
                    return RPGMAKER
            except OSError:
                pass
    data = folder / "Data"
    try:
        if data.is_dir() and any(
                f.suffix.lower() in (".rvdata2", ".rvdata", ".rxdata")
                for f in data.iterdir()):
            return RPGMAKER
    except OSError:
        pass
    # Unity: the player library, or the <Game>_Data folder it always makes.
    if "unityplayer.dll" in names:
        return UNITY
    for n in names:
        if n.endswith("_data") and (folder / n / "globalgamemanagers").exists():
            return UNITY
    # GameMaker keeps its whole game in one file next to the exe.
    if "data.win" in names:
        return GAMEMAKER
    # Godot packs everything into a .pck beside the exe.
    if ".pck" in suffixes:
        return GODOT
    # Unreal: the engine tree, or the cooked content packs.
    if "engine" in names and (folder / "Engine" / "Binaries").is_dir():
        return UNREAL
    # TyranoScript keeps its runtime in a folder of its own. Where that folder
    # sits depends on how the game was exported — TyranoBuilder puts the game
    # under data/, a plain TyranoScript export puts the runtime at the top,
    # and an Electron build buries both under resources/app. So it is looked
    # for rather than listed, and it must be found BEFORE the wrappers below:
    # a Tyrano game is packaged with NW.js or Electron, and answering with the
    # wrapper would be answering with the box instead of what is in it.
    for probe in (folder / "data" / "tyrano", folder / "tyrano",
                  folder / "www" / "tyrano",
                  folder / "resources" / "app" / "data" / "tyrano",
                  folder / "resources" / "app" / "tyrano"):
        if probe.is_dir():
            return TYRANO
    # Bakin ships its runtime beside the game rather than as the game: the
    # executable at the top is the title's own, and bakinplayer is under data.
    if "bakinengine.dll" in names or "bakinplayer.exe" in names:
        return BAKIN
    if (folder / "data" / "bakinengine.dll").exists() \
            or (folder / "data" / "data.rbpack").exists():
        return BAKIN
    # AliceSoft: the archives its System 3/4 games are built out of, and the
    # ini its launcher reads.
    if "alicestart.ini" in names or ".ald" in suffixes or ".alk" in suffixes:
        return ALICESOFT
    if any(n.startswith("system4") and n.endswith(".ini") for n in names):
        return ALICESOFT
    # AI5WIN (elf): its program or its ini, beside the .ARC archives the game is packed into (MES.ARC, BG.ARC...).
    # The program alone is not enough - a renamed copy of it says nothing - nor are .arc files, which others use.
    if {"ai5win.exe", "ai5eng.exe", "ai5win.ini", "ai5eng.ini"} & names and ".arc" in suffixes:
        return AI5WIN
    # FlyingShine (cc-eng.exe): the game in .pd archives, its pictures, sound effects and music by these names. The
    # program's own name is left out: a translation renames it.
    if {"gx.pd", "se.pd", "bgm.pd"} <= names:
        return FLYINGSHINE
    # Artemis packs its content into .pfs archives, root.pfs first.
    #
    # Every marker in this function has been checked against a real
    # installation except one: the Electron branch at the end. It is written
    # narrowly for that reason — a marker that is too tight only fails to
    # recognise a game, which is where it already stood, while one that is too
    # loose claims somebody else's.
    if "root.pfs" in names or ".pfs" in suffixes:
        return ARTEMIS
    # Wolf RPG Editor: encrypted .wolfx assets, a packed Data.wolf, or the
    # classic unpacked layout (Game.ini + Data/BasicData or SystemFile)
    # next to Game.exe.
    if any(n.endswith(".wolfx") for n in names) or ".wolf" in suffixes:
        return WOLFRPG
    # (and the packed layout: Data/BasicData.wolf, Data/MapData.wolf … beside Game.exe)
    if "game.ini" in names and (folder / "Data" / "BasicData.wolf").is_file():
        return WOLFRPG
    if "game.ini" in names and (
            (folder / "Data" / "BasicData").is_dir()
            or (folder / "Data" / "SystemFile").is_dir()):
        return WOLFRPG
    # TADS: MJR TADS 2/3 image files (.gam / .t3), or the TAD-kit layout
    # (system/system.rec + pic/*.tad asset packs — the .tad files live in a
    # subfolder, so the top-level listing alone will not see them).
    if ".t3" in suffixes or ".gam" in suffixes:
        return TADS
    if any(n.startswith("htmltads") or n.startswith("t3run")
           or n in ("tads.exe", "frob.exe") for n in names):
        return TADS
    if (folder / "system" / "system.rec").is_file() or "system" in names:
        pic = folder / "pic"
        try:
            if pic.is_dir() and any(
                    c.suffix.lower() == ".tad" for c in pic.iterdir()):
                return TADS
        except OSError:
            pass
    if ".tad" in suffixes:
        return TADS
    # Desktop Java — three common layouts:
    #  1. jars beside a private JRE / java.exe
    #  2. bundled JVM in the exe folder (java.dll + jvm.dll / awt.dll) —
    #     jpackage and MSIX/Conveyor apps put the launcher here
    #  3. sibling app/*.jar next to bin/ (Compose Desktop / Conveyor)
    # HTML shells with jars inside node tooling are left alone.
    if "nw.dll" not in names and "node_modules" not in names:
        if "java.dll" in names and (
                "jvm.dll" in names or "awt.dll" in names):
            return JAVA
        jars = [n for n in names if n.endswith(".jar")]
        if jars and (
                "jre" in names or "jdk" in names or "java.exe" in names):
            return JAVA
        if jars and any(n.endswith(".exe") for n in names) and not (
                {"index.html", "index.htm"} & names):
            return JAVA
        app = folder / "app"
        try:
            if app.is_dir() and any(
                    c.suffix.lower() == ".jar" for c in app.iterdir()):
                # bin/java.dll one level down, or already standing in bin/
                if (folder / "bin" / "java.dll").is_file() \
                        or "java.dll" in names:
                    return JAVA
        except OSError:
            pass
    # WebGL / HTML5 shell — including Unity WebGL exports (Build/*.wasm) and
    # NW.js/Electron packages whose main is index.html. Must run BEFORE the
    # wrapper answers below, or the box is named instead of the contents.
    if _looks_like_webgl(folder, names, suffixes):
        return WEBGL
    # SRPG Studio: its packed data, and only alongside the folders a published
    # game carries — .dts on its own is too plain a name to claim a game with.
    if ".dts" in suffixes and ("material" in names or "resource" in names
                              or "save" in names):
        return SRPGSTUDIO
    # The wrappers, last of all. NW.js and Electron are a Chromium runtime
    # with somebody's game inside, and every engine above that ships as one —
    # RPG Maker MV on NW.js, TyranoScript on either — would be answered with
    # the wrapper instead of with itself if this ran any earlier.
    if "nw.dll" in names or "package.nw" in names:
        return NWJS
    if (folder / "resources" / "app.asar").exists() \
            or (folder / "resources" / "app").is_dir():
        return ELECTRON
    return ""


def _looks_like_webgl(folder: Path, names: set, suffixes: set) -> bool:
    """HTML5 / WebGL content, including Unity WebGL and packaged web shells.

    Unity *desktop* still answers UNITY via UnityPlayer.dll earlier. A Unity
    WebGL export has no player DLL — only the Build/ wasm payload — so it
    lands here. Plain HTML games and NW-packaged index.html shells do too,
    unless Tyrano already claimed the folder above.
    """
    build = folder / "Build"
    try:
        if build.is_dir():
            bnames = {c.name.lower() for c in build.iterdir()}
            if any(n.endswith(".wasm") for n in bnames) or any(
                    n.endswith(".framework.js") or "unityloader" in n
                    or n.endswith(".data") for n in bnames):
                return True
    except OSError:
        pass
    if ".wasm" in suffixes:
        return True
    if "index.html" in names or "index.htm" in names:
        # Packaged Chromium + index.html is a web game, not "NW.js" as the
        # engine answer — same rationale as Tyrano before the wrappers.
        if "nw.dll" in names or "package.nw" in names \
                or (folder / "resources" / "app.asar").exists() \
                or (folder / "resources" / "app").is_dir():
            return True
        # Unpackaged HTML5 folder: webgl/three/babylon hints in sibling JS,
        # or a Build-less Unity-style data file at the root.
        if any(n.endswith((".data", ".unityweb")) for n in names):
            return True
        for n in names:
            if n.endswith(".js") and any(
                    k in n for k in ("webgl", "three", "babylon", "unity")):
                return True
    return False


def detect_engine(exe_path: str = "", game_dir: str = "", thorough: bool = False) -> str:
    """The engine a game was built with, or "" when nothing says.

    Cheap, and POSITIVE answers are cached: what an executable was built
    with does not change while SaveSync runs, and this is asked once per
    detection run. An unknown answer is not cached — see below.

    *thorough* lifts the per-folder entry cap (_MAX_ENTRIES) that keeps the
    routine callers — a whole library's worth of cards, one lookup each —
    from turning into a directory walk. It costs nothing extra there since
    those folders are essentially always well under the ordinary cap; it
    matters for the rare, deliberate, single-folder case: opening a save
    whose engine needs recognising to even pick the right reader (see
    core/save_editor/save_editor.py's _candidates), where a marker that
    happened to sit past entry 400 — filesystem order, not alphabetical —
    would otherwise read as "unknown" and the save as "unsupported".
    """
    key = str(exe_path or game_dir or "")
    if not key:
        return ""
    if key in _cache:
        return _cache[key]

    start = Path(game_dir) if game_dir else Path(exe_path).parent
    engine = ""
    # A wrapper is the answer only when nothing more particular is, and that
    # has to hold across the WHOLE walk rather than within one folder: a game
    # whose executable sits in a subfolder keeps the Chromium runtime beside
    # it and its own engine a level up, so stopping at the first answer would
    # stop on the wrapper and never reach the engine. Remember it and keep
    # walking; it is returned only if the levels above have nothing to say.
    wrapper = ""
    folder = start
    for _ in range(_MAX_UP):
        try:
            if folder.is_dir():
                engine = _engine_of_folder(folder, thorough=thorough)
                if engine and engine not in (NWJS, ELECTRON):
                    break
                if engine:
                    wrapper, engine = wrapper or engine, ""
        except OSError:
            break
        if folder.parent == folder:
            break
        folder = folder.parent
    engine = engine or wrapper

    # Only a POSITIVE answer is remembered. "Unknown" is often just "not
    # reachable yet" — an unplugged drive, a game added before it was
    # installed — and caching that would keep the game unknown for the rest
    # of the session with no way to retry. Re-asking costs a bounded listing
    # of at most three folders.
    if engine:
        _cache[key] = engine
        logger.debug(f"{Path(key).name}: looks like {label(engine)}")
    return engine


def detection_skip_extensions(engine: str = "") -> set:
    """Extensions that must not DRIVE automatic save detection.

    The base set is deliberately broad because those extensions are engine
    noise far more often than they are saves. When the engine is known to
    save into one of them, it comes off the list for that game — which is
    the whole reason the engine is detected at all.
    """
    from core.constants import DETECTION_SKIP_EXTENSIONS

    return set(DETECTION_SKIP_EXTENSIONS) - _ENGINE_SAVE_EXTENSIONS.get(engine, set())


def engine_save_name(engine: str, name: str) -> bool:
    """Whether a file called *name* is one of *engine*'s saves by its name alone - see _ENGINE_SAVE_NAMES."""
    rx = _ENGINE_SAVE_NAMES.get(engine or "")
    return bool(rx and rx.fullmatch(name or ""))


def engine_save_extensions(engine: str = "") -> set:
    """The extensions this engine actually saves into — see the table."""
    return set(_ENGINE_SAVE_EXTENSIONS.get(engine, set()))


def saves_in_skipped_dir(engine: str, path) -> bool:
    """Whether *path* is a folder this engine genuinely saves into, even
    though its name is on the skip list — see _ENGINE_SAVE_DIRS."""
    from pathlib import Path as _Path

    tails = _ENGINE_SAVE_DIRS.get(engine)
    if not tails:
        return False
    parts = [p.lower() for p in _Path(str(path)).parts]
    return any(len(parts) >= len(tail) and parts[-len(tail):] == list(tail)
               for tail in tails)


def engine_for_game(entry) -> str:
    """The engine of a library entry, from whatever it can be read off.

    What the entry already records wins over reading the disk again: it may
    have been corrected by hand, and the install folder detection needs is
    gone once the game is uninstalled.
    """
    if entry is None:
        return ""
    stored = (getattr(entry, "engine", "") or "").strip()
    if stored:
        return stored
    exe = getattr(entry, "exe_path", "") or ""
    return detect_engine(exe_path=exe) if exe else ""


def known_engines() -> list:
    """Every engine that can be named, ordered by label — for pickers."""
    return sorted(_LABELS, key=lambda e: _LABELS[e].casefold())


def engine_display(engine: str) -> str:
    """A label for *engine*, falling back to the raw value.

    A hand-typed engine SaveSync does not know about is still the user's
    answer, so it is shown as given rather than reduced to "unknown".
    """
    engine = (engine or "").strip()
    if not engine:
        return ""
    return _LABELS.get(engine) or engine
