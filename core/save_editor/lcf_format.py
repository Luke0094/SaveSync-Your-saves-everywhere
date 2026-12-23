from .base import SaveEditorError, SaveField, _Format

class LcfFormat(_Format):
    """RPG Maker 2000/2003 ``.lsd``. See core/lcf: chunks this reader does not
    understand travel as their own bytes, so the file rebuilds exactly."""
    name = "RPG Maker 2000/2003"  # i18n-ignore (engine / format name, an identifier)
    engine = "RPG Maker 2000/2003"  # i18n-ignore (engine / format name, an identifier)

    def __init__(self):
        self._save = None

    def load(self, data: bytes) -> None:
        from core.engines.lcf import LcfError, loads
        try:
            self._save = loads(data)
        except LcfError as e:
            raise SaveEditorError(str(e)) from e

    def dump(self) -> bytes:
        return self._save.dump()

    def fields(self) -> list:
        # (the path is what the value IS - ("items", chunk, id), ("variables", chunk, sub, n) -, not its place)
        return [SaveField(tuple(where), name, kind, value, where[0])
                for where, name, kind, value in self._save.values()]

    def set_field(self, path: tuple, value) -> None:
        from core.engines.lcf import LcfError
        try:
            self._save.set_value(tuple(path), value)
        except LcfError as e:
            raise SaveEditorError(str(e)) from e

    def party(self) -> list:
        """The ids of the actors in the party, in its order."""
        return self._save.party()

    # The party's items ("items.<id>": how many): one more kind, by its id - liblcf keeps them as three lists side
    # by side (ids, counts, uses) and how many there are, which core.engines.lcf.LsdSave.add_item keeps in step.
    # The table is ("items", <its chunk>): what an item's own path, ("items", <chunk>, <id>), is inside.
    def _items_box(self):
        at = self._save._inventory_at()
        return None if at is None or self._save.item_ids() is None else ("items", at)

    def table_at(self, path: tuple):
        if not path or path[0] != "items":
            return None
        box = self._items_box()
        if box is None:
            return None
        return {"box": box, "key": "int", "kind": "int", "taken": {str(i) for i in self._save.item_ids()}}

    def find_container(self, tail: tuple):
        return self._items_box() if tuple(str(x) for x in tail)[-1:] == ("items",) else None

    def add_entry(self, container: tuple, key, value) -> None:
        from core.engines.lcf import LcfError
        if self._items_box() is None or tuple(container) != self._items_box():
            raise SaveEditorError("this table cannot take that entry")
        try:
            self._save.add_item(int(key), int(value))
        except (LcfError, TypeError, ValueError) as e:
            raise SaveEditorError(f"this table cannot take that entry ({e})") from e

    def remove_entry(self, container: tuple, key) -> None:
        self._save.remove_item(int(key))


