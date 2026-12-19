"""SaveSync — LiveMaker saves (save.dat).

A LiveMaker save file is one of the engine's "VF" archives (the same container the game's data comes in):

    b"vf" | u32 version | u32 n
    n x (u32 length | name)          each name byte XOR-ed with the low byte of the key stream, which runs on
                                     across all the names
    (n+1) x (u32 lo | u32 hi)        the offsets; the key stream starts again: lo ^ k, hi ^ (k's sign bit spread)
    n x u8 compression (0 = zlib) | n x u32 (0) | n x u32 CRC32 of the stored blob | n x u8 scrambled (0)
    the blobs; the last offset is the file's size
    key stream: k = 0, then k = k * 5 + 0x75D6EE39 (32 bits) for each value

Its entries: "GAMESAVEDATA<n>" (a slot: a format number, the slot's label, then the game's state), "STATUSSAVEDATA"
(what holds across slots) and the slots' thumbnails. The state holds the game's variables, with their names:

    i32 count, then per variable:
    u8 type (1 Int: i32, 2 Float: 80-bit extended, 3 Flag: u8, 4 Str: i32 length + Shift-JIS)
    i32 name length | name (Shift-JIS) | i32 dimensions | the dimensions (i32 each)
    i32 values | the values | u8 | u8 | i32 scope (-1: a global; else a frame of the call stack) | u8 local

The list sits at no fixed place in a slot, so it is found by reading one strictly from each place it could start.
An edit rewrites the variable in place, compresses that entry again and rebuilds the offsets and its CRC; every
other entry is written back exactly as it was.
"""
import math
import re
import struct
import zlib

_SEED = 0x75D6EE39
_SAVE_ENTRY = re.compile(r"GAMESAVEDATA\d+|STATUSSAVEDATA")
INT, FLOAT, FLAG, STR = 1, 2, 3, 4
_TYPES = (INT, FLOAT, FLAG, STR)


class LiveMakerError(Exception):
    pass


def _keys():
    k = 0
    while True:
        k = (k * 5 + _SEED) & 0xFFFFFFFF
        yield k


