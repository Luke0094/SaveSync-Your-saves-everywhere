from .base import SaveEditorError, SaveField
from .json_format import JsonFormat

class Es3Format(JsonFormat):
    """Unity Easy Save 3 with encryption turned on.

    Inside it is JSON, so once it is open it behaves like any other JSON save
    — except that Easy Save wraps every value in its own type note, which is
    bookkeeping rather than anything to edit. See crypt/es3 for where the
    password comes from.
    """
    name = "Easy Save 3"  # i18n-ignore (engine / format name, an identifier)
    engine = "Unity (Easy Save 3)"
    verify_exact = False       # (told per file, once it is read: see load)

    def __init__(self):
        super().__init__()
        self.source_path = None
        self.game_dir = None
        # Told how long the hunt for a password has been going, and able to
        # call it off — see open_save. None means let it run.
        self.progress = None
        self._iv = b""
        self._password = ""
        # The file is in Easy Save's own JSON (bare dictionary keys, boxed values: crypt.es3.to_strict), and is
        # written back in it.
        self._dialect = False
        self._dialect_mark = b""       # (the UTF-8 mark such a file began with)

    def load(self, data: bytes) -> None:
        self._read(data)
        # Left alone, the save is written back as the bytes it was - when that holds, which is told here.
        self.verify_exact = (self.dump() == data)

    def _read(self, data: bytes) -> None:
        from core.save_editor.crypt.es3 import (
            Es3Error, decrypt, find_password, is_encrypted,
        )
        if not is_encrypted(data):
            # Encryption is optional, and most games leave it off.
            return self._load_plain(data)
        if data.startswith(b"Encrypted"):
            # Text, not Easy Save's binary IV + blocks: another AES scheme (see salted_aes_json_format), whose
            # Base64 length passes the block test below now and then - never worth a password hunt.
            raise SaveEditorError("not an Easy Save 3 file")
        if len(data) <= 16 or (len(data) - 16) % 16:
            # Encrypted Easy Save is a 16-byte IV and whole AES blocks: bytes of any other length cannot be one, and
            # hunting the game's archives for a password (tens of seconds on a large game) would be for nothing.
            raise SaveEditorError("not an Easy Save 3 file")
        # Probe round-trips may already carry the password the first reader
        # found — skip a second archive hunt.
        if not self._password:
            self._password = find_password(
                data, self.source_path, self.game_dir, progress=self.progress)
        if not self._password:
            raise SaveEditorError(
                "this Easy Save 3 file is encrypted and its password is not "
                "in the game's files — put the key in an es3.key file beside "
                "the save")
        self._iv = self._iv or data[:16]
        try:
            self._load_plain(decrypt(data, self._password))
        except Es3Error as e:
            raise SaveEditorError(str(e)) from e

    def _load_plain(self, data: bytes) -> None:
        """The JSON inside: strict as most games' is, or Easy Save's own dialect made strict first."""
        from core.save_editor.crypt.es3 import to_strict
        self._dialect = False
        self._dialect_mark = b""
        try:
            return JsonFormat.load(self, data)
        except ValueError:
            try:
                strict = to_strict(data.decode("utf-8-sig"))
            except UnicodeDecodeError:
                strict = None
            if strict is None:
                raise
        self._dialect = True
        self._dialect_mark = data[:3] if data.startswith(b"\xef\xbb\xbf") else b""
        try:
            JsonFormat.load(self, strict.encode("utf-8"))
        except ValueError:
            self._dialect = False
            raise

    def _styled(self) -> bytes:
        # Easy Save's own layout, not the compact one: the closest to what the game writes.
        from core.save_editor.crypt.es3 import dumps
        return dumps(self.data)

    def dump(self) -> bytes:
        from core.save_editor.crypt.es3 import encrypt, from_strict, undo_strict
        # The text as it was read, with the changed values in their places (JsonFormat._exact): a save opened
        # and left alone comes back out as the identical file. Written anew, in Easy Save's layout, only when
        # an entry was added or the text could not be followed.
        plain = self._exact()
        if plain is None:
            plain = self._styled()
            if self._dialect:
                plain = self._dialect_mark + from_strict(plain.decode("utf-8")).encode("utf-8")
        elif self._dialect:
            plain = self._dialect_mark + undo_strict(plain.decode("utf-8")).encode("utf-8")
        return encrypt(plain, self._password, self._iv) if self._password else plain

    def fields(self) -> list:
        # Easy Save stores each value as {"__type": ..., "value": ...}. The
        # type is not the player's business, and the name reads better without
        # the ".value" that every single entry would otherwise carry.
        from core.save_editor.crypt.es3 import BARE_KEY, BOXED_VALUE
        out = []
        for f in super().fields():
            if f.path and f.path[-1] == "__type":
                continue
            label = f.label
            if self._dialect:
                # (the marks of Easy Save's dialect are not part of any name: see crypt.es3)
                label = label.replace(BOXED_VALUE, "value").replace(BARE_KEY, "")
            if label.endswith(".value"):
                label = label[:-len(".value")]
            out.append(SaveField(f.path, label, f.kind, f.value, f.group))
        return out


