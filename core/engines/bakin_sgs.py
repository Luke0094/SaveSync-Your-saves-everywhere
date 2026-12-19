"""SaveSync — RPG Developer Bakin saves (.sgs).

    b"YUKRDATA" | i32 version (2) | chunks: i32 length + payload, little-endian
    a save slot has three chunks; a file with two is the engine's system/settings file, not a slot

The second chunk opens with the game's global variables, by name (.NET BinaryWriter strings: a 7-bit length and
UTF-8):

    i32 count, then per variable: name | u8 type (0: double, 1: string) | value

What follows them (32 bytes, then the events' own variables keyed by the event's GUID, then the party, items and
places, which carry no names) is kept byte for byte; only the global table is rewritten when a value changes.
"""
import struct

MAGIC = b"YUKRDATA"


class SgsError(Exception):
    pass


def _r7(d: bytes, p: int):
    value = shift = 0
    for _ in range(5):
        b = d[p]
        p += 1
        value |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return value, p
    raise ValueError("bad 7-bit length")


def _w7(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _rstr(d: bytes, p: int):
    n, p = _r7(d, p)
    if p + n > len(d):
        raise ValueError("string runs past the chunk")
    return d[p:p + n].decode("utf-8"), p + n


def _wstr(s: str) -> bytes:
    b = s.encode("utf-8")
    return _w7(len(b)) + b


def is_slot(data: bytes) -> bool:
    """A Bakin save slot (three chunks or more), from its header only."""
    if len(data) < 16 or data[:8] != MAGIC:
        return False
    try:
        return len(_chunks(data)) >= 3
    except SgsError:
        return False


def _chunks(data: bytes) -> list:
    p, out = 12, []
    while p < len(data):
        if p + 4 > len(data):
            raise SgsError("a chunk's length is cut short")
        (n,) = struct.unpack_from("<i", data, p)
        if n < 0 or p + 4 + n > len(data):
            raise SgsError("a chunk runs past the end of the file")
        out.append(data[p + 4:p + 4 + n])
        p += 4 + n
    return out


class SgsSave:
    """A slot, read: ``globals`` is a list of [name, type, value] (type 0: float, 1: str)."""

    def __init__(self, data: bytes):
        if data[:8] != MAGIC:
            raise SgsError("not a Bakin save")
        (self.version,) = struct.unpack_from("<i", data, 8)
        self.chunks = _chunks(data)
        if len(self.chunks) < 3:
            raise SgsError("this is the engine's system file, not a save slot")
        c = self.chunks[1]
        try:
            (count,) = struct.unpack_from("<i", c, 0)
            if not 0 <= count <= 1_000_000:
                raise ValueError("bad count")
            p, rows = 4, []
            for _ in range(count):
                name, p = _rstr(c, p)
                kind = c[p]
                p += 1
                if kind == 0:
                    (value,) = struct.unpack_from("<d", c, p)
                    p += 8
                elif kind == 1:
                    value, p = _rstr(c, p)
                else:
                    raise ValueError(f"value type {kind}")
                rows.append([name, kind, value])
        except (ValueError, IndexError, struct.error, UnicodeDecodeError) as e:
            raise SgsError(f"the save's variables do not read: {e}") from e
        self.globals = rows
        self._rest = c[p:]

    def to_bytes(self) -> bytes:
        table = bytearray(struct.pack("<i", len(self.globals)))
        for name, kind, value in self.globals:
            table += _wstr(name)
            table += b"\x00" + struct.pack("<d", value) if kind == 0 else b"\x01" + _wstr(value)
        chunks = list(self.chunks)
        chunks[1] = bytes(table) + self._rest
        out = bytearray(MAGIC + struct.pack("<i", self.version))
        for c in chunks:
            out += struct.pack("<i", len(c)) + c
        return bytes(out)
