"""SaveSync — .NET BinaryFormatter saves (MS-NRBF), read and written in place.

Unity games (and other .NET ones) that save with ``BinaryFormatter.Serialize`` write the object graph as a record
stream: the classes describe their own members (names and types), every object has an id, a second use of one is a
reference to that id. So the file names everything in it - ``PlayerData.<Money>k__BackingField`` - and nothing in it
points at a byte offset: a value is changed by putting its new bytes where the old ones were (a string's length
prefix with it), and the rest of the stream is left exactly as it was.

What is offered, and how it is called:

- every number and true/false the root object reaches, and every string used in one place, labelled by the way
  there: ``player.Money``, ``player.items.3``, ``flags.metAnna`` (a field's ``<Name>k__BackingField`` is its
  property's name; an enum is its number);
- a ``List<T>`` as its items up to its count (what lies past it is spare room, not items), a ``Dictionary`` as its
  values by their keys.

Never offered: a string the same object holds in several places (changing one would change the others - in the game
they are separate values that happened to share one string); dates, time spans, decimals and single characters
(kept as written); a byte array past a few dozen bytes (a picture, a blob - not a value).

The whole stream must be understood: a record this reader does not know, a reference to nothing, a declared length
the file cannot hold, or bytes left after the end, and the file is refused - a save it does not fully understand is
one it must not write to. A file holding several streams one after another (two Serialize calls) is read as such.

Reference: [MS-NRBF] .NET Remoting: Binary Format Data Structure (records 0-17, PrimitiveTypeEnumeration,
BinaryTypeEnumeration). Its first reader here was core.engines.rags (RAGS saves are this format behind AES).
"""
import re
import struct
from collections import Counter

STREAM_HEADER_TAIL = b"\x01\x00\x00\x00\x00\x00\x00\x00"     # MajorVersion 1, MinorVersion 0


class NrbfError(Exception):
    pass


# PrimitiveTypeEnumeration: fixed width and struct code.
_FIXED = {
    1: (1, "<?"), 2: (1, "<B"), 6: (8, "<d"), 7: (2, "<h"), 8: (4, "<i"), 9: (8, "<q"),
    10: (1, "<b"), 11: (4, "<f"), 12: (8, "<q"), 13: (8, "<Q"), 14: (2, "<H"), 15: (4, "<I"),
    16: (8, "<Q"),
}
# What the editor calls them. 3 Char, 5 Decimal, 12 TimeSpan, 13 DateTime, 17 Null: read and kept, not offered.
_KIND = {1: "bool", 2: "int", 6: "float", 7: "int", 8: "int", 9: "int", 10: "int", 11: "float",
         14: "int", 15: "int", 16: "int", 18: "str"}
# A string whose bytes are not UTF-8 (the format's own encoding): shown by no one - an edit could not give its bytes
# back. Not a type of the format: this reader's own mark, past the format's numbers.
_STR_NOT_UTF8 = 0x112
_RANGE = {2: (0, 0xFF), 7: (-0x8000, 0x7FFF), 8: (-0x80000000, 0x7FFFFFFF),
          9: (-0x8000000000000000, 0x7FFFFFFFFFFFFFFF), 10: (-0x80, 0x7F), 14: (0, 0xFFFF),
          15: (0, 0xFFFFFFFF), 16: (0, 0xFFFFFFFFFFFFFFFF)}

# Limits a bad file meets long before memory does.
_MAX_DEPTH = 200                  # inline objects within objects (BinaryFormatter itself writes them flat)
_MAX_SLOTS = 1 << 24              # elements of one array
_MAX_LISTED_PRIMITIVES = 65536    # a primitive array longer than this is stepped over, not listed
_BLOB_BYTES = 64                  # a byte array longer than this is a blob
_MAX_FIELDS = 500_000             # values offered from one file
_MAX_STREAMS = 16

_BACKING = re.compile(r"<([^>]+)>k__BackingField")


class Prim:
    """A primitive as written: its type, its value, and where its bytes are (a string's length prefix included)."""
    __slots__ = ("ptype", "value", "start", "end")

    def __init__(self, ptype, value, start, end):
        self.ptype, self.value, self.start, self.end = ptype, value, start, end


class Ref:
    __slots__ = ("id",)

    def __init__(self, ident):
        self.id = ident


