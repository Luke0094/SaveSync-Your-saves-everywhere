"""Wolf RPG saves: unlock and read the values inside them.

``core.engines.wolf`` holds the obfuscation primitives. This module — like
the other decryptors here — is what the save editor uses to open a file and
reach the editable values.

A Wolf save ends with a *variable database*: one record per database type,
each carrying its own field layout followed by the rows. Crucially that
layout is stored IN THE SAVE — a list of field codes, 1000 and up for numbers
and 2000 and up for strings — so the values can be read without the game at
all. The game's ``CDataBase.project`` is needed only to put NAMES on them, and
plenty of released games pack it away inside ``Data.wolf``, so it is optional
here.

Finding where that database starts is the interesting part. The save's
earlier sections are a long reverse-engineered walk, and porting all of them
to reach the last one would be a great deal of code to trust. Instead the
database is located by its own shape: a byte, a type count, and then records
that must parse cleanly and finish within a few bytes of the end of the file.
A wrong guess desynchronises almost immediately and lands nowhere near.

That test is not quite unique on its own — one save here also parses cleanly
at a second, later offset — so the earliest offset wins. A false start has to
begin LATER than the real one to still reach the end, which makes "earliest"
the reliable tie-break, and the project file's own type count settles it
outright when the file is there.
"""
import logging
import re
import struct
from collections import Counter
from pathlib import Path

from core.engines.wolf import WolfError, decrypt, encrypt, fix_checksum, START_OFFSET

logger = logging.getLogger(__name__)

# Field codes below this are numbers; from here up they are strings.
_STRING_FROM = 2000
# How close to the end of the file a correct reading must land. Wolf writes a
# short trailing section after the database; on every save examined it was
# two bytes.
_TAIL_SLACK = 8
# A database with no table in it and the save's two closing bytes: the last seven bytes of a game's system file.
_EMPTY_DB_TAIL = 7
# Type counts are small. Searching past this is looking for coincidences.
_MAX_TYPES = 255
# How many types in a row may hold no fields before a reading is taken to be
# a wrong offset rather than a database. Real ones do have unused slots; the
# longest run measured was one, so this is sixteen times the observed worst.
_MAX_EMPTY_RUN = 16
# Guards so a wrong offset gives up immediately instead of allocating.
_MAX_FIELDS = 100_000
_MAX_ROWS = 100_000
_MAX_STRING = 1 << 20
# Text in a Wolf save is Shift-JIS unless the header says otherwise.
_UTF8_FLAG_AT, _UTF8_FLAG = 6, 0x55
# Field codes seen in real databases run 1000+ for numbers and 2000+ for
# strings. Requiring that range rejects essentially every wrong offset on its
# first field — a random four bytes lands in it about once in two million —
# which is what makes searching the whole file affordable.
_CODE_LOW, _CODE_HIGH = 1000, 3000
# A type count, little-endian, capped at _MAX_TYPES: one non-zero byte and
# three zeroes.
_CANDIDATE = re.compile(rb"[\x01-\xff]\x00\x00\x00")


# Game databases already parsed, by path, size and modification time. The
# database belongs to the game rather than to any one save, and holding a
# value asks for it again on every round.
_PROJECTS = {}
_PROJECT_KEEP = 32


def _needle_offsets(data: bytes, count: int, start: int = START_OFFSET):
    """Every place *count* appears as a little-endian word, in order."""
    needle = struct.pack("<I", count)
    at = data.find(needle, start)
    while at >= 0:
        yield at, count
        at = data.find(needle, at + 1)


class WolfSaveError(WolfError):
    pass


class _Cursor:
    __slots__ = ("d", "o")

    def __init__(self, data: bytes, offset: int = 0):
        self.d = data
        self.o = offset

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.d, self.o)[0]
        self.o += 4
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.d, self.o)[0]
        self.o += 4
        return v

    def blob(self) -> bytes:
        n = self.u32()
        if n > _MAX_STRING:
            raise WolfSaveError("string length out of range")
        raw = self.d[self.o:self.o + n]
        if len(raw) != n:
            raise WolfSaveError("string runs past the end")
        self.o += n
        return raw


def read_project(path) -> list:
    """The game's own database: (type name, field names, row names) per type, from a .project file (a path,
    or its bytes - a packed game's comes out of its archive).

    Only used for labels. A game whose database cannot be read simply gets numbered labels instead.

    Text is Shift-JIS (cp932) in every standard Wolf RPG Editor project - but a Unicode-mode build (the same
    kind of build this engine's own save files can flag, see ``_UTF8_FLAG``) writes this file as UTF-8
    instead, with nothing here that says which up front: see _project_encoding for how it is told.
    """
    data = path if isinstance(path, (bytes, bytearray)) else Path(path).read_bytes()
    if len(data) < 8:
        raise WolfSaveError("this database is too short")
    c = _Cursor(data)

    if struct.unpack_from("<I", data, 0)[0] > 0xFF:
        raise WolfSaveError("this database is encrypted")

    encoding = _project_encoding(data)

    def text() -> str:
        return c.blob().rstrip(b"\x00").decode(encoding, errors="replace")

    types = []
    for _ in range(c.u32()):
        name = text()
        fields = [text() for _ in range(c.u32())]
        rows = [text() for _ in range(c.u32())]
        text()                                   # description
        # Two statements on purpose. "c.o += c.u32()" reads c.o BEFORE
        # evaluating the right-hand side, so the four bytes the length itself
        # occupies get un-consumed by the assignment — the cursor ends up
        # four bytes short, every type, and the file desynchronises later on
        # in a way that looks like a corrupt string.
        type_list_size = c.u32()
        c.o += type_list_size                    # the field type list
        for _ in range(c.u32()):
            text()
        for _ in range(c.u32()):
            for _ in range(c.u32()):
                text()
        for _ in range(c.u32()):
            for _ in range(c.u32()):
                c.u32()
        for _ in range(c.u32()):
            c.u32()
        types.append((name, fields, rows))
    if c.o != len(data):
        raise WolfSaveError("the database did not end where it should")
    return types


