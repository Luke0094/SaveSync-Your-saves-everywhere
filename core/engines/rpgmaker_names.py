"""The names an RPG Maker game gives its switches and variables.

A save only stores their VALUES, by number: switch 12 is on, variable 34
holds 250. What the number stands for ("Gold found", "Met the witch") lives
in the game's own data, written by whoever made the game, and is what makes
a list of thousands of numbered rows readable at all. This reads it.

Where it is, by engine:

- MV: ``www/data/System.json``; MZ: ``data/System.json`` — plain JSON, keys
  ``"variables"`` and ``"switches"``: lists indexed by id, 0 unused.
- XP / VX / VX Ace: ``Data/System.rxdata`` / ``.rvdata`` / ``.rvdata2`` — a
  Ruby Marshal ``RPG::System`` whose ``@variables`` / ``@switches`` are the
  same lists — or, in a released game, that same file packed inside
  ``Game.rgssad`` / ``Game.rgss2a`` / ``Game.rgss3a`` (see
  core.save_editor.crypt.rgss_archive, which reads that one entry only).

Read-only, display-only and never fatal: anything that goes wrong gives no
names, and the editor shows numbers as it always did. Nothing here writes.
Headless — no Qt — so it can be tested on its own.
"""
import json
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

KIND_JSON = "json"
KIND_MARSHAL = "marshal"
KIND_RGSS = "rgss"
KIND_LCF = "lcf"            # RPG Maker 2000/2003: RPG_RT.ldb, the game's database

# Where each kind of source sits, relative to a folder being searched. Fixed
# paths only: a backup copy beside the real one ("data(Original)", "backup")
# must never be picked over the game's own data.
_JSON_PLACES = (("www", "data", "System.json"), ("data", "System.json"))
_MARSHAL_PLACES = (("Data", "System.rvdata2"), ("Data", "System.rvdata"),
                   ("Data", "System.rxdata"))
_RGSS_PLACES = (("Game.rgss3a",), ("Game.rgss2a",), ("Game.rgssad",))
_LCF_PLACES = (("RPG_RT.ldb",),)

# How far above the save's own folder to look. Saves sit in the game folder
# (XP/VX/Ace), in ``save/`` beside ``data/`` (MZ) or in ``www/save/`` beside
# ``www/data/`` (MV): two levels covers all of them.
_LEVELS_UP = 2

# A System file past this is not one; refuse rather than parse it.
_MAX_SOURCE = 64 * 1024 * 1024

_VAR_RE = re.compile(
    r"(?:^|\.)(?:Game_Variables|variables)\.(?:_data|data)(?:\.@a)?\.(\d+)$")
_SW_RE = re.compile(
    r"(?:^|\.)(?:Game_Switches|switches)\.(?:_data|data)(?:\.@a)?\.(\d+)$")
# The party's bag: how many of each item, weapon and armor it holds, by the thing's id (MV/MZ party._items.12,
# VX Ace party.items.12 - its save is one Hash of the game's objects -, XP/VX Game_Party.items.12, a stream each).
_BAG_RE = re.compile(r"(?:^|\.)(?:party|Game_Party)\._?(items|weapons|armors)\.(\d+)$")
# RPG Maker 2000/2003 (core.engines.lcf): the save's rows are "variable 12", "switch 3" and "items.31" - whole labels,
# no path before them. Only for that family: an "items.31" of any other save is not the database's item 31.
_LCF_RE = re.compile(r"^(?:(variable|switch) (\d+)|(items)\.(\d+))$")


def bag_tails(family: str, table: str) -> tuple:
    """Where a save of *family* ("json" / "marshal") keeps the party's *table* ("items", "weapons", "armors"),
    as the labels its table's path ends with - every layout of the family, most common first."""
    if family == KIND_JSON:
        return (("party", f"_{table}"),)
    if family == KIND_LCF:              # (2000/2003: weapons and armour are kinds of item, in the one table)
        return (("items",),) if table == "items" else ()
    return (("party", table), ("Game_Party", table))

def slot_tails(family: str, table: str) -> tuple:
    """Where a save of *family* keeps its *table* ("switches", "variables") as a list by id - a switch or variable
    never set has nothing there (null / nil) and so no row: MV/MZ ``switches._data`` (JsonEx keeps it under "@a"),
    XP/VX ``Game_Switches.data`` (a stream each), VX Ace ``switches.data`` (one Hash of the game's objects).
    None for 2000/2003: its save keeps them as one block of bytes / numbers, every one there already."""
    if family == KIND_LCF:
        return ()
    if family == KIND_JSON:
        return ((table, "_data", "@a"), (table, "_data"))
    return ((f"Game_{table.capitalize()}", "data"), (table, "data"))


# The game's database tables that name what the bag holds, beside its System file.
_BAG_TABLES = ("Items", "Weapons", "Armors")

_CACHE: dict = {}
_CACHE_KEEP = 8


def _child(folder: Path, name: str):
    """*folder*/*name*, found whatever case the file system gives it, or None.

    Windows already ignores case; elsewhere a game copied from Windows keeps
    whichever case its maker typed, so the folder is listed once and the
    name matched by hand. Cheap: the folders asked about are small.
    """
    exact = folder / name
    try:
        if exact.exists():
            return exact
        if os.name == "nt" or not folder.is_dir():
            return None
        low = name.lower()
        for entry in folder.iterdir():
            if entry.name.lower() == low:
                return entry
    except OSError:
        return None
    return None


def _at(base: Path, parts: tuple):
    here = base
    for part in parts:
        here = _child(here, part)
        if here is None:
            return None
    try:
        return here if here.is_file() else None
    except OSError:
        return None


def _bases(game_dir, save_path) -> list:
    """The folders worth looking in, nearest first, each once."""
    out = []

    def add(p):
        if p is None:
            return
        try:
            p = Path(p)
        except TypeError:
            return
        key = os.path.normcase(str(p))
        if key not in {os.path.normcase(str(o)) for o in out}:
            out.append(p)

    add(game_dir)
    if save_path:
        here = Path(save_path).parent
        for _ in range(_LEVELS_UP + 1):
            add(here)
            if here.parent == here:
                break
            here = here.parent
    return out


