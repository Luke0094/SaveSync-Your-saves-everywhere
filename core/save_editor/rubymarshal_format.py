"""Ruby Marshal — thin adapter over ``core.engines.rubymarshal``."""
from .base import SaveEditorError, SaveField, _Format


class RubyMarshalFormat(_Format):
    """RPG Maker XP / VX / VX Ace, and anything else Ruby dumped.

    See ``core.engines.rubymarshal``: several Marshal streams back to back,
    walked as a graph of arrays, hashes and objects.
    """
    name = "Ruby Marshal"
    engine = "RPG Maker XP/VX/VX Ace"

    def __init__(self):
        self._save = None

    def load(self, data: bytes) -> None:
        from core.engines.rubymarshal import MarshalError, open_save
        try:
            self._save = open_save(data)
        except MarshalError as e:
            raise SaveEditorError(str(e)) from e

    def dump(self) -> bytes:
        return self._save.dump()

    def fields(self) -> list:
        return [SaveField(path, label, kind, value, group)
                for path, label, kind, value, group in self._save.values()]

    def set_field(self, path: tuple, value) -> None:
        self._save.set_value(path, value)

    def table_at(self, path: tuple):
        return self._save.table_at(path)

    def find_container(self, tail: tuple):
        return self._save.find_hash(tuple(str(x) for x in tail))

    def add_entry(self, container: tuple, key, value) -> None:
        try:
            self._save.add_pair(container, int(key), int(value))
        except (TypeError, ValueError, IndexError) as e:
            raise SaveEditorError(f"this table cannot take that entry ({e})") from e

    def remove_entry(self, container: tuple, key) -> None:
        self._save.remove_pair(container, int(key))

    def find_list(self, tail: tuple):
        return self._save.find_list(tuple(str(x) for x in tail))

    def fill_slot(self, container: tuple, index, value) -> None:
        if not hasattr(self, "_slot_before"):
            self._slot_before = {}
        try:
            before = self._save.fill_slot(container, int(index), value)
        except (TypeError, ValueError, IndexError) as e:
            raise SaveEditorError(f"that place cannot take it ({e})") from e
        self._slot_before[(tuple(container), int(index))] = before

    def clear_slot(self, container: tuple, index) -> None:
        before = getattr(self, "_slot_before", {}).pop((tuple(container), int(index)), None)
        self._save.clear_slot(container, int(index), before)
