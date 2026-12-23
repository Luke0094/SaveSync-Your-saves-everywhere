"""Ren'Py save files.

A ``.save`` is a ZIP holding a ``log`` entry — a pickle of the whole game
state — plus a screenshot, a small JSON blob, and (since Ren'Py 8) a
``signatures`` entry.

Two things make this format its own module rather than a few lines:

**The pickle is never executed.** Unpickling a Ren'Py save would import and
construct the game's own classes, which is the same as running code from a
file — the thing Ren'Py's own security page warns about. Instead the opcode
stream is walked with ``pickletools`` (which only reads), values are found by
their names, and an edit splices new bytes over the old ones. Nothing in the
save is ever instantiated.

**Ren'Py 8 refuses a save whose signature does not match.** The signature is
ECDSA over the ``log`` bytes, made with a key that lives on the player's own
machine. So an edited save is re-signed with that same key, and if the key
cannot be found the save is NOT written: handing back a file the game will
reject is worse than saying no.
"""
import base64
import io
import logging
import os
import pickletools
import re
import struct
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)


class RenpyError(Exception):
    pass


# The mark the pickle stack uses to remember where a run of items began.
_MARK = object()
# Keys whose value names the record holding them, so a repeated field can be
# told apart: the reward of Task[first] rather than the fourth "money".
_IDENTIFIERS = ("objectname", "name", "id", "label", "title")
# Ren'Py's undo buffer. It is a copy of past states, not the state itself:
# editing it changes nothing a player would see, and it is nearly half of
# everything in the file.
_ROLLBACK = "RollbackLog"
# Ren'Py's own container types. Naming them in a path adds a word to every
# step and tells nobody anything: "perks.RevertableDict.description"
# is the same address as "perks.description", only longer. Classes
# the GAME defined are kept, because those do identify what a value belongs
# to — Task[first] is worth saying.
_PLUMBING = frozenset({
    "RevertableDict", "RevertableList", "RevertableSet", "RevertableObject",
    "dict", "list", "set", "tuple", "defaultdict", "OrderedDict",
})


class _Node:
    """A stand-in for one object in the stream — never the object itself."""
    __slots__ = ("kind", "cls", "items", "value", "span", "shape", "insert_at", "built", "module",
                 "memo", "memo_at", "klass", "parent")

    def __init__(self, kind, value=None, span=None, cls=""):
        self.kind = kind          # dict | list | obj | class | scalar | other
        self.cls = cls
        self.items = []
        self.value = value
        self.span = span
        # What a "list" node really is (list, tuple, set, frozenset): only a list can take one more item. Not the
        # class, which names the path a value is listed under.
        self.shape = ""
        # Where in the stream this object was last on top of the stack - where one more item can be added to it
        # (RenpySave.add_entry) - and whether a BUILD folded a state into it (or it was that state).
        self.insert_at = None
        self.built = False
        self.module = ""          # the module of the class (or of an object's class) the stream names
        # Where the stream can name it again (RenpySave.add_row): its memo index, the position it was memoised
        # at, the class node an object was made from, and the container it was first put in.
        self.memo = None
        self.memo_at = None
        self.klass = None
        self.parent = None


# The containers that take one more item, by what the stream calls them (see RenpySave.table_at).
_DICT_TYPES = frozenset({"RevertableDict", "defaultdict", "OrderedDict"})
_LIST_TYPES = frozenset({"RevertableList"})


class _Inert(dict):
    """What every class in a save becomes for _loads_inertly: a thing that takes whatever is put in it and does
    nothing - no game or Ren'Py code is ever imported, let alone run."""
    __hash__ = object.__hash__

    def __new__(cls, *args, **kwargs):
        return dict.__new__(cls)

    def __init__(self, *args, **kwargs):
        pass

    def __setstate__(self, state):
        pass

    def append(self, item):
        pass

    def extend(self, items):
        pass

    def add(self, item):
        pass


def _loads_inertly(log: bytes) -> None:
    """Unpickle *log* for real, every class standing in as _Inert: the proof that the stream still makes sense to
    an unpickler - every opcode in reach, the stack and the memo in step - after something was added to it.
    Raises when it does not."""
    import pickle

    class _Unpickler(pickle.Unpickler):
        def find_class(self, module, name):
            return _Inert

        def persistent_load(self, pid):
            raise pickle.UnpicklingError("a persistent id")

    _Unpickler(io.BytesIO(log), encoding="bytes").load()


def _label(trail) -> str:
    """The name a value or object at *trail* is listed under (see _describe)."""
    parts = [str(t) for t in trail]
    if parts and parts[0].isdigit():
        parts = parts[1:]
    return ".".join(parts)