def find_names_source(game_dir, save_path, family: str = ""):
    """``(kind, path)`` of the file holding this game's switch and variable
    names, or None.

    *family* narrows it to what the save can use: ``"json"`` for MV/MZ,
    ``"marshal"`` for XP/VX/Ace (which also allows the packed archive),
    ``"lcf"`` for 2000/2003 (RPG_RT.ldb, its only source); empty allows any
    but the last. Loose files are preferred to an archive anywhere, since
    reading them needs no decoding.
    """
    kinds = []
    if family == KIND_LCF:
        kinds.append((KIND_LCF, _LCF_PLACES))
    if family in ("", KIND_JSON):
        kinds.append((KIND_JSON, _JSON_PLACES))
    if family in ("", KIND_MARSHAL, KIND_RGSS):
        kinds.append((KIND_MARSHAL, _MARSHAL_PLACES))
        kinds.append((KIND_RGSS, _RGSS_PLACES))
    bases = _bases(game_dir, save_path)
    for kind, places in kinds:
        for base in bases:
            for parts in places:
                hit = _at(base, parts)
                if hit is not None:
                    return kind, hit
    return None


def needs_decoding(source) -> bool:
    """Whether reading *source* means decoding a packed archive first."""
    return bool(source) and source[0] == KIND_RGSS


def game_root(source):
    """The game folder *source* belongs to — what an answer about it is
    remembered against, so the same game is asked once whichever save, or
    whichever way in (library or a loose file), led to it."""
    if not source:
        return None
    kind, path = source
    path = Path(path)
    if kind in (KIND_RGSS, KIND_LCF):
        return path.parent
    root = path.parent.parent            # <root>/data/System.* , <root>/Data/...
    if kind == KIND_JSON and root.name.lower() == "www":
        root = root.parent               # <root>/www/data/System.json
    return root


# Ruby's encoding names, as a String carries them (its :encoding ivar), to Python's codecs.
_RUBY_CODECS = {
    "utf-8": "utf-8", "shift_jis": "cp932", "windows-31j": "cp932", "cp932": "cp932", "sjis": "cp932",
    "euc-jp": "euc_jp", "windows-1252": "cp1252", "cp1252": "cp1252", "iso-8859-1": "latin-1",
    "us-ascii": "ascii", "gbk": "gbk", "cp936": "gbk", "big5": "big5", "euc-kr": "euc_kr", "cp949": "cp949",
}

# The Western punctuation that sits inside or right after a word ("Lily’s", "Rock–Paper").
_W_PUNCT = "’‘“”–—…"


def _declared_codec(value):
    """The codec a Ruby String says its bytes are in, or None when it says nothing.

    RGSS3 (VX Ace, Ruby 1.9) marks every string: :E true is UTF-8, :E false is US-ASCII, :encoding names any
    other. RGSS1/2 (XP, VX: Ruby 1.8) mark none - their editors write UTF-8 all the same."""
    for key, v in getattr(value, "ivars", None) or []:
        name = str(key).lstrip("@")
        if name == "E":
            return "utf-8" if v is True else "ascii"
        if name == "encoding":
            raw = getattr(v, "data", v)
            label = raw.decode("ascii", "replace") if isinstance(raw, bytes) else str(raw)
            return _RUBY_CODECS.get(label.strip().lower())
    return None


def _guess_codec(raw: bytes):
    """cp932 or cp1252 for one name that is neither UTF-8 nor says what it is, or None when the name alone
    cannot tell.

    Japanese (cp932) on evidence: bytes that Western text cannot have, or hiragana / katakana - which Western
    text read as cp932 next to never gives. Western (cp1252) on evidence: bytes cp932 cannot read, an accented
    letter or a typographic quote inside a Latin word ("Pièce", "Lily’s"), or what cp932 would make half-width
    katakana or private-area characters of (where Ä, Ö, Ü, ß, ñ... land). Kanji with none of that is left to
    the rest of the file (_legacy_codecs). Before, Japanese was simply tried first, so "Pièce" read as kanji."""
    try:
        jp = raw.decode("cp932")
    except UnicodeDecodeError:
        return "cp1252"
    try:
        we = raw.decode("cp1252")
    except UnicodeDecodeError:
        return "cp932"                         # (0x81, 0x8D, 0x8F, 0x90, 0x9D: not Western, common in Japanese)
    kana = odd = western = 0
    for ch in jp:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF:
            kana += 1
        elif 0xFF61 <= o <= 0xFF9F or 0xE000 <= o <= 0xF8FF:
            odd += 1
    for i, ch in enumerate(we):
        if i and ord(ch) >= 0x80:
            prev = we[i - 1]
            if prev.isascii() and prev.isalpha() and (ch.isalpha() or ch in _W_PUNCT):
                western += 1
    if kana and kana >= odd:
        return "cp932"
    if western or odd:
        return "cp1252"
    return None


def _reads_western(raw: bytes) -> bool:
    """Whether *raw* read as cp1252 looks like Western text: every accented letter or symbol next to plain
    text, as in "Café" or "’Tis". A Japanese name read so is runs of them ("‹à‰Ý" for 金貨)."""
    try:
        we = raw.decode("cp1252")
    except UnicodeDecodeError:
        return False
    for i, ch in enumerate(we):
        if ord(ch) < 0x80:
            continue
        near = we[i - 1:i] + we[i + 1:i + 2]
        if not any(ord(c) < 0x80 for c in near):
            return False
    return True


def _legacy_codecs(raws) -> dict:
    """{raw bytes: codec} for the names of a game's data that neither declare an encoding nor read as UTF-8.

    Every RPG Maker XP/VX/VX Ace game tried writes UTF-8 throughout: this is for the odd one edited with
    another tool. Each name goes by its own evidence (_guess_codec); one that has none - kanji only - takes
    what most of the file's other names turned out to be - Western only when it reads as Western text
    (_reads_western) - and Japanese when none of them tell either."""
    guessed = {r: _guess_codec(r) for r in raws if r}
    votes = [c for c in guessed.values() if c]
    prior = max(("cp932", "cp1252"), key=votes.count) if votes else "cp932"
    return {r: c or ("cp1252" if prior == "cp1252" and _reads_western(r) else "cp932")
            for r, c in guessed.items()}


def _text(value, legacy=None) -> str:
    """A name out of the game's data, as text: in the encoding the string declares, else UTF-8, else the one
    *legacy* ({raw bytes: codec}, see _legacy_codecs) worked out for it."""
    from core.engines.rubymarshal import RString
    if isinstance(value, str):
        return value
    if isinstance(value, RString):
        raw = value.data
        for enc in (_declared_codec(value), "utf-8"):
            if not enc:
                continue
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        codec = (legacy or {}).get(raw) or _guess_codec(raw) or "cp932"
        return raw.decode(codec, errors="replace")
    return ""


