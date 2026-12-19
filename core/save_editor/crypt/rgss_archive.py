"""One file out of an RPG Maker XP / VX / VX Ace archive, and nothing else.

RGSS games can ship their ``Data`` folder packed into a single archive beside
the executable — ``Game.rgssad`` (XP), ``Game.rgss2a`` (VX), ``Game.rgss3a``
(VX Ace). The packing is an XOR obfuscation with a fixed scheme, not real
encryption, and the save editor needs exactly one small entry from it: the
game's ``System`` data, where the names of its switches and variables are
kept. So this reads the archive's directory, finds that entry and decodes
just its bytes — the rest of the archive is never read, let alone written
anywhere. Nothing on disk is changed.

Two layouts:

- version 1 (XP, VX): entries back to back, each a header (name length, name,
  size — all XORed with a key that advances after every word and every name
  byte) followed by the file's own bytes. The key in force right after the
  size is the file's key. Finding an entry means walking the headers, seeking
  past each file.
- version 3 (VX Ace): a directory at the start, each record (offset, size,
  file key, name length, name) XORed with one key derived from the archive's
  own seed; the files follow wherever their offsets say.

A file's bytes are XORed word by word with its key, the key advancing after
each word; a short tail uses the low bytes of the key in force.

Every read is bounded and checked: a malformed or hostile archive gets None,
never an exception and never an unbounded read.
"""
import logging
import struct
from pathlib import Path

logger = logging.getLogger(__name__)

MAGIC = b"RGSSAD\x00"

_V1_KEY = 0xDEADCAFE
_MASK = 0xFFFFFFFF

# Bigger than any System data file a game ships by a wide margin; past this
# an entry is either not what we are after or the directory is garbage.
MAX_ENTRY = 64 * 1024 * 1024
MAX_NAME = 1024
# How many directory records to walk before deciding something is wrong.
# Large games pack tens of thousands of files; a corrupt archive must not
# turn this into an endless loop.
_MAX_ENTRIES = 500_000

SYSTEM_NAMES = (
    "data\\system.rvdata2",
    "data\\system.rvdata",
    "data\\system.rxdata",
)


def _advance(key: int) -> int:
    return (key * 7 + 3) & _MASK


def _norm(name: bytes) -> str:
    """An archive path compared the way Windows would: case and slash blind.

    Decoded as latin-1 only so it can be compared at all — the names looked
    for are ASCII, and a non-ASCII name can never equal one of them.
    """
    return name.replace(b"/", b"\\").decode("latin-1").lower()


def decode(data: bytes, key: int) -> bytes:
    """The file bytes behind *data*, XORed off with *key* as the engine does."""
    n = len(data)
    words = n // 4
    out = bytearray(n)
    if words:
        vals = struct.unpack_from(f"<{words}I", data, 0)
        dec = []
        k = key & _MASK
        for v in vals:
            dec.append(v ^ k)
            k = (k * 7 + 3) & _MASK
        struct.pack_into(f"<{words}I", out, 0, *dec)
        key = k
    tail = n - words * 4
    for j in range(tail):
        out[words * 4 + j] = data[words * 4 + j] ^ ((key >> (8 * j)) & 0xFF)
    return bytes(out)


def _read_exact(fh, n: int):
    raw = fh.read(n)
    return raw if len(raw) == n else None


def _walk_v1(fh, total: int):
    """Every entry of a version 1 archive's directory as ``(name, offset, size, key)``, in order; stops
    quietly where the directory stops making sense."""
    key = _V1_KEY
    pos = 8
    for _ in range(_MAX_ENTRIES):
        if pos >= total:
            return
        fh.seek(pos)
        raw = _read_exact(fh, 4)
        if raw is None:
            return
        name_len = struct.unpack("<I", raw)[0] ^ key
        key = _advance(key)
        if not 0 < name_len <= MAX_NAME:
            return
        enc = _read_exact(fh, name_len)
        if enc is None:
            return
        name = bytearray(name_len)
        for i, b in enumerate(enc):
            name[i] = b ^ (key & 0xFF)
            key = _advance(key)
        raw = _read_exact(fh, 4)
        if raw is None:
            return
        size = struct.unpack("<I", raw)[0] ^ key
        key = _advance(key)
        offset = pos + 4 + name_len + 4
        if offset + size > total:
            return
        yield bytes(name), offset, size, key
        pos = offset + size