def _describe(node, trail, out, seen=None, where=None, aliases=None, box=None, slot=None, owner=None):
    """Give every scalar under *node* the path that identifies it.

    A pickle writes an object once and refers back to it afterwards, so an
    object kept in two places is listed under whichever came first. *where*
    remembers that first place, and *aliases* collects every later mention as
    ``(trail it was mentioned at, trail it was listed at)``: the one thing that
    says two places in the save hold the same object.
    """
    if seen is None:
        seen = set()
    if not isinstance(node, _Node):
        return
    if id(node) in seen:
        if aliases is not None and where is not None and node.kind != "scalar":
            first = where.get(id(node))
            if first is not None:
                aliases.append((trail, first))
        return
    seen.add(id(node))
    if where is not None and node.kind != "scalar":
        where[id(node)] = trail
    if node.kind == "scalar":
        key = trail[-1] if trail else ""
        if node.cls and key and not str(key).startswith("_"):
            # The first step is the save's position in the outermost list,
            # which is always the same and says nothing.
            parts = [str(t) for t in trail]
            if parts and parts[0].isdigit():
                parts = parts[1:]
            # A name opening with an underscore is Ren'Py talking to itself —
            # the dialogue history, the set of defaults, an object's version
            # stamp. Editing those does nothing a player would see. The test
            # allows for a step carrying its class in front of the key, as in
            # "store._history_list", where the underscore is not first.
            if any(p.startswith("_") or "._" in p for p in parts):
                return
            out.append({"name": ".".join(parts), "kind": node.cls,
                        "value": node.value,
                        "start": node.span[0], "end": node.span[1],
                        # (the container it is in, its key or position there, and the object that container
                        # belongs to: see RenpySave.table_at)
                        "box": box, "slot": slot, "owner": owner})
        return
    # BUILD folds a state dict into an object, so one node can hold both
    # (key, value) pairs and bare items. Take them as they come.
    pairs = [it for it in node.items if isinstance(it, tuple)]
    loose = [it for it in node.items if not isinstance(it, tuple)]
    named = ""
    for key, child in pairs:
        if (key in _IDENTIFIERS and isinstance(child, _Node)
                and child.kind == "scalar" and child.cls == "str"):
            named = str(child.value)
            break
    cls = "" if node.cls in _PLUMBING else (node.cls or "")
    here = f"{cls}[{named}]" if named else cls
    if node.cls.startswith(_ROLLBACK):
        return
    inner = node if node.kind == "obj" and node.cls not in _PLUMBING else owner
    for key, child in pairs:
        step = f"{here}.{key}" if here else str(key)
        _describe(child, trail + (step,), out, seen, where, aliases, node, key, inner)
    for i, child in enumerate(loose):
        step = f"{here}[{i}]" if here else str(i)
        _describe(child, trail + (step,), out, seen, where, aliases, node, i, inner)


# A value is offered when a name is followed straight away by a scalar — the
# shape a dict takes in a pickle stream. Names are filtered to things that
# look like variables, because the stream also carries class and module names.
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Ren'Py's own bookkeeping. Editing these breaks the save rather than the game.
_INTERNAL_PREFIXES = ("_", "renpy.", "store.")
_STRING_OPS = ("SHORT_BINUNICODE", "BINUNICODE", "UNICODE", "BINUNICODE8")
_INT_OPS = ("BININT", "BININT1", "BININT2", "LONG1")
_BOOL_OPS = ("NEWTRUE", "NEWFALSE")
# The memo opcodes that sit between a key and its value.
_MEMO_OPS = ("BINPUT", "LONG_BINPUT", "PUT", "MEMOIZE", "FRAME")


