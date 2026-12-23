"""The game's variables in a Wolf RPG save: the section that comes before its database.

A decrypted save is a start byte, the game's name, a file version and then seven sections. The last but one is
the variable database ``crypt.wolf`` reads. The third holds what an event calls a variable:

    u32   a stamp
    u32   maps;    per map: u32 events; per event: u8 n (0-10), n x i32   - each map event's own variables
    u32   groups (10); per group: u32 n, n x i32        - the normal variables, then the spare sets 1 to 9
    u32   strings; each: u32 length, the bytes          - the string variables
    u32   common events; each: u8 n (100), n x i32      - a common event's own variables
    u32   common events; each: u8 n (5), n x strings    - and its own strings

The layout of every section is the one worked out in WolfSave (Sinflower, MIT licence), which this module was
checked against on real saves: it is reached in one of two ways, and whichever is used has to prove itself.

  * By walking sections one and two field by field, for the file versions whose fields are known (up to 0x8E,
    Wolf RPG 3.2). The proof: the walk goes on through sections four and five and must end exactly where the
    database starts - a place ``crypt.wolf`` finds on its own, by the database's shape.
  * By shape, for a newer file. The common events' block cannot be mistaken - N times a byte 100 and a hundred
    numbers, then the same N again, each a byte 5 and five strings. The groups and strings are the block that
    ends exactly where it starts, and the maps the block that ends exactly where the groups start.

A common event's own variables are mostly its scratch space - two hundred thousand of them in a large game -
so they are listed only when asked for (common_listing, common_records), and then only what says something:
the events with anything set, and of those the variables the game names or that are not zero. Everything here
is a number or a text at a known place, so an edit is spliced in like one of the database's (WolfValues.dump);
nothing is added or removed.
"""
import logging
import struct

logger = logging.getLogger(__name__)

_START = 0x19
_WALKED_UP_TO = 0x8E           # (the newest file version whose first two sections are known field by field)
_WIDE_STRINGS_FROM = 0x6F      # (a string's length is four bytes from this version, two before)
_GROUPS = 10                   # the normal variables and nine spare sets
_OWN_MAX = 10                  # a map event has ten variables of its own
_COMMON_OWN, _COMMON_TEXTS = 100, 5
_COMMON_FIRST_TEXT = 5         # an event's variables 5 to 9 are its five texts; the numbers there are not used
_MAX_MAPS, _MAX_EVENTS, _MAX_COUNT, _MAX_TEXT = 9999, 100_000, 1_000_000, 1 << 24
_SHAPE_WINDOW = 4 << 20        # how far back from the common events' block the other two are looked for

# The names of what this section holds are rows of the game's system database, by the type's place in it
# (the editor's own schema: a game may rename a type, it cannot move it).
SYS_MAPS, SYS_STRINGS, SYS_VARIABLES = 0, 4, 14


class _Stop(Exception):
    pass


class _Walker:
    def __init__(self, data: bytes, at: int):
        self.d, self.o = data, at

    def need(self, n: int) -> None:
        if n < 0 or self.o + n > len(self.d):
            raise _Stop("past the end")

    def skip(self, n: int) -> None:
        self.need(n)
        self.o += n

    def u8(self) -> int:
        self.need(1)
        self.o += 1
        return self.d[self.o - 1]

    def u16(self) -> int:
        self.need(2)
        self.o += 2
        return struct.unpack_from("<H", self.d, self.o - 2)[0]

    def u32(self) -> int:
        self.need(4)
        self.o += 4
        return struct.unpack_from("<I", self.d, self.o - 4)[0]

    def i32(self) -> int:
        self.need(4)
        self.o += 4
        return struct.unpack_from("<i", self.d, self.o - 4)[0]

    def text(self, width: int) -> tuple:
        """(where its length is written, its whole size) of a length and that many bytes."""
        at = self.o
        n = self.u16() if width == 2 else self.u32()
        if n > _MAX_TEXT:
            raise _Stop("text length")
        self.skip(n)
        return at, self.o - at

    def counted(self, size: int = 4) -> None:
        """A count (when positive) of things *size* bytes each."""
        n = self.i32()
        if n > 0:
            self.skip(size * n)