# ── whose names a table's rows go by ─────────────────────────────────────────────────────────────────────────────
#
# The editor lets a type take its rows' names ("data IDs") from elsewhere instead of typing them: from the row's
# own first text field, from the type before it, or from a type of another database - which is how the basic
# system counts what the party carries: "所持アイテム個数" (items held) has a hundred unnamed rows, each the
# count of the item of that number in the user database's "アイテム". The project file then has no name for
# those rows; the setting is in the database's .dat, at the head of each type:
#
#     magic (11 bytes, the first 0 when the file is not encrypted), type count, then per type
#     FE FF FF FF, the setting, field count, one index per field (1000 + n a number, 2000 + n a text),
#     row count, then per row its numbers (4 bytes each) and its texts (length, bytes)
#
# The setting: 0 typed by hand, 1 the first text field, 2 the type before, 10000 + n / 20000 + n / 30000 + n the
# type n of the system / user / changeable database. Worked out on a real basic-system game (2026-12): its
# items, weapons and armour counts read 20002, 20003, 20004 - the user database's item, weapon and armour types.
# A 3.x editor packs the file (read_dat) and can point at the other type by its name instead: 110000 / 120000 /
# 130000, the name written after the field count (one real game: a changeable "shop stock" type named after the
# user database's type of the same name).

_DAT_MAGIC_LEN = 11
_DAT_SEPARATOR = b"\xfe\xff\xff\xff"
_DB_FILES = {1: "SysDatabase", 2: "DataBase", 3: "CDataBase"}       # (10000s, 20000s, 30000s)
_MAX_ROWS = 100000
_MAX_FIELDS = 10000
_BY_NAME = 100000
_MAX_DAT = 256 * 1024 * 1024


_OLD_KEY_LEN = 10
_OLD_PASSES = ((0, 1), (3, 2), (9, 5))     # (which byte of the key seeds a pass, how far apart its bytes are)


def _unlock_old(data: bytes) -> bytes:
    """What follows the key of a database file locked the way old editors (2.x) locked them: the file's first
    ten bytes are the key, the first of them not zero, and the rest is XORed in three passes exactly as a save
    is (core.engines.wolf), counted from the end of the key. As the public tools describe it; no game here is
    locked this way, so what proves a reading is the file itself - its types must line up (read_dat)."""
    from core.engines.wolf import _keystream
    out = bytearray(data[_OLD_KEY_LEN:])
    for seed_at, step in _OLD_PASSES:
        part = out[::step]
        if part:
            key = _keystream(data[seed_at], len(part))
            mixed = int.from_bytes(part, "big") ^ int.from_bytes(key[:len(part)], "big")
            out[::step] = mixed.to_bytes(len(part), "big")
    return bytes(out)


def read_dat(path, encoding: str) -> list:
    """[(setting, [each row's first text], the other type's name or "")] per type of a database's .dat (a path,
    or the file's bytes). Raises WolfSaveError for one that does not read to its end, locked or not."""
    data = path if isinstance(path, (bytes, bytearray)) else Path(path).read_bytes()
    if len(data) < _DAT_MAGIC_LEN + 4:
        raise WolfSaveError("this database is too short")
    if data[0] != 0:
        # (locked the old way: one byte, then the types as an unlocked file has them after its magic)
        body = _unlock_old(data)[1:]
        if body[4:8] != _DAT_SEPARATOR:
            raise WolfSaveError("this database is encrypted")
        data = b"\x00" * _DAT_MAGIC_LEN + body
    body = data[_DAT_MAGIC_LEN:]
    if len(data) > _DAT_MAGIC_LEN + 8:
        # A newer editor (3.x) packs what follows the magic: the size it unpacks to, the size it takes here,
        # then one LZ4 block. Told by the second number being exactly what is left of the file.
        size, packed = struct.unpack_from("<II", data, _DAT_MAGIC_LEN)
        if packed == len(data) - _DAT_MAGIC_LEN - 8 and 0 < size <= _MAX_DAT:
            try:
                import lz4.block
                body = lz4.block.decompress(data[_DAT_MAGIC_LEN + 8:], uncompressed_size=size)
            except Exception as e:
                raise WolfSaveError(f"the database could not be unpacked ({e})") from e
            if len(body) != size:
                raise WolfSaveError("the database did not unpack to its size")
    data = body
    c = _Cursor(data, 0)
    out = []
    for _ in range(c.u32()):
        if data[c.o:c.o + 4] != _DAT_SEPARATOR:
            raise WolfSaveError("the database's types do not line up")
        c.o += 4
        setting = c.u32()
        count = c.u32()
        named = ""
        if setting >= _BY_NAME:
            # (3.x: the other type by its NAME, written here between the field count and the fields)
            named = c.blob().rstrip(b"\x00").decode(encoding, errors="replace")
        if count > _MAX_FIELDS:
            raise WolfSaveError("field count out of range")
        kinds = [c.u32() for _ in range(count)]
        numbers = sum(1 for k in kinds if k < 2000)
        texts = len(kinds) - numbers
        rows = c.u32()
        if rows > _MAX_ROWS:
            raise WolfSaveError("row count out of range")
        firsts = []
        for _ in range(rows):
            c.o += 4 * numbers
            first = ""
            for n in range(texts):
                raw = c.blob()
                if n == 0:
                    first = raw.rstrip(b"\x00").decode(encoding, errors="replace")
            firsts.append(first)
        out.append((setting, firsts, named))
    if c.o > len(data):
        raise WolfSaveError("the database did not end where it should")
    return out


def _project_encoding(path) -> str:
    """cp932, or UTF-8 for a Unicode build, from the first names of a database's .project (a path, or its
    bytes): the type's name, its fields', its rows'.

    Decided by whether those names are valid UTF-8, not by whether they are valid cp932: Japanese in UTF-8
    often IS a valid run of cp932 codes (a real Unicode game's user database, 2026-12: its first type's name
    read as two kanji and a half-width kana, and every item name after it came out as mojibake), while cp932
    text passing for UTF-8 takes a coincidence in every single name. Names without a byte over 0x7F say
    nothing and are skipped."""
    data = path if isinstance(path, (bytes, bytearray)) else Path(path).read_bytes()
    probe = _Cursor(data)
    seen = 0
    try:
        types = probe.u32()
        if not types:
            return "cp932"
        names = [probe.blob()]
        for _ in range(2):                                 # (the field names, then the row names)
            for _ in range(min(probe.u32(), 4096)):
                names.append(probe.blob())
    except (WolfSaveError, struct.error, IndexError):
        names = locals().get("names") or []
    for raw in names:
        raw = raw.rstrip(b"\x00")
        if not raw or max(raw) < 0x80:
            continue
        seen += 1
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            return "cp932"
        if seen >= 64:
            break
    return "utf-8" if seen else "cp932"