def _undecided(values) -> list:
    """The raw bytes of the names in *values* that neither declare their encoding nor read as UTF-8."""
    from core.engines.rubymarshal import RString
    out = []
    for v in values if isinstance(values, list) else []:
        if not isinstance(v, RString) or not v.data:
            continue
        enc = _declared_codec(v)
        try:
            v.data.decode(enc or "utf-8")
            continue
        except (UnicodeDecodeError, LookupError):
            out.append(v.data)
    return out


def _table(values, legacy=None) -> dict:
    """{id: name} from a list indexed by id, empty names left out."""
    out = {}
    if not isinstance(values, list):
        return out
    for i, v in enumerate(values):
        if i == 0:
            continue                     # id 0 is never used
        name = _text(v, legacy).strip()
        if name:
            out[i] = name
    return out


def _from_json(data: bytes) -> dict:
    doc = json.loads(data.decode("utf-8-sig"))
    if not isinstance(doc, dict):
        return {}
    return {"variables": _table(doc.get("variables")),
            "switches": _table(doc.get("switches"))}


def _from_marshal(data: bytes) -> dict:
    from core.engines.rubymarshal import RObject, loads
    obj = loads(data)
    if not isinstance(obj, RObject):
        return {}
    ivars = {str(k).lstrip("@"): v for k, v in obj.ivars}
    legacy = _legacy_codecs(_undecided(ivars.get("variables")) + _undecided(ivars.get("switches")))
    return {"variables": _table(ivars.get("variables"), legacy),
            "switches": _table(ivars.get("switches"), legacy)}


def _own_id(value, index: int) -> int:
    """The id a database entry gives itself (its "id" / @id), else its place in the table - they are the same in
    every database the editor wrote; the entry's own word is the one the save's bag is keyed by."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else index


def _objects_json(data: bytes) -> dict:
    """{id: name} of a MV/MZ database table (Items.json...): a list of ``{"id", "name"...}``, null first."""
    doc = json.loads(data.decode("utf-8-sig"))
    out = {}
    for i, v in enumerate(doc if isinstance(doc, list) else []):
        if i and isinstance(v, dict):
            name = str(v.get("name") or "").strip()
            if name:
                out[_own_id(v.get("id"), i)] = name
    return out


def _objects_marshal(data: bytes) -> dict:
    """{id: name} of a XP/VX/Ace database table (Items.rvdata2...): an array of RPG::Item... with @id and @name,
    nil first (id 0 is never used)."""
    from core.engines.rubymarshal import RObject, loads
    doc = loads(data)
    ids, names = [], []
    for i, v in enumerate(doc if isinstance(doc, list) else []):
        if i and isinstance(v, RObject):
            iv = {str(k).lstrip("@"): x for k, x in v.ivars}
            ids.append(_own_id(iv.get("id"), i))
            names.append(iv.get("name"))
    legacy = _legacy_codecs(_undecided(names))
    out = {}
    for ident, value in zip(ids, names):
        name = _text(value, legacy).strip()
        if name:
            out[ident] = name
    return out


# How the game ties its switches and variables to the things the party carries, read from its own data (MV/MZ):
#
#   - an event that gives or takes an item, a weapon or an armor inside a condition on a variable or a switch
#     ("if variable 79 >= 50: +1 armor 17") - the thing depends on that value;
#   - an item's, weapon's or armor's own text that prints a variable ("Number of exposures reaches 50  Current:
#     \\V[79] times" in armor 17's note) - the value is what that thing counts.
#
# Read off the event commands as text, not as JSON: a game of hundreds of MB of maps is gone through in a couple
# of seconds (each command is {"code", "indent", "parameters"}, in order; a branch is what follows its condition at
# a deeper indent, up to its "else" or its end).
_CMD_RE = re.compile(rb'\{\s*"code":\s*(\d+),\s*"indent":\s*(\d+),\s*"parameters":\s*(\[.*?\])\s*\}', re.DOTALL)
_COND_CODE_RE = re.compile(rb'"code":\s*111\b')
_BAG_CODE_RE = re.compile(rb'"code":\s*12[678]\b')
_SHOWN_RE = re.compile(r"\\[Vv]\[(\d+)\]")
_CODE_RE = re.compile(r"\\(?:[A-Za-z]{1,3}\[[^\]]*\]|[A-Za-z{}|.!<>^$])")
_MAX_EVENTS_FILE = 64 * 1024 * 1024
_MAX_EVENTS_TOTAL = 600 * 1024 * 1024
_LINKS_PER_THING = 8
_BAG_CODES = {126: "items", 127: "weapons", 128: "armors"}
_VAR_OPS = {0: "=", 1: "≥", 2: "≤", 3: ">", 4: "<", 5: "≠"}


def _clean_shown(line: str, var: int) -> str:
    """One line of game text, as a person would read it, the variable's own place a "#"."""
    text = _SHOWN_RE.sub(lambda m: "#" if int(m.group(1)) == var else "…", line)
    text = _CODE_RE.sub("", text)
    text = re.sub(r"^\s*<\w+:\s*", "", text)          # (a note tag around it: "<Hint:...>")
    text = re.sub(r">\s*$", "", text)
    text = re.sub(r"\s+", " ", text).strip(" :-")
    return text[:90] + ("…" if len(text) > 90 else "")


def _condition(params):
    """(("variables" | "switches", id), "≥ 50" | "ON" ...) of a conditional branch on a variable or a switch."""
    try:
        if params[0] == 1:
            value = f"V[{int(params[3])}]" if params[2] == 1 else str(params[3])
            return ("variables", int(params[1])), f"{_VAR_OPS.get(int(params[4]), '?')} {value}"
        if params[0] == 0:
            return ("switches", int(params[1])), "ON" if params[2] == 0 else "OFF"
    except (IndexError, TypeError, ValueError):
        pass
    return None


def _add_link(out: dict, a, b, rel: str, back: str, **extra) -> None:
    """*a* → *b* as *rel*, and *b* → *a* as *back*; the same tie once (its places joined)."""
    for src, dst, kind in ((a, b, rel), (b, a, back)):
        have = out.setdefault(src, [])
        for link in have:
            if link["to"] == dst and link["rel"] == kind and link.get("cond") == extra.get("cond"):
                where = extra.get("where")
                if where and where not in link["where"]:
                    link["where"].append(where)
                if extra.get("text") and not link.get("text"):
                    link["text"] = extra["text"]
                break
        else:
            if len(have) < _LINKS_PER_THING:
                link = {"to": dst, "rel": kind, "cond": extra.get("cond", ""), "text": extra.get("text", ""),
                        "where": [extra["where"]] if extra.get("where") else []}
                have.append(link)