# ── sections one, two, four and five: walked only to get past them ───────────────────────────────────────────

def _route(w: _Walker) -> None:
    w.skip(6)
    n = w.u32()
    if n > 0x10000:
        raise _Stop("route length")
    for _ in range(n):
        w.u8()
        w.skip(4 * w.u8())
        w.skip(w.u8())


def _event(w: _Walker, ver: int) -> None:
    """One event as it stands on the map (the hero is one too)."""
    w.skip(21)
    w.text(2)
    w.skip(10)
    _route(w)
    _route(w)
    w.skip(15)
    w.counted()
    if ver >= 0x70:
        w.skip(2)
    if ver >= 0x73:
        w.skip(16)
    if ver >= 0x78:
        w.skip(4)
    if ver >= 0x85:
        w.skip(12)
    if ver >= 0x8A:
        n = w.u16()
        if n < 0x8000:
            for _ in range(n):
                w.text(2)
        w.skip(13)
    if ver >= 0x8B:
        w.skip(4)
    if ver >= 0x8C:
        w.skip(4)


def _section1(w: _Walker, ver: int) -> None:
    w.skip(12)
    if ver >= 0x69:
        width, height = w.u32(), w.u32()
        if w.i32() != -1:                      # (the map's three layers, when the save carries them)
            w.o -= 4
            if width > _MAX_COUNT or height > _MAX_COUNT:
                raise _Stop("map size")
            w.skip(12 * width * height)
    w.text(4)
    for _ in range(31 if ver >= 0x8A else 15 if ver >= 0x73 else 7):
        w.text(4)
    w.counted(4 if ver >= 0x64 else 1)
    n = w.i32()
    if n > _MAX_EVENTS:
        raise _Stop("events on the map")
    for _ in range(max(n, 0)):
        _event(w, ver)
    if ver >= 0x72:
        w.skip(44)
    w.counted()


def _section2(w: _Walker, ver: int) -> None:
    w.skip(162)
    if ver <= 96:
        w.skip(4)
    w.skip(4)
    if ver >= 98:
        w.skip(8)
    if ver >= 100:
        w.skip(9)
        for _ in range(max(w.i32(), 0)):
            w.text(4)
        w.counted()
        w.skip(20)
    if ver >= 101:
        w.skip(24)
    if ver >= 102:
        w.skip(2)
    if ver >= 103:
        w.text(2)
        w.text(2)
    if ver >= 104:
        w.skip(4)
    if ver >= 106:
        w.skip(12)
    if ver >= 108:
        w.text(2)
        w.skip(12)
        w.text(2)
        w.skip(12)
    if ver >= 109:
        w.text(2)
        w.text(2)
        w.skip(1)
    if ver >= 110:
        w.skip(1)
    if ver >= 119:
        w.text(2)
        w.text(2)
        w.text(2)
    for since, size in ((121, 4), (122, 4), (124, 4), (126, 4), (128, 4), (129, 8), (130, 4), (131, 4),
                        (132, 16), (134, 1), (136, 1), (137, 112)):
        if ver >= since:
            w.skip(size)
    if ver >= 0x8A:
        w.skip(16)
        w.text(4)
        for _ in range(max(w.i32(), 0)):
            w.text(4)
    if ver >= 0x8D:
        w.skip(14 + 0x100 + 2)
    if ver >= 0x8E:
        w.skip(4)


def _section4(w: _Walker, ver: int) -> None:
    _event(w, ver)
    n = w.u32()
    if n > _MAX_EVENTS:
        raise _Stop("followers")
    for _ in range(n):
        _event(w, ver)
    w.skip(2)
    w.counted()
    if ver >= 0x8A:
        w.counted(8)