def _name_rows(read, cdb: list) -> list:
    """*cdb* (CDataBase.project's types) with the rows it leaves unnamed given the names their setting points
    at. *read* gives a file of the game's BasicData by its name (bytes, or None). What cannot be read leaves
    the type as it was: the names are extra."""
    loaded = {3: cdb}
    dats = {}

    def database(db: int):
        if db not in loaded:
            try:
                raw = read(_DB_FILES[db] + ".project")
                loaded[db] = read_project(raw) if raw is not None else None
            except (OSError, WolfSaveError, struct.error, KeyError, IndexError):
                loaded[db] = None
        return loaded[db]

    def dat(db: int):
        if db not in dats:
            try:
                project = read(_DB_FILES[db] + ".project")
                raw = read(_DB_FILES[db] + ".dat")
                dats[db] = (read_dat(raw, _project_encoding(project))
                            if raw is not None and project is not None else None)
            except (OSError, WolfSaveError, struct.error, KeyError, IndexError):
                dats[db] = None
        return dats[db]

    def names(db: int, t: int, depth: int = 0) -> list:
        types = database(db)
        if types is None or not 0 <= t < len(types) or depth > 8:
            return []
        rows = list(types[t][2])
        layout = dat(db)
        if layout is None or t >= len(layout):
            return rows
        setting, firsts, named = layout[t]
        other = []
        if setting == 1:
            other = firsts
        elif setting == 2 and t > 0:
            other = names(db, t - 1, depth + 1)
        elif 10000 <= setting < 40000:
            other = names(setting // 10000, setting % 10000, depth + 1)
        elif _BY_NAME + 10000 <= setting < _BY_NAME + 40000 and named:
            there = database((setting - _BY_NAME) // 10000) or []
            at = next((n for n, (type_name, _f, _r) in enumerate(there) if type_name == named), None)
            if at is not None and ((setting - _BY_NAME) // 10000, at) != (db, t):
                other = names((setting - _BY_NAME) // 10000, at, depth + 1)
        # (the type it points at may be the longer one: a save's table grows past the rows the game ships it
        # with - the party's weapons, one row per weapon it was ever given - and those rows are named there too)
        return [row or (other[n] if n < len(other) else "") for n, row in enumerate(rows)] + list(other[len(rows):])

    out = []
    for t, (name, fields, rows) in enumerate(cdb):
        try:
            # (a changeable type named by its own first text: the save has the text as it is NOW - see _label)
            layout = dat(3)
            if layout is not None and t < len(layout) and layout[t][0] == 1:
                out.append((name, fields, rows))
                continue
            out.append((name, fields, names(3, t)))
        except (WolfSaveError, struct.error, IndexError, RecursionError):
            out.append((name, fields, rows))
    return out


def find_game(save_path, game_dir=None):
    """The game a save belongs to, as its data (core.engines.wolf_archive.WolfData), or None: the folder the
    save's own folder is in ("Save" beside "Data"), that folder itself, then *game_dir* - where the library
    says the game is installed, which is what finds it for a save opened out of a backup. A game counts when
    its database is there, loose or inside its archives."""
    from core.engines.wolf_archive import WolfData
    places = []
    if save_path:
        base = Path(save_path).parent
        places += [base.parent, base]
    if game_dir:
        places.append(Path(game_dir))
    seen = set()
    for folder in places:
        try:
            folder = folder.resolve()
        except OSError:
            continue
        if str(folder).lower() in seen:
            continue
        seen.add(str(folder).lower())
        try:
            data = folder / "Data"
            if not ((data / "BasicData" / "CDataBase.project").is_file() or (data / "BasicData.wolf").is_file()
                    or (folder / "Data.wolf").is_file()):
                continue
        except OSError:
            continue
        game = WolfData(folder)
        if game.read("BasicData/CDataBase.project") is not None:
            return game
    return None


def find_project(save_path, game_dir=None) -> "list | None":
    """The game database that belongs to a save, if it can be found (find_game): CDataBase.project's types,
    their unnamed rows named from where the game points them (_name_rows)."""
    try:
        game = find_game(save_path, game_dir)
    except Exception as e:                                   # (labels only: never the reason a save won't open)
        logger.debug(f"Could not look for the game of {save_path}: {type(e).__name__}: {e}")
        return None
    if game is None:
        return None
    key = (str(game.folder).lower(),) + game.stamp("BasicData")
    if key in _PROJECTS:
        return _PROJECTS[key]
    try:
        types = read_project(game.read("BasicData/CDataBase.project"))
    except (OSError, WolfSaveError, struct.error, TypeError) as e:
        logger.debug(f"Could not read the database of {game.folder}: {e}")
        return None
    try:
        types = _name_rows(lambda name: game.read("BasicData/" + name), types)
    except Exception as e:                                   # (display only)
        logger.debug(f"Could not name the rows of {game.folder}: {type(e).__name__}: {e}")
    if len(_PROJECTS) >= _PROJECT_KEEP:
        _PROJECTS.clear()
    _PROJECTS[key] = types
    return types


def find_system(save_path, game_dir=None) -> "list | None":
    """The system database of the game a save belongs to (find_game), SysDatabase.project's types: its rows are
    what the game calls its maps, its variables and its strings. None when the game or the file is not found."""
    try:
        game = find_game(save_path, game_dir)
        if game is None:
            return None
        key = ("system", str(game.folder).lower()) + game.stamp("BasicData")
        if key in _PROJECTS:
            return _PROJECTS[key]
        data = game.read("BasicData/SysDatabase.project")
        types = read_project(data) if data else None
    except Exception as e:                                   # (names only: never the reason a save won't open)
        logger.debug(f"Could not read the system database for {save_path}: {type(e).__name__}: {e}")
        return None
    if len(_PROJECTS) >= _PROJECT_KEEP:
        _PROJECTS.clear()
    _PROJECTS[key] = types
    return types


def find_common_names(save_path, game_dir=None) -> "dict | None":
    """{common event: (its name, [what it calls each of its own variables])} for the game a save belongs to
    (find_game), from its common events. None when the game or the file is not found, or is locked."""
    try:
        game = find_game(save_path, game_dir)
        if game is None:
            return None
        key = ("commons", str(game.folder).lower()) + game.stamp("BasicData")
        if key in _PROJECTS:
            return _PROJECTS[key]
        from core.engines.wolf_events import read_common_events
        data = game.read("BasicData/CommonEvent.dat")
        names = {}
        if data:
            read_common_events(data, names)
    except Exception as e:                                   # (names only: the variables are listed numbered)
        logger.debug(f"Could not read the common events' names for {save_path}: {type(e).__name__}: {e}")
        return None
    if len(_PROJECTS) >= _PROJECT_KEEP:
        _PROJECTS.clear()
    _PROJECTS[key] = names or None
    return names or None


class WolfValues:
    """The variable database of one Wolf save, opened for editing.

    *body_offset* is where the variable database's search is allowed to
    start looking — the standard format's clear header runs to
    ``START_OFFSET`` (0x14), so the default skips it the same way the module
    always has. A subclass whose "plain" bytes are something else entirely —
    an already-decompressed body with no such header of its own, say — passes
    0 instead. See ``core.save_editor.crypt.wolf_lz4`` for the one that does.
    """

    def __init__(self, body_offset: int = START_OFFSET):
        self.plain = b""
        self._records = []        # dicts: label, kind, value, offset, length
        self._encoding = "cp932"
        self._db_offset = -1
        self._type_count = 0
        self._parse_end = 0
        self._body_offset = body_offset
        self._types = None        # the game's database, when it was found (see _label)
        self._system = None       # the game's system database, which names its variables (see _read_state)
        self._grown = []          # the rows added to a bag table, to take back (see grow)
        # The common events' own variables, listed only when asked for (show_commons).
        self._where = (None, None)    # the save's path and the game's folder: where their names come from
        self._state = None            # what wolf_state.locate found
        self._commons_listed = None   # ((event, variable), ...) listed now; None when none is
        self._commons_recs = {}       # (event, variable) -> its record, made the first time it is listed

    # ── reading ──────────────────────────────────────────────────────────────

    def load(self, raw: bytes, project=None, plain: bytes = None,
             on_tick=None) -> None:
        """*plain* lets a subclass hand over bytes it unlocked itself —
        skipping this module's own ``decrypt()`` — while still sharing
        everything from here down: locating the database, labelling it,
        editing, splicing edits back in.

        *on_tick*, when given, is checked periodically during ``_locate``'s
        scan and stops it by returning False — see that method. A save
        this size genuinely is registered ``expensive`` (see registry.py:
        "roughly a second per megabyte"), and until this had a way to be
        interrupted, "roughly a second per megabyte" on a large or
        mismatched file was also roughly how long Cancel did nothing.
        """
        self.plain = plain if plain is not None else decrypt(raw)
        marker_ok = self.plain[self._body_offset] == 0x19
        if not marker_ok:
            # Thin evidence on its own (see is_wolf_save's own docstring: it
            # only pins three bits), and not load-bearing here either — the
            # real proof is _locate() below, which requires a database that
            # parses cleanly end-to-end with field codes in a tight range,
            # essentially impossible to satisfy by coincidence. A build of
            # the editor that starts its body with a different constant (or
            # keeps this one at a different offset) still has the SAME
            # variable-database layout underneath, so failing here outright
            # was refusing saves _locate() could have opened correctly.
            # Logged either way: if this file truly is not Wolf's, _locate()
            # failing right after makes that clear without the mismatch
            # being lost to see why.
            logger.debug(
                f"Wolf marker mismatch (0x{self.plain[self._body_offset]:02x}, "
                f"expected 0x19) — trying to locate the database anyway; "
                f"header={raw[:self._body_offset].hex()}")
        if len(self.plain) > _UTF8_FLAG_AT and self.plain[_UTF8_FLAG_AT] == _UTF8_FLAG:
            self._encoding = "utf-8"
        elif plain is not None and len(raw) > _UTF8_FLAG_AT and raw[_UTF8_FLAG_AT] == _UTF8_FLAG:
            # (a body unlocked by a subclass has no header of its own: the flag is in the file's, which stays
            # in the clear - without it a Unicode game's texts were read, and written back, as Shift-JIS)
            self._encoding = "utf-8"

        best = self._locate(len(project) if project else 0, on_tick=on_tick)
        if best is None and project:
            # A save of another version of its game: an update that adds a table to the game's database
            # leaves every earlier save one table short, and the game goes on reading them. Insisting on the
            # count the game has NOW found nothing in such a save, which was then called unreadable - while
            # the same file, opened with no game beside it, opened. So: found by its shape alone, as that
            # one is; and named by the game only where the tables both have are the same tables.
            best = self._locate(0, on_tick=on_tick)
            if best is not None:
                if self._names_fit(best[2], project):
                    logger.info(f"Wolf save: {best[1]} tables where the game now has {len(project)} - a save "
                                f"of another version of it; named by the game all the same")
                else:
                    logger.info(f"Wolf save: {best[1]} tables, not the {len(project)} of the game it was "
                                f"opened with, and not the same ones: shown without that game's names")
                    project = None
                    self._system = None
                    self._where = (None, None)
        if best is None:
            best = self._no_tables()
        if best is None:
            # A wider window than the marker-mismatch case above: _locate()
            # scanning the WHOLE file and still finding nothing means the
            # mismatch is not just the marker constant, it runs through the
            # body — which needs more than 16 bytes of ground truth to
            # reason about. Both windows are early-file structural bytes
            # (offsets, type counts, field codes), well before the actual
            # values Wolf keeps near the end — safe to log in full.
            window = 256
            detail = (
                f"; marker byte was also 0x{self.plain[self._body_offset]:02x} "  # i18n-ignore (diagnostic for the log)
                f"instead of 0x19" if not marker_ok else ""
            )
            raise WolfSaveError(
                f"could not find the variable database in this save "
                f"(file size={len(raw)}{detail}; "
                f"first {window} RAW bytes="
                f"{raw[:window].hex()}; "
                f"first {window} decrypted bytes="
                f"{self.plain[self._body_offset:self._body_offset + window].hex()})")
        self._db_offset, self._type_count, self._records = best
        self._label(project)
        self._read_state()
        if not self._records:
            raise WolfSaveError("this save holds nothing that can be edited")
        logger.info(f"Wolf save: {len(self._records)} values, database at "
                    f"0x{self._db_offset:x} ({self._type_count} types)")

    def _locate(self, want: int, on_tick=None):
        """Where the database starts, found by its shape.

        *want* is the type count the game's own database says to expect, or 0
        when that file is not around and any count will be considered.

        Every candidate is a small number stored little-endian, so — with the
        count capped at _MAX_TYPES = 255 — it is one non-zero byte followed by
        three zero bytes. One regular expression finds every one of them in a
        single pass at C speed, in increasing order, which is also the order
        the tie-break wants: the first that parses cleanly is the earliest,
        so it can be returned on the spot.

        *on_tick*, when given, is checked once per CANDIDATE (not once per
        byte — the regex/needle scan that produces candidates is itself one
        uninterruptible C call either way) and stops the search by returning
        False. What actually costs the "second per megabyte" registry.py
        warns about is this loop calling _parse_db on every candidate a
        large or non-Wolf file throws up, so checking here is checking
        where the real time goes.
        """
        data = self.plain
        n = len(data)
        if want > _MAX_TYPES:
            # A game with more types than fit in a byte. Rare enough that the
            # plain search is the right answer rather than a wider pattern.
            spots = _needle_offsets(data, want, start=self._body_offset)
        else:
            spots = ((m.start(), data[m.start()])
                     for m in _CANDIDATE.finditer(data, self._body_offset))
        for at, count in spots:
            if on_tick is not None and on_tick() is False:
                return None
            if at < 1 or (want and count != want):
                continue
            try:
                records = self._parse_db(at - 1, count)
            except (WolfSaveError, struct.error, IndexError):
                continue
            # A database with nothing in it is not the one we are looking for.
            # Types whose rows hold no fields consume no bytes, so a run of
            # them can end up anywhere at all, including two bytes from the
            # end — which is otherwise exactly what a correct reading looks
            # like.
            if not records:
                continue
            # A correct reading consumes the database and stops just short of
            # the end of the file. _parse_db leaves the cursor on the instance
            # because the last record is not necessarily the last thing in it.
            if n - self._parse_end <= _TAIL_SLACK:
                return (at - 1, count, records)
        return None

    def _parse_db(self, offset: int, type_count: int) -> list:
        c = _Cursor(self.plain, offset + 1)      # the byte Wolf skips
        if c.u32() != type_count:
            raise WolfSaveError("type count does not match")
        out = []
        empty_run = 0
        for t in range(type_count):
            unknown = c.i32()
            field_count = unknown
            if unknown <= -1:
                if unknown <= -2:
                    c.i32()                      # data-id specification
                field_count = c.u32()
            config = []
            if field_count > 0:
                if field_count > _MAX_FIELDS:
                    raise WolfSaveError("field count out of range")
                # Checked as they are read, not after. A save is full of small
                # numbers, so a wrong offset routinely claims a field count of
                # fifty or a hundred; reading them all and judging afterwards
                # costs a hundred times what stopping at the first bad one
                # does, on every wrong offset in the file.
                for _ in range(field_count):
                    code = c.u32()
                    if not _CODE_LOW <= code < _CODE_HIGH:
                        raise WolfSaveError("field code out of range")
                    config.append(code)
            rows = c.u32()
            if rows > _MAX_ROWS:
                raise WolfSaveError("row count out of range")
            if not config:
                # No fields means the rows hold nothing and consume no bytes.
                # Walking them would spin the row count times over an
                # unmoving cursor, which on a wrong offset is unbounded work
                # for a reading that was never going to be accepted.
                #
                # An empty type also advances the cursor by only its header,
                # so a wrong offset that reads as nothing but empty types
                # strolls through every type it claims to have and costs more
                # than every real candidate put together. Real databases do
                # have empty types — unused slots — but never many in a row:
                # the longest run in the games measured was one.
                empty_run += 1
                if empty_run > _MAX_EMPTY_RUN:
                    raise WolfSaveError("nothing but empty types")
                continue
            empty_run = 0
            for r in range(rows):
                # Wolf writes every number first, then every string.
                for f, code in enumerate(config):
                    if code < _STRING_FROM:
                        out.append({"type": t, "row": r, "field": f,
                                    "kind": "int", "value": c.i32(),
                                    "offset": c.o - 4, "length": 4})
                for f, code in enumerate(config):
                    if code >= _STRING_FROM:
                        at = c.o
                        raw = c.blob()
                        out.append({"type": t, "row": r, "field": f,
                                    "kind": "str",
                                    "value": raw.rstrip(b"\x00").decode(
                                        self._encoding, errors="replace"),
                                    "offset": at, "length": c.o - at})
            if c.o > len(self.plain):
                raise WolfSaveError("ran past the end of the save")
        self._parse_end = c.o
        return out

    # ── the party's own tables (the editor's basic system) ───────────────────────────────────────────────────
    #
    # A game is free to keep its party anywhere; most keep the tables the editor ships with, under the names it
    # gives them: the heroes' sheets (name, level, HP, attack... one row each), the party (its money, who is in
    # it) and how many of each item, weapon and armour it holds. Found by those names, so a game that renamed
    # or replaced them simply has no such view. A type marked "×" is the system's scratch space.

    _HEROES, _PARTY = "主人公ステータス", "パーティー情報"
    _BAGS = (("items", "所持アイテム"), ("weapons", "所持武器"), ("armors", "所持防具"))

    def party(self) -> dict:
        """{"general": [value numbers], "actors": [{"id", "name", "in_party", "rows": [value numbers]}],
        "items": [...], "weapons": [...], "armors": [...]} - the places in values() of the party's own rows;
        only the keys that have something, {} without the game's database."""
        types = self._types or []
        if not types:
            return {}
        kinds = {}
        for t, (name, _fields, _rows) in enumerate(types):
            plain = name.lstrip("┣┗┏├└│ 　■□")
            if plain == self._HEROES:
                kinds[t] = "actors"
            elif plain == self._PARTY:
                kinds[t] = "general"
            elif not name.lstrip().startswith("×"):
                for view, word in self._BAGS:
                    if word in plain:
                        kinds[t] = view
        out, heroes, members = {}, {}, []
        for i, rec in enumerate(self._records):
            kind = kinds.get(rec["type"])
            if kind is None:
                continue
            if kind == "actors":
                heroes.setdefault(rec["row"], []).append(i)
                continue
            out.setdefault(kind, []).append(i)
            if kind == "general" and rec["kind"] == "int" and rec["field"] >= 1:
                members.append(rec["value"])          # (after the money: who is in each place, -1 for nobody)
        actors = []
        for row, places in heroes.items():
            recs = [self._records[i] for i in places]
            t = recs[0]["type"]
            name = next((str(r["value"]).strip() for r in recs if r["kind"] == "str"), "")
            if not name and row < len(types[t][2]):
                name = types[t][2][row]
            if not name or not any(ch.isalnum() for ch in name) or (name[0] in "【［[<＜" and name[-1] in "】］]>＞"):
                continue             # (a sheet nobody was written on, a "-----" or a "【 samples below 】" divider)
            actors.append({"id": row, "name": name, "in_party": row in members, "rows": places})
        actors.sort(key=lambda a: (members.index(a["id"]) if a["in_party"] else len(members), a["id"]))
        if actors:
            out["actors"] = actors
        return out

    def bag_things(self) -> dict:
        """{value number: ("items" | "weapons" | "armors", the thing's number)} for the values counting what the
        party carries: the first number of each row of the bag tables, a row's place being the thing's number in
        the game's database (which is also how its name is found). {} without the game's database."""
        bags = {}
        for t, (name, _fields, _rows) in enumerate(self._types or []):
            plain = name.lstrip("┣┗┏├└│ 　■□")
            if plain in (self._HEROES, self._PARTY) or name.lstrip().startswith("×"):
                continue
            for view, word in self._BAGS:
                if word in plain:
                    bags[t] = view
        out = {}
        for i, rec in enumerate(self._records):
            view = bags.get(rec["type"])
            if view is not None and rec["kind"] == "int" and rec["field"] == 0:
                out[i] = (view, rec["row"])
        return out

    # ── a bag table that is shorter than the game's list ────────────────────────────────────────────────────
    #
    # A save's table can have fewer rows than the game has things: the game itself adds a row the first time it
    # writes past the end (a save here had 101 rows of weapons where the game ships 96 and lists 112). Until
    # then a thing never handed out has no row to edit. Giving one in advance is that same step: the rows up to
    # it are added at the table's end, all zero, and the table's row count says so.

    def _table(self, t: int):
        """(where the row count is, rows, number fields per row, where the rows end) of the type *t* as the
        save holds it, or None for one this cannot extend: no row yet, or one with texts in it."""
        recs = [rec for rec in self._records if rec["type"] == t and rec.get("state") is None]
        if not recs or any(rec["kind"] != "int" for rec in recs):
            return None
        rows = max(rec["row"] for rec in recs) + 1
        fields = sorted({rec["field"] for rec in recs})
        if len(recs) != rows * len(fields):
            return None
        first = min(rec["offset"] for rec in recs)
        end = max(rec["offset"] + rec["length"] for rec in recs)
        if end - first != 4 * len(recs) or first < 4 \
                or struct.unpack_from("<I", self.plain, first - 4)[0] != rows:
            return None
        return first - 4, rows, fields, end

    def bag_room(self) -> dict:
        """{"items" | "weapons" | "armors": {number: name}} of the things the game lists past the end of the
        save's bag tables (grow gives one). {} without the game's database, or when every table is whole."""
        seen = {}
        for view, _row in self.bag_things().values():
            seen.setdefault(view, None)
        out = {}
        for t, (name, _fields, names) in enumerate(self._types or []):
            plain = name.lstrip("┣┗┏├└│ 　■□")
            view = next((v for v, word in self._BAGS if word in plain), None)
            if view is None or view not in seen or view in out or name.lstrip().startswith("×"):
                continue
            table = self._table(t)
            if table is None:
                continue
            # (a row that is only a line of dashes divides the game's list: it is not a thing to hand out)
            more = {n: names[n] for n in range(table[1], min(len(names), _MAX_ROWS))
                    if names[n] and any(ch.isalnum() for ch in names[n])}
            if more:
                out[view] = more
        return out

    def _bag_type(self, view: str):
        for t, (name, _fields, _names) in enumerate(self._types or []):
            plain = name.lstrip("┣┗┏├└│ 　■□")
            if not name.lstrip().startswith("×") and any(v == view and word in plain for v, word in self._BAGS):
                return t
        return None

    def grow(self, view: str, number: int, value: int) -> None:
        """Give the bag table *view* the rows it lacks up to the thing *number*, and that thing the count
        *value*. Raises WolfSaveError when the table is not one this can extend, or already has the row."""
        t = self._bag_type(view)
        table = self._table(t) if t is not None else None
        if table is None:
            raise WolfSaveError("this table cannot take new rows")
        count_at, rows, fields, end = table
        if not rows <= number < _MAX_ROWS:
            raise WolfSaveError("the row is already there, or out of range")
        added = number + 1 - rows
        size = 4 * len(fields) * added
        for rec in self._records:                       # (what follows the table moves down by its new rows)
            if rec["offset"] >= end:
                rec["offset"] += size
        self.plain = (self.plain[:count_at] + struct.pack("<I", number + 1) + self.plain[count_at + 4:end]
                      + bytes(size) + self.plain[end:])
        name, field_names, row_names = self._types[t]

        def coordinates(rec) -> str:
            return f"  #{rec['type']}.{rec['row']}.{rec['field']}"

        at = end
        new = []
        for r in range(rows, number + 1):
            row = row_names[r] if r < len(row_names) and row_names[r] else f"row {r}"
            for f in fields:
                field = field_names[f] if f < len(field_names) and field_names[f] else f"field {f}"
                new.append({"type": t, "row": r, "field": f, "kind": "int", "value": 0, "offset": at,
                            "length": 4, "label": f"{name or f'type {t}'} / {row} / {field}"})
                at += 4
        # Named as a fresh reading of the save names them (_label): a name more than one value has - a
        # table's separator rows are all called the same - carries its coordinates on every one of them. So
        # a value that was alone under its name until now gets them too (and gives them back in shrink).
        wanted = {rec["label"] for rec in new}
        same = {}
        for rec in self._records:
            if rec.get("state") is None:
                label, own = rec["label"], coordinates(rec)
                base = label[:-len(own)] if label.endswith(own) else label
                if base in wanted:
                    same.setdefault(base, []).append(rec)
        for rec in new:
            same.setdefault(rec["label"], []).append(rec)
        renamed = []
        fresh = {id(rec) for rec in new}
        for base, recs in same.items():
            if len(recs) > 1:
                for rec in recs:
                    if rec["label"] == base:
                        if id(rec) not in fresh:
                            renamed.append((rec, base))
                        rec["label"] = base + coordinates(rec)
        self._records.extend(new)
        self._grown.append((count_at, rows, end, size, new, renamed))
        self.set_value(len(self._records) - len(fields) + 0, int(value))

    def shrink(self) -> None:
        """Take back the last grow."""
        count_at, rows, end, size, new, renamed = self._grown.pop()
        gone = {id(rec) for rec in new}
        self._records = [rec for rec in self._records if id(rec) not in gone]
        for rec, label in renamed:
            rec["label"] = label
        self.plain = (self.plain[:count_at] + struct.pack("<I", rows) + self.plain[count_at + 4:end]
                      + self.plain[end + size:])
        for rec in self._records:
            if rec["offset"] >= end + size:
                rec["offset"] -= size

    def _no_tables(self):
        """(offset, 0, []) when the database is there and holds no table, else None. That is the game's system
        file (System.sav): written exactly as a save is - the game's variables, its strings, the common events'
        own - with an empty database, which the search by shape has nothing to find in. So the sections before
        it are walked instead (crypt.wolf_state), and the walk has to end on a table count of zero with only
        the save's closing bytes after it."""
        from core.save_editor.crypt.wolf_state import before_database, locate
        at = before_database(self.plain, self._body_offset)
        if at is None:
            # A file version the walk does not know: the empty database is then where a save ends - a byte,
            # the count of zero, the two closing bytes - and what proves it is the variables found in front
            # of it by their shape.
            at = len(self.plain) - _EMPTY_DB_TAIL
            if at <= self._body_offset or locate(self.plain, self._body_offset, at, bare=True) is None:
                return None
        if at + 5 > len(self.plain):
            return None
        if struct.unpack_from("<I", self.plain, at + 1)[0] != 0 or len(self.plain) - (at + 5) > _TAIL_SLACK:
            return None
        self._parse_end = at + 5
        return (at, 0, [])

    @staticmethod
    def _names_fit(records, project) -> bool:
        """Whether *project* (the game's database) describes the tables of a save that holds a different
        number of them: nine in ten of the tables both have, with a row in the save, must have as many fields
        as the game gives names to. A game updated since the save was written passes; another game's does not."""
        fields = {}
        for rec in records:
            if rec["row"] == 0 and rec["field"] >= fields.get(rec["type"], 0):
                fields[rec["type"]] = rec["field"] + 1
        both = [t for t in fields if t < len(project)]
        same = sum(1 for t in both if fields[t] == len(project[t][1]))
        return bool(both) and same * 10 >= len(both) * 9

    def _label(self, project) -> None:
        self._types = project
        counts = Counter()
        for rec in self._records:
            t, r, f = rec["type"], rec["row"], rec["field"]
            if project and t < len(project):
                name, fields, rows = project[t]
                row = rows[r] if r < len(rows) and rows[r] else f"row {r}"
                field = fields[f] if f < len(fields) and fields[f] else f"field {f}"
                rec["label"] = f"{name or f'type {t}'} / {row} / {field}"
            else:
                rec["label"] = f"type {t} / row {r} / field {f}"
            counts[rec["label"]] += 1
        # Wolf reuses one name across a whole block of fields — a row of a
        # hundred resistances every one of which is called the same thing.
        # Labels have to come out unique: a held value is found again by its
        # label on every round, and an ambiguous one is skipped rather than
        # guessed at, which would quietly turn holding into nothing at all.
        # Only the repeats carry coordinates, so names that already read
        # clearly are left alone.
        for rec in self._records:
            if counts[rec["label"]] > 1:
                rec["label"] += f"  #{rec['type']}.{rec['row']}.{rec['field']}"

    # ── the values ───────────────────────────────────────────────────────────

    # ── the game's variables (the section before the database) ──────────────────────────────────────────────

    _FRONT = ("variables", "strings")

    def _read_state(self) -> None:
        """The game's variables, its strings and each map event's own variables (crypt.wolf_state), added
        after the database's values, which keep their places. Never fatal: a save whose section cannot be
        reached in a way that proves itself shows its database alone, as it always did."""
        try:
            from core.save_editor.crypt.wolf_state import locate, records
            found = locate(self.plain, self._body_offset, self._db_offset, bare=not self._type_count)
            if found is None:
                logger.info("Wolf save: the variables' section was not found; the database alone is shown")
                return
            extra = records(self.plain, found, self._encoding, self._system)
        except Exception as e:
            logger.debug(f"Wolf save: could not read the variables' section: {type(e).__name__}: {e}")
            return
        self._state = found
        taken = {rec["label"] for rec in self._records}
        for rec in extra:
            if rec["label"] in taken:          # (a database type of the same name: the label has to stay unique)
                rec["label"] += "  #var"
        self._records.extend(extra)
        logger.info(f"Wolf save: {len(extra)} variables read ({found['how']}, file version "
                    f"0x{found['version']:02x}, {found['commons']} common events)")

    def prepare_commons(self) -> None:
        """Read the game's names for the common events' variables now (find_common_names keeps them): the one
        slow part of show_commons, and one that touches nothing of this save - so it can be waited for on
        another thread than the one that paints."""
        if self._state and (self._where[0] or self._where[1]):
            find_common_names(*self._where)

    def common_room(self):
        """How many common events keep something in their own variables ({"events": n}): what show_commons
        would list. None when the save has no common events, or its variables were not reached."""
        if not self._state or not self._state.get("common_own"):
            return None
        try:
            from core.save_editor.crypt.wolf_state import common_events_set
            return {"events": len(common_events_set(self.plain, self._state))}
        except Exception:
            return None

    def show_commons(self, listed, keep=(), labels=()):
        """List the common events' own variables, or stop listing them. *listed* is True to choose what is
        worth a row (wolf_state.common_listing), the pairs an earlier reader of this save listed (so a second
        reading lists exactly the same, whatever was edited since), or None for none. Listed either way: the
        rows named by *labels*, and the values numbered in *keep* (an edit waiting on them, a value held).
        Returns the pairs listed, None when there are none."""
        from core.save_editor.crypt import wolf_state
        state = self._state
        if not state or not state.get("common_own"):
            self._commons_listed = None
            return None
        also = [self._records[i]["pair"] for i in keep
                if 0 <= i < len(self._records) and self._records[i].get("state") == "commons"]
        also += [pair for pair in map(wolf_state.common_pair, labels) if pair is not None]
        def names():
            # (read once a game, and only when a row is about to be named or chosen by its name)
            return find_common_names(*self._where) if (self._where[0] or self._where[1]) else None

        if listed is True:
            pairs = wolf_state.common_listing(self.plain, state, names(), also)
        elif listed:
            pairs = tuple(pair for pair in listed if wolf_state.common_valid(state, pair))
        else:
            pairs = tuple(sorted(pair for pair in set(also) if wolf_state.common_valid(state, pair)))
        new = [pair for pair in pairs if pair not in self._commons_recs]
        if new:
            names = names()
            taken = {rec["label"] for rec in self._records}
            for rec in wolf_state.common_records(self.plain, self._state, self._encoding, new, names):
                if rec["label"] in taken:
                    rec["label"] += "  #var"
                self._commons_recs[rec["pair"]] = rec
                self._records.append(rec)
        self._commons_listed = tuple(pair for pair in pairs if pair in self._commons_recs) or None
        return self._commons_listed

    def value_things(self) -> dict:
        """{value number: what an event calls it} for the game's variables: ("variables", n) for the normal
        variable n, ("spare", set, n) for one of a spare set, ("events", map, event, k) for a map event's own
        variable k - the names core.engines.wolf_links gives what the game's events test and set."""
        out = {}
        for i, rec in enumerate(self._records):
            state = rec.get("state")
            if state == "variables":
                out[i] = ("variables", rec["row"])
            elif state == "spare":
                out[i] = ("spare", rec["set"], rec["row"])
            elif state == "events":
                out[i] = ("events", rec["map"], rec["row"], rec["field"])
        return out

    def values(self) -> list:
        """(number, label, kind, value) of every value; the number is what set_value takes. The game's
        variables and strings are listed first, then the database, the spare variables and the map events'."""
        recs = self._records
        front = [i for i, rec in enumerate(recs) if rec.get("state") in self._FRONT]
        tables = [i for i, rec in enumerate(recs) if rec.get("state") is None]
        if self._grown:                      # (rows added to a table are listed in it: by type, then by row)
            tables.sort(key=lambda i: (recs[i]["type"], recs[i]["row"]))
        rest = [i for i, rec in enumerate(recs) if rec.get("state") not in self._FRONT
                and rec.get("state") not in (None, "commons")]
        if self._commons_listed:
            # (the common events' own variables last, when they are asked for: by event, then by variable)
            shown = {id(self._commons_recs[pair]) for pair in self._commons_listed}
            rest += sorted((i for i, rec in enumerate(recs) if id(rec) in shown),
                           key=lambda i: recs[i]["pair"])
        return [(i, recs[i]["label"], recs[i]["kind"], recs[i]["value"]) for i in front + tables + rest]

    def set_value(self, index: int, value) -> None:
        rec = self._records[index]
        if rec["kind"] == "int":
            rec["new"] = struct.pack("<i", int(value))
        else:
            raw = str(value).encode(self._encoding, errors="replace")
            # Wolf stores a length and the bytes, with the terminator counted.
            rec["new"] = struct.pack("<I", len(raw) + 1) + raw + b"\x00"
        rec["value"] = value

    def dump(self) -> bytes:
        """Splice the edits in, put the checksum right, and lock it again."""
        edits = [r for r in self._records if "new" in r]
        out = self.plain
        # Back to front, so an edit never moves an offset still to be used.
        for rec in sorted(edits, key=lambda r: r["offset"], reverse=True):
            o, n = rec["offset"], rec["length"]
            out = out[:o] + rec["new"] + out[o + n:]
        return encrypt(fix_checksum(out))


def loads(raw: bytes, save_path=None, on_tick=None, game_dir=None) -> WolfValues:
    """Read a Wolf save, using anything the game beside it - or, for a save kept elsewhere, the game at
    *game_dir* - can tell us.

    *on_tick*, when given, lets a caller stop the (registry.py-registered
    ``expensive``) database scan early — see WolfValues.load's own
    docstring for why that matters.
    """
    save = WolfValues()
    save._where = (save_path, game_dir)
    save._system = find_system(save_path, game_dir) if (save_path or game_dir) else None
    save.load(raw, find_project(save_path, game_dir) if (save_path or game_dir) else None,
              on_tick=on_tick)
    return save
