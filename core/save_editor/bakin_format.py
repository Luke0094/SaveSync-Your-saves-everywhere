"""SaveSync — RPG Developer Bakin save slots (.sgs): the game's global variables. See core/engines/bakin_sgs."""
import math

from .base import SaveEditorError, SaveField, _Format


class BakinFormat(_Format):
    name = "RPG Developer Bakin"  # i18n-ignore (engine name, an identifier)
    engine = "RPG Developer Bakin"  # i18n-ignore (engine name, an identifier)

    def __init__(self):
        self._save = None

    def load(self, data: bytes) -> None:
        from core.engines.bakin_sgs import SgsError, SgsSave
        try:
            self._save = SgsSave(data)
        except SgsError as e:
            raise SaveEditorError(str(e)) from e

    def parse_is_plausible(self) -> bool:
        return self._save is not None and bool(self._save.globals)

    def dump(self) -> bytes:
        return self._save.to_bytes()

    def fields(self) -> list:
        return [SaveField((i,), name, "float" if kind == 0 else "str", value, "")
                for i, (name, kind, value) in enumerate(self._save.globals)]

    def set_field(self, path: tuple, value) -> None:
        try:
            row = self._save.globals[path[0]]
        except (IndexError, TypeError) as e:
            raise SaveEditorError("no such value in this save") from e
        if row[1] == 0:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SaveEditorError("a number is needed")
            value = float(value)
            if math.isnan(value) or math.isinf(value):
                raise SaveEditorError("not a number the game can keep")
        elif not isinstance(value, str):
            raise SaveEditorError("text is needed")
        row[2] = value