def _walk_v3(fh, total: int):
    """Every entry of a version 3 archive's directory as ``(name, offset, size, key)``, in order."""
    fh.seek(8)
    raw = _read_exact(fh, 4)
    if raw is None:
        return
    key = (struct.unpack("<I", raw)[0] * 9 + 3) & _MASK
    key_bytes = struct.pack("<I", key)
    for _ in range(_MAX_ENTRIES):
        raw = _read_exact(fh, 16)
        if raw is None:
            return
        offset, size, fkey, name_len = (v ^ key for v in struct.unpack("<4I", raw))
        if offset == 0:
            return                          # the end of the directory
        if not 0 < name_len <= MAX_NAME:
            return
        enc = _read_exact(fh, name_len)
        if enc is None:
            return
        name = bytes(b ^ key_bytes[i % 4] for i, b in enumerate(enc))
        if offset + size > total:
            return
        # (the directory is read on: where the next record starts is where this one's name ended)
        here = fh.tell()
        yield name, offset, size, fkey
        fh.seek(here)


def _find_v1(fh, total: int, wanted: tuple):
    """(name, offset, size, key) of the first entry in *wanted*, or None."""
    return next((e for e in _walk_v1(fh, total) if _norm(e[0]) in wanted), None)


def _find_v3(fh, total: int, wanted: tuple):
    """(name, offset, size, key) of the first entry in *wanted*, or None."""
    return next((e for e in _walk_v3(fh, total) if _norm(e[0]) in wanted), None)


def read_entries(archive, wanted) -> dict:
    """``{wanted path: bytes}`` for every entry of *archive* whose path is one of *wanted*, found in ONE
    walk of its directory (a game's System and Items, Weapons, Armors together) - {} when none is there,
    or for anything read_entry would refuse. An entry past MAX_ENTRY is left out."""
    wanted = {w.replace("/", "\\").lower() for w in wanted}
    p = Path(archive)
    out: dict = {}
    try:
        total = p.stat().st_size
        with p.open("rb") as fh:
            head = _read_exact(fh, 8)
            if head is None or head[:7] != MAGIC or head[7] not in (1, 3):
                return {}
            walk = _walk_v1 if head[7] == 1 else _walk_v3
            hits = []
            for name, offset, size, key in walk(fh, total):
                norm = _norm(name)
                if norm in wanted and norm not in out and size <= MAX_ENTRY:
                    hits.append((norm, offset, size, key))
                    out[norm] = b""
                    if len(out) == len(wanted):
                        break
            for norm, offset, size, key in hits:
                fh.seek(offset)
                data = _read_exact(fh, size)
                if data is None:
                    out.pop(norm, None)
                    continue
                out[norm] = decode(data, key)
    except (OSError, struct.error, ValueError, OverflowError) as e:
        logger.debug(f"{p.name}: could not read the archive ({e})")
        return {}
    return {k: v for k, v in out.items() if v}


def read_entry(archive, wanted=SYSTEM_NAMES):
    """``(name, bytes)`` of the first entry of *archive* whose path is one of
    *wanted* (lower-case, backslash-separated), or None.

    None as well for anything that is not a version 1 or 3 RGSS archive, an
    entry past MAX_ENTRY, or a directory that stops making sense.
    """
    wanted = tuple(w.replace("/", "\\").lower() for w in wanted)
    p = Path(archive)
    try:
        total = p.stat().st_size
        with p.open("rb") as fh:
            head = _read_exact(fh, 8)
            if head is None or head[:7] != MAGIC:
                return None
            version = head[7]
            if version == 1:
                hit = _find_v1(fh, total, wanted)
            elif version == 3:
                hit = _find_v3(fh, total, wanted)
            else:
                logger.debug(f"{p.name}: RGSS archive version {version} is not one this reads")
                return None
            if hit is None:
                return None
            name, offset, size, key = hit
            if size > MAX_ENTRY:
                logger.debug(f"{p.name}: {size} bytes is too large for the entry wanted")
                return None
            fh.seek(offset)
            data = _read_exact(fh, size)
            if data is None:
                return None
            return name.decode("latin-1"), decode(data, key)
    except (OSError, struct.error, ValueError, OverflowError) as e:
        logger.debug(f"{p.name}: could not read the archive ({e})")
        return None
