"""SaveSync — a JSON save sealed as "Encrypted" + Base64(HMAC | IV | AES-CBC) (see crypt/salted_aes).

Opened, it is plain JSON and is edited like any; written back, it is sealed again with the key it was opened with
and the IV it had, so an untouched save comes back byte for byte. The JSON is written the way the game's LitJson
writes it - compact, every non-ASCII character as an upper-case \\uXXXX escape - and each number keeps the int or
double form it had: LitJson's reads are strict about it.
"""
import json
import re

from .base import SaveEditorError, SaveField
from .json_format import JsonFormat

# \uxxxx escapes (not an escaped backslash followed by "u"), to write them upper-case as LitJson does.
_ESCAPE = re.compile(r"(?<!\\)((?:\\\\)*)\\u([0-9a-f]{4})")


class SaltedAesJsonFormat(JsonFormat):
    name = "Encrypted JSON (AES + HMAC)"  # i18n-ignore (format name, an identifier)
    engine = "Unity"  # i18n-ignore (engine name, an identifier)

    def __init__(self):
        super().__init__()
        self._recipe = None
        self._iv = b""

    def load(self, data: bytes) -> None:
        from core.save_editor.crypt.salted_aes import SealError, open_sealed
        try:
            plain, self._recipe, self._iv = open_sealed(data)
        except SealError as e:
            raise SaveEditorError(str(e)) from e
        try:
            super().load(plain)
        except (UnicodeDecodeError, ValueError) as e:
            raise SaveEditorError("the save opened, but what is inside is not JSON") from e
        # (JsonFormat compared its own text with the plaintext; what is written is the sealed file)
        self.verify_exact = self.dump() == data

    def _json_text(self) -> str:
        text = json.dumps(self.data, ensure_ascii=True, separators=(",", ":"))
        return _ESCAPE.sub(lambda m: m.group(1) + "\\u" + m.group(2).upper(), text)

    def dump(self) -> bytes:
        from core.save_editor.crypt.salted_aes import seal
        if self._recipe is None:
            return super().dump()
        return seal(self._json_text().encode("utf-8"), self._recipe, self._iv)

    # ── values: the XOR-ed ones as the numbers they stand for, each number in its own form ────────────────────

    def _xor_of(self, path: tuple):
        if self._recipe is None:
            return None
        return self._recipe.xor_fields.get(tuple(path))

    def fields(self) -> list:
        from core.save_editor.crypt.salted_aes import to_int32
        out = []
        for f in super().fields():
            key = self._xor_of(f.path)
            if key is not None and isinstance(f.value, int) and not isinstance(f.value, bool):
                f = SaveField(f.path, f.label, f.kind, to_int32(f.value ^ key), f.group)
            out.append(f)
        return out

    def _current(self, path: tuple):
        node = self.data
        for key in path:
            node = node[key]
        return node

    def set_field(self, path: tuple, value) -> None:
        from core.save_editor.crypt.salted_aes import to_int32
        try:
            old = self._current(path)
        except (KeyError, IndexError, TypeError):
            old = None
        if isinstance(old, int) and not isinstance(old, bool) and isinstance(value, float):
            if not value.is_integer():
                raise SaveEditorError("this value is a whole number in the save", "cheats.err_value_whole")
            value = int(value)
        elif isinstance(old, float) and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        key = self._xor_of(path)
        if key is not None and isinstance(value, int) and not isinstance(value, bool):
            if not -(1 << 31) <= value < (1 << 31):
                raise SaveEditorError("this value must stay between -2147483648 and 2147483647",
                                      "cheats.err_value_range", low=-(1 << 31), high=(1 << 31) - 1)
            value = to_int32(value ^ key)
        super().set_field(path, value)