def _picture(w: _Walker, ver: int) -> None:
    w.skip(10)
    w.text(2)
    w.skip(72)
    if ver >= 0x69:
        w.skip(72)
    if ver >= 0x6B:
        w.skip(1)
    if ver >= 0x72:
        w.skip(34)
    if ver >= 0x73:
        w.skip(40 + (20 if ver >= 0x74 else 0) + (24 if ver >= 0x75 else 0))
    if ver >= 0x76:
        w.skip(12)
    if ver < 0x81:
        return
    w.skip(84)
    if ver >= 0x87:
        w.skip(20)
    if ver >= 0x89:
        for _ in range(max(w.i32(), 0)):
            w.counted()
        w.skip(28)


def _section5(w: _Walker, ver: int) -> None:
    n = w.u16()
    if not n & 0x8000:
        for _ in range(n):
            _picture(w, ver)


# ── section three ────────────────────────────────────────────────────────────────────────────────────────────

def _maps(w: _Walker) -> list:
    """[[(where its numbers start, how many)] per event] per map, the walker left after the last one."""
    w.u32()                                    # (a stamp)
    n = w.u32()
    if n > _MAX_MAPS:
        raise _Stop("maps")
    maps = []
    for _ in range(n):
        events = w.u32()
        if events > _MAX_EVENTS:
            raise _Stop("events")
        own = []
        for _ in range(events):
            count = w.u8()
            if count > _OWN_MAX:
                raise _Stop("an event's variables")
            own.append((w.o, count))
            w.skip(4 * count)
        maps.append(own)
    return maps


def _groups(w: _Walker, ver: int) -> tuple:
    """([(where its numbers start, how many)] per group, [(where, size)] per string)."""
    n = w.u32()
    if n > _MAX_MAPS:
        raise _Stop("groups")
    groups = []
    for _ in range(n):
        count = w.u32()
        if count > _MAX_COUNT:
            raise _Stop("a group's size")
        groups.append((w.o, count))
        w.skip(4 * count)
    n = w.u32()
    if n > _MAX_COUNT:
        raise _Stop("strings")
    width = 4 if ver >= _WIDE_STRINGS_FROM else 2
    return groups, [w.text(width) for _ in range(n)]


def _commons(w: _Walker, ver: int, keep: "list | None" = None) -> int:
    """Past the common events' own variables and strings; how many common events there are. *keep*, when
    given, gets (where its numbers start, how many, [(where, size)] per text) for each."""
    n = w.u32()
    if n > 10000:
        raise _Stop("common events")
    numbers = []
    for _ in range(n):
        count = w.u8()
        numbers.append((w.o, count))
        w.skip(4 * count)
    m = w.u32()
    if m > 10000 or m != n:
        raise _Stop("common events' strings")
    width = 4 if ver >= _WIDE_STRINGS_FROM else 2
    for e in range(m):
        texts = [w.text(width) for _ in range(w.u8())]
        if keep is not None:
            keep.append(numbers[e] + (texts,))
    return n


def _head(plain: bytes, body: int):
    """(the file version, where section one starts) or None."""
    try:
        w = _Walker(plain, body)
        if w.u8() != _START:
            return None
        w.text(2)                              # (the game's name)
        return w.u16(), w.o
    except _Stop:
        return None


def _by_walk(plain: bytes, at: int, ver: int, db_offset: int):
    w = _Walker(plain, at)
    try:
        _section1(w, ver)
        _section2(w, ver)
        maps = _maps(w)
        groups, strings = _groups(w, ver)
        own = []
        commons = _commons(w, ver, own)
        _section4(w, ver)
        _section5(w, ver)
    except (_Stop, struct.error):
        return None
    if w.o != db_offset:
        return None                            # (not proved: the walk has to land on the database)
    return {"maps": maps, "groups": groups, "strings": strings, "commons": commons, "common_own": own,
            "how": "walk"}


