"""The event commands of a Wolf RPG Editor game: its common events (``CommonEvent.dat``) and its maps' events
(``MapData/*.mps``).

Read for the save editor's "links from the game's code": which of a save's values the game's own events test
before they hand something out. Only the commands are kept - what an event looks like, where it stands and how
it moves are skipped over.

The layout is the one the open translation tools for the engine document (wolftrans, WolfTL), checked here
against real games of editor 2.10, 2.2x and 3.x (2026-12): every common event and every map of them reads to its
last byte.

A command::

    1 byte   how many numbers follow, plus one
    4 bytes  the command's id
    4 bytes  each number
    1 byte   indent (how deep in branches and loops)
    1 byte   how many texts follow; each a length (4 bytes, terminator included) and its bytes
    1 byte   0, or 1 when a movement route follows (5 bytes, flags, a count, the route's steps)
    3.5 on:  1 byte n and n more bytes

Texts are Shift-JIS, or UTF-8 in a Unicode game (byte 6 of ``CommonEvent.dat``, byte 16 of a map, is "U").
A 3.x editor packs what follows the header with LZ4. A file locked by the editor's "encrypt" option or by the
Pro edition is refused (WolfEventsError): nothing here reads those.
"""

import struct

_MAX_COUNT = 2_000_000
_MAX_TEXT = 16 * 1024 * 1024
_MAX_UNPACKED = 512 * 1024 * 1024

_COMMON_MAGIC_AT = ((0, 0x00), (1, 0x57), (4, 0x4F), (5, 0x4C), (7, 0x46), (8, 0x43))
_MAP_MAGIC = b"\x00" * 10 + b"WOLFM\x00"
_UNICODE = 0x55


class WolfEventsError(Exception):
    pass


class _Reader:
    def __init__(self, data: bytes, at: int = 0, encoding: str = "cp932"):
        self.d, self.o, self.encoding = data, at, encoding
        self.v35 = False

    def byte(self) -> int:
        v = self.d[self.o]
        self.o += 1
        return v

    def int(self) -> int:
        v = struct.unpack_from("<i", self.d, self.o)[0]
        self.o += 4
        return v

    def count(self) -> int:
        v = struct.unpack_from("<I", self.d, self.o)[0]
        self.o += 4
        if v > _MAX_COUNT:
            raise WolfEventsError("a count is out of range")
        return v

    def skip(self, n: int) -> None:
        self.o += n
        if self.o > len(self.d):
            raise WolfEventsError("the file ends early")

    def raw_text(self) -> bytes:
        n = struct.unpack_from("<I", self.d, self.o)[0]
        self.o += 4
        if n > _MAX_TEXT or self.o + n > len(self.d):
            raise WolfEventsError("a text runs past the end")
        raw = self.d[self.o:self.o + n]
        self.o += n
        return raw

    def text(self) -> str:
        return self.raw_text().rstrip(b"\x00").decode(self.encoding, errors="replace")

    def skip_text(self) -> None:
        n = struct.unpack_from("<I", self.d, self.o)[0]
        if n > _MAX_TEXT:
            raise WolfEventsError("a text runs past the end")
        self.skip(4 + n)

    def expect(self, value: int, what: str) -> None:
        got = self.byte()
        if got != value:
            raise WolfEventsError(f"{what}: expected {value:#04x}, found {got:#04x} at {self.o - 1}")

    def route(self) -> None:
        for _ in range(self.count()):
            self.skip(1)
            self.skip(self.byte() * 4)
            if self.d[self.o:self.o + 2] != b"\x01\x00":
                raise WolfEventsError("a route step does not end where it should")
            self.o += 2

    def command(self) -> tuple:
        """(id, numbers, indent, texts)."""
        n = self.byte() - 1
        if n < 0:
            raise WolfEventsError("a command has no id")
        cid = self.int()
        args = struct.unpack_from("<%di" % n, self.d, self.o) if n else ()
        self.o += 4 * n
        indent = self.byte()
        texts = tuple(self.text() for _ in range(self.byte()))
        end = self.byte()
        if end == 1:
            self.skip(6)
            self.route()
        elif end != 0:
            raise WolfEventsError(f"a command ends with {end:#04x}")
        if self.v35:
            self.skip(self.byte())
        return cid, args, indent, texts

    def commands(self) -> list:
        return [self.command() for _ in range(self.count())]


def _unpack(data: bytes, at: int) -> bytes:
    """*data* with what follows *at* (unpacked size, packed size, one LZ4 block) unpacked in place."""
    size, packed = struct.unpack_from("<II", data, at)
    if packed > len(data) - at - 8 or size > _MAX_UNPACKED:
        raise WolfEventsError("the packed part's sizes do not add up")
    try:
        import lz4.block
        body = lz4.block.decompress(data[at + 8:at + 8 + packed], uncompressed_size=size)
    except Exception as e:
        raise WolfEventsError(f"the file could not be unpacked ({e})") from e
    return data[:at] + body