class _Nulls:
    __slots__ = ("n",)

    def __init__(self, n):
        self.n = n


class Obj:
    __slots__ = ("id", "cls", "names", "values")

    def __init__(self, ident, cls, names):
        self.id, self.cls, self.names, self.values = ident, cls, names, []


class Arr:
    __slots__ = ("id", "items")

    def __init__(self, ident, items):
        self.id, self.items = ident, items       # items None: stepped over (a blob)


class Str:
    __slots__ = ("id", "prim")

    def __init__(self, ident, prim):
        self.id, self.prim = ident, prim


def encode_length(n: int) -> bytes:
    """NRBF's 7-bit length prefix (a string of 128 bytes or more takes two)."""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def is_nrbf(data: bytes) -> bool:
    """A BinaryFormatter stream's header: record 0, then root and header ids, then version 1.0."""
    return len(data) > 17 and data[0] == 0 and data[9:17] == STREAM_HEADER_TAIL


class _Stream:
    """One Serialize call's worth: its root, its objects by id, how many places use each."""

    def __init__(self, root):
        self.root = root
        self.objects = {}
        self.uses = Counter()


class _Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.o = 0
        self.depth = 0
        self.s = None

    # ── primitives of the format ─────────────────────────────────────────────

    def need(self, n: int) -> None:
        if n < 0 or self.o + n > len(self.d):
            raise NrbfError(f"a record runs past the end of the file (at {self.o})")

    def u8(self) -> int:
        self.need(1)
        v = self.d[self.o]
        self.o += 1
        return v

    def i32(self) -> int:
        self.need(4)
        v = struct.unpack_from("<i", self.d, self.o)[0]
        self.o += 4
        return v

    def count(self) -> int:
        n = self.i32()
        if n < 0 or n > _MAX_SLOTS:
            raise NrbfError(f"a count of {n} (at {self.o - 4})")
        return n

    def length(self) -> int:
        n = shift = 0
        for _ in range(5):
            b = self.u8()
            n |= (b & 0x7F) << shift
            if not b & 0x80:
                return n
            shift += 7
        raise NrbfError("a length prefix out of range")

    def text(self) -> str:
        n = self.length()
        self.need(n)
        s = self.d[self.o:self.o + n].decode("utf-8", "replace")
        self.o += n
        return s

    def string(self):
        """(text, whether its bytes were UTF-8)."""
        n = self.length()
        self.need(n)
        raw = self.d[self.o:self.o + n]
        self.o += n
        try:
            return raw.decode("utf-8"), True
        except UnicodeDecodeError:
            return raw.decode("utf-8", "replace"), False

    def prim(self, ptype: int) -> Prim:
        start = self.o
        if ptype in _FIXED:
            width, code = _FIXED[ptype]
            self.need(width)
            value = struct.unpack_from(code, self.d, self.o)[0]
            self.o += width
        elif ptype == 18:
            value, clean = self.string()
            if not clean:
                ptype = _STR_NOT_UTF8
        elif ptype == 5:                         # Decimal, as text
            value = self.text()
        elif ptype == 3:                         # Char: one UTF-8 code point
            self.need(1)
            b = self.d[self.o]
            width = 1 if b < 0x80 else 2 if b < 0xE0 else 3 if b < 0xF0 else 4
            self.need(width)
            value = self.d[self.o:self.o + width].decode("utf-8", "replace")
            self.o += width
        elif ptype == 17:
            value = None
        else:
            raise NrbfError(f"unknown primitive type {ptype} (at {start})")
        return Prim(ptype, value, start, self.o)

    def skip_prims(self, ptype: int, n: int) -> None:
        if ptype in _FIXED:
            self.need(n * _FIXED[ptype][0])
            self.o += n * _FIXED[ptype][0]
            return
        for _ in range(n):
            self.prim(ptype)

    # ── records ──────────────────────────────────────────────────────────────

    def put(self, obj) -> None:
        if obj.id in self.s.objects:
            raise NrbfError(f"object {obj.id} written twice")
        self.s.objects[obj.id] = obj

    def class_info(self):
        oid = self.i32()
        name = self.text()
        n = self.count()
        return oid, name, [self.text() for _ in range(n)]

    def member_types(self, n: int) -> list:
        kinds = [self.u8() for _ in range(n)]
        out = []
        for k in kinds:
            if k in (0, 7):
                out.append((k, self.u8()))
            elif k == 3:
                self.text()
                out.append((k, None))
            elif k == 4:
                self.text()
                self.i32()
                out.append((k, None))
            elif k in (1, 2, 5, 6):
                out.append((k, None))
            else:
                raise NrbfError(f"unknown member type {k}")
        return out

    def value(self, counted: bool = True):
        """The next value record: a Prim (boxed), a Ref (to an object written here or elsewhere), None, or a run of
        nulls. *counted*: whether it is a use of what it refers to (an object written at the top level is not)."""
        while True:
            t = self.u8()
            if t == 12:                          # BinaryLibrary: before the class that names it, wherever that is
                self.i32()
                self.text()
                continue
            break
        if t in (1, 2, 3, 4, 5):
            obj = self.class_record(t)
        elif t == 6:
            oid = self.i32()
            obj = Str(oid, self.prim(18))
            self.put(obj)
        elif t in (7, 15, 16, 17):
            obj = self.array(t)
        elif t == 8:
            return self.prim(self.u8())
        elif t == 9:
            ref = self.i32()
            if counted:
                self.s.uses[ref] += 1
            return Ref(ref)
        elif t == 10:
            return None
        elif t == 13:
            return _Nulls(self.u8())
        elif t == 14:
            return _Nulls(self.count())
        else:
            raise NrbfError(f"unexpected record {t} (at {self.o - 1})")
        if counted:
            self.s.uses[obj.id] += 1
        return Ref(obj.id)

    def class_record(self, t: int) -> Obj:
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            raise NrbfError("objects nested too deeply")
        if t == 1:
            oid = self.i32()
            meta = self.i32()
            layout = self.s.layouts.get(meta)
            if layout is None:
                raise NrbfError(f"class {meta} was never described")
            name, names, types = layout
        else:
            oid, name, names = self.class_info()
            types = self.member_types(len(names)) if t in (4, 5) else None
            if t in (3, 5):
                self.i32()                       # its library
            self.s.layouts[oid] = (name, names, types)
        obj = Obj(oid, name, names)
        self.put(obj)
        for i in range(len(names)):
            if types is not None and types[i][0] == 0:
                obj.values.append(self.prim(types[i][1]))
            else:
                v = self.value()
                if isinstance(v, _Nulls):
                    raise NrbfError("a run of nulls as a member")
                obj.values.append(v)
        self.depth -= 1
        return obj

    def prim_array(self, oid: int, ptype: int, n: int) -> Arr:
        if ptype in _FIXED:
            self.need(n * _FIXED[ptype][0])          # (declared lengths the file cannot hold are refused up front)
        if (ptype in (2, 10) and n > _BLOB_BYTES) or n > _MAX_LISTED_PRIMITIVES or ptype == 17:
            self.skip_prims(ptype, n)
            return Arr(oid, None)
        return Arr(oid, [self.prim(ptype) for _ in range(n)])

    def slots(self, n: int) -> list:
        items = []
        while len(items) < n:
            v = self.value()
            if isinstance(v, _Nulls):
                if len(items) + v.n > n:
                    raise NrbfError("more nulls than the array has room for")
                items.extend([None] * v.n)
            else:
                items.append(v)
        return items

    def array(self, t: int) -> Arr:
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            raise NrbfError("objects nested too deeply")
        oid = self.i32()
        if t == 15:
            n = self.count()
            arr = self.prim_array(oid, self.u8(), n)
        elif t in (16, 17):
            n = self.count()
            self.need(min(n, 1))
            arr = Arr(oid, None)
            self.put(arr)                     # (its elements may refer back to it)
            arr.items = self.slots(n)
            self.depth -= 1
            return arr
        else:                                 # BinaryArray: any rank, any element type
            shape = self.u8()
            rank = self.i32()
            if not 1 <= rank <= 32:
                raise NrbfError(f"an array of rank {rank}")
            lengths = [self.count() for _ in range(rank)]
            if shape in (3, 4, 5):
                for _ in range(rank):
                    self.i32()
            total = 1
            for n in lengths:
                total *= n
                if total > _MAX_SLOTS:
                    raise NrbfError("an array past any real save's size")
            btype = self.u8()
            extra = None
            if btype in (0, 7):
                extra = self.u8()
            elif btype == 3:
                self.text()
            elif btype == 4:
                self.text()
                self.i32()
            if btype == 0:
                arr = self.prim_array(oid, extra, total)
            else:
                arr = Arr(oid, None)
                self.put(arr)
                arr.items = self.slots(total)
                self.depth -= 1
                return arr
        self.put(arr)
        self.depth -= 1
        return arr

    def run(self) -> list:
        streams = []
        while self.o < len(self.d):
            if len(streams) >= _MAX_STREAMS:
                raise NrbfError("too many streams in one file")
            if not is_nrbf(self.d[self.o:self.o + 18]):
                raise NrbfError(f"{len(self.d) - self.o} bytes after the end of the save")
            self.o += 1
            root = self.i32()
            self.o += 12
            self.s = _Stream(root)
            self.s.layouts = {}
            while True:
                self.need(1)
                if self.d[self.o] == 11:          # MessageEnd
                    self.o += 1
                    break
                v = self.value(counted=False)
                if not isinstance(v, Ref):
                    raise NrbfError(f"a stray value at the top level (at {self.o})")
            for ident in self.s.uses:
                if ident not in self.s.objects:
                    raise NrbfError(f"a reference to object {ident}, which the file does not hold")
            if root not in self.s.objects:
                raise NrbfError("the root object is missing")
            streams.append(self.s)
        if not streams:
            raise NrbfError("not a BinaryFormatter stream")
        return streams


