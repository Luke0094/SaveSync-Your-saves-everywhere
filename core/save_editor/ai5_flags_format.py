"""SaveSync — AI5WIN saves (FLAG00, FLAG10 ...): the engine's 8 KB state block, dumped as it is in memory.

    0x0000 char[128]  the script being run (Shift-JIS, NUL-ended), e.g. "P07_3.MES"
    0x0080 u8[4096]   the game's flags, B[0] to B[4095] - the values its scripts set (0, 1, 2, 3 ...)
    0x1080 ...        the engine's own words, pointers and the player's name

The scripts address flags by number only - no name exists anywhere - so they are shown as B[n]. Only they can
be changed; everything else is written back byte for byte.
"""
import re

from .base import SaveEditorError, SaveField, _Format

_SIZE, _B, _N = 0x2000, 0x80, 0x1000
_FILE = re.compile(r"FLAG\d\d", re.I)


def is_flags(path, data: bytes) -> bool:
    return (bool(_FILE.fullmatch(getattr(path, "name", "") or "")) and len(data) == _SIZE
            and b".MES\0" in data[:_B].upper())


class Ai5FlagsFormat(_Format):
    name = "AI5WIN"  # i18n-ignore (engine name, an identifier)
    engine = "AI5WIN"  # i18n-ignore (engine name, an identifier)

    def __init__(self):
        self._data = None

    def load(self, data: bytes) -> None:
        if len(data) != _SIZE or b".MES\0" not in data[:_B].upper():
            raise SaveEditorError("not an AI5WIN flag file")
        self._data = bytearray(data)

    def dump(self) -> bytes:
        return bytes(self._data)

    def fields(self) -> list:
        script = bytes(self._data[:_B]).split(b"\0", 1)[0].decode("cp932", "replace")
        return [SaveField((i,), f"B[{i}]", "int", self._data[_B + i], script) for i in range(_N)]

    def set_field(self, path: tuple, value) -> None:
        try:
            i = int(path[0])
            if not 0 <= i < _N:
                raise IndexError
        except (IndexError, TypeError, ValueError) as e:
            raise SaveEditorError("no such value in this save") from e
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, int) or not 0 <= value <= 255:
            raise SaveEditorError("a flag holds a whole number from 0 to 255", "cheats.err_value_range", low=0, high=255)
        self._data[_B + i] = value
