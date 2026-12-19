from .base import SaveEditorError, SaveField, _Format


class NrbfFormat(_Format):
    """A .NET BinaryFormatter save (MS-NRBF) - what many Unity games write with ``BinaryFormatter.Serialize``,
    whatever they call the file (.sav, .dat, .fun, .data, no extension at all). See core/engines/nrbf: the file names
    its own classes and members, so every value comes with the way to it; an edit puts new bytes where the old ones
    were and leaves the rest of the stream exactly as it was."""
    name = ".NET BinaryFormatter"  # i18n-ignore (format name, an identifier)
    engine = ".NET"  # i18n-ignore (engine / format name, an identifier)

    def __init__(self):
        self._save = None

    def load(self, data: bytes) -> None:
        from core.engines.nrbf import NrbfError, loads
        try:
            self._save = loads(data)
        except NrbfError as e:
            raise SaveEditorError(str(e)) from e

    def parse_is_plausible(self) -> bool:
        return self._save is not None and bool(self._save.classes())

    def dump(self) -> bytes:
        return self._save.dump()

    def fields(self) -> list:
        return [SaveField(tuple(path), label, kind, value, group)
                for path, label, kind, value, group in self._save.values()]

    def set_field(self, path: tuple, value) -> None:
        from core.engines.nrbf import NrbfError
        try:
            self._save.set_value(tuple(path), value)
        except NrbfError as e:
            raise SaveEditorError(str(e)) from e
