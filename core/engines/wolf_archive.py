"""Reading a file out of a Wolf RPG Editor archive (``Data.wolf``, ``Data/BasicData.wolf`` ...).

A released Wolf game usually ships its data packed: the databases that name what a save holds, the common
events and the maps are inside ``.wolf`` files, which are the DX Library's own archive ("DXArchive") under
another extension. The save editor only wants a handful of small files out of them (the three databases, the
events), so this reads the archive's table and then just those files - nothing is unpacked to disk.

The layout, from the DX Library's published source (DXArchive.cpp, Huffman.cpp):

* versions up to 6 (editor 2.0x - 2.2x): the whole file is XORed with a 12-byte key. The header, the files and
  then the three tables (names, files, directories) follow one another; files may be packed with the library's
  own LZ. The key is not needed up front: the header's fields are known (the "DX" mark, the version, where the
  data starts, tables that end where the file ends), so the key falls out of the first bytes (_xor_key).
* version 8 (2.225 and later, 3.x): the header is in the clear. The tables are LZ-packed, then Huffman-packed,
  then XORed with a 7-byte key made from a key string; every file has its own key, made from that string, its
  name and its folders' names; a file's first and last kilobytes (or all of it) may be Huffman-packed on top
  of the LZ. The key string is the editor's own, one per editor version (_KEY_STRINGS); a game published with
  the "Pro" editor has its own protection instead, and such an archive is left alone (WolfArchiveError).

Read-only, and proven against real archives (2026-12): a 2.10 game's single 150 MB ``Data.wolf`` (version 3 of
the format), a 2.2 GB one of version 6, a 2.2x game's ``BasicData.wolf`` / ``MapData.wolf`` (version 8, every
file the same bytes as the game's unpacked copy) and a 3.x game's 1.5 GB ``Data.wolf`` published with the Pro
editor under the editor's own key - the databases read out of them parse to their last byte. An archive under a
key of the game's own has not been met.
"""

import logging
import struct
import threading
import zlib
from pathlib import Path

logger = logging.getLogger(__name__)


class WolfArchiveError(Exception):
    pass


_MAX_HEAD = 64 * 1024 * 1024
_MAX_FILE = 256 * 1024 * 1024
_NONE64 = 0xFFFFFFFFFFFFFFFF
_NONE32 = 0xFFFFFFFF
_DIRECTORY = 0x10
_MIN_COMPRESS = 4
_DEFAULT_KEY = b"DXBDXARC"

# The key strings of the editor itself, as published in the open translation tools for it (WolfDec's list):
# one per run of editor versions. Tried in turn; the one that makes the tables unpack to their stated size is it.
_KEY_STRINGS = (
    b"WLFRPrO!p(;s5((8P@((UFWlu$#5(=",                                                             # 2.225 - 2.281
    bytes([0x0F, 0x53, 0xE1, 0x3E, 0x8E, 0xB5, 0x41, 0x91, 0x52, 0x16, 0x55, 0xAE, 0x34, 0xC9, 0x8F, 0x79, 0x59,
           0x2F, 0x59, 0x6B, 0x95, 0x19, 0x9B, 0x1B, 0x35, 0x9A, 0x2F, 0xDE, 0xC9, 0x7C, 0x12, 0x96, 0xC3, 0x14,
           0xB5, 0x0F, 0x53, 0xE1, 0x3E, 0x8E]),                                                    # 3.00 - 3.14
    bytes([0x31, 0xF9, 0x01, 0x36, 0xA3, 0xE3, 0x8D, 0x3C, 0x7B, 0xC3, 0x7D, 0x25, 0xAD, 0x63, 0x28, 0x19, 0x1B,
           0xF7, 0x8E, 0x6C, 0xC4, 0xE5, 0xE2, 0x76, 0x82, 0xEA, 0x4F, 0xED, 0x61, 0xDA, 0xE0, 0x44, 0x5B, 0xB6,
           0x46, 0x3B, 0x06, 0xD5, 0xCE, 0xB6, 0x78, 0x58, 0xD0, 0x7C, 0x82]),                      # 3.173 on
)
_KEY_STRING_MAX = 63