def _event_links(data_dir: Path, out: dict) -> None:
    files = sorted(f for f in data_dir.glob("*.json")
                   if f.name.startswith("Map") or f.name in ("CommonEvents.json", "Troops.json"))
    total = 0
    for f in files:
        try:
            size = f.stat().st_size
            if size > _MAX_EVENTS_FILE or total + size > _MAX_EVENTS_TOTAL:
                continue
            raw = f.read_bytes()
        except OSError:
            continue
        total += size
        if not _COND_CODE_RE.search(raw) or not _BAG_CODE_RE.search(raw):
            continue
        where = f.stem
        branches = []          # [indent, (value, cond) | None, in its "else"]
        for m in _CMD_RE.finditer(raw):
            code, indent = int(m.group(1)), int(m.group(2))
            while branches and indent <= branches[-1][0]:
                if code == 411 and indent == branches[-1][0]:
                    branches[-1][2] = True              # (the "else": what follows is NOT under the condition)
                    break
                branches.pop()
            if code == 111:
                try:
                    cond = _condition(json.loads(m.group(3)))
                except ValueError:
                    cond = None
                branches.append([indent, cond, False])
            elif code in _BAG_CODES and branches:
                try:
                    params = json.loads(m.group(3))
                    thing = (_BAG_CODES[code], int(params[0]))
                    gives = int(params[1]) == 0
                except (ValueError, IndexError, TypeError):
                    continue
                for _ind, cond, in_else in branches:
                    if cond and not in_else:
                        value, test = cond
                        _add_link(out, value, thing, "gives" if gives else "takes",
                                  "given_by" if gives else "taken_by", cond=test, where=where)


def _text_links(data_dir: Path, out: dict) -> None:
    """The bag's things whose own text prints a variable."""
    for table in _BAG_TABLES:
        f = _child(data_dir, table + ".json")
        if f is None:
            continue
        try:
            if f.stat().st_size > _MAX_SOURCE:
                continue
            raw = f.read_bytes()
            if b"V[" not in raw and b"v[" not in raw:
                continue
            rows = json.loads(raw.decode("utf-8-sig", errors="replace"))
        except (OSError, ValueError):
            continue
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or not isinstance(row.get("id"), int):
                continue
            for key in ("description", "note", "name"):
                for line in str(row.get(key) or "").splitlines():
                    for vm in _SHOWN_RE.finditer(line):
                        var = int(vm.group(1))
                        said = _clean_shown(line, var)
                        if len(said) >= 3 and said != "#":
                            _add_link(out, ("variables", var), (table.lower(), row["id"]), "shown_in", "shows",
                                      text=said)


def _game_links(system_file) -> dict:
    """{("variables" | "switches" | "items" | "weapons" | "armors", id): [link]} for a MV/MZ game: see above. A
    link: {"to": (table, id), "rel": gives | takes | given_by | taken_by | shown_in | shows, "cond": "≥ 50",
    "text": the game's words, "where": [data files]}."""
    data_dir = Path(system_file).parent
    out: dict = {}
    _text_links(data_dir, out)
    _event_links(data_dir, out)
    return out


# The same ties for RPG Maker XP, VX and VX Ace. Their data is Ruby Marshal - Map001.rvdata2, CommonEvents,
# Troops, loose in Data or packed in Game.rgss3a / .rgss2a / .rgssad - and their event commands are the ones
# MV/MZ took over as they were: an RPG::EventCommand with @code, @indent and @parameters, 111 a conditional
# branch (on a switch: [0, id, 0 = ON]; on a variable: [1, id, constant or variable, value, comparison]), 411
# its "else", 126 / 127 / 128 change items / weapons / armors ([id, 0 = give]). The item texts print a variable
# the same way, \V[n].
_MARSHAL_EXTS = (".rvdata2", ".rvdata", ".rxdata")
_MAX_MAPS = 999


def _links_of_commands(commands, where: str, out: dict) -> None:
    """The ties in ONE list of event commands, [(code, indent, parameters)] in the list's own order: what is
    given or taken under a condition on a variable or a switch (a branch is what follows its condition at a
    deeper indent, up to its "else" or its end)."""
    branches = []          # [indent, (value, cond) | None, in its "else"]
    for code, indent, params in commands:
        while branches and indent <= branches[-1][0]:
            if code == 411 and indent == branches[-1][0]:
                branches[-1][2] = True              # (the "else": what follows is NOT under the condition)
                break
            branches.pop()
        if code == 111:
            branches.append([indent, _condition(params), False])
        elif code in _BAG_CODES and branches:
            try:
                thing = (_BAG_CODES[code], int(params[0]))
                gives = int(params[1]) == 0
            except (ValueError, IndexError, TypeError):
                continue
            for _ind, cond, in_else in branches:
                if cond and not in_else:
                    value, test = cond
                    _add_link(out, value, thing, "gives" if gives else "takes",
                              "given_by" if gives else "taken_by", cond=test, where=where)


def _marshal_command_lists(value, found: list) -> None:
    """Every list of RPG::EventCommand under *value* (an event page's, a common event's, a troop page's), each
    as [(code, indent, parameters)], appended to *found*."""
    from core.engines.rubymarshal import RHash, RObject
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, list):
            if v and isinstance(v[0], RObject) and v[0].cls.endswith("EventCommand"):
                commands = []
                for c in v:
                    if not isinstance(c, RObject):
                        continue
                    iv = {str(k).lstrip("@"): x for k, x in c.ivars}
                    code, indent, params = iv.get("code"), iv.get("indent"), iv.get("parameters")
                    if isinstance(code, int) and isinstance(indent, int):
                        commands.append((code, indent, params if isinstance(params, list) else []))
                found.append(commands)
            else:
                stack.extend(v)
        elif isinstance(v, RObject):
            stack.extend(x for _k, x in v.ivars)
        elif isinstance(v, RHash):
            stack.extend(x for _k, x in v.pairs)