def _encode_int(value: int) -> bytes:
    """The shortest pickle opcode that carries *value*, as Python's own
    pickler would choose it."""
    if 0 <= value <= 0xFF:
        return b"K" + bytes([value])                    # BININT1
    if 0 <= value <= 0xFFFF:
        return b"M" + struct.pack("<H", value)          # BININT2
    if -0x80000000 <= value <= 0x7FFFFFFF:
        return b"J" + struct.pack("<i", value)          # BININT
    raw = value.to_bytes((value.bit_length() // 8) + 1, "little", signed=True)
    return b"\x8a" + bytes([len(raw)]) + raw            # LONG1


def _encode_float(value: float) -> bytes:
    return b"G" + struct.pack(">d", float(value))       # BINFLOAT


def _encode_str(value: str) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) < 256:
        return b"\x8c" + bytes([len(raw)]) + raw        # SHORT_BINUNICODE
    return b"X" + struct.pack("<I", len(raw)) + raw     # BINUNICODE


class RenpySave:
    """One Ren'Py save, opened for reading and editing."""

    def __init__(self):
        self._entries = []       # (name, bytes) in the order the zip had them
        self._log = b""
        self._values = []        # dicts: name, kind, value, start, end
        self._aliases_raw = []   # (trail, trail): see aliases()
        self._signed = False
        self._inserts = []       # entries added to a table: see add_entry
        self._graph = {}         # the stream's roots and where each object is listed: see item_lists

    # ── reading ──────────────────────────────────────────────────────────────

    def load(self, data: bytes) -> None:
        try:
            from core.zip_guard import check_archive, read_member
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
                if "log" not in names:
                    raise RenpyError("no log entry: not a Ren'Py save")
                # (the same bounds a restore applies: a save from a friend or the cloud that unpacks to gigabytes
                # is refused, not read into memory)
                check_archive(zf)
                self._entries = [(n, read_member(zf, n)) for n in names]
        except zipfile.BadZipFile as e:       # (UnsafeArchive is one)
            raise RenpyError(f"not a usable zip archive: {e}") from e
        self._signed = any(n == "signatures" for n, _ in self._entries)
        self._log = dict(self._entries)["log"]
        self._aliases_raw = []
        self._graph = {}
        self._values = self._scan(self._log, self._aliases_raw, self._graph)
        if not self._values:
            raise RenpyError("no editable values found in the save")

    @staticmethod
    def _scan(log: bytes, aliases: list = None, graph: dict = None) -> list:
        """Every scalar in the pickle, with the path that identifies it.

        *aliases*, when given, is filled with the places an object is mentioned
        again after the one it is listed under (see _describe).

        The stream is walked by simulating the pickle STACK — pickletools says
        what each opcode takes and leaves — so the container every value sits
        in is known rather than guessed. Nothing is unpickled: the stack holds
        markers standing for objects, never objects, so no class is imported
        and no ``__reduce__`` ever runs. That is the property this whole module
        exists to keep.

        Reading the stream flat, as this used to, misses almost all of it.
        Ren'Py memoises a key name the first time it writes it and refers back
        to it afterwards, so from the second object of a class onward the keys
        are back-references and a flat pass cannot see the pair at all: 1,484
        values found in a save that holds 34,696. Worse, the ones it did find
        arrived as bare names, so nine quest rewards all called "money" were
        indistinguishable — and a value whose name is not unique cannot be
        held, because holding resolves by name and skips anything ambiguous.
        """
        try:
            ops = list(pickletools.genops(log))
        except Exception as e:
            raise RenpyError(f"could not read the save's pickle: {e}") from e
        ends = [ops[i + 1][2] for i in range(len(ops) - 1)] + [len(log)]

        stack, memo, scalars = [], {}, []

        def take_to_mark():
            out = []
            while stack:
                top = stack.pop()
                if top is _MARK:
                    return out[::-1]
                out.append(top)
            return out[::-1]

        for i, (op, arg, pos) in enumerate(ops):
            if (i & 0x7FF) == 0:
                import time
                time.sleep(0.0005)
            name = op.name
            if name == "MARK":
                stack.append(_MARK)
            elif name in ("EMPTY_DICT", "EMPTY_LIST", "EMPTY_SET"):
                node = _Node("dict" if name == "EMPTY_DICT" else "list")
                node.shape = {"EMPTY_DICT": "dict", "EMPTY_LIST": "list"}.get(name, "set")
                stack.append(node)
            elif name in ("DICT", "LIST", "FROZENSET", "TUPLE"):
                items = take_to_mark()
                node = _Node("dict" if name == "DICT" else "list")
                node.shape = {"DICT": "dict", "LIST": "list", "FROZENSET": "frozenset"}.get(name, "tuple")
                node.items = (list(zip(items[::2], items[1::2]))
                              if name == "DICT" else items)
                stack.append(node)
            elif name in ("TUPLE1", "TUPLE2", "TUPLE3"):
                n = int(name[-1])
                node = _Node("list")
                node.shape = "tuple"
                node.items = [stack.pop() for _ in range(min(n, len(stack)))][::-1]
                stack.append(node)
            elif name in ("SETITEMS", "SETITEM"):
                if name == "SETITEMS":
                    items = take_to_mark()
                else:
                    v = stack.pop() if stack else None
                    k = stack.pop() if stack else None
                    items = [k, v]
                target = stack[-1] if stack else None
                if isinstance(target, _Node):
                    for k, v in zip(items[::2], items[1::2]):
                        target.items.append(
                            (k.value if isinstance(k, _Node) else None, v))
            elif name in ("APPENDS", "APPEND"):
                items = take_to_mark() if name == "APPENDS" else (
                    [stack.pop()] if stack else [])
                target = stack[-1] if stack else None
                if isinstance(target, _Node):
                    target.items.extend(items)
                    for it in items:
                        if isinstance(it, _Node) and it.parent is None:
                            it.parent = target
            elif name == "BUILD":
                state = stack.pop() if stack else None
                target = stack[-1] if stack else None
                if isinstance(target, _Node) and isinstance(state, _Node):
                    target.items.extend(state.items)
                    target.built = state.built = True
            elif name in ("GLOBAL", "STACK_GLOBAL"):
                if name == "STACK_GLOBAL":
                    cls = stack.pop() if stack else None
                    mod = stack.pop() if stack else None
                    label = getattr(cls, "value", "") or ""
                    module = getattr(mod, "value", "") or ""
                else:
                    parts = str(arg).split()
                    label = parts[-1] if parts else ""
                    module = parts[0] if len(parts) > 1 else ""
                node = _Node("class")
                node.cls = str(label)
                node.module = str(module)
                stack.append(node)
            elif name in ("NEWOBJ", "NEWOBJ_EX", "REDUCE", "OBJ", "INST"):
                if stack:
                    stack.pop()
                cls = stack.pop() if stack else None
                node = _Node("obj")
                node.cls = getattr(cls, "cls", "") or ""
                node.module = getattr(cls, "module", "") or ""
                node.klass = cls if isinstance(cls, _Node) and cls.kind == "class" else None
                stack.append(node)
            elif name in ("BINPUT", "LONG_BINPUT", "PUT"):
                if stack and stack[-1] is not _MARK:
                    memo[arg] = stack[-1]
                    if isinstance(stack[-1], _Node) and stack[-1].memo is None:
                        stack[-1].memo, stack[-1].memo_at = int(arg), pos
            elif name == "MEMOIZE":
                if stack and stack[-1] is not _MARK:
                    if isinstance(stack[-1], _Node) and stack[-1].memo is None:
                        stack[-1].memo, stack[-1].memo_at = len(memo), pos
                    memo[len(memo)] = stack[-1]
            elif name in ("BINGET", "LONG_BINGET", "GET"):
                stack.append(memo.get(arg, _Node("other")))
            elif name in _STRING_OPS or name in ("BINSTRING", "SHORT_BINSTRING"):
                node = _Node("scalar", arg, (pos, ends[i]), "str")
                stack.append(node)
                scalars.append(node)
            elif name in _INT_OPS or name in ("LONG", "INT"):
                node = _Node("scalar", arg, (pos, ends[i]), "int")
                stack.append(node)
                scalars.append(node)
            elif name in ("BINFLOAT", "FLOAT"):
                node = _Node("scalar", arg, (pos, ends[i]), "float")
                stack.append(node)
                scalars.append(node)
            elif name in _BOOL_OPS:
                node = _Node("scalar", name == "NEWTRUE", (pos, ends[i]), "bool")
                stack.append(node)
                scalars.append(node)
            elif name in ("PROTO", "FRAME", "STOP"):
                continue
            else:
                # Anything not modelled keeps the simulation in step by its own
                # declared stack effect, rather than drifting silently.
                if any(s is pickletools.markobject for s in op.stack_before):
                    take_to_mark()
                else:
                    for _ in range(min(len(op.stack_before), len(stack))):
                        stack.pop()
                for _ in op.stack_after:
                    stack.append(_Node("other"))
            # (where one more item could go into the object now on top: see RenpySave.add_entry)
            if stack and isinstance(stack[-1], _Node) and stack[-1].kind in ("dict", "list", "obj"):
                stack[-1].insert_at = ends[i]

        out = []
        where = {} if aliases is not None or graph is not None else None
        for root in stack:
            _describe(root, (), out, None, where, aliases)
        if graph is not None:
            graph["roots"] = [r for r in stack if isinstance(r, _Node)]
            graph["where"] = where
        return out


    # ── the values ───────────────────────────────────────────────────────────

    def aliases(self) -> list:
        """``(where an object is mentioned again, where it is listed)`` as the
        names the values carry, for objects kept in more than one place.

        Only for working out which values belong to the same thing; it is not
        a list of anything that can be edited."""
        out = []
        for trail, first in self._aliases_raw:
            a, b = _label(trail), _label(first)
            if not a or not b or a == b:
                continue
            # Ren'Py talking to itself, as in _describe: never a value's name.
            if any(p.startswith("_") or "._" in p for p in (a, b)):
                continue
            out.append((a, b))
        return out

    def values(self) -> list:
        """(index, name, kind, value) for everything that can be edited."""
        return [(i, v["name"], v["kind"], v["value"])
                for i, v in enumerate(self._values)]

    # ── new entries ──────────────────────────────────────────────────────────
    #
    # One more item in a dict or a list the save keeps: its opcodes - the key, the value, SETITEM (or the value,
    # APPEND) - put into the stream where that container is on top of the stack, which is all an unpickler needs
    # to add it there. Nothing is memoised by them, so no back-reference after them moves; nothing else changes.
    # Only for a container of plain values of one kind (names to counts, a list of names): an inventory that keeps
    # a whole object per item would get a count, or a name, with no object behind it.

    def _value_of_box(self, box_id):
        name, occurrence = box_id
        seen = 0
        for v in self._values:
            if v.get("added") or v["name"] != name:
                continue
            if seen == occurrence:
                return v
            seen += 1
        return None

    def table_at(self, index: int):
        """See core.save_editor.base._Format.table_at."""
        if not 0 <= index < len(self._values):
            return None
        v = self._values[index]
        box = v.get("box")
        if v.get("added") or not isinstance(box, _Node) or box.insert_at is None or box.built:
            return None
        # (a container belonging to Ren'Py's own objects - a character's settings, a transform's arguments, a
        # functools.partial's keywords - is read by code that expects exactly what is there)
        owner = v.get("owner")
        if isinstance(owner, _Node) and (owner.module.split(".")[0] in ("renpy", "functools", "_ast", "builtins",
                                                                        "__builtin__", "collections")
                                         or owner.cls.lower() == "partial"):
            return None
        dictish = (box.kind == "dict" and box.shape == "dict") or (box.kind == "obj" and box.cls in _DICT_TYPES)
        listish = (box.kind == "list" and box.shape == "list") or (box.kind == "obj" and box.cls in _LIST_TYPES)
        if not (dictish or listish) or not box.items:
            return None
        if dictish:
            if not all(isinstance(it, tuple) for it in box.items):
                return None
            keys = [k for k, _ in box.items]
            if all(isinstance(k, str) for k in keys):
                key = "str"
            elif all(isinstance(k, int) and not isinstance(k, bool) for k in keys):
                key = "int"
            else:
                return None
            children = [c for _, c in box.items]
        else:
            if any(isinstance(it, tuple) for it in box.items):
                return None
            key, keys, children = "index", [], list(box.items)
        if not all(isinstance(c, _Node) and c.kind == "scalar" for c in children):
            return None
        kinds = {c.cls for c in children}
        from core.save_editor.base import TABLE_KINDS
        if len(kinds) != 1 or next(iter(kinds)) not in TABLE_KINDS[key]:
            return None
        occurrence = sum(1 for w in self._values[:index] if w["name"] == v["name"] and not w.get("added"))
        return {"box": (v["name"], occurrence), "key": key, "kind": kinds.pop(),
                "taken": {str(k) for k in keys}}

    @staticmethod
    def _encode(kind: str, value) -> bytes:
        if kind == "int":
            return _encode_int(int(value))
        if kind == "float":
            return _encode_float(float(value))
        if kind == "bool":
            return b"\x88" if value else b"\x89"
        return _encode_str(str(value))

    def add_entry(self, box_id, key, value) -> None:
        """Put ``key: value`` into the table *box_id* names (table_at's "box"), or *value* at the end of that list.
        Proved at once: the stream, with every edit and addition so far, must still unpickle (inertly)."""
        v = self._value_of_box(box_id)
        if v is None:
            raise RenpyError("that table is no longer in the save")
        info = self.table_at(self._values.index(v))
        if info is None:
            raise RenpyError("that table cannot take new entries")
        node, kind = v["box"], info["kind"]
        pending = [e for e in self._inserts if e["node"] is node]
        if info["key"] == "index":
            slot = len(node.items) + len(pending)
            if key is not None and str(key) != str(slot):
                raise RenpyError("this list takes new entries at its end")
            blob = self._encode(kind, value) + b"a"                       # APPEND
            last = str(v["slot"])
            name = (v["name"][:-len(f"[{last}]")] + f"[{slot}]" if v["name"].endswith(f"[{last}]")
                    else v["name"][:-len(last)] + str(slot))
        else:
            key = str(key) if info["key"] == "str" else int(key)
            if str(key) in info["taken"] or any(str(e["key"]) == str(key) for e in pending):
                raise RenpyError("that table already has this entry")
            blob = (_encode_str(key) if info["key"] == "str" else _encode_int(key)) + self._encode(kind, value) + b"s"
            slot = key                                                    # (SETITEM above)
            name = v["name"][:-len(str(v["slot"]))] + str(key)
        entry = {"node": node, "at": node.insert_at, "bytes": blob, "key": slot}
        row = {"name": name, "kind": kind, "value": value, "start": None, "end": None, "added": entry}
        self._inserts.append(entry)
        self._values.append(row)
        try:
            _loads_inertly(self._rebuilt_log())
        except Exception as e:
            self._inserts.remove(entry)
            self._values.remove(row)
            raise RenpyError(f"the save would no longer load with that entry ({type(e).__name__})") from e

    def remove_entry(self, box_id, key) -> None:
        """Take back an add_entry."""
        v = self._value_of_box(box_id)
        node = v["box"] if v is not None else None
        for entry in reversed(self._inserts):
            # (key None: a list's new item, the last one put into it)
            if entry["node"] is node and (key is None or str(entry["key"]) == str(key)):
                self._inserts.remove(entry)
                self._values[:] = [w for w in self._values if w.get("added") is not entry]
                return

    # ── new rows in an inventory of objects ─────────────────────────────────────
    #
    # Some games keep what is carried as a list of [object, count] rows (store.inventory, say), the object being
    # the game's own one for that item - the one the store holds under its name (store.corn_pickled) - and the row
    # appended when the item is first picked up: before that, nothing in the save names it as carried. A new row
    # here is what the game itself would write: [that same object, count] - the object named by its memo index (a
    # GET, nothing built anew), the row made like its siblings, appended to the list where the list was last on top
    # of the stack. Only objects the game keeps in such rows as they are (not copies: equipment is cloned per
    # piece, and is left out), only ones memoised before that point, and never an item the list already has.

    def _store_globals(self) -> dict:
        """{id(node): "store.name"} for the objects the store holds under a name of their own."""
        cached = self._graph.get("globals")
        if cached is not None:
            return cached
        out = {}
        for root in self._graph.get("roots", []):
            for top in [root] + [c for c in root.items if isinstance(c, _Node)]:
                pairs = [it for it in top.items if isinstance(it, tuple)]
                if not any(isinstance(k, str) and k.startswith("store.") for k, _ in pairs):
                    continue
                for k, node in pairs:
                    if (isinstance(k, str) and k.startswith("store.") and "._" not in k and isinstance(node, _Node)
                            and node.kind == "obj"):
                        out.setdefault(id(node), k)
        self._graph["globals"] = out
        return out

    @staticmethod
    def _attrs(node) -> dict:
        return {k: c.value for k, c in (it for it in node.items if isinstance(it, tuple))
                if isinstance(c, _Node) and c.kind == "scalar"}

    @staticmethod
    def _row_parts(row):
        """(object, count) of a [object, count] row, or None."""
        if not isinstance(row, _Node):
            return None
        listish = (row.kind == "list" and row.shape == "list") or (row.kind == "obj" and row.cls in _LIST_TYPES)
        loose = [it for it in row.items if not isinstance(it, tuple)]
        if not listish or row.built or len(loose) != 2 or len(loose) != len(row.items):
            return None
        obj, count = loose
        if not (isinstance(obj, _Node) and obj.kind == "obj" and isinstance(count, _Node)
                and count.kind == "scalar" and count.cls == "int"):
            return None
        return obj, count

    def _row_lists(self) -> dict:
        """{label: list node} for the lists of [object, count] rows this save keeps (see item_lists)."""
        cached = self._graph.get("row_lists")
        if cached is not None:
            return cached
        where = self._graph.get("where") or {}
        outers = {}
        for v in self._values:
            row = v.get("box")
            if v.get("added") or v.get("slot") != 1 or not isinstance(row, _Node):
                continue
            outer = row.parent
            if outer is not None and id(outer) not in outers and self._row_parts(row) is not None:
                outers[id(outer)] = outer
        out = {}
        for outer in outers.values():
            listish = (outer.kind == "list" and outer.shape == "list") or (outer.kind == "obj"
                                                                           and outer.cls in _LIST_TYPES)
            if not listish or outer.built or outer.insert_at is None or not outer.items:
                continue
            if not all(self._row_parts(r) is not None for r in outer.items):
                continue
            label = _label(where.get(id(outer)) or ())
            if not label.startswith("store.") or "._" in label or "[" in label or label.count(".") != 1:
                continue        # (a variable of the game's own, the list itself - not one inside an object)
            out[label] = outer
        self._graph["row_lists"] = out
        return out

    def item_lists(self) -> list:
        """The lists of [object, count] rows that can take one more row, best guess of the carried items first:
        [{"box": ("rows", label), "label", "held": {item ids in it, or about to be}, "choices": [{"ref", "id",
        "name", "cls"}]}]. A choice's "ref" is what add_row takes."""
        lists = self._row_lists()
        if not lists:
            return []
        globals_ = self._store_globals()
        # What each list holds, and which classes the game keeps in rows as they are - the store's own object for
        # the item, not a copy (equipment is cloned per piece). A list's items are the classes in its rows and in
        # the lists sharing one with it (an inventory the story emptied still has its snapshot elsewhere), never
        # those of an unrelated list ([party member, xp]).
        own, as_is, in_rows = {}, set(), set()
        for label, outer in lists.items():
            own[label] = set()
            for row in outer.items:
                obj, _count = self._row_parts(row)
                own[label].add(obj.cls)
                if obj.memo is not None:
                    in_rows.add(obj.memo)
                attrs = self._attrs(obj)
                if id(obj) in globals_ and "is_equipped" not in attrs and "instance_id" not in attrs:
                    as_is.add(obj.cls)
        out = []
        for label, outer in lists.items():
            held = set()
            for row in outer.items:
                obj, _count = self._row_parts(row)
                a = self._attrs(obj)
                held.add(str(a.get("id") or a.get("name") or ""))
            for e in self._inserts:
                if e.get("rows") is outer:
                    held.add(e["item_key"])
            family = set(own[label])
            for other, classes in own.items():
                if classes & own[label]:
                    family |= classes
            family &= as_is
            choices = []
            nodes = self._global_nodes()
            for node in nodes:
                if node.cls not in family or node.memo is None or node.memo_at is None:
                    continue
                if node.memo_at >= outer.insert_at:
                    continue                  # (memoised after the list: the stream cannot name it there)
                a = self._attrs(node)
                key = str(a.get("id") or a.get("name") or "")
                if not key or "is_equipped" in a or "instance_id" in a:
                    continue
                choices.append({"ref": node.memo, "id": str(a.get("id") or ""), "name": str(a.get("name") or key),
                                "cls": node.cls, "global": globals_[id(node)], "key": key})
            # One choice per item. The store can hold the same item twice - a variable a loop left pointing at
            # one, a copy made along the way ("Wolf Loin" as store.wolf_meat and as store.loot_item) - and both
            # were offered, one under the other. Kept: the object the game's own lists have in their rows, when
            # one of them is; else the first met.
            unique = {}
            for c in choices:
                kept = unique.get(c["key"])
                if kept is None or (c["ref"] in in_rows and kept["ref"] not in in_rows):
                    unique[c["key"]] = c
            choices = list(unique.values())
            if choices:
                choices.sort(key=lambda c: (c["cls"], c["name"].casefold()))
                out.append({"box": ("rows", label), "label": label, "held": held, "choices": choices})
        out.sort(key=lambda d: (d["label"] != "store.inventory", "inventory" not in d["label"],
                                -len(lists[d["label"]].items), d["label"]))
        return out

    def row_counts(self, box_id) -> dict:
        """{item key: the name its count is listed under} for the rows of the list *box_id* names - the place an
        item's count really is (a row kept in two lists is listed under the first)."""
        outer = self._row_lists().get(box_id[1]) if isinstance(box_id, tuple) and len(box_id) == 2 else None
        if outer is None:
            return {}
        spans = self._graph.get("spans")
        if spans is None:
            spans = self._graph["spans"] = {(v["start"], v["end"]): v["name"] for v in self._values
                                            if not v.get("added") and v.get("start") is not None}
        out = {}
        for row in outer.items:
            parts = self._row_parts(row)
            if parts is None:
                continue
            obj, count = parts
            a = self._attrs(obj)
            key = str(a.get("id") or a.get("name") or "")
            name = spans.get(tuple(count.span or ()))
            if key and name and key not in out:
                out[key] = name
        return out

    def _global_nodes(self) -> list:
        cached = self._graph.get("global_nodes")
        if cached is None:
            by_id = {}
            for root in self._graph.get("roots", []):
                for top in [root] + [c for c in root.items if isinstance(c, _Node)]:
                    for it in top.items:
                        if isinstance(it, tuple) and isinstance(it[1], _Node):
                            by_id.setdefault(id(it[1]), it[1])
            globals_ = self._store_globals()
            cached = self._graph["global_nodes"] = [n for i, n in by_id.items() if i in globals_]
        return cached

    @staticmethod
    def _get(memo_index: int) -> bytes:
        return (b"h" + bytes([memo_index]) if memo_index < 256                       # BINGET
                else b"j" + struct.pack("<I", memo_index))                          # LONG_BINGET

    def add_row(self, box_id, ref: int, count: int) -> None:
        """One more [object, count] row at the end of the list *box_id* names (item_lists' "box"): the object
        memoised as *ref* (a choice of item_lists), *count* of it. Proved at once, as add_entry is."""
        if not (isinstance(box_id, tuple) and len(box_id) == 2 and box_id[0] == "rows"):
            raise RenpyError("not a list of rows")
        info = next((d for d in self.item_lists() if d["box"] == tuple(box_id)), None)
        if info is None:
            raise RenpyError("that list cannot take new rows")
        choice = next((c for c in info["choices"] if c["ref"] == ref), None)
        if choice is None:
            raise RenpyError("that item cannot be put in this list")
        if choice["key"] in info["held"]:
            raise RenpyError("the list has that item already: change its count instead")
        count = int(count)
        if count < 1:
            raise RenpyError("a row needs at least one")
        outer = self._row_lists()[info["label"]]
        sibling = next((r for r in outer.items if self._row_parts(r) is not None), None)
        if sibling is None:
            raise RenpyError("no row to make the new one like")
        if sibling.kind == "obj":
            k = sibling.klass
            if k is None or k.memo is None or k.memo_at is None or k.memo_at >= outer.insert_at:
                raise RenpyError("the rows' class cannot be named there")
            head = self._get(k.memo) + b")" + b"\x81"                                # EMPTY_TUPLE, NEWOBJ
        else:
            head = b"]"                                                             # EMPTY_LIST
        blob = head + b"(" + self._get(ref) + _encode_int(count) + b"e" + b"a"     # MARK ... APPENDS, APPEND
        pending = [e for e in self._inserts if e.get("rows") is outer]
        slot = len(outer.items) + len(pending)
        entry = {"node": outer, "rows": outer, "at": outer.insert_at, "bytes": blob, "key": None,
                 "item_key": choice["key"]}
        row = {"name": f"{info['label']}.{slot}.1", "kind": "int", "value": count, "start": None, "end": None,
               "added": entry}
        self._inserts.append(entry)
        self._values.append(row)
        try:
            _loads_inertly(self._rebuilt_log())
        except Exception as e:
            self._inserts.remove(entry)
            self._values.remove(row)
            raise RenpyError(f"the save would no longer load with that row ({type(e).__name__})") from e

    def remove_row(self, box_id) -> None:
        """Take back the last add_row into the list *box_id* names."""
        outer = self._row_lists().get(box_id[1]) if isinstance(box_id, tuple) and len(box_id) == 2 else None
        for entry in reversed(self._inserts):
            if outer is not None and entry.get("rows") is outer:
                self._inserts.remove(entry)
                self._values[:] = [w for w in self._values if w.get("added") is not entry]
                return

    def set_value(self, index: int, value) -> None:
        v = self._values[index]
        if v.get("added"):
            raise RenpyError("a new entry is written as it was added")
        if v["kind"] == "int":
            v["new"] = _encode_int(int(value))
        elif v["kind"] == "float":
            v["new"] = _encode_float(float(value))
        elif v["kind"] == "bool":
            v["new"] = b"\x88" if value else b"\x89"    # NEWTRUE / NEWFALSE
        else:
            v["new"] = _encode_str(str(value))
        v["value"] = value

    def _rebuilt_log(self) -> bytes:
        """The pickle with the edits spliced in.

        Applied back to front so that replacing a value never moves the
        offsets of the ones not yet done. Pickle refers to earlier objects by
        memo INDEX, never by byte offset, so a replacement of a different
        length is safe.
        """
        splices = [(v["start"], v["end"], v["new"]) for v in self._values if "new" in v and not v.get("added")]
        splices += [(e["at"], e["at"], e["bytes"]) for e in self._inserts]
        if not splices:
            return self._log
        splices += self._frame_fixes(splices)
        out = self._log
        # (an insertion sorts after an edit ending where it starts, so the edit never swallows it)
        for start, end, new in sorted(splices, key=lambda x: (x[0], x[1]), reverse=True):
            out = out[:start] + new + out[end:]
        return out

    def _frame_fixes(self, splices) -> list:
        """Protocol 4 and later cut the stream into FRAMEs, each saying how many bytes it holds. A value that
        grows or shrinks, or an entry added, changes that: the header of the frame it is in says the new size,
        so the stream is exactly what a pickler would have written. (The C unpickler Ren'Py uses reads past a
        frame's end regardless; the pure Python one does not.)"""
        if self._log[:1] != b"\x80" or len(self._log) < 2 or self._log[1] < 4:
            return []
        frames = []
        try:
            for op, arg, pos in pickletools.genops(self._log):
                if op.name == "FRAME":
                    frames.append((pos, int(arg)))
        except Exception:
            return []
        fixes = []
        for pos, size in frames:
            lo, hi = pos + 9, pos + 9 + size
            delta = sum(len(new) - (end - start) for start, end, new in splices
                        if lo <= start and end <= hi and (start < hi or start == end))
            if delta:
                fixes.append((pos + 1, pos + 9, (size + delta).to_bytes(8, "little")))
        return fixes

    def is_signed(self) -> bool:
        return self._signed

    # ── writing ──────────────────────────────────────────────────────────────

    def dump(self) -> bytes:
        log = self._rebuilt_log()
        signatures = None
        if self._signed and log != self._log:
            signatures = sign_log(log)
            if signatures is None:
                raise RenpyError(
                    "this save is signed, and the signing key for this "
                    "machine could not be found — Ren'Py would refuse to "
                    "load an edited save without a matching signature")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, blob in self._entries:
                if name == "log":
                    blob = log
                elif name == "signatures" and signatures is not None:
                    blob = signatures.encode("utf-8")
                zf.writestr(name, blob)
        return buf.getvalue()


# ── Signing ──────────────────────────────────────────────────────────────────

def _token_dirs() -> list:
    """Where Ren'Py keeps the signing key on this machine."""
    out = []
    appdata = os.getenv("APPDATA", "")
    if appdata:
        out.append(Path(appdata) / "RenPy" / "tokens")
    home = Path.home()
    out.append(home / ".renpy" / "tokens")
    out.append(home / "Library" / "RenPy" / "tokens")
    return out


def find_signing_keys() -> list:
    """Every private signing key Ren'Py has on this machine, DER-encoded.

    These are the player's OWN keys, used by their own copy of Ren'Py to sign
    their own saves. Signing an edited save with them is what lets their game
    load it; nothing here reads or writes anyone else's.
    """
    keys = []
    for d in _token_dirs():
        f = d / "security_keys.txt"
        try:
            if not f.is_file():
                continue
            for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "signing-key":
                    try:
                        keys.append(base64.b64decode(parts[1]))
                    except Exception:
                        continue
        except OSError:
            continue
    return keys


def sign_log(log: bytes) -> "str | None":
    """The ``signatures`` entry for *log*, or None when no key is available.

    ECDSA over P-256 with SHA-1, and the signature written as the raw 64-byte
    r||s pair rather than DER — that is what Ren'Py's own signer produces, and
    a signature in any other shape would simply fail its check.
    """
    keys = find_signing_keys()
    if not keys:
        return None
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import (
            decode_dss_signature)
    except ImportError:
        logger.info("cryptography is not available; cannot sign a Ren'Py save")
        return None

    lines = []
    for der in keys:
        try:
            private = serialization.load_der_private_key(der, password=None)
            der_sig = private.sign(log, ec.ECDSA(hashes.SHA1()))
            r, s = decode_dss_signature(der_sig)
            raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
            public = private.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo)
            lines.append("signature " + base64.b64encode(public).decode("ascii")
                         + " " + base64.b64encode(raw).decode("ascii"))
        except Exception as e:
            logger.debug(f"Could not sign with one of the keys: {e}")
            continue
    if not lines:
        return None
    return "\n".join(lines) + "\n"


def loads(data: bytes) -> RenpySave:
    save = RenpySave()
    save.load(data)
    return save