# ── the library's own packing ────────────────────────────────────────────────────────────────────────────────

def _lz_decode(src: bytes) -> bytes:
    """DXArchive::Decode: unpacked size, packed size, the byte that announces a copy, then literals and copies
    ("the next N bytes are the N bytes found M back")."""
    if len(src) < 9:
        raise WolfArchiveError("packed data too short")
    size, packed = struct.unpack_from("<II", src, 0)
    if size > _MAX_FILE or packed > len(src) or packed < 9:
        raise WolfArchiveError("packed data's sizes are out of range")
    key = src[8]
    mark = bytes([key])
    out = bytearray()
    sp, end = 9, packed
    while sp < end:
        at = src.find(mark, sp, end)
        if at < 0:
            out += src[sp:end]
            break
        if at > sp:
            out += src[sp:at]
            sp = at
        if sp + 1 >= end:
            raise WolfArchiveError("packed data ends inside a code")
        code = src[sp + 1]
        if code == key:                      # (the announcing byte itself, written twice)
            out.append(key)
            sp += 2
            continue
        if code > key:
            code -= 1
        sp += 2
        run = code >> 3
        if code & 4:
            run |= src[sp] << 5
            sp += 1
        run += _MIN_COMPRESS
        width = code & 3
        if width == 0:
            back = src[sp]
            sp += 1
        elif width == 1:
            back = src[sp] | (src[sp + 1] << 8)
            sp += 2
        elif width == 2:
            back = src[sp] | (src[sp + 1] << 8) | (src[sp + 2] << 16)
            sp += 3
        else:
            raise WolfArchiveError("packed data has an impossible code")
        back += 1
        if back > len(out):
            raise WolfArchiveError("packed data copies from before its start")
        if back >= run:
            start = len(out) - back
            out += out[start:start + run]
        else:                                # (the copy overlaps what it writes: the pattern repeats)
            pattern = bytes(out[-back:])
            out += (pattern * (run // back + 1))[:run]
    if len(out) != size:
        raise WolfArchiveError("packed data did not unpack to its size")
    return bytes(out)


class _Bits:
    """The Huffman header's numbers: bit fields, most significant bit first."""

    def __init__(self, data: bytes):
        self.d, self.byte, self.bit = data, 0, 0

    def read(self, n: int) -> int:
        v = 0
        for _ in range(n):
            if self.byte >= len(self.d):
                raise WolfArchiveError("Huffman header runs past the data")
            v = (v << 1) | ((self.d[self.byte] >> (7 - self.bit)) & 1)
            self.bit += 1
            if self.bit == 8:
                self.byte, self.bit = self.byte + 1, 0
        return v

    def used(self) -> int:
        return self.byte + (1 if self.bit else 0)


def _huffman_head(data: bytes):
    """(unpacked size, packed size, the 256 weights, where the packed bits start)."""
    bits = _Bits(data)
    size = bits.read(bits.read(6) + 1)
    packed = bits.read(bits.read(6) + 1)
    weights = []
    for i in range(256):
        n = (bits.read(3) + 1) * 2
        minus = bits.read(1)
        v = bits.read(n) & 0xFFFF
        if i == 0:
            weights.append(v)
        else:
            weights.append((weights[-1] - v if minus else weights[-1] + v) & 0xFFFF)
    return size, packed, weights, bits.used()


def _huffman_decode(data: bytes) -> bytes:
    """Huffman_Decode: the tree is rebuilt from the weights exactly as the packer built it (same scan order,
    same tie-breaks), then the bits - least significant first within a byte - walk it from the top."""
    size, packed, weights, start = _huffman_head(data)
    if size > _MAX_FILE or start + packed > len(data) + 1:
        raise WolfArchiveError("Huffman sizes are out of range")
    weight = list(weights) + [0] * 255
    parent = [-1] * 511
    child = [None] * 511
    live = list(range(256))
    nxt = 256
    while len(live) > 1:
        m1 = m2 = -1
        for n in live:
            if m1 == -1 or weight[m1] > weight[n]:
                m2, m1 = m1, n
            elif m2 == -1 or weight[m2] > weight[n]:
                m2 = n
        weight[nxt] = weight[m1] + weight[m2]
        child[nxt] = (m1, m2)
        parent[m1] = parent[m2] = nxt
        live = [n for n in live if n != m1 and n != m2]
        live.append(nxt)
        nxt += 1
    root = 510
    # One step per packed BYTE: from a node and the next eight bits, the bytes that come out and the node the
    # walk is left on. Worked out as they are met (a tree has 255 inner nodes, most never the start of a byte).
    steps = {}
    out = bytearray()
    node = root
    body = memoryview(data)[start:start + packed]
    for byte in body:
        key = (node << 8) | byte
        step = steps.get(key)
        if step is None:
            emitted = bytearray()
            n = node
            b = byte
            for _ in range(8):
                n = child[n][b & 1]
                b >>= 1
                if n < 256:
                    emitted.append(n)
                    n = root
            step = steps[key] = (bytes(emitted), n)
        out += step[0]
        node = step[1]
        if len(out) >= size:
            break
    if len(out) < size:
        raise WolfArchiveError("Huffman data ends before its size")
    return bytes(out[:size])


def _key_v8(source: bytes) -> bytes:
    """DXArchive::KeyCreate (version 8): seven bytes from the CRC32s of the string's even and odd bytes."""
    if len(source) < 4:
        source = source + _DEFAULT_KEY
    a = zlib.crc32(source[0::2]) & 0xFFFFFFFF
    b = zlib.crc32(source[1::2]) & 0xFFFFFFFF
    return struct.pack("<I", a) + struct.pack("<I", b)[:3]


def _xor(data: bytes, key: bytes, position: int) -> bytes:
    """*data* XORed with *key* repeated, the key starting at *position* into itself."""
    if not data:
        return b""
    n = len(key)
    shift = position % n
    turned = key[shift:] + key[:shift]
    stream = (turned * (len(data) // n + 1))[:len(data)]
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")).to_bytes(len(data), "little")


def _xor_key(head: bytes, size: int):
    """(version, the 12-byte key) of an archive of the old kind, from what its header must say; None when the
    first bytes are not such a header under any key."""
    if len(head) < 48:
        return None
    cipher = head
    for version in (6, 5, 4, 3, 2, 1):
        key = bytearray(12)
        key[0:4] = bytes(a ^ b for a, b in zip(cipher[0:4], b"DX" + struct.pack("<H", version)))
        if version == 6:
            key[8:12] = bytes(a ^ b for a, b in zip(cipher[8:12], struct.pack("<I", 48)))
            if bytes(a ^ b for a, b in zip(cipher[12:16], key[0:4])) != b"\x00\x00\x00\x00":
                continue
            key[4:8] = cipher[28:32]                      # (the high half of a table's offset: zero)
            plain = _xor(cipher[:48], bytes(key), 0)
            head_size = struct.unpack_from("<I", plain, 4)[0]
            start, names, files, dirs = struct.unpack_from("<QQQQ", plain, 8)
        else:
            data_start = 24 if version <= 3 else 28
            key[8:12] = bytes(a ^ b for a, b in zip(cipher[8:12], struct.pack("<I", data_start)))
            names = struct.unpack("<I", bytes(a ^ b for a, b in zip(cipher[12:16], key[0:4])))[0]
            head_size = size - names
            if not 0 < head_size < size:
                continue
            key[4:8] = bytes(a ^ b for a, b in zip(cipher[4:8], struct.pack("<I", head_size)))
            plain = _xor(cipher[:28], bytes(key), 0)
            start, names, files, dirs = struct.unpack_from("<IIII", plain, 8)
        if names + head_size == size and start <= names and files < dirs < head_size:
            return version, bytes(key)
    return None


# ── the archive ──────────────────────────────────────────────────────────────────────────────────────────────

class WolfArchive:
    """One ``.wolf`` file's table, and its files on demand. Raises WolfArchiveError when it is not an archive
    this can read (not a DXArchive, or one locked with a key that is not the editor's own)."""

    def __init__(self, path):
        self.path = Path(path)
        self._files = {}            # "folder/name" in lower case -> entry
        self._names = []
        self._lock = threading.Lock()
        with open(self.path, "rb") as fh:
            fh.seek(0, 2)
            self._size = fh.tell()
            fh.seek(0)
            head = fh.read(64)
            if len(head) < 48:
                raise WolfArchiveError("too short for an archive")
            if head[:2] == b"DX" and struct.unpack_from("<H", head, 2)[0] >= 7:
                self._open_v8(fh, head)
            else:
                self._open_xor(fh, head)

    # -- version 8 ----------------------------------------------------------------------------------------------

    def _open_v8(self, fh, head: bytes) -> None:
        if len(head) < 64:
            raise WolfArchiveError("too short for an archive")
        version, head_size, start, names, files, dirs, codepage, flags = struct.unpack_from("<HIQQQQII", head, 2)
        if version != 8:
            raise WolfArchiveError(f"archive version {version} is not one this reads")
        if not 0 < head_size <= _MAX_HEAD or not 64 <= names < self._size or files >= head_size or dirs >= head_size:
            raise WolfArchiveError("the archive's header does not add up")
        self._version, self._wide = 8, True
        self._data_start = start
        self._kb = head[48]                 # (how many kilobytes at each end of a file went through Huffman)
        self._encoding = "utf-8" if codepage == 65001 else "cp932"
        no_key = bool(flags & 1)
        fh.seek(names)
        packed = fh.read(self._size - names)
        table = None
        for string in ((None,) if no_key else _KEY_STRINGS):
            if string is not None:
                string = string.split(b"\x00", 1)[0][:_KEY_STRING_MAX]
            try:
                raw = packed if string is None else _xor(packed, _key_v8(string), 0)
                if flags & 2:                                   # (tables not packed)
                    candidate = raw[:head_size]
                else:
                    size, press, _w, at = _huffman_head(raw)
                    if at + press != len(raw) or size > _MAX_HEAD:
                        continue                                # (not this key)
                    candidate = _lz_decode(_huffman_decode(raw))
                if len(candidate) != head_size:
                    continue
            except (WolfArchiveError, IndexError, struct.error):
                continue
            table, self._key_string = candidate, string
            break
        if table is None:
            raise WolfArchiveError("the archive is locked with a key that is not the editor's own")
        self._walk(table, files, dirs)

    def _file_key(self, entry) -> "bytes | None":
        if self._key_string is None:
            return None
        return _key_v8(self._key_string + entry["upper"] + b"".join(entry["folders"]))

    # -- versions 1 to 6 ----------------------------------------------------------------------------------------

    def _open_xor(self, fh, head: bytes) -> None:
        found = _xor_key(head, self._size)
        if found is None:
            raise WolfArchiveError("not an archive this reads")
        self._version, self._key = found
        self._wide = self._version == 6
        plain = _xor(head[:48], self._key, 0)
        if self._wide:
            head_size = struct.unpack_from("<I", plain, 4)[0]
            start, names, files, dirs = struct.unpack_from("<QQQQ", plain, 8)
            codepage = struct.unpack_from("<Q", plain, 40)[0]
        else:
            head_size, start, names, files, dirs = struct.unpack_from("<IIIII", plain, 4)
            codepage = struct.unpack_from("<I", plain, 24)[0] if self._version >= 4 else 932
        if not 0 < head_size <= _MAX_HEAD:
            raise WolfArchiveError("the archive's header does not add up")
        self._data_start = start
        self._encoding = "utf-8" if codepage == 65001 else "cp932"
        self._key_string = None
        fh.seek(names)
        raw = fh.read(head_size)
        # (from version 5 the tables are keyed from their own start; before, from where they sit in the file)
        table = _xor(raw, self._key, 0 if self._version >= 5 else names)
        self._walk(table, files, dirs)

    # -- the tables -----------------------------------------------------------------------------------------------

    def _walk(self, table: bytes, files_at: int, dirs_at: int) -> None:
        wide = self._wide
        if wide:
            file_size = 72 if self._version == 8 else 64
            dir_fmt, none = "<QQQQ", _NONE64
        else:
            file_size = 44 if self._version >= 2 else 40
            dir_fmt, none = "<IIII", _NONE32
        dir_size = struct.calcsize(dir_fmt)

        def name_at(at: int):
            packs = struct.unpack_from("<H", table, at)[0]
            upper = table[at + 4:at + 4 + packs * 4].split(b"\x00", 1)[0]
            real = table[at + 4 + packs * 4:at + 4 + packs * 8].split(b"\x00", 1)[0]
            return upper, real.decode(self._encoding, errors="replace")

        def file_at(at: int) -> dict:
            if wide:
                name, attributes = struct.unpack_from("<QQ", table, at)
                data, size, press = struct.unpack_from("<QQQ", table, at + 40)
                huff = struct.unpack_from("<Q", table, at + 64)[0] if self._version == 8 else none
            else:
                name, attributes = struct.unpack_from("<II", table, at)
                data, size = struct.unpack_from("<II", table, at + 32)
                press = struct.unpack_from("<I", table, at + 40)[0] if self._version >= 2 else none
                huff = none
            return {"name": name, "directory": bool(attributes & _DIRECTORY), "data": data, "size": size,
                    "press": None if press == none else press, "huff": None if huff == none else huff}

        seen = set()

        def walk(dir_at: int, prefix: str, folders: tuple, depth: int) -> None:
            if dir_at in seen or depth > 32:
                return
            seen.add(dir_at)
            _own, _parent, count, first = struct.unpack_from(dir_fmt, table, dirs_at + dir_at)
            if count > 1_000_000:
                raise WolfArchiveError("the archive's tables do not add up")
            for i in range(count):
                entry = file_at(files_at + first + i * file_size)
                upper, real = name_at(entry["name"])
                if entry["directory"]:
                    # (a file's key string has its folders' names innermost first: see CreateKeyFileString)
                    walk(entry["data"], prefix + real + "/", (upper,) + folders, depth + 1)
                    continue
                entry["upper"], entry["folders"] = upper, folders
                path = prefix + real
                self._files[path.lower()] = entry
                self._names.append(path)

        try:
            walk(0, "", (), 0)
        except (struct.error, IndexError) as e:
            raise WolfArchiveError(f"the archive's tables do not read ({e})") from e

    # -- the files ----------------------------------------------------------------------------------------------

    def names(self) -> list:
        return list(self._names)

    def has(self, name: str) -> bool:
        return name.replace("\\", "/").lower() in self._files

    def read(self, name: str) -> bytes:
        """The file *name* ("BasicData/CDataBase.project", any case). KeyError when the archive has no such
        file, WolfArchiveError when it does not unpack."""
        entry = self._files[name.replace("\\", "/").lower()]
        size = entry["size"]
        if size == 0:
            return b""
        if size > _MAX_FILE:
            raise WolfArchiveError("that file is too large to read whole")
        with self._lock, open(self.path, "rb") as fh:
            at = self._data_start + entry["data"]
            if self._version == 8:
                return self._read_v8(fh, at, entry)
            fh.seek(at)
            stored = entry["press"] if entry["press"] is not None else size
            raw = fh.read(stored)
            raw = _xor(raw, self._key, size if self._version >= 5 else at)
            out = _lz_decode(raw) if entry["press"] is not None else raw
        if len(out) != size:
            raise WolfArchiveError("that file did not come out at its size")
        return out

    def _read_v8(self, fh, at: int, entry: dict) -> bytes:
        size, press, huff = entry["size"], entry["press"], entry["huff"]
        key = self._file_key(entry)
        stored = press if press is not None else size          # (what the Huffman layer, if any, wraps)
        fh.seek(at)

        def take(n: int, position: int) -> bytes:
            raw = fh.read(n)
            if len(raw) != n:
                raise WolfArchiveError("that file runs past the end of the archive")
            return raw if key is None else _xor(raw, key, position)

        if huff is None:
            body = take(stored, size)
        else:
            ends = _huffman_decode(take(huff, size))
            edge = self._kb * 1024
            if self._kb != 0xFF and stored > edge * 2:
                # (only the first and last kilobytes went through Huffman; the middle follows as it is)
                middle = take(stored - edge * 2, size + huff)
                body = ends[:edge] + middle + ends[edge:edge * 2]
            else:
                body = ends
        out = _lz_decode(body) if press is not None else body
        if len(out) != size:
            raise WolfArchiveError("that file did not come out at its size")
        return out


# ── a game's data files, wherever they are ────────────────────────────────────────────────────────────────────

_ARCHIVES = {}
_ARCHIVES_KEEP = 16
_ARCHIVES_LOCK = threading.Lock()


def open_archive(path) -> "WolfArchive | None":
    """The archive at *path*, kept between calls while the file stays as it is; None when it cannot be read
    (the reason goes to the log once)."""
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path).lower(), st.st_size, st.st_mtime_ns)
    with _ARCHIVES_LOCK:
        if key in _ARCHIVES:
            return _ARCHIVES[key]
    try:
        archive = WolfArchive(path)
    except (WolfArchiveError, OSError, struct.error, IndexError, MemoryError) as e:
        logger.info(f"Wolf archive {path.name}: {e}")
        archive = None
    with _ARCHIVES_LOCK:
        if len(_ARCHIVES) >= _ARCHIVES_KEEP:
            _ARCHIVES.clear()
        _ARCHIVES[key] = archive
    return archive


class WolfData:
    """The ``Data`` folder of a Wolf game, read the same way whether its files are loose or packed:
    ``read("BasicData/CDataBase.project")``, ``names("MapData")``. Loose files win, as they do for the game."""

    def __init__(self, game_folder):
        self.folder = Path(game_folder)
        self.data = self.folder / "Data"

    def _archives(self, top: str):
        """The archives that may hold the folder *top*: ``Data/<top>.wolf``, then ``Data.wolf`` (whose own
        paths start at *top*)."""
        for path, inside in ((self.data / (top + ".wolf"), False), (self.folder / "Data.wolf", True),
                             (self.data / "Data.wolf", True)):
            if path.is_file():
                archive = open_archive(path)
                if archive is not None:
                    yield archive, inside

    def stamp(self, top: str = "BasicData") -> tuple:
        """What changes when the game's data does: for a cache key."""
        out = []
        for path in (self.data / top, self.data / (top + ".wolf"), self.folder / "Data.wolf"):
            try:
                st = path.stat()
                out += [st.st_size, st.st_mtime_ns]
            except OSError:
                out += [0, 0]
        return tuple(out)

    def read(self, rel: str) -> "bytes | None":
        rel = rel.replace("\\", "/")
        loose = self.data / rel
        try:
            if loose.is_file():
                return loose.read_bytes()
        except OSError:
            pass
        top, _, rest = rel.partition("/")
        for archive, inside in self._archives(top):
            for name in ((rel,) if inside else (rest, rel)):
                if archive.has(name):
                    try:
                        return archive.read(name)
                    except (WolfArchiveError, OSError, struct.error, IndexError) as e:
                        logger.info(f"Wolf archive {archive.path.name}: {name}: {e}")
                        return None
        return None

    def names(self, top: str) -> list:
        """The files of the folder *top* ("MapData"), as paths to give read()."""
        loose = self.data / top
        try:
            if loose.is_dir():
                return sorted(top + "/" + p.name for p in loose.iterdir() if p.is_file())
        except OSError:
            pass
        low = top.lower() + "/"
        for archive, inside in self._archives(top):
            if inside:
                found = [n for n in archive.names() if n.lower().startswith(low)]
            else:
                found = [top + "/" + n if not n.lower().startswith(low) else n for n in archive.names()]
            if found:
                return sorted(found)
        return []