def _common_block(plain: bytes, lo: int, hi: int):
    """(where the common events' count is, where their block ends) for the one block of the shape in
    plain[lo:hi], or None when there is none or more than one."""
    stride = 1 + 4 * _COMMON_OWN
    mark = bytes([_COMMON_OWN])
    found = []
    for r in range(stride):
        column = plain[lo + r:hi:stride]
        i = column.find(mark * 4)
        while i >= 0:
            j = i
            while j < len(column) and column[j] == _COMMON_OWN:
                j += 1
            for k in range(i, j):              # (a run may start by chance before the block does)
                first = lo + r + stride * k
                if first < lo + 4:
                    continue
                n = struct.unpack_from("<I", plain, first - 4)[0]
                if not 4 <= n <= j - k:
                    continue
                try:
                    w = _Walker(plain, first - 4)
                    _commons(w, _WIDE_STRINGS_FROM)
                except (_Stop, struct.error):
                    continue
                if w.o <= hi and plain[first + stride * n + 4] == _COMMON_TEXTS:
                    found.append((first - 4, w.o))
            i = column.find(mark * 4, j)
    found = sorted(set(found))
    return found[0] if len(found) == 1 else None


def _by_shape(plain: bytes, body: int, db_offset: int, ver: int, bare: bool = False):
    if ver < _WIDE_STRINGS_FROM:
        return None
    block = _common_block(plain, body, db_offset)
    if block is None:
        return None
    commons_at = block[0]
    lo = max(body, commons_at - _SHAPE_WINDOW)
    # The groups and the strings: the block that starts with the count of groups and ends exactly where the
    # common events start. Looked for from the far end, so the first that fits is the whole of it.
    needle = struct.pack("<I", _GROUPS)
    groups_at, groups, strings = -1, None, None
    at = plain.find(needle, lo, commons_at)
    while at >= 0:
        try:
            w = _Walker(plain, at)
            got = _groups(w, ver)
            if w.o == commons_at and len(got[0]) == _GROUPS:
                groups_at, (groups, strings) = at, got
                break
        except (_Stop, struct.error):
            pass
        at = plain.find(needle, at + 1, commons_at)
    if groups is None:
        return None
    # The maps: the block that ends exactly where the groups start - the earliest start that does, since
    # what is left of the real block after one of its own maps reads as a (shorter) block too.
    maps = None
    unpack = struct.unpack_from
    for at in range(max(body, groups_at - _SHAPE_WINDOW), groups_at - 7):
        if unpack("<I", plain, at + 4)[0] > _MAX_MAPS:
            continue
        try:
            w = _Walker(plain, at)
            got = _maps(w)
        except (_Stop, struct.error):
            continue
        if w.o == groups_at and got:
            maps = got
            break
    if maps is None and bare and groups_at - 4 >= body and unpack("<I", plain, groups_at - 4)[0] == 0:
        maps = []                              # (the game's system file: a save that was on no map)
    if maps is None:
        return None
    own = []
    try:
        _commons(_Walker(plain, commons_at), ver, own)
    except (_Stop, struct.error):
        own = []
    return {"maps": maps, "groups": groups, "strings": strings,
            "commons": struct.unpack_from("<I", plain, commons_at)[0], "common_own": own, "how": "shape"}


def before_database(plain: bytes, body: int):
    """Where the database of the decrypted save *plain* has to start, reached by walking every section before
    it; None for a file version the walk does not know, or a file it does not get through. For the one save
    whose database cannot be found by its shape: the game's system file, a save with no table in it."""
    head = _head(plain, body)
    if head is None or head[0] > _WALKED_UP_TO:
        return None
    ver, at = head
    w = _Walker(plain, at)
    try:
        _section1(w, ver)
        _section2(w, ver)
        _maps(w)
        _groups(w, ver)
        _commons(w, ver)
        _section4(w, ver)
        _section5(w, ver)
    except (_Stop, struct.error):
        return None
    return w.o