def _marshal_data(source) -> dict:
    """{file stem, lower case: bytes} of a XP/VX/Ace game's maps, common events, troops and bag tables - from
    the files beside its System file, or out of its archive in one walk."""
    kind, path = source
    out = {}
    if kind == KIND_RGSS:
        from core.save_editor.crypt.rgss_archive import read_entries
        stems = ["commonevents", "troops"] + [t.lower() for t in _BAG_TABLES] \
            + [f"map{i:03d}" for i in range(1, _MAX_MAPS + 1)]
        wanted = [f"data\\{stem}{ext}" for stem in stems for ext in _MARSHAL_EXTS]
        for entry, data in read_entries(path, wanted).items():
            out[entry.rsplit("\\", 1)[-1].rsplit(".", 1)[0]] = data
        return out
    folder, ext = Path(path).parent, Path(path).suffix
    total = 0
    for f in sorted(folder.glob("*" + ext)):
        stem = f.stem.lower()
        is_map = stem.startswith("map") and stem[3:].isdigit()
        if not is_map and stem not in ("commonevents", "troops", "items", "weapons", "armors"):
            continue
        try:
            size = f.stat().st_size
            if size > _MAX_EVENTS_FILE or total + size > _MAX_EVENTS_TOTAL:
                continue
            out[stem] = f.read_bytes()
            total += size
        except OSError:
            continue
    return out


def _game_links_marshal(source) -> dict:
    """_game_links for a XP/VX/Ace game (see above): the same links, read from its Marshal data."""
    from core.engines.rubymarshal import RObject, loads
    files = _marshal_data(source)
    out: dict = {}
    # The bag's things whose own text prints a variable.
    for table in _BAG_TABLES:
        data = files.get(table.lower())
        if not data or (b"V[" not in data and b"v[" not in data):
            continue
        try:
            rows = loads(data)
        except Exception as e:
            logger.debug(f"Could not read {table}: {type(e).__name__}: {e}")
            continue
        for i, row in enumerate(rows if isinstance(rows, list) else ()):
            if not i or not isinstance(row, RObject):
                continue
            iv = {str(k).lstrip("@"): x for k, x in row.ivars}
            ident = _own_id(iv.get("id"), i)
            for key in ("description", "note", "name"):
                for line in _text(iv.get(key)).splitlines():
                    for vm in _SHOWN_RE.finditer(line):
                        var = int(vm.group(1))
                        said = _clean_shown(line, var)
                        if len(said) >= 3 and said != "#":
                            _add_link(out, ("variables", var), (table.lower(), ident), "shown_in", "shows",
                                      text=said)
    # What an event gives or takes under a condition. A file with no branch or no change of the bag in it is
    # not parsed at all.
    for stem in sorted(files):
        if stem in ("items", "weapons", "armors"):
            continue
        data = files[stem]
        # (Marshal's integers: 111 is "i" and 111 + 5; 126 to 128, past 122, are "i", 1 and the number itself)
        if b"i\x74" not in data or not any(b"i\x01" + bytes([code]) in data for code in _BAG_CODES):
            continue
        try:
            lists: list = []
            _marshal_command_lists(loads(data), lists)
        except Exception as e:
            logger.debug(f"Could not read {stem}: {type(e).__name__}: {e}")
            continue
        where = "CommonEvents" if stem == "commonevents" else stem.capitalize()
        for commands in lists:
            _links_of_commands(commands, where, out)
    return out


def _bag_files(source) -> dict:
    """{table: path} of the loose Items / Weapons / Armors files beside a loose System file."""
    kind, path = source
    if kind in (KIND_RGSS, KIND_LCF):
        return {}
    folder, ext = Path(path).parent, Path(path).suffix
    out = {}
    for table in _BAG_TABLES:
        hit = _child(folder, table + ext)
        if hit is not None:
            out[table.lower()] = hit
    return out


def _read_archive(path) -> dict:
    """Everything a packed game names - System and the bag's tables - out of ONE walk of the archive."""
    from core.save_editor.crypt.rgss_archive import SYSTEM_NAMES, read_entries
    tables = {f"data\\{t.lower()}{ext}": t.lower() for t in _BAG_TABLES
              for ext in (".rvdata2", ".rvdata", ".rxdata")}
    got = read_entries(path, list(SYSTEM_NAMES) + list(tables))
    names = {}
    system = next((got[n] for n in SYSTEM_NAMES if n in got), None)
    if system is not None:
        names = _from_marshal(system)
    for entry, data in got.items():
        table = tables.get(entry)
        if table and table not in names:
            try:
                names[table] = _objects_marshal(data)
            except Exception as e:
                logger.debug(f"Could not read {entry}: {type(e).__name__}: {e}")
    return names


def _read_bag(source) -> dict:
    """{"items": {id: name}, "weapons": ..., "armors": ...} beside a LOOSE System file - what the game calls
    the things its party carries. Each table on its own: one that cannot be read leaves the others."""
    kind, path = source
    out = {}
    for table, file in _bag_files(source).items():
        try:
            if file.stat().st_size > _MAX_SOURCE:
                continue
            data = file.read_bytes()
            out[table] = _objects_json(data) if kind == KIND_JSON else _objects_marshal(data)
        except Exception as e:
            logger.debug(f"Could not read {file.name}: {type(e).__name__}: {e}")
    return out


_INI_ENCODING_RE = re.compile(rb"^\s*Encoding\s*=\s*(\d+)\s*$", re.MULTILINE | re.IGNORECASE)


def _ini_codec(folder: Path):
    """The code page RPG_RT.ini says the game's text is in (EasyRPG's ``Encoding=``), or None."""
    ini = _child(folder, "RPG_RT.ini")
    if ini is None:
        return None
    try:
        m = _INI_ENCODING_RE.search(ini.read_bytes()[:65536])
    except OSError:
        return None
    if not m:
        return None
    page = int(m.group(1))
    codec = "utf-8" if page == 65001 else f"cp{page}"
    try:
        import codecs
        codecs.lookup(codec)
    except LookupError:
        return None
    return codec


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _from_ldb(path) -> dict:
    """{"switches": {id: name}, "variables": ..., "items": ...} from RPG_RT.ldb. Its text carries no encoding:
    the one RPG_RT.ini names when it does, else UTF-8 when a name reads so (EasyRPG's editor), else what
    _legacy_codecs works out - name by name, as a translated game mixes them (English items, Japanese switches).
    A name with no letter or digit in it ("--------", a separator between groups of the database) is no name."""
    from core.engines.lcf import read_database_names
    db = read_database_names(Path(path).read_bytes())
    forced = _ini_codec(Path(path).parent)
    raws = [r for r in list(db["switches"].values()) + list(db["variables"].values())
            + list(db.get("actors", {}).values()) + [r for r, _kind in db["items"].values()]]
    legacy = {} if forced else _legacy_codecs([r for r in raws if r and not _is_utf8(r)])

    def text(raw: bytes) -> str:
        if forced:
            name = raw.decode(forced, errors="replace")
        elif _is_utf8(raw):
            name = raw.decode("utf-8")
        else:
            name = raw.decode(legacy.get(raw) or "cp932", errors="replace")
        name = name.strip()
        return name if any(ch.isalnum() for ch in name) else ""

    out = {}
    for table in ("switches", "variables", "items", "actors"):
        got = {}
        for ident, raw in db.get(table, {}).items():
            name = text(raw[0] if table == "items" else raw)
            if name:
                got[ident] = name
        out[table] = got
    return out