# ── labels ───────────────────────────────────────────────────────────────────

def _member_name(name: str) -> str:
    return _BACKING.sub(r"\1", name)


def _generic(cls: str) -> str:
    """"System.Collections.Generic.List`1" for "System.Collections.Generic.List`1[[Foo, Asm]]"."""
    return cls.split("[", 1)[0]


def _key_text(stream: _Stream, v):
    """A dictionary key as a label piece, or None when it is not a plain value."""
    if isinstance(v, Prim):
        return None if v.value is None else str(v.value)
    if isinstance(v, Ref):
        obj = stream.objects.get(v.id)
        if isinstance(obj, Str):
            return obj.prim.value
        if isinstance(obj, Obj) and obj.names == ["value__"] and isinstance(obj.values[0], Prim):
            return str(obj.values[0].value)
    return None


class _Labeller:
    def __init__(self, stream: _Stream, prefix: tuple):
        self.s = stream
        self.prefix = prefix
        self.seen = set()
        self.out = []                 # (label parts, Prim, editable)

    def add(self, parts, prim: Prim, shared: bool = False):
        if len(self.out) >= _MAX_FIELDS:
            return
        editable = prim.ptype in _KIND and not shared
        self.out.append((parts, prim, editable))

    def walk(self, v, parts: tuple, depth: int = 0) -> None:
        if depth > _MAX_DEPTH * 4 or len(self.out) >= _MAX_FIELDS:
            return
        if isinstance(v, Prim):
            self.add(parts, v)
            return
        if not isinstance(v, Ref):
            return
        obj = self.s.objects.get(v.id)
        if isinstance(obj, Str):
            self.add(parts, obj.prim, shared=self.s.uses[obj.id] > 1)
            return
        if obj is None or obj.id in self.seen:
            return
        self.seen.add(obj.id)
        if isinstance(obj, Arr):
            for i, item in enumerate(obj.items or ()):
                self.walk(item, parts + (str(i),), depth + 1)
            return
        names, values = obj.names, obj.values
        if names == ["value__"]:                                 # an enum: its number
            self.walk(values[0], parts, depth + 1)
            return
        kind = _generic(obj.cls)
        members = dict(zip(names, values))
        if kind == "System.Collections.Generic.List`1" and "_items" in members:
            size = members.get("_size")
            size = size.value if isinstance(size, Prim) and isinstance(size.value, int) else None
            arr = self.s.objects.get(members["_items"].id) if isinstance(members["_items"], Ref) else None
            if isinstance(arr, Arr) and arr.id not in self.seen:
                self.seen.add(arr.id)
                for i, item in enumerate((arr.items or ())[:size] if size is not None else (arr.items or ())):
                    self.walk(item, parts + (str(i),), depth + 1)
            return
        if kind == "System.Collections.Generic.Dictionary`2" and "KeyValuePairs" in members:
            arr = self.s.objects.get(members["KeyValuePairs"].id) if isinstance(members["KeyValuePairs"], Ref) else None
            if isinstance(arr, Arr) and arr.id not in self.seen:
                self.seen.add(arr.id)
                for i, item in enumerate(arr.items or ()):
                    pair = self.s.objects.get(item.id) if isinstance(item, Ref) else None
                    if not isinstance(pair, Obj):
                        continue
                    kv = dict(zip(pair.names, pair.values))
                    key = _key_text(self.s, kv.get("key"))
                    if key is None:
                        self.walk(item, parts + (str(i),), depth + 1)
                    else:
                        self.seen.add(pair.id)
                        self.walk(kv.get("value"), parts + (key,), depth + 1)
            return
        for name, value in zip(names, values):
            self.walk(value, parts + (_member_name(name),), depth + 1)


