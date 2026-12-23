"""RPG Maker 2000 / 2003 save files (``.lsd``), the LCF chunk format.

Built from liblcf (github.com/EasyRPG/liblcf), which is the reference for this
format: the chunk identifiers below are its generated tables, not guesses.

An LCF file is a length-prefixed name followed by a stream of chunks — an id,
a length, and that many bytes — where some chunks are themselves streams of
chunks. Every chunk is kept as the bytes it arrived as; only the ones worth
editing are decoded. Rebuilding therefore reproduces the file exactly, and a
chunk this reader does not understand cannot be damaged by one it does.

Checked against a real game's save (2026-12): it is what showed the variables
are four-byte integers (liblcf: std::vector<int32_t>), not packed ones - a
mistake a byte-exact round trip cannot catch, since packed integers re-encode
to the same bytes; editing one would have shifted every variable after it.
"""
import logging
import struct

logger = logging.getLogger(__name__)

HEADER = b"LcfSaveData"

# Top level (liblcf: ChunkSave).
SAVE_SYSTEM = 0x65
SAVE_ACTORS = 0x6C
SAVE_INVENTORY = 0x6D

# One actor of the actors chunk (liblcf: ChunkSaveActor), an array entry: what a hero is NOW. Level, experience
# and HP / SP are there once the hero has been in the party (liblcf leaves them out at -1, "as the database has
# it" - not offered then, there is no number to show); the four bonuses to attack, defence, spirit and agility are
# left out at 0, and offered all the same, like the gold.
ACTOR_NAMED = {
    0x1F: "level",
    0x20: "exp",
    0x47: "hp",
    0x48: "sp",
    0x21: "max_hp_mod",
    0x22: "max_sp_mod",
    0x29: "attack_mod",
    0x2A: "defense_mod",
    0x2B: "spirit_mod",
    0x2C: "agility_mod",
}
ACTOR_ZERO_DEFAULT = (0x29, 0x2A, 0x2B, 0x2C)

# Inside the system chunk (liblcf: ChunkSaveSystem).
SYS_SWITCHES_SIZE = 0x1F
SYS_SWITCHES = 0x20
SYS_VARIABLES_SIZE = 0x21
SYS_VARIABLES = 0x22
SYS_SAVE_COUNT = 0x83

# Inside the inventory chunk (liblcf: ChunkSaveInventory). These are the
# numbers anyone actually opens a save editor to change.
INV_PARTY = 0x02               # who is in the party: actor ids, 16-bit little-endian each
INV_ITEM_SIZE = 0x0B           # how many kinds of item the party carries
INV_ITEM_IDS = 0x0C            # their ids, 16-bit little-endian each
INV_ITEM_COUNTS = 0x0D         # how many of each, a byte each (the engine's most is 99)
INV_ITEM_USAGE = 0x0E          # uses left of each, a byte each
INV_GOLD = 0x15
INV_NAMED = {
    0x15: "gold",
    0x17: "timer1_frames",
    0x1B: "timer2_frames",
    0x20: "battles",
    0x21: "defeats",
    0x22: "escapes",
    0x23: "victories",
    0x29: "turns",
    0x2A: "steps",
}


class LcfError(Exception):
    pass


def read_int(data: bytes, pos: int):
    """liblcf's packed integer: 7 bits per byte, big-endian, high bit set on
    every byte but the last."""
    value = 0
    for _ in range(5):
        if pos >= len(data):
            raise LcfError("truncated LCF integer")
        b = data[pos]
        pos += 1
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            return value, pos
    raise LcfError("LCF integer too long")


def write_int(value: int) -> bytes:
    """The same encoding, and the same treatment of negatives: liblcf writes
    the value as unsigned 32-bit, so -1 becomes five bytes rather than an
    error."""
    v = value & 0xFFFFFFFF
    out = bytearray()
    for i in range(28, -1, -7):
        if v >= (1 << i) or i == 0:
            out.append(((v >> i) & 0x7F) | (0x80 if i > 0 else 0))
    return bytes(out)


