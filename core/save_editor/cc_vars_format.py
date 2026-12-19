"""SaveSync — variable tables of a FlyingShine-engine game (cc-eng.exe): play3rNNN.dat (a save slot's variables)
and omak3/4.dat (extras unlocked). The same engine's globa1/2.dat (what has been read) and sav3.dat (the slots'
screen, backlog and script stack) are its own state, not the player's, and are not taken.

    an array of 40-byte records: i32 type | i32 value | char[32] name (Shift-JIS, NUL-ended; what follows the
    NUL is stale and kept as it is)

The table is the run of records from the start whose type is not 0; the rest of the file is the engine's
uninitialised buffer, kept byte for byte. The game reads the values back by name and checks none of them. Names
repeat (the same one can be declared twice), so values are kept by their place. Editable: a slot's variables
(type 4) and the extras' flags (type 3).
"""
import re
import struct

from .base import SaveEditorError, SaveField, _Format

_REC = 40
_FILE = re.compile(r"(play3r\d{3}|omak[34])\.dat", re.I)
_EDITABLE = (3, 4)


def _rows(data: bytes) -> int:
    n = 0
    while (n + 1) * _REC <= len(data):
        kind = struct.unpack_from("<i", data, n * _REC)[0]
        name = data[n * _REC + 8:(n + 1) * _REC].split(b"\0", 1)[0]
        if kind == 0 or not name or any(c < 0x20 for c in name):
            break
        n += 1
    return n


def is_table(path, data: bytes) -> bool:
    if not _FILE.fullmatch(getattr(path, "name", "") or "") or not data or len(data) % _REC:
        return False
    if _rows(data) == 0:
        return False
    kind = struct.unpack_from("<i", data, 0)[0]
    try:
        data[8:_REC].split(b"\0", 1)[0].decode("cp932")
    except UnicodeDecodeError:
        return False
    return 1 <= kind <= 8


class CcVarsFormat(_Format):
    name = "cc-eng variables"  # i18n-ignore (format name, an identifier)
    engine = "FlyingShine"  # i18n-ignore (engine name, an identifier)

    def __init__(self):
        self._data = None
        self._n = 0

    def load(self, data: bytes) -> None:
        if not data or len(data) % _REC:
            raise SaveEditorError("not a cc-eng variable table")
        self._n = _rows(data)
        if not self._n:
            raise SaveEditorError("not a cc-eng variable table")
        self._data = bytearray(data)

    def parse_is_plausible(self) -> bool:
        return self._n > 0

    def dump(self) -> bytes:
        return bytes(self._data)

    def _row(self, i: int):
        kind, value = struct.unpack_from("<ii", self._data, i * _REC)
        name = bytes(self._data[i * _REC + 8:(i + 1) * _REC]).split(b"\0", 1)[0].decode("cp932", "replace")
        return kind, value, name

    def fields(self) -> list:
        out = []
        for i in range(self._n):
            kind, value, name = self._row(i)
            if kind in _EDITABLE:
                out.append(SaveField((i,), name, "int", value, ""))
        return out

    def set_field(self, path: tuple, value) -> None:
        try:
            i = int(path[0])
            if not 0 <= i < self._n:
                raise IndexError
        except (IndexError, TypeError, ValueError) as e:
            raise SaveEditorError("no such value in this save") from e
        if self._row(i)[0] not in _EDITABLE:
            raise SaveEditorError("this is the engine's own value, not the game's state")
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool) or not isinstance(value, int):
            raise SaveEditorError("a whole number is needed", "cheats.err_value_whole")
        if not -(1 << 31) <= value < (1 << 31):
            raise SaveEditorError("this value must stay between -2147483648 and 2147483647",
                                  "cheats.err_value_range", low=-(1 << 31), high=(1 << 31) - 1)
        struct.pack_into("<i", self._data, i * _REC + 4, value)