def locate(plain: bytes, body: int, db_offset: int, bare: bool = False):
    """Where the game's variables are in the decrypted save *plain* (its start byte at *body*, its database at
    *db_offset*): {"maps": [[(offset, count)] per event] per map, "groups": [(offset, count)] x 10, "strings":
    [(offset, size)], "commons": how many common events, "common_own": [(offset, count, [(offset, size)])] per
    common event, "how": "walk" | "shape"}, or None when neither way proves itself. *bare* is for the game's
    system file, which is on no map: found by shape, it may have no map events at all."""
    head = _head(plain, body)
    if head is None or db_offset <= head[1]:
        return None
    ver, at = head
    found = _by_walk(plain, at, ver, db_offset) if ver <= _WALKED_UP_TO else None
    if found is None:
        found = _by_shape(plain, body, db_offset, ver, bare)
    if found is not None:
        found["version"] = ver
    return found


def _name(system, kind: int, index: int) -> str:
    try:
        rows = system[kind][2]
        return (rows[index] or "").strip() if index < len(rows) else ""
    except (IndexError, TypeError):
        return ""


def records(plain: bytes, found: dict, encoding: str, system=None) -> list:
    """The values of locate()'s answer as WolfValues records ({"label", "kind", "value", "offset", "length",
    "state"}), named from the game's system database *system* (crypt.wolf.read_project's types) when it was
    found: the normal variables and the strings first, then the spare sets, then the map events' own."""
    out = []
    width = 4 if found["version"] >= _WIDE_STRINGS_FROM else 2

    def numbers(state, group, set_number, at, count):
        values = struct.unpack_from(f"<{count}i", plain, at) if count else ()
        for i, value in enumerate(values):
            name = _name(system, SYS_VARIABLES + set_number, i)
            out.append({"label": f"{group} / {i}" + (f" / {name}" if name else ""), "kind": "int", "value": value,
                        "offset": at + 4 * i, "length": 4, "state": state, "type": -1, "row": i, "field": 0,
                        "set": set_number})

    groups = found["groups"]
    if groups:
        numbers("variables", "Variables", 0, *groups[0])
    if width == 4:                             # (a two-byte length is not what set_value writes: left alone)
        for i, (at, size) in enumerate(found["strings"]):
            raw = plain[at + 4:at + size]
            name = _name(system, SYS_STRINGS, i)
            out.append({"label": f"Strings / {i}" + (f" / {name}" if name else ""), "kind": "str",
                        "value": raw.rstrip(b"\x00").decode(encoding, errors="replace"),
                        "offset": at, "length": size, "state": "strings", "type": -1, "row": i, "field": 0})
    for g, (at, count) in enumerate(groups[1:], 1):
        numbers("spare", f"Spare variables {g}", g, at, count)
    for m, events in enumerate(found["maps"]):
        if not any(count for _at, count in events):
            continue
        name = _name(system, SYS_MAPS, m)
        where = f"Map events / {m}" + (f" {name}" if name else "")
        for e, (at, count) in enumerate(events):
            values = struct.unpack_from(f"<{count}i", plain, at) if count else ()
            for k, value in enumerate(values):
                out.append({"label": f"{where} / event {e} / {k}", "kind": "int", "value": value,
                            "offset": at + 4 * k, "length": 4, "state": "events", "type": -1, "row": e, "field": k,
                            "map": m})
    return out


# ── the common events' own variables: listed on request ─────────────────────────────────────────────────────

def _text_set(plain: bytes, at: int, size: int, width: int) -> bool:
    return bool(plain[at + width:at + size].strip(b"\x00"))


def common_events_set(plain: bytes, found: dict) -> list:
    """The numbers of the common events that keep anything at all: a number that is not zero, a text that is
    not empty."""
    width = 4 if found["version"] >= _WIDE_STRINGS_FROM else 2
    out = []
    for e, (at, count, texts) in enumerate(found.get("common_own") or ()):
        if plain[at:at + 4 * count].strip(b"\x00") or any(_text_set(plain, a, n, width) for a, n in texts):
            out.append(e)
    return out