def read_common_events(data: bytes, own_names: "dict | None" = None) -> list:
    """[(id, name, [commands])] of a ``CommonEvent.dat``. *own_names*, when given, is filled with {id: (name,
    [what the event calls each of its hundred own variables])}."""
    if len(data) < 16:
        raise WolfEventsError("too short for common events")
    if data[0] != 0:
        raise WolfEventsError("the common events are encrypted")
    if any(data[at] != value for at, value in _COMMON_MAGIC_AT):
        raise WolfEventsError("not a common events file")
    encoding = "utf-8" if data[6] == _UNICODE else "cp932"
    version = data[10]
    v35 = version in (0x93, 0xCC)
    if v35:
        data = _unpack(data, 11)
    r = _Reader(data, 11, encoding)
    r.v35 = v35
    out = []
    try:
        for _ in range(r.count()):
            r.expect(0x8E, "common event")
            event_id = r.int()
            r.skip(4 + 7)
            name = r.text()
            commands = r.commands()
            r.skip_text()                                  # (a note)
            r.skip_text()                                  # (the description)
            r.expect(0x8F, "common event's settings")
            for _ in range(r.count()):                     # (its arguments' names)
                r.skip_text()
            r.skip(r.count())                              # (their kinds)
            for _ in range(r.count()):                     # (their choices' names)
                for _ in range(r.count()):
                    r.skip_text()
            for _ in range(r.count()):                     # (their choices' values)
                r.skip(4 * r.count())
            r.skip(0x1D)
            if own_names is None:
                for _ in range(100):                       # (its own variables' names)
                    r.skip_text()
            else:
                own_names[event_id] = (name, [r.text() for _ in range(100)])
            r.expect(0x91, "common event's end")
            r.skip_text()
            mark = r.byte()
            if mark == 0x92:
                r.skip_text()
                r.skip(4)
                r.expect(0x92, "common event's end")
            elif mark != 0x91:
                raise WolfEventsError(f"common event's end: found {mark:#04x}")
            out.append((event_id, name, commands))
    except (struct.error, IndexError) as e:
        raise WolfEventsError(f"the common events end early ({e})") from e
    return out


def read_map_events(data: bytes) -> list:
    """[(event id, event name, [each page's commands])] of a map (``.mps``)."""
    if len(data) < 40 or data[:16] != _MAP_MAGIC:
        raise WolfEventsError("not a map")
    encoding = "utf-8" if data[16] == _UNICODE else "cp932"
    if data[20] >= 0x65:
        data = _unpack(data, 25)
    r = _Reader(data, 20, encoding)
    out = []
    try:
        version = r.int()
        r.skip(1)
        r.skip_text()
        r.skip(4)                                          # (the tileset)
        width, height = r.count(), r.count()
        events = r.count()
        layers = 3
        if version >= 0x67:
            r.skip(4)
            layers = r.count()
            r.v35 = True
        last = len(data) - 1
        if data[last] != 0x66:
            raise WolfEventsError("the map does not end where it should")
        if r.o >= last:
            return out
        tiles = True
        if encoding == "utf-8" and struct.unpack_from("<i", data, r.o)[0] == -1:
            r.skip(4)                                      # (a Unicode game's map may keep no tiles here)
            tiles = False
        if tiles:
            r.skip(width * height * layers * 4)
        while True:
            mark = r.byte()
            if mark != 0x6F:
                break
            if data[r.o:r.o + 4] != b"\x39\x30\x00\x00":
                raise WolfEventsError("a map event does not start where it should")
            r.skip(4)
            event_id = r.int()
            name = r.text()
            r.skip(8)                                      # (where it stands)
            pages_said = r.count()
            r.skip(4)
            pages = []
            while True:
                mark = r.byte()
                if mark != 0x79:
                    break
                r.skip(4)
                r.skip_text()                              # (its picture)
                r.skip(4 + 37 + 4 + 1 + 1)                 # (facing, when it shows, how it moves, flags)
                r.route()
                commands = r.commands()
                features = r.int()
                r.skip(3)
                if features > 3:
                    r.skip(1)
                r.expect(0x7A, "map event page")
                pages.append(commands)
            if mark != 0x70 or len(pages) != pages_said:
                raise WolfEventsError("a map event does not end where it should")
            out.append((event_id, name, pages))
        if mark != 0x66 or len(out) != events or r.o != len(data):
            raise WolfEventsError("the map's events do not add up")
    except (struct.error, IndexError) as e:
        raise WolfEventsError(f"the map ends early ({e})") from e
    return out
