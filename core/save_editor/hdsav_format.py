"""SaveSync — .hdsav saves (a Unity game's big-endian binary save). See core/engines/hdsav.

Shown: every location's and every character's variables (money, inventory counts, affection, what is open ...),
the player's names and the characters' nicknames. Not shown: the rest is the game's machinery (schedules, render
tags, the scene being read), and the scene-replay snapshots some saves carry keep the values they were taken with.
Written back from the parsed save, so values change and nothing is added; a leftover tail from an older, longer
save (the game does not truncate its file) is dropped.
"""
import math

from .base import SaveEditorError, SaveField, _Format


class HdsavFormat(_Format):
    name = ".hdsav (big-endian binary)"  # i18n-ignore (format name, an identifier)
    engine = "Unity"  # i18n-ignore (engine name, an identifier)

    def __init__(self):
        self._v = None

    def load(self, data: bytes) -> None:
        from core.engines.hdsav import HdsavError, loads
        try:
            self._v, end = loads(data)
        except HdsavError as e:
            raise SaveEditorError(str(e)) from e
        # Everything read must come back byte for byte - only an old save's leftover tail may be dropped. (The
        # value round trip would not notice a part it shows no values from, such as the scene snapshots.)
        rebuilt = self.dump()
        if rebuilt != data[:end]:
            raise SaveEditorError("this save does not rebuild as it was read")
        self.verify_exact = end == len(data)

    def parse_is_plausible(self) -> bool:
        return self._v is not None and bool(self._v["gameState"]["characters"])

    def dump(self) -> bytes:
        from core.engines.hdsav import build
        return build(self._v)

    # ── fields ────────────────────────────────────────────────────────────────────────────────────────────────

    def _owners(self):
        """(kind, index, entry, group) for every location and character."""
        from core.engines.hdsav import character_name, location_name
        gs = self._v["gameState"]
        for i, c in enumerate(gs["characters"]):
            yield "c", i, c, character_name(c["type"])
        for i, loc in enumerate(gs["locations"]):
            yield "l", i, loc, location_name(loc["type"])

    def fields(self) -> list:
        out = [SaveField(("hdr", "mainName"), "mainName", "str", str(self._v["mainName"]), "")]
        for kind, i, owner, group in self._owners():
            ext = owner["extensions"] if kind == "c" else []
            if len(ext) > 1:
                for key in ("forename", "lastname"):
                    out.append(SaveField(("main", i, key), key, "str", str(ext[1][key]), group))
            if ext:
                out.append(SaveField(("nick", i), "nickname", "str", str(ext[0]["nickname"]), group))
            for j, var in enumerate(owner["statusManager"]):
                out.append(SaveField(("var", kind, i, j), str(var["name"]), "float", var["value"], group))
        return out

    def set_field(self, path: tuple, value) -> None:
        gs = self._v["gameState"]
        try:
            if path[0] == "var":
                _, kind, i, j = path
                owner = (gs["characters"] if kind == "c" else gs["locations"])[i]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise SaveEditorError("a number is needed")
                value = float(value)
                if math.isnan(value) or math.isinf(value):
                    raise SaveEditorError("not a number the game can keep")
                owner["statusManager"][j]["value"] = value
                return
            if not isinstance(value, str):
                raise SaveEditorError("text is needed")
            if path[0] == "hdr":
                self._v["mainName"] = value
            elif path[0] == "main":
                _, i, key = path
                ext = gs["characters"][i]["extensions"][1]
                self._check_utf(value)
                ext[key] = value
            elif path[0] == "nick":
                self._check_utf(value)
                gs["characters"][path[1]]["extensions"][0]["nickname"] = value
            else:
                raise SaveEditorError("no such value in this save")
        except (IndexError, KeyError, ValueError) as e:
            raise SaveEditorError("no such value in this save") from e

    @staticmethod
    def _check_utf(value: str) -> None:
        from core.engines.hdsav import mutf8_encode
        if len(mutf8_encode(value)) > 0xFFFF:
            raise SaveEditorError("this text is too long for the save")