def _read(source) -> dict:
    kind, path = source
    if kind == KIND_RGSS:
        return _read_archive(path)
    if kind == KIND_LCF:
        if Path(path).stat().st_size > _MAX_SOURCE:
            return {}
        return _from_ldb(path)
    if Path(path).stat().st_size > _MAX_SOURCE:
        names = {}
    else:
        data = Path(path).read_bytes()
        names = _from_json(data) if kind == KIND_JSON else _from_marshal(data)
    try:
        names.update(_read_bag(source))
    except Exception as e:                     # (the bag's names are extra: the switches' still count)
        logger.debug(f"Could not read the item names: {type(e).__name__}: {e}")
    return names


def _cache_key(source):
    try:
        kind, path = source
        st = Path(path).stat()
        # (the Items / Weapons / Armors files beside it too: an update can change those alone)
        bag = tuple((p.stat().st_size, p.stat().st_mtime_ns) for p in _bag_files(source).values())
        return kind, os.path.normcase(str(path)), st.st_size, st.st_mtime_ns, bag
    except (OSError, TypeError, ValueError):
        return None


def cached_names(source):
    """What read_names already read from *source* as it is now, or None when
    it would have to read it — for a caller that must not wait on a read."""
    key = _cache_key(source) if source else None
    return _CACHE.get(key) if key is not None else None


def read_names(source) -> dict:
    """``{"variables": {id: name}, "switches": {id: name}}`` from *source*
    (as find_names_source gives it), or ``{}`` when it cannot be read.

    Kept for the file as it is — path, size and modification time — so the
    next save of the same game does not decode the archive again, and an
    updated game is read afresh.
    """
    if not source:
        return {}
    key = _cache_key(source)
    if key is None:
        return {}
    kind, path = source
    if key in _CACHE:
        return _CACHE[key]
    try:
        names = _read(source)
    except Exception as e:                     # display only: never fatal
        logger.debug(f"Could not read switch/variable names from "
                     f"{Path(path).name}: {type(e).__name__}: {e}")
        names = {}
    if not names or not any(names.values()):
        names = {}
    if len(_CACHE) >= _CACHE_KEEP:
        _CACHE.clear()
    _CACHE[key] = names
    if names:
        logger.info(f"Read {len(names.get('variables', {}))} variable, {len(names.get('switches', {}))} switch "
                    f"and {sum(len(names.get(t, {})) for t in ('items', 'weapons', 'armors'))} item names "
                    f"from {Path(path).name}")
    return names


def _match(label: str, family: str = ""):
    """("variables" | "switches" | "items" | "weapons" | "armors", id) for a row that is one, else None.
    *family* ("lcf"): the save's own way of naming them, where it has one (_LCF_RE)."""
    if family == KIND_LCF:
        m = _LCF_RE.match(label)
        if m is None:
            return None
        if m.group(3):
            return "items", int(m.group(4))
        return ("variables" if m.group(1) == "variable" else "switches"), int(m.group(2))
    # Every row a pattern takes ends in "data.<n>" or is in the party's bag - a substring test
    # first keeps a save of a hundred thousand other values cheap to scan.
    if "data." not in label and "party." not in label and "Party." not in label:
        return None
    m = _VAR_RE.search(label)
    if m:
        return "variables", int(m.group(1))
    m = _SW_RE.search(label)
    if m:
        return "switches", int(m.group(1))
    m = _BAG_RE.search(label)
    if m:
        return m.group(1), int(m.group(2))
    return None


# The same ties for RPG Maker 2000 / 2003: its maps (MapNNNN.lmu beside RPG_RT.ldb) and the database's common
# events and battles, read by core.engines.lcf. The commands MV still has under other numbers: 12010 a
# conditional branch (the same parameters: [0, switch, 0 = ON] / [1, variable, constant or variable, value,
# comparison]), 22010 its "else", 10320 a change of items ([0 = give, 0 = this item, its id, ...]). Weapons and
# armour are items there, in the one table.
_LCF_BRANCH, _LCF_ELSE, _LCF_ITEMS = 12010, 22010, 10320
_MAX_LCF_MAPS = 9999


def _game_links_lcf(source) -> dict:
    from core.engines.lcf import database_command_lists, map_command_lists
    folder = Path(source[1]).parent
    out: dict = {}

    def take(lists, where):
        for commands in lists:
            if not any(code == _LCF_ITEMS for code, _i, _p in commands):
                continue
            same = []
            for code, indent, params in commands:
                if code == _LCF_BRANCH:
                    same.append((111, indent, params))
                elif code == _LCF_ELSE:
                    same.append((411, indent, params))
                elif code == _LCF_ITEMS and len(params) >= 3 and params[1] == 0:
                    same.append((126, indent, [params[2], 0 if params[0] == 0 else 1]))
                else:
                    same.append((0, indent, params))
            _links_of_commands(same, where, out)

    try:
        take(database_command_lists(Path(source[1]).read_bytes()), "CommonEvents")
    except Exception as e:
        logger.debug(f"Could not read the database's events: {type(e).__name__}: {e}")
    total = 0
    for n, f in enumerate(sorted(folder.glob("Map[0-9]*.lmu"))):
        if n >= _MAX_LCF_MAPS:
            break
        try:
            size = f.stat().st_size
            if size > _MAX_EVENTS_FILE or total + size > _MAX_EVENTS_TOTAL:
                continue
            total += size
            take(map_command_lists(f.read_bytes()), f.stem)
        except Exception as e:
            logger.debug(f"Could not read {f.name}: {type(e).__name__}: {e}")
    return out


# A name that is a divider between groups of the database, not a thing: "-----Recovery Items", "##### Mana
# #######", "■■■ Chapter 1 ■■■", "———". Nearly every game's Items / Weapons / Armors has some (the editor has no
# other way to group entries). They keep their place beside a row that has one; they are not offered as something
# to put in the bag.
_DIVIDER_RE = re.compile(r"^\s*(?:[-=*#~＝－—―─━■□▼▲◆◇●○]{2,}.*|[-=*#~＝－—―─━]+)\s*$")