def _names(data: bytes, count: int, pos: int, limit: int):
    """The archive's entry names from *pos*, and where they end. ValueError when they do not read."""
    keys = _keys()
    names = []
    for _ in range(count):
        if pos + 4 > limit:
            raise ValueError("names cut short")
        (length,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if not 0 < length <= 1024 or pos + length > limit:
            raise ValueError("bad name length")
        names.append(bytes(b ^ (next(keys) & 0xFF) for b in data[pos:pos + length]))
        pos += length
    return names, pos


def is_save(data: bytes) -> bool:
    """A LiveMaker save: a VF archive holding a slot or the status entry. (The game's own data archives have the
    same header, so the names decide - read from the first few KB only.)"""
    if len(data) < 10 or data[:2] != b"vf":
        return False
    version, count = struct.unpack_from("<II", data, 2)
    if not 100 <= version < 200 or not 0 < count <= 4096:
        return False
    try:
        names, _end = _names(data, count, 10, min(len(data), 10 + count * 64 + 4096))
    except (ValueError, struct.error):
        return False
    return any(_SAVE_ENTRY.fullmatch(n.decode("latin-1")) for n in names)


# ── 80-bit extended floats (Delphi's Extended) ─────────────────────────────────────────────────────────────────

def ext80_to_float(raw: bytes) -> float:
    mant = int.from_bytes(raw[:8], "little")
    se = int.from_bytes(raw[8:10], "little")
    sign = -1.0 if se & 0x8000 else 1.0
    exp = se & 0x7FFF
    if exp == 0 and mant == 0:
        return sign * 0.0
    if exp == 0x7FFF:
        return float("nan") if (mant << 1) & ((1 << 64) - 1) else sign * float("inf")
    return sign * math.ldexp(mant, exp - 16383 - 63)


def float_to_ext80(x: float) -> bytes:
    if math.isinf(x) or math.isnan(x):
        raise LiveMakerError("not a number the game can keep")
    if x == 0:
        return b"\0" * 8 + (b"\x00\x80" if math.copysign(1.0, x) < 0 else b"\0\0")
    sign = 0x8000 if x < 0 else 0
    m, e = math.frexp(abs(x))                  # abs(x) = m * 2**e, 0.5 <= m < 1
    mant = int(m * (1 << 64))                  # exact: a double has 53 bits
    return mant.to_bytes(8, "little") + (sign | (e - 1 + 16383)).to_bytes(2, "little")


# ── variables ─────────────────────────────────────────────────────────────────────────────────────────────────

class Variable:
    __slots__ = ("type", "name_raw", "dims", "values", "tail")

    @property
    def name(self) -> str:
        return self.name_raw.decode("cp932", "replace")

    @property
    def scope(self) -> int:
        return struct.unpack_from("<i", self.tail, 2)[0]

    def value(self, i: int):
        raw = self.values[i]
        if self.type == INT:
            return struct.unpack("<i", raw)[0]
        if self.type == FLOAT:
            return ext80_to_float(raw)
        if self.type == FLAG:
            return bool(raw[0])
        return raw[4:].decode("cp932", "replace")

    def encode(self, value) -> bytes:
        if self.type == INT:
            if isinstance(value, bool) or not isinstance(value, int):
                raise LiveMakerError("a whole number is needed")
            if not -(1 << 31) <= value < (1 << 31):
                raise LiveMakerError("this value must stay between -2147483648 and 2147483647")
            return struct.pack("<i", value)
        if self.type == FLOAT:
            return float_to_ext80(float(value))
        if self.type == FLAG:
            return b"\x01" if bool(value) else b"\x00"
        try:
            text = str(value).encode("cp932")
        except UnicodeEncodeError as e:
            raise LiveMakerError("the game keeps its text in Shift-JIS, which has no room for some of these "
                                 "characters") from e
        return struct.pack("<i", len(text)) + text

    def to_bytes(self) -> bytes:
        out = bytearray([self.type])
        out += struct.pack("<i", len(self.name_raw)) + self.name_raw
        out += struct.pack("<i", len(self.dims)) + b"".join(struct.pack("<i", d) for d in self.dims)
        out += struct.pack("<i", len(self.values)) + b"".join(self.values)
        return bytes(out + self.tail)


def _read_variable(data: bytes, pos: int):
    """One variable read strictly at *pos*: (Variable, end). ValueError when it is not one."""
    kind = data[pos]
    if kind not in _TYPES:
        raise ValueError
    (length,) = struct.unpack_from("<i", data, pos + 1)
    if not 1 <= length <= 255:
        raise ValueError
    name = data[pos + 5:pos + 5 + length]
    if len(name) != length or any(c < 0x20 for c in name):
        raise ValueError
    name.decode("cp932")
    pos += 5 + length
    (ndims,) = struct.unpack_from("<i", data, pos)
    pos += 4
    if not 0 <= ndims <= 8:
        raise ValueError
    dims = list(struct.unpack_from(f"<{ndims}i", data, pos))
    pos += 4 * ndims
    if any(not 0 <= d <= 10_000_000 for d in dims):
        raise ValueError
    (count,) = struct.unpack_from("<i", data, pos)
    pos += 4
    if not 0 <= count <= 10_000_000:
        raise ValueError
    values = []
    for _ in range(count):
        if kind == INT:
            width = 4
        elif kind == FLOAT:
            width = 10
        elif kind == FLAG:
            width = 1
        else:
            (slen,) = struct.unpack_from("<i", data, pos)
            if not 0 <= slen <= 1_000_000:
                raise ValueError
            width = 4 + slen
        if pos + width > len(data):
            raise ValueError
        values.append(data[pos:pos + width])
        pos += width
    tail = data[pos:pos + 7]
    if len(tail) != 7 or tail[6] > 1 or not -1 <= struct.unpack_from("<i", tail, 2)[0] <= 100_000:
        raise ValueError
    var = Variable()
    var.type, var.name_raw, var.dims, var.values, var.tail = kind, name, dims, values, tail
    return var, pos + 7


_LIST_START = re.compile(rb"(?=(?:.{4})[\x01-\x04][\x01-\xff]\x00\x00\x00)", re.S)


def _variable_lists(data: bytes) -> list:
    """[(start, end, [Variable])] - every variable list in an entry's state."""
    found = []
    after = 0
    for m in _LIST_START.finditer(data):
        start = m.start()
        if start < after:
            continue
        (count,) = struct.unpack_from("<i", data, start)
        if not 1 <= count <= 200_000:
            continue
        pos, variables = start + 4, []
        try:
            for _ in range(count):
                var, pos = _read_variable(data, pos)
                variables.append(var)
        except (ValueError, UnicodeDecodeError, struct.error, IndexError):
            continue
        found.append((start, pos, variables))
        after = pos
    return found


# ── the archive ───────────────────────────────────────────────────────────────────────────────────────────────

class _Entry:
    __slots__ = ("name", "comp", "unknown", "crc", "scrambled", "blob", "data", "lists")


class LiveMakerSave:
    """A save.dat, read. ``entries``: the archive's entries in order; a slot's or the status entry's ``lists`` hold
    its variables."""

    def __init__(self, data: bytes):
        if len(data) < 10 or data[:2] != b"vf":
            raise LiveMakerError("not a LiveMaker archive")
        self.version, count = struct.unpack_from("<II", data, 2)
        if not 0 < count <= 4096:
            raise LiveMakerError("not a LiveMaker archive")
        try:
            raw_names, pos = _names(data, count, 10, len(data))
        except (ValueError, struct.error) as e:
            raise LiveMakerError("the archive's index does not read") from e
        self._name_block = data[10:pos]
        keys = _keys()
        offsets = []
        try:
            for _ in range(count + 1):
                lo, hi = struct.unpack_from("<II", data, pos)
                pos += 8
                k = next(keys)
                offsets.append(((hi ^ (0xFFFFFFFF if k >> 31 else 0)) << 32) | (lo ^ k))
            comps = data[pos:pos + count]
            pos += count
            unknowns = struct.unpack_from(f"<{count}I", data, pos)
            pos += 4 * count
            crcs = struct.unpack_from(f"<{count}I", data, pos)
            pos += 4 * count
            scrambled = data[pos:pos + count]
            pos += count
        except struct.error as e:
            raise LiveMakerError("the archive's index is cut short") from e
        if offsets[0] != pos or offsets[-1] != len(data) or any(a > b for a, b in zip(offsets, offsets[1:])):
            raise LiveMakerError("the archive's offsets do not add up")
        self.entries = []
        for i in range(count):
            e = _Entry()
            e.name = raw_names[i].decode("cp932", "replace")
            e.comp, e.unknown, e.crc, e.scrambled = comps[i], unknowns[i], crcs[i], scrambled[i]
            e.blob = data[offsets[i]:offsets[i + 1]]
            if zlib.crc32(e.blob) != e.crc:
                raise LiveMakerError(f"the archive's entry {e.name!r} is damaged (CRC)")
            e.data = None
            e.lists = []
            if _SAVE_ENTRY.fullmatch(e.name):
                if e.comp != 0 or e.scrambled != 0:
                    raise LiveMakerError(f"the entry {e.name!r} is stored in a way SaveSync does not read")
                try:
                    e.data = zlib.decompress(e.blob)
                except zlib.error as ex:
                    raise LiveMakerError(f"the entry {e.name!r} does not decompress") from ex
                e.lists = _variable_lists(e.data)
            self.entries.append(e)

    def slot_label(self, entry) -> str:
        """The label the game gave a slot (its number, date, place), or ""."""
        if entry.data is None or not entry.name.startswith("GAMESAVEDATA") or len(entry.data) < 8:
            return ""
        (length,) = struct.unpack_from("<i", entry.data, 4)
        if not 0 < length <= 512 or 8 + length > len(entry.data):
            return ""
        return entry.data[8:8 + length].decode("cp932", "replace").strip()

    def entry(self, name: str):
        for e in self.entries:
            if e.name == name:
                return e
        raise LiveMakerError(f"no entry {name!r}")

    def set_value(self, entry_name: str, list_index: int, var_index: int, value_index: int, value) -> None:
        e = self.entry(entry_name)
        try:
            start, end, variables = e.lists[list_index]
            var = variables[var_index]
            var.values[value_index]
        except IndexError as ex:
            raise LiveMakerError("no such value") from ex
        var.values[value_index] = var.encode(value)
        # the list written again in its place; the entry compressed again (as the game does: zlib, level 6)
        new_list = struct.pack("<i", len(variables)) + b"".join(v.to_bytes() for v in variables)
        e.data = e.data[:start] + new_list + e.data[end:]
        shift = len(new_list) - (end - start)
        e.lists = [(s if s < start else s + shift, en if en < start else en + shift, vs)
                   for s, en, vs in e.lists]
        e.lists[list_index] = (start, start + len(new_list), variables)
        e.blob = zlib.compress(e.data, 6)
        e.crc = zlib.crc32(e.blob)

    def to_bytes(self) -> bytes:
        count = len(self.entries)
        head = b"vf" + struct.pack("<II", self.version, count) + self._name_block
        offset = len(head) + 8 * (count + 1) + count * 10
        offsets = [offset]
        for e in self.entries:
            offset += len(e.blob)
            offsets.append(offset)
        keys = _keys()
        table = bytearray()
        for o in offsets:
            k = next(keys)
            table += struct.pack("<II", (o & 0xFFFFFFFF) ^ k, (o >> 32) ^ (0xFFFFFFFF if k >> 31 else 0))
        table += bytes(e.comp for e in self.entries)
        table += struct.pack(f"<{count}I", *(e.unknown for e in self.entries))
        table += struct.pack(f"<{count}I", *(e.crc for e in self.entries))
        table += bytes(e.scrambled for e in self.entries)
        return head + bytes(table) + b"".join(e.blob for e in self.entries)