def read_chunks(data: bytes):
    """((id, payload)…, terminated) for a chunk stream.

    Whether a stream ends with an explicit zero chunk or simply with its
    parent's length is RECORDED rather than assumed: re-emitting it the other
    way changes the file by a byte, which is the difference between a save
    that rebuilds exactly and one this reader would then refuse to write.
    """
    out = []
    pos = 0
    terminated = False
    while pos < len(data):
        cid, pos = read_int(data, pos)
        if cid == 0:
            terminated = True
            break
        size, pos = read_int(data, pos)
        if pos + size > len(data):
            raise LcfError("chunk runs past the end of the file")
        out.append((cid, data[pos:pos + size]))
        pos += size
    return out, terminated


def write_chunks(chunks: list, terminate: bool = True) -> bytes:
    out = bytearray()
    for cid, payload in chunks:
        out += write_int(cid)
        out += write_int(len(payload))
        out += payload
    if terminate:
        out += write_int(0)
    return bytes(out)


class LsdSave:
    """One .lsd, decoded far enough to edit the numbers in it.

    A value finds its bytes by the chunk's ID, not its place: a chunk liblcf leaves out while it holds its default
    (the gold, at 0) is put in when it is given another, and the chunks after it do not move under the others."""

    def __init__(self):
        self._header = b""
        self._chunks = []            # top level, in order
        self._terminated = True      # did the top-level stream end with a 0?
        self._values = []            # dicts describing each editable value

    # ── reading ──────────────────────────────────────────────────────────────

    def load(self, data: bytes) -> None:
        length, pos = read_int(data, 0)
        name = data[pos:pos + length]
        if name != HEADER:
            raise LcfError("not an RPG Maker 2000/2003 save")
        self._header = data[:pos + length]
        self._chunks, self._terminated = read_chunks(data[pos + length:])
        self._values = self._collect()
        if not self._values:
            raise LcfError("no editable values found")

    def _items(self, subs: dict):
        """[(id, count)] of the party's items, or None when the four lists do not agree (then they are not offered)."""
        ids_raw = subs.get(INV_ITEM_IDS, b"")
        counts = subs.get(INV_ITEM_COUNTS, b"")
        if len(ids_raw) % 2 or len(ids_raw) // 2 != len(counts):
            return None
        usage = subs.get(INV_ITEM_USAGE)
        if usage is not None and len(usage) != len(counts):
            return None
        size = subs.get(INV_ITEM_SIZE)
        if size is not None:
            try:
                if read_int(size, 0)[0] != len(counts):
                    return None
            except LcfError:
                return None
        ids = struct.unpack(f"<{len(counts)}H", ids_raw) if counts else ()
        return list(zip(ids, counts))

    @staticmethod
    def _actors(payload: bytes):
        """[(actor id, [(field id, bytes)])] of the actors chunk, or None when it does not write back to the very
        bytes it was read from (then its values are not offered: nothing of it is touched)."""
        try:
            entries = _read_array_ordered(payload)
        except (LcfError, IndexError):
            return None
        return entries if _write_array(entries) == payload else None

    def party(self) -> list:
        """The ids of the actors in the party, in its order ([] when the save does not say)."""
        at = self._inventory_at()
        if at is None:
            return []
        raw = dict(read_chunks(self._chunks[at][1])[0]).get(INV_PARTY, b"")
        return list(struct.unpack(f"<{len(raw) // 2}h", raw[:len(raw) // 2 * 2]))

    def _collect(self) -> list:
        out = []
        for i, (cid, payload) in enumerate(self._chunks):
            if cid == SAVE_INVENTORY:
                subs = dict(read_chunks(payload)[0])
                for item_id, count in self._items(subs) or ():
                    out.append({"kind": "int", "name": f"items.{item_id}",
                                "where": ("items", i, item_id), "value": count})
                for sub, name in INV_NAMED.items():
                    if sub not in subs and sub != INV_GOLD:
                        continue          # (left out at its default; the gold is offered all the same)
                    try:
                        value = read_int(subs[sub], 0)[0] if sub in subs else 0
                    except LcfError:
                        continue
                    out.append({"kind": "int", "name": name, "where": ("inventory", i, sub), "value": value})
            elif cid == SAVE_ACTORS:
                for actor_id, subs in self._actors(payload) or ():
                    got = dict(subs)
                    for sub, name in ACTOR_NAMED.items():
                        if sub not in got and sub not in ACTOR_ZERO_DEFAULT:
                            continue
                        try:
                            value = _signed(read_int(got[sub], 0)[0]) if sub in got else 0
                        except LcfError:
                            continue
                        out.append({"kind": "int", "name": f"actor {actor_id}.{name}",
                                    "where": ("actors", i, actor_id, sub), "value": value})
            elif cid == SAVE_SYSTEM:
                subs = dict(read_chunks(payload)[0])
                raw = subs.get(SYS_VARIABLES)
                if raw is not None and len(raw) % 4 == 0:
                    for k, v in enumerate(struct.unpack(f"<{len(raw) // 4}i", raw)):
                        out.append({"kind": "int", "name": f"variable {k + 1}",
                                    "where": ("variables", i, SYS_VARIABLES, k), "value": v})
                raw = subs.get(SYS_SWITCHES)
                if raw is not None:
                    for k, v in enumerate(raw):
                        out.append({"kind": "bool", "name": f"switch {k + 1}",
                                    "where": ("switches", i, SYS_SWITCHES, k), "value": bool(v)})
                if SYS_SAVE_COUNT in subs:
                    try:
                        value = read_int(subs[SYS_SAVE_COUNT], 0)[0]
                    except LcfError:
                        value = None
                    if value is not None:
                        out.append({"kind": "int", "name": "save count",
                                    "where": ("system", i, SYS_SAVE_COUNT), "value": value})
        return out

    # ── the values ───────────────────────────────────────────────────────────

    def values(self) -> list:
        """(where, name, kind, value) for every value: *where* says which value it is - the same after an item is
        added before it, which a place in this list would not (an edit queued with an add would land on another)."""
        return [(v["where"], v["name"], v["kind"], v["value"]) for v in self._values]

    def groups(self) -> list:
        """What each value IS — a switch, a variable, an inventory count, the
        save's own bookkeeping — in the same order as ``values``.

        The reader already knows this, because it is how it finds a value
        again to write it. Handing it out lets the editor show the switches
        apart from the variables instead of one undivided list.
        """
        return [v["where"][0] for v in self._values]

    def _subs(self, at: int):
        cid, payload = self._chunks[at]
        subs, terminated = read_chunks(payload)
        return cid, subs, terminated

    def _put(self, at: int, cid: int, subs: list, terminated: bool) -> None:
        self._chunks[at] = (cid, write_chunks(subs, terminated))

    @staticmethod
    def _set_sub(subs: list, sub_id: int, raw: bytes) -> None:
        """*sub_id*'s payload is *raw*: replaced where it is, or put in before the first chunk with a higher id."""
        for n, (sid, _old) in enumerate(subs):
            if sid == sub_id:
                subs[n] = (sub_id, raw)
                return
        at = next((n for n, (sid, _r) in enumerate(subs) if sid > sub_id), len(subs))
        subs.insert(at, (sub_id, raw))

    def set_value(self, where, value) -> None:
        """*where*: a value's first item from values() (an index into it is still taken)."""
        if isinstance(where, int):
            v = self._values[where]
        else:
            v = next((x for x in self._values if x["where"] == tuple(where)), None)
            if v is None:
                raise LcfError("no such value in this save")
        where = v["where"]
        kind = where[0]
        if kind == "actors":
            if not -(1 << 31) <= int(value) < (1 << 31):
                raise LcfError("an actor's value is a 32-bit number")
            cid, payload = self._chunks[where[1]]
            entries = self._actors(payload)
            subs = next((s for ident, s in entries or () if ident == where[2]), None)
            if subs is None:
                raise LcfError("no such actor in this save")
            self._set_sub(subs, where[3], write_int(int(value)))
            self._chunks[where[1]] = (cid, _write_array(entries))
            v["value"] = value
            return
        cid, subs, terminated = self._subs(where[1])
        got = dict(subs)

        if kind in ("inventory", "system"):
            self._set_sub(subs, where[2], write_int(int(value)))
        elif kind == "variables":
            raw = got[where[2]]
            arr = list(struct.unpack(f"<{len(raw) // 4}i", raw))
            if not -(1 << 31) <= int(value) < (1 << 31):
                raise LcfError("a variable is a 32-bit number")
            arr[where[3]] = int(value)
            self._set_sub(subs, where[2], struct.pack(f"<{len(arr)}i", *arr))
        elif kind == "items":
            if not 0 <= int(value) <= 99:
                raise LcfError("an item's count is 0 to 99")
            items = self._items(got)
            n = [i for i, _c in items].index(where[2])
            counts = bytearray(got[INV_ITEM_COUNTS])
            counts[n] = int(value)
            self._set_sub(subs, INV_ITEM_COUNTS, bytes(counts))
        else:                                   # switches
            buf = bytearray(got[where[2]])
            buf[where[3]] = 1 if value else 0
            self._set_sub(subs, where[2], bytes(buf))

        self._put(where[1], cid, subs, terminated)
        v["value"] = value

    # ── the party's items: one more, or one taken back ───────────────────────

    def _inventory_at(self):
        return next((i for i, (cid, _p) in enumerate(self._chunks) if cid == SAVE_INVENTORY), None)

    def item_ids(self):
        """The ids of the items the party carries, or None when its lists cannot be read (nothing is added then)."""
        at = self._inventory_at()
        if at is None:
            return None
        items = self._items(dict(self._subs(at)[1]))
        return None if items is None else [i for i, _c in items]

    def add_item(self, item_id: int, count: int) -> None:
        """One more kind of item in the party's bag, as the engine keeps it: its id, its count, its uses (none
        spent), and the number of kinds one higher."""
        at = self._inventory_at()
        if at is None:
            raise LcfError("this save has no inventory")
        cid, subs, terminated = self._subs(at)
        got = dict(subs)
        items = self._items(got)
        if items is None:
            raise LcfError("the party's items could not be read")
        if not 1 <= int(item_id) <= 0xFFFF or not 1 <= int(count) <= 99:
            raise LcfError("an item is 1 to 65535, its count 1 to 99")
        if any(i == int(item_id) for i, _c in items):
            raise LcfError("the party carries it already")
        ids = got.get(INV_ITEM_IDS, b"") + struct.pack("<H", int(item_id))
        counts = got.get(INV_ITEM_COUNTS, b"") + bytes([int(count)])
        usage = got.get(INV_ITEM_USAGE, b"") + b"\x00"
        self._set_sub(subs, INV_ITEM_SIZE, write_int(len(counts)))
        self._set_sub(subs, INV_ITEM_IDS, ids)
        self._set_sub(subs, INV_ITEM_COUNTS, counts)
        self._set_sub(subs, INV_ITEM_USAGE, usage)
        self._put(at, cid, subs, terminated)
        self._values = self._collect()

    def remove_item(self, item_id: int) -> None:
        """Take back add_item."""
        at = self._inventory_at()
        if at is None:
            return
        cid, subs, terminated = self._subs(at)
        got = dict(subs)
        items = self._items(got)
        if not items or int(item_id) not in [i for i, _c in items]:
            return
        n = [i for i, _c in items].index(int(item_id))
        ids = bytearray(got[INV_ITEM_IDS])
        del ids[2 * n:2 * n + 2]
        counts = bytearray(got[INV_ITEM_COUNTS])
        del counts[n]
        self._set_sub(subs, INV_ITEM_SIZE, write_int(len(counts)))
        self._set_sub(subs, INV_ITEM_IDS, bytes(ids))
        self._set_sub(subs, INV_ITEM_COUNTS, bytes(counts))
        if INV_ITEM_USAGE in got:
            usage = bytearray(got[INV_ITEM_USAGE])
            del usage[n]
            self._set_sub(subs, INV_ITEM_USAGE, bytes(usage))
        self._put(at, cid, subs, terminated)
        self._values = self._collect()

    def dump(self) -> bytes:
        return self._header + write_chunks(self._chunks, self._terminated)


# ── the game's database (RPG_RT.ldb): what it calls its switches, variables and items ──────────────────────────
#
# The same chunks as a save (liblcf's generated ldb_chunks: LcfDataBase), read only for names. An array is a count,
# then per entry its id and its fields up to a zero chunk. Checked against a real database: every array is used up
# to its last byte, ids 1..n in order, and weapons and armour are kinds of item in the one Items table (type 1-5),
# as the editor has it - there is no table of their own.

DB_HEADER = b"LcfDataBase"
DB_ACTORS = 0x0B
DB_ITEMS = 0x0D
DB_TROOPS = 0x0F
DB_COMMON_EVENTS = 0x19
DB_SWITCHES = 0x17
DB_VARIABLES = 0x18
DB_NAME = 0x01
DB_ITEM_TYPE = 0x03


def _read_struct(data: bytes, pos: int):
    """({field id: payload}, the position after its zero chunk) for the struct at *pos*."""
    out = {}
    while pos < len(data):
        cid, pos = read_int(data, pos)
        if cid == 0:
            return out, pos
        size, pos = read_int(data, pos)
        if pos + size > len(data):
            raise LcfError("chunk runs past the end of the file")
        out[cid] = data[pos:pos + size]
        pos += size
    return out, pos


def _signed(value: int) -> int:
    """A packed integer as the 32-bit signed number liblcf wrote (-1 is five bytes of it, read back as 2^32-1)."""
    return value - (1 << 32) if value >= (1 << 31) else value


def _read_array_ordered(data: bytes) -> list:
    """[(id, [(field id, payload)])] for an array chunk's payload, the fields in the order they are in: what
    _write_array puts back as it was."""
    count, pos = read_int(data, 0)
    if count > len(data):
        raise LcfError("array count past its size")
    out = []
    for _ in range(count):
        ident, pos = read_int(data, pos)
        fields = []
        while True:
            cid, pos = read_int(data, pos)
            if cid == 0:
                break
            size, pos = read_int(data, pos)
            if pos + size > len(data):
                raise LcfError("chunk runs past the end of the file")
            fields.append((cid, data[pos:pos + size]))
            pos += size
        out.append((ident, fields))
    if pos != len(data):
        raise LcfError("array does not end where it should")
    return out


def _write_array(entries: list) -> bytes:
    out = bytearray(write_int(len(entries)))
    for ident, fields in entries:
        out += write_int(ident)
        out += write_chunks(fields, True)
    return bytes(out)


def _read_array(data: bytes) -> list:
    """[(id, {field id: payload})] for an array chunk's payload."""
    count, pos = read_int(data, 0)
    if count > len(data):                 # (every entry takes two bytes at least: a bad count is not looped over)
        raise LcfError("array count past its size")
    out = []
    for _ in range(count):
        ident, pos = read_int(data, pos)
        fields, pos = _read_struct(data, pos)
        out.append((ident, fields))
    return out


def read_database_names(data: bytes) -> dict:
    """{"switches": {id: raw name}, "variables": {...}, "actors": {...}, "items": {id: (raw name, item type)}}
    from RPG_RT.ldb's bytes - the names as the file has them, in no encoding: the database does not say which
    (see core.engines.rpgmaker_names). Entries with no name are left out."""
    n, pos = read_int(data, 0)
    if data[pos:pos + n] != DB_HEADER:
        raise LcfError("not an RPG Maker 2000/2003 database")
    top = dict(read_chunks(data[pos + n:])[0])
    out = {"switches": {}, "variables": {}, "items": {}, "actors": {}}
    for cid, table in ((DB_SWITCHES, "switches"), (DB_VARIABLES, "variables"), (DB_ITEMS, "items"),
                       (DB_ACTORS, "actors")):
        if cid not in top:
            continue
        for ident, fields in _read_array(top[cid]):
            raw = fields.get(DB_NAME, b"")
            if not raw:
                continue
            if table == "items":
                try:
                    kind = read_int(fields[DB_ITEM_TYPE], 0)[0] if DB_ITEM_TYPE in fields else 0
                except LcfError:
                    kind = 0
                out[table][ident] = (raw, kind)
            else:
                out[table][ident] = raw
    return out


# ── the game's events: what its maps and common events DO ───────────────────────────────────────────────────────
#
# A map (MapNNNN.lmu, "LcfMapUnit") keeps its events (0x51), each with pages (0x05), each with its commands
# (0x34); the database keeps the common events (0x19, commands 0x16) and the battles' (troops 0x0F, pages 0x0B,
# commands 0x0C). A command list is, per command: its code, its indent, a string (length, bytes) and its
# parameters (count, then each) - all packed integers; liblcf: RawStruct<EventCommand>. Read only, for the links
# the save editor shows (core.engines.rpgmaker_names).

MAP_HEADER = b"LcfMapUnit"
MAP_EVENTS = 0x51
EVENT_PAGES = 0x05
PAGE_COMMANDS = 0x34
COMMON_COMMANDS = 0x16
TROOP_PAGES = 0x0B
TROOP_COMMANDS = 0x0C


def read_commands(raw: bytes) -> list:
    """[(code, indent, [parameters])] of one command list. What cannot be read ends the list where it is."""
    out = []
    pos = 0
    try:
        while pos < len(raw):
            code, pos = read_int(raw, pos)
            indent, pos = read_int(raw, pos)
            size, pos = read_int(raw, pos)
            pos += size
            count, pos = read_int(raw, pos)
            if count > len(raw) - pos:
                break
            params = []
            for _ in range(count):
                value, pos = read_int(raw, pos)
                params.append(_signed(value))
            if code:
                out.append((code, indent, params))
    except LcfError:
        pass
    return out


def _body(data: bytes, header: bytes) -> dict:
    n, pos = read_int(data, 0)
    if data[pos:pos + n] != header:
        raise LcfError("not the RPG Maker 2000/2003 file it should be")
    return dict(read_chunks(data[pos + n:])[0])


def map_command_lists(data: bytes) -> list:
    """Every command list of a map's events (MapNNNN.lmu's bytes), one per page."""
    out = []
    for _event_id, event in _read_array(_body(data, MAP_HEADER).get(MAP_EVENTS, b"\x00")):
        for _page_id, page in _read_array(event.get(EVENT_PAGES, b"\x00")):
            if PAGE_COMMANDS in page:
                out.append(read_commands(page[PAGE_COMMANDS]))
    return out


def database_command_lists(data: bytes) -> list:
    """Every command list of the database (RPG_RT.ldb's bytes): the common events' and the battles' pages'."""
    top = _body(data, DB_HEADER)
    out = []
    for _id, event in _read_array(top.get(DB_COMMON_EVENTS, b"\x00")):
        if COMMON_COMMANDS in event:
            out.append(read_commands(event[COMMON_COMMANDS]))
    for _id, troop in _read_array(top.get(DB_TROOPS, b"\x00")):
        for _page_id, page in _read_array(troop.get(TROOP_PAGES, b"\x00")):
            if TROOP_COMMANDS in page:
                out.append(read_commands(page[TROOP_COMMANDS]))
    return out


def loads(data: bytes) -> LsdSave:
    save = LsdSave()
    save.load(data)
    return save