def is_divider_name(name) -> bool:
    return bool(_DIVIDER_RE.match(str(name or "")))


# ── the party's own rows ────────────────────────────────────────────────────────────────────────────────────
#
# What a player looks for first in a save of tens of thousands of values: the party's money, each member's level,
# HP and stats, and what it carries. Every RPG Maker keeps them in the same places under its own spelling:
#
#   MV/MZ      party._gold      party._actors.@a.0 = 3     actors._data.@a.3._hp     (MZ: no "@a")
#   VX Ace     1.party.gold     1.party.actors.0 = 3       1.actors.data.3.hp
#   XP / VX    Game_Party.gold  Game_Party.actors.0 = 3    Game_Actors.data.3.hp
#   2000/2003  gold, steps, items.31 - whole labels (its save names nothing else of the party)
_PARTY_STAT_RE = re.compile(r"(?:^|\.)(?:party|Game_Party)\._?(gold|steps)$")
# (how the game went so far, kept with the system: battles fought, won and fled, saves made)
_SYSTEM_STAT_RE = re.compile(r"(?:^|\.)(?:system|Game_System)\._?(?:battle|win|escape|save)_?[Cc]ount$")
# (XP keeps the members themselves in the party, each with its actor_id, not their ids)
_PARTY_MEMBER_RE = re.compile(r"(?:^|\.)(?:party|Game_Party)\._?actors\.(?:@a\.)?(\d+)(?:\.actor_id)?$")
_ACTOR_RE = re.compile(r"(?:^|\.)(?:actors|Game_Actors)\._?data\.(?:@a\.)?(\d+)\._?(.+)$")
# An actor's values worth listing: who it is, level and experience, HP / MP / TP as they are now, what was added
# to its parameters (param_plus: max HP, max MP, attack, defence...), its class and what it has equipped. Not the
# rest of the object: the battle's scratch values, its sprites, the table of experience per level.
_ACTOR_STAT_RE = re.compile(
    r"^(?:name|nickname|level|exp(?:\.\d+)?|hp|mp|tp|sp"
    r"|param_?[Pp]lus\.(?:@a\.)?\d+"
    r"|(?:maxhp|maxmp|maxsp|atk|def|spi|agi|str|dex|int)_plus"
    r"|class_?[Ii]d"
    r"|equips\.(?:@a\.)?\d+\._?item_?[Ii]d|weapon_id|armor\d_id)$")
_LCF_ACTOR_RE = re.compile(r"^actor (\d+)\.(\w+)$")
_LCF_GENERAL = ("gold", "steps", "battles", "victories", "defeats", "escapes", "save count")
PARTY_VIEWS = ("general", "items", "weapons", "armors")
# The order an actor's values are listed in (a Ruby save keeps them in no order at all): by what the name of
# the value starts with.
_ACTOR_ORDER = ("name", "nickname", "class", "level", "exp", "hp", "mp", "sp", "tp", "maxhp", "maxmp", "maxsp",
                "max_hp", "max_sp", "param", "atk", "attack", "def", "spi", "str", "dex", "agi", "int", "equips",
                "weapon", "armor")

# What a row of an actor adds to: the parameter it is the bonus of, by the engine's own layout. MV, MZ and VX Ace
# keep the eight in one list (param_plus), VX and XP one value each, 2000/2003 the six "mod" values. The number
# the game shows is the class's value at the actor's level, plus its equipment, plus this.
_PARAM_KEYS = ("mhp", "mmp", "atk", "def", "mat", "mdf", "agi", "luk")
_PARAM_PLUS_RE = re.compile(r"param_?[Pp]lus\.(?:@a\.)?(\d)$")
_PLUS_KEYS = {"maxhp_plus": "mhp", "maxmp_plus": "mmp", "maxsp_plus": "msp", "atk_plus": "atk", "def_plus": "def",
              "spi_plus": "spi", "agi_plus": "agi", "str_plus": "str", "dex_plus": "dex", "int_plus": "int",
              "max_hp_mod": "mhp", "max_sp_mod": "msp", "attack_mod": "atk", "defense_mod": "def",
              "spirit_mod": "spi", "agility_mod": "agi"}
_EQUIP_RE = re.compile(r"equips\.(?:@a\.)?(\d+)\._?(item_?[Ii]d|dataClass)$")


def stat_key(label: str, family: str = "") -> str:
    """Which parameter the row *label* is an actor's bonus to - "mhp", "mmp", "msp", "atk", "def", "mat",
    "mdf", "agi", "luk", "spi", "str", "dex", "int" - or "" for any other row."""
    if family == KIND_LCF:
        m = _LCF_ACTOR_RE.match(label or "")
        return _PLUS_KEYS.get(m.group(2), "") if m else ""
    m = _ACTOR_RE.search(label or "")
    if m is None:
        return ""
    tail = m.group(2)
    pm = _PARAM_PLUS_RE.search(tail)
    if pm:
        return _PARAM_KEYS[int(pm.group(1))] if int(pm.group(1)) < len(_PARAM_KEYS) else ""
    return _PLUS_KEYS.get(tail, "")


def _actor_rank(field_name: str) -> int:
    name = field_name.lstrip("_").lower()
    # (the longest head that fits: "spirit_mod" is "spi", not "sp")
    fits = [(len(head), i) for i, head in enumerate(_ACTOR_ORDER) if name.startswith(head)]
    return max(fits)[1] if fits else len(_ACTOR_ORDER)


