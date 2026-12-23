import json

from .base import SaveField, _Format, _walk

class JsonFormat(_Format):
    """Plain JSON — Unity, many indie engines, and anything sane.

    When the file's own indent / newlines can be reproduced, the round trip
    is byte-exact (``verify_exact`` flips on after load). A file written in
    another style - its own spacing, a number's digits, ``\\/`` - is rewritten
    as the very text that was read, with the changed values put in their places
    (``json_spans``). Only when neither holds does it fall back to value
    equality, which is what the open gate checks for every non-exact format.
    """
    name = "JSON"
    engine = "JSON"
    verify_exact = False
    # Whether the save's lists are its engine's fixed structures (RPG Maker's tones, colours, event pages), never
    # collections to add to: see table_at.
    fixed_lists = False

    def __init__(self):
        self.data = None
        self._encoding = "utf-8"
        self._bom = False
        self._indent = None          # None = compact
        self._newline = "\n"
        self._trailing_nl = False
        self.verify_exact = False
        self._spans = None           # where each value is in the text read (json_spans), when a style cannot give it back

    def load(self, data: bytes) -> None:
        self._bom = data.startswith(b"\xef\xbb\xbf")
        text = data.decode("utf-8-sig" if self._bom else "utf-8")
        self._trailing_nl = text.endswith("\n")
        self._newline = "\r\n" if "\r\n" in text else "\n"
        # Pretty-printed files use a 2- or 4-space indent after the first
        # newline; everything else is written compact.
        self._indent = None
        if "\n" in text:
            for candidate in (4, 2):
                if f"\n{' ' * candidate}\"" in text.replace("\r\n", "\n") \
                        or f"\n{' ' * candidate}{{" in text.replace("\r\n", "\n") \
                        or f"\n{' ' * candidate}[" in text.replace("\r\n", "\n"):
                    self._indent = candidate
                    break
            if self._indent is None and text.lstrip()[:1] in "{[":
                # Multiline but no obvious indent — still prefer indent=2 over
                # crushing to one line when the source had newlines.
                self._indent = 2
        self.data = json.loads(text)
        self._spans = None
        if self._styled() != data:
            from .json_spans import Spans
            self._spans = Spans.of(text, self.data)
        # Prefer the byte-exact gate when the rebuild matches the file.
        self.verify_exact = (self.dump() == data)

    def dump(self) -> bytes:
        exact = self._exact()
        return exact if exact is not None else self._styled()

    def _exact(self) -> "bytes | None":
        """The file as it was read with the changed values in their places, or None when that cannot be done
        (see json_spans): the caller writes in a style."""
        if self._spans is None:
            return None
        text = self._spans.rewrite(self.data)
        if text is None:
            return None
        raw = text.encode("utf-8")
        return (b"\xef\xbb\xbf" + raw) if self._bom else raw

    def _styled(self) -> bytes:
        if self._indent is not None:
            text = json.dumps(self.data, ensure_ascii=False, indent=self._indent)
            if self._newline == "\r\n":
                text = text.replace("\n", "\r\n")
        else:
            text = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        if self._trailing_nl and not text.endswith(("\n", "\r\n")):
            text += self._newline
        raw = text.encode("utf-8")
        return (b"\xef\xbb\xbf" + raw) if self._bom else raw

    def fields(self) -> list:
        return _walk(self.data)

    def find_container(self, tail: tuple):
        tail = tuple(str(x) for x in tail)

        def walk(node, path, depth):
            if depth > 6:
                return None
            items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
            for k, v in items:
                here = path + (k,)
                if isinstance(v, dict) and tuple(str(x) for x in here[-len(tail):]) == tail:
                    return here
                if isinstance(v, (dict, list)):
                    hit = walk(v, here, depth + 1)
                    if hit is not None:
                        return hit
            return None
        return walk(self.data, (), 0)

    @staticmethod
    def _kind(v):
        if isinstance(v, bool):
            return "bool"
        if isinstance(v, int):
            return "int"
        if isinstance(v, float):
            return "float"
        if isinstance(v, str):
            return "str"
        return None

    def table_at(self, path: tuple):
        # Only where the values ARE the document's tree (fields read straight from self.data and written straight
        # back): a format that lays its own reading over it (Easy Save's typed entries, Tyrano's state, Naninovel's
        # JSON inside JSON) would not list the new entry where it is put.
        if (type(self).fields is not JsonFormat.fields or type(self).set_field is not JsonFormat.set_field
                or len(path) < 1):
            return None
        try:
            node, parent = self.data, None
            for k in path[:-1]:
                parent, node = node, node[k]
        except (KeyError, IndexError, TypeError):
            return None
        # (Unity's dictionary as two lists: one more value with no key beside it would break the pairing)
        if isinstance(parent, dict) and set(parent) == {"keys", "values"}:
            return None
        if isinstance(node, dict):
            # RPG Maker's JsonEx marks every object it writes: "@c" (its id, for references), "@a" (an array kept as
            # an object). Those are bookkeeping, not entries. "@" names the CLASS of an object - Game_Party,
            # Game_Picture -: its fields are the engine's, not a collection. Easy Save's "__type" likewise.
            if "@" in node or set(node) == {"keys", "values"} or any(str(k).startswith("__") for k in node):
                return None
            entries = {k: v for k, v in node.items() if not str(k).startswith("@")}
            if not entries:
                return None
            kinds = {self._kind(v) for v in entries.values()}
            key = "str"
        elif isinstance(node, list):
            if not node or self.fixed_lists:
                return None
            kinds = {self._kind(v) for v in node}
            key = "index"
        else:
            return None
        from .base import TABLE_KINDS
        if len(kinds) != 1 or None in kinds or next(iter(kinds)) not in TABLE_KINDS[key]:
            return None
        if str(path[-1]).startswith("@"):
            return None                    # (the row of a mark itself: see above)
        return {"box": tuple(path[:-1]), "key": key, "kind": kinds.pop(),
                "taken": {str(k) for k in node} if key == "str" else set()}

    def add_entry(self, container: tuple, key, value) -> None:
        from .base import SaveEditorError
        node = self.data
        for k in container:
            node = node[k]
        if isinstance(node, list):
            if key is not None and str(key) != str(len(node)):
                raise SaveEditorError("this list takes new entries at its end")
            node.append(value)
            return
        if not isinstance(node, dict) or str(key) in node:
            raise SaveEditorError("this table cannot take that entry")
        node[str(key)] = value

    def find_list(self, tail: tuple):
        """The path of the first list whose keys end with *tail* (``("switches", "_data", "@a")``), or None."""
        tail = tuple(str(x) for x in tail)

        def walk(node, path, depth):
            if depth > 6:
                return None
            items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
            for k, v in items:
                here = path + (k,)
                if isinstance(v, list) and tuple(str(x) for x in here[-len(tail):]) == tail:
                    return here
                if isinstance(v, (dict, list)):
                    hit = walk(v, here, depth + 1)
                    if hit is not None:
                        return hit
            return None
        return walk(self.data, (), 0)

    def fill_slot(self, container: tuple, index, value) -> None:
        """``list[index] = value`` where the list at *container* has nothing (null, or not that long yet) - what
        RPG Maker MV/MZ does for a switch or variable set the first time: JavaScript fills the gap with null."""
        from .base import SaveEditorError
        node = self.data
        for k in container:
            node = node[k]
        index = int(index)
        if not isinstance(node, list) or index < 0 or (index < len(node) and node[index] is not None):
            raise SaveEditorError("that place cannot take it")
        if not hasattr(self, "_slot_before"):
            self._slot_before = {}
        self._slot_before[(tuple(container), index)] = len(node)
        if index >= len(node):
            node.extend([None] * (index + 1 - len(node)))
        node[index] = value

    def clear_slot(self, container: tuple, index) -> None:
        node = self.data
        for k in container:
            node = node[k]
        index = int(index)
        before = getattr(self, "_slot_before", {}).pop((tuple(container), index), None)
        if isinstance(node, list):
            if 0 <= index < len(node):
                node[index] = None
            if before is not None and len(node) > before and all(v is None for v in node[before:]):
                del node[before:]

    def remove_entry(self, container: tuple, key) -> None:
        node = self.data
        for k in container:
            node = node[k]
        if isinstance(node, list):
            # (a list's entry went at its end: no key, or the position it took)
            if node and (key is None or str(key) == str(len(node) - 1)):
                node.pop()
            return
        node.pop(str(key), None)

    def set_field(self, path: tuple, value) -> None:
        node = self.data
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value