class NrbfSave:
    """A BinaryFormatter file, its values, and the edits put on it."""

    def __init__(self):
        self._data = b""
        self._streams = []
        self._fields = []            # (label, group, kind, Prim, stream index)
        self._by_path = {}
        self._edits = {}             # Prim.start -> (Prim, new bytes)

    def load(self, data: bytes) -> None:
        if not is_nrbf(data):
            raise NrbfError("not a BinaryFormatter stream")
        try:
            self._streams = _Reader(data).run()
        except (struct.error, IndexError, RecursionError) as e:
            raise NrbfError(f"cannot read the stream: {type(e).__name__}") from e
        self._data = data
        self._edits = {}
        many = len(self._streams) > 1
        fields, labels = [], Counter()
        for k, stream in enumerate(self._streams):
            lab = _Labeller(stream, ())
            lab.walk(Ref(stream.root), (f"#{k + 1}",) if many else ())
            for parts, prim, editable in lab.out:
                if not editable:
                    continue
                label = ".".join(parts) or "value"
                labels[label] += 1
                if labels[label] > 1:
                    label = f"{label}~{labels[label]}"
                group = parts[0] if parts else ""
                fields.append((label, group, _KIND[prim.ptype], prim, k))
        self._fields = fields
        self._by_path = {(f[4], f[3].start): f for f in fields}

    def values(self) -> list:
        """(path, label, kind, value, group) for every value offered; the path is (stream, the value's offset)."""
        out = []
        for label, group, kind, prim, k in self._fields:
            edit = self._edits.get(prim.start)
            value = edit[2] if edit else prim.value
            out.append(((k, prim.start), label, kind, value, group))
        return out

    def set_value(self, path, value) -> None:
        f = self._by_path.get(tuple(path))
        if f is None:
            raise NrbfError("no such value")
        prim = f[3]
        p = prim.ptype
        if p == 1:
            raw, value = (b"\x01" if bool(value) else b"\x00"), bool(value)
        elif p in (6, 11):
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise NrbfError("not a number")
            if value != value or value in (float("inf"), float("-inf")):
                raise NrbfError("not a finite number")
            raw = struct.pack(_FIXED[p][1], value)
            if p == 11:
                value = struct.unpack("<f", raw)[0]
        elif p == 18:
            text = str(value)
            body = text.encode("utf-8")
            raw, value = encode_length(len(body)) + body, text
        else:
            if isinstance(value, bool) or not isinstance(value, int):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise NrbfError("not a whole number")
            lo, hi = _RANGE[p]
            if not lo <= value <= hi:
                raise NrbfError(f"out of range for this value ({lo} to {hi})")
            raw = struct.pack(_FIXED[p][1], value)
        if raw == self._data[prim.start:prim.end]:
            self._edits.pop(prim.start, None)
        else:
            self._edits[prim.start] = (prim, raw, value)

    def dump(self) -> bytes:
        if not self._edits:
            return self._data
        out = bytearray()
        at = 0
        for start in sorted(self._edits):
            prim, raw, _v = self._edits[start]
            out += self._data[at:prim.start]
            out += raw
            at = prim.end
        out += self._data[at:]
        return bytes(out)

    def classes(self) -> list:
        """The class names the root object is (one per stream) - what a caller may tell a save by."""
        out = []
        for s in self._streams:
            root = s.objects.get(s.root)
            out.append(root.cls if isinstance(root, Obj) else type(root).__name__)
        return out


def loads(data: bytes) -> NrbfSave:
    save = NrbfSave()
    save.load(data)
    return save