def party_rows(fields, family: str = "", party=None) -> dict:
    """The rows of *fields* that are the party's, by what a player looks for:

        {"general": [rows],                     its gold, its steps, how many battles and saves
         "actors": [{"id", "name", "in_party", "rows"}],   one per character the save keeps, the party's
                                                members first and in its order: who it is, level, experience,
                                                HP / MP, the bonus to each parameter, its equipment
         "items": [rows], "weapons": [rows], "armors": [rows],            the bag, by table
         "equips": {label: "weapons" | "armors"}}          which table an equipment row's number is an id of

    Only the keys that have something; {} for a save that keeps none of this. *party*: the ids of the party's
    members when the rows themselves do not say (2000/2003: core.engines.lcf.LsdSave.party)."""
    out = {view: [] for view in PARTY_VIEWS}
    members, by_actor, order, names, equips, slot_class = [], {}, [], {}, {}, {}

    def keep(actor: int, tail: str, f) -> None:
        if actor not in by_actor:
            by_actor[actor] = []
            order.append(actor)
        by_actor[actor].append((_actor_rank(tail), len(by_actor[actor]), f))

    if family == KIND_LCF:
        members = [(n, int(a)) for n, a in enumerate(party or ())]
        for f in fields:
            label = getattr(f, "label", "") or ""
            if label in _LCF_GENERAL:
                out["general"].append(f)
            elif _LCF_RE.match(label) and label.startswith("items."):
                out["items"].append(f)
            else:
                m = _LCF_ACTOR_RE.match(label)
                if m:
                    keep(int(m.group(1)), m.group(2), f)
    else:
        for f in fields:
            label = getattr(f, "label", "") or ""
            if "party." not in label and "Party." not in label and "data." not in label \
                    and "ystem." not in label:
                continue
            m = _BAG_RE.search(label)
            if m:
                out[m.group(1)].append(f)
                continue
            if _PARTY_STAT_RE.search(label) or _SYSTEM_STAT_RE.search(label):
                out["general"].append(f)
                continue
            m = _PARTY_MEMBER_RE.search(label)
            if m:
                try:
                    members.append((int(m.group(1)), int(getattr(f, "value", 0))))
                except (TypeError, ValueError):
                    pass
                continue
            m = _ACTOR_RE.search(label)
            if m is None:
                continue
            actor, tail = int(m.group(1)), m.group(2)
            em = _EQUIP_RE.match(tail)
            if em and em.group(2) == "dataClass":       # (MV/MZ: what the slot holds, beside its id)
                slot_class[(actor, int(em.group(1)))] = str(getattr(f, "value", "") or "")
                continue
            if not _ACTOR_STAT_RE.match(tail):
                continue
            keep(actor, tail, f)
            if tail in ("name", "_name") and isinstance(getattr(f, "value", None), str):
                names[actor] = f.value.strip()
            if em:
                equips[label] = (actor, int(em.group(1)))
            elif tail == "weapon_id":
                equips[label] = "weapons"
            elif re.match(r"armor[2-9]_id$", tail):     # (armor1 is a second weapon for a two-sword actor)
                equips[label] = "armors"
    # Which table an equipment slot's number belongs to: MV/MZ say it per slot; VX Ace does not, and there the
    # first slot is the weapon, the third on are armor (the second: a shield, or a second weapon - left unnamed).
    for label, where in list(equips.items()):
        if isinstance(where, str):
            continue
        said = slot_class.get(where, None)
        if said is not None:
            table = {"weapon": "weapons", "armor": "armors"}.get(said, "")
        else:
            table = "weapons" if where[1] == 0 else ("armors" if where[1] >= 2 else "")
        if table:
            equips[label] = table
        else:
            del equips[label]
    in_party = list(dict.fromkeys(actor for _place, actor in sorted(members) if actor in by_actor))
    actors = []
    for actor in in_party + [a for a in order if a not in in_party]:
        actors.append({"id": actor, "name": names.get(actor, ""), "in_party": actor in in_party,
                       "rows": [f for _rank, _n, f in sorted(by_actor[actor], key=lambda r: r[:2])]})
    found = {view: rows for view, rows in out.items() if rows}
    if actors:
        found["actors"] = actors
    if found and equips:
        found["equips"] = equips
    return found


def has_named_rows(fields, family: str = "") -> bool:
    """Whether any of *fields* is a switch, a variable or a thing in the party's bag names could go on."""
    return any(_match(getattr(f, "label", "") or "", family) for f in fields)


_LINKS_CACHE: dict = {}


def can_read_links(source) -> bool:
    """Whether read_game_links has anything to read for *source*: a MV/MZ game (its data is plain JSON), a
    XP/VX/VX Ace one (Ruby Marshal, loose or in its archive), or a 2000/2003 one (its database and maps)."""
    try:
        kind, path = source
        return kind in (KIND_JSON, KIND_MARSHAL, KIND_RGSS, KIND_LCF) and Path(path).is_file()
    except (TypeError, ValueError, OSError):
        return False


def cached_game_links(source):
    key = _cache_key(source) if source else None
    return _LINKS_CACHE.get(key) if key is not None else None


def read_game_links(source) -> dict:
    """How the game ties its switches and variables to the things the party carries (_game_links), read from its
    event commands and its database - the optional step of the save editor ("links from the game's code"), apart
    from the names: it goes through every map. {} when there is nothing to read or it cannot be read. Kept like
    the names, for the data as it is."""
    if not can_read_links(source):
        return {}
    key = _cache_key(source)
    if key is None:
        return {}
    if key in _LINKS_CACHE:
        return _LINKS_CACHE[key]
    try:
        if source[0] == KIND_JSON:
            links = _game_links(source[1])
        elif source[0] == KIND_LCF:
            links = _game_links_lcf(source)
        else:
            links = _game_links_marshal(source)
    except Exception as e:                     # display only: never fatal
        logger.debug(f"Could not read how the game ties its values to its items: {type(e).__name__}: {e}")
        links = {}
    if len(_LINKS_CACHE) >= _CACHE_KEEP:
        _LINKS_CACHE.clear()
    _LINKS_CACHE[key] = links
    logger.info(f"Read {sum(len(v) for v in links.values()) // 2} ties between values and items from the game's data")
    return links


def thing_of(label: str, family: str = ""):
    """(table, id) of a switch, a variable or a thing in the party's bag *label* is, or None."""
    return _match(label or "", family)


def game_links_for(label: str, links, names=None, family: str = "") -> list:
    """How the game ties the row *label* to others (*links*: read_game_links), each with what the other is called
    when the game's names were read too (*names*: read_names): [{"to": (table, id), "name": "Silver Key", "rel",
    "cond", "text", "where"}]."""
    if not links:
        return []
    hit = _match(label or "", family)
    if hit is None:
        return []
    out = []
    for link in links.get(hit, ()):
        table, ident = link["to"]
        out.append(dict(link, name=str(((names or {}).get(table) or {}).get(ident, "") or "")))
    return out


def names_for_fields(fields, names, family: str = "") -> dict:
    """{label: name} for every row of *fields* the game has a name for.

    Keyed by the label, which stays exactly what it was: the name is shown
    beside it, never instead of it, because the label is what a held value
    and a linked value are found again by.
    """
    if not names:
        return {}
    out = {}
    for f in fields:
        label = getattr(f, "label", "") or ""
        hit = _match(label, family)
        if hit is None:
            continue
        name = names.get(hit[0], {}).get(hit[1])
        if name:
            out[label] = name
    return out