def common_valid(found: dict, pair) -> bool:
    """Whether (event, variable) is something a save of this layout keeps and this module can write."""
    own = found.get("common_own") or ()
    try:
        e, k = pair
    except (TypeError, ValueError):
        return False
    if not (0 <= e < len(own) and 0 <= k < own[e][1]):
        return False
    if _COMMON_FIRST_TEXT <= k < _COMMON_FIRST_TEXT + _COMMON_TEXTS:
        return found["version"] >= _WIDE_STRINGS_FROM and k - _COMMON_FIRST_TEXT < len(own[e][2])
    return True


def common_listing(plain: bytes, found: dict, names=None, also=()) -> tuple:
    """Which of the common events' own variables are worth a row: ((event, variable), ...). Of the events with
    anything set (common_events_set), the variables that are not zero and the ones the game gives a name
    (*names*: {event: (its name, [its variables' names])}, from the game's common events) - every one of them
    when that event's names are not known. Variables 5 to 9 are the event's texts. *also* are pairs to list
    whatever they hold."""
    width = 4 if found["version"] >= _WIDE_STRINGS_FROM else 2
    own = found.get("common_own") or ()
    out = []
    for e in common_events_set(plain, found):
        at, count, texts = own[e]
        known = (names or {}).get(e)
        called = known[1] if known else None
        values = struct.unpack_from(f"<{count}i", plain, at) if count else ()
        for k, value in enumerate(values):
            if _COMMON_FIRST_TEXT <= k < _COMMON_FIRST_TEXT + _COMMON_TEXTS:
                j = k - _COMMON_FIRST_TEXT
                if width != 4 or j >= len(texts):      # (a two-byte length is not what set_value writes)
                    continue
                if called is None or (k < len(called) and called[k].strip()) or _text_set(plain, *texts[j], width):
                    out.append((e, k))
            elif value or called is None or (k < len(called) and called[k].strip()):
                out.append((e, k))
    listed = set(out)
    more = [pair for pair in dict.fromkeys(also) if pair not in listed and common_valid(found, pair)]
    return tuple(sorted(out + more)) if more else tuple(out)


def common_records(plain: bytes, found: dict, encoding: str, pairs, names=None) -> list:
    """The records (see records) of the common events' own variables *pairs* ((event, variable), ...), each
    with its "pair"; labelled "Common events / 12 its name / 3 the variable's name"."""
    own = found.get("common_own") or ()
    out = []
    for e, k in pairs:
        at, count, texts = own[e]
        known = (names or {}).get(e)
        # (a name never holds the label's own separator: common_pair reads the two numbers back from it)
        event = (known[0] or "").strip().replace(" / ", "/") if known else ""
        name = (known[1][k] or "").strip().replace(" / ", "/") if known and k < len(known[1]) else ""
        label = f"Common events / {e}" + (f" {event}" if event else "") + f" / {k}" + (f" {name}" if name else "")
        if _COMMON_FIRST_TEXT <= k < _COMMON_FIRST_TEXT + _COMMON_TEXTS:
            where, size = texts[k - _COMMON_FIRST_TEXT]
            raw = plain[where + 4:where + size]
            out.append({"label": label, "kind": "str", "value": raw.rstrip(b"\x00").decode(encoding, errors="replace"),
                        "offset": where, "length": size, "state": "commons", "type": -1, "row": e, "field": k,
                        "pair": (e, k)})
        else:
            out.append({"label": label, "kind": "int", "value": struct.unpack_from("<i", plain, at + 4 * k)[0],
                        "offset": at + 4 * k, "length": 4, "state": "commons", "type": -1, "row": e, "field": k,
                        "pair": (e, k)})
    return out


def common_pair(label: str):
    """(event, variable) of a label common_records wrote, or None."""
    parts = label.split(" / ")
    if len(parts) != 3 or parts[0] != "Common events":
        return None
    try:
        return int(parts[1].split(" ", 1)[0]), int(parts[2].split(" ", 1)[0])
    except ValueError:
        return None
