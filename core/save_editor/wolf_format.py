"""Wolf RPG Editor — binary save adapter for the Save Editor UI.

Obfuscation primitives live in ``core.engines.wolf``; unlock + variable
database parsing live in ``crypt.wolf``. This module only bridges that into
the shared ``SaveField`` list the dialog expects.
"""
import struct

from .base import SaveEditorError, SaveField, _Format


class WolfFormat(_Format):
    """Wolf RPG Editor saves.

    The file is obfuscated and its values live in a variable database near
    the end (``crypt.wolf``). Field names come from the game's own database
    when it is lying about; a game that packs it away still gets every
    value, just numbered.
    """
    name = "Wolf RPG"
    engine = "Wolf RPG Editor"

    def __init__(self):
        self._save = None
        self.source_path = None
        # Where the game is installed, when the caller knows (open_save sets it): a save opened out of a backup
        # has no game beside it to take its labels from.
        self.game_dir = None
        # Told how long the database scan has been going, and able to call
        # it off — see open_save. None means let it run. Matters here for
        # the same reason it does for GVAS's key search: registry.py marks
        # this reader "expensive" ("roughly a second per megabyte"), and
        # until _locate() had a way to be interrupted, that was also
        # roughly how long Cancel did nothing on a large or mismatched file.
        self.progress = None
        self._started = None
        # The common events' own variables this save lists besides its usual values (show_more), None for none.
        self.more_shown = None

    def _tick(self) -> bool:
        if self.progress is None:
            return True
        import time
        if self._started is None:
            self._started = time.monotonic()
        return self.progress(time.monotonic() - self._started) is not False

    def load(self, data: bytes) -> None:
        from core.engines.wolf import WolfError
        from core.save_editor.crypt.wolf import loads
        try:
            self._save = loads(data, save_path=self.source_path, on_tick=self._tick, game_dir=self.game_dir)
        except (WolfError, struct.error, IndexError, ValueError) as e:
            raise SaveEditorError(str(e)) from e
        if self.more_shown:
            self.more_shown = self._save.show_commons(self.more_shown)

    def dump(self) -> bytes:
        return self._save.dump()

    def party_views(self) -> dict:
        """The party's own tables, as the paths of their values (crypt.wolf.WolfValues.party)."""
        found = self._save.party()
        out = {k: [(i,) for i in v] for k, v in found.items() if k != "actors"}
        if found.get("actors"):
            out["actors"] = [dict(a, rows=[(i,) for i in a["rows"]]) for a in found["actors"]]
        return out

    def bag_things(self) -> dict:
        """{path: (table, the thing's number)} of the values counting what the party carries
        (crypt.wolf.WolfValues.bag_things)."""
        return {(i,): thing for i, thing in self._save.bag_things().items()}

    def value_things(self) -> dict:
        """{path: what an event calls it} of the game's variables (crypt.wolf.WolfValues.value_things)."""
        return {(i,): thing for i, thing in self._save.value_things().items()}

    def bag_room(self) -> dict:
        """{table: {number: name}} of the things the game lists past the end of this save's bag tables."""
        return self._save.bag_room()

    def grow_rows(self, table: str, number: int, value: int) -> None:
        """Rows for the bag *table* up to the thing *number*, which gets *value* (crypt.wolf.WolfValues.grow)."""
        self._save.grow(table, int(number), int(value))

    def shrink_rows(self) -> None:
        self._save.shrink()

    def more_values(self):
        """What this save can also list when asked (show_more): {"events": how many common events keep
        something in their own variables}, or None."""
        return self._save.common_room()

    def prepare_more(self) -> None:
        """Read what show_more will want from the game's files (crypt.wolf.WolfValues.prepare_commons)."""
        self._save.prepare_commons()

    def show_more(self, on: bool, keep=(), labels=()) -> None:
        """List the common events' own variables, or stop (crypt.wolf.WolfValues.show_commons). What is listed
        is remembered in more_shown, which a second reader of the same save is given: it lists the same."""
        self.more_shown = self._save.show_commons(bool(on), keep=[p[0] for p in keep], labels=labels)

    def fields(self) -> list:
        return [SaveField((i,), name, kind, value, name.split(" / ")[0])
                for i, name, kind, value in self._save.values()]

    def set_field(self, path: tuple, value) -> None:
        self._save.set_value(path[0], value)
