"""SaveSync — LiveMaker saves (save.dat): the game's own variables, by name, slot by slot. See core/engines/livemaker.

Shown: the globals of each slot and of the status entry (what holds across slots). Not shown: the variables of
the call stack the save caught mid-script and the engine's own working ones (names starting "_"), which are not
the player's state and which changing would only confuse the script it resumes into; nor the arrays too big to be
anyone's state value by value - a game's map kept as a 60x99x13 table is 77,220 numbers per slot.
"""
from .base import SaveEditorError, SaveField, _Format

_KIND = {1: "int", 2: "float", 3: "bool", 4: "str"}
_ENGINE_OWN = ("PrevIndex", "pri")
_MAX_ELEMENTS = 5000        # past this, an array is data the game works with (a map), not values to edit


class LiveMakerFormat(_Format):
    name = "LiveMaker"  # i18n-ignore (engine / format name, an identifier)
    engine = "LiveMaker"  # i18n-ignore (engine / format name, an identifier)

    def __init__(self):
        self._save = None

    def load(self, data: bytes) -> None:
        from core.engines.livemaker import LiveMakerError, LiveMakerSave, is_save
        if not is_save(data):
            raise SaveEditorError("not a LiveMaker save")
        try:
            self._save = LiveMakerSave(data)
        except LiveMakerError as e:
            raise SaveEditorError(str(e)) from e

    def parse_is_plausible(self) -> bool:
        return self._save is not None and any(e.lists for e in self._save.entries)

    def dump(self) -> bytes:
        return self._save.to_bytes()

    @staticmethod
    def _shown(var) -> bool:
        name = var.name
        return (var.scope == -1 and not name.startswith("_") and name not in _ENGINE_OWN
                and len(var.values) <= _MAX_ELEMENTS)

    def fields(self) -> list:
        out = []
        for e in self._save.entries:
            if not e.lists:
                continue
            label = self._save.slot_label(e)
            group = f"{e.name} — {label}" if label else e.name
            for li, (_s, _e, variables) in enumerate(e.lists):
                for vi, var in enumerate(variables):
                    if not self._shown(var):
                        continue
                    many = len(var.values) > 1 or bool(var.dims)
                    for xi in range(len(var.values)):
                        out.append(SaveField((e.name, li, vi, xi),
                                             f"{var.name}[{xi}]" if many else var.name,
                                             _KIND[var.type], var.value(xi), group))
        return out

    def set_field(self, path: tuple, value) -> None:
        from core.engines.livemaker import LiveMakerError
        entry, li, vi, xi = path
        try:
            var = self._save.entry(entry).lists[li][2][vi]
        except (LiveMakerError, IndexError) as e:
            raise SaveEditorError("no such value in this save") from e
        if not self._shown(var):
            raise SaveEditorError("this is the engine's own working value, not the game's state")
        if var.type == 1 and isinstance(value, float):
            if not value.is_integer():
                raise SaveEditorError("this value is a whole number in the save", "cheats.err_value_whole")
            value = int(value)
        if var.type == 1 and isinstance(value, int) and not -(1 << 31) <= value < (1 << 31):
            raise SaveEditorError("this value must stay between -2147483648 and 2147483647",
                                  "cheats.err_value_range", low=-(1 << 31), high=(1 << 31) - 1)
        if var.type == 4:
            try:
                str(value).encode("cp932")
            except UnicodeEncodeError as e:
                raise SaveEditorError("the game keeps its text in Shift-JIS, which cannot hold some of these "
                                      "characters", "cheats.err_text_encoding") from e
        try:
            self._save.set_value(entry, li, vi, xi, value)
        except LiveMakerError as e:
            raise SaveEditorError(str(e)) from e
