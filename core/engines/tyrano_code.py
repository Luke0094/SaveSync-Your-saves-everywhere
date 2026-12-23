"""What a TyranoScript / TyranoBuilder game's own scenario files say about the variables its saves keep - read
only when asked (the save editor's "links from the game's code"), from the .ks files of data/scenario.

A scenario is text: lines of dialogue with tags in it - ``[eval exp="f.love = f.love + 1"]``, ``[if exp="f.love
>= 3"]``, ``[jump target=*good cond="f.flag == 1"]`` - or the same tag alone on a line as ``@eval exp=...``, and
JavaScript between ``[iscript]`` and ``[endscript]``. The game's variables are ``f.name`` (kept in each save) and
``sf.name`` (kept once, for every save). For each one, by plain reading - nothing is run:

  set    where the game gives it a value: an assignment in an ``exp`` or in a script block
  test   where the game decides on it: the ``exp`` of an ``if`` / ``elsif``, any tag's ``cond``
  use    where it is only read: shown with ``emb``, or part of another value

The files are read where a game keeps them: loose under the game's folder (data/scenario, resources/app/...),
inside resources/app.asar, or inside a zip - app.nw, package.nw, or the one joined to the end of the game's exe.
"""
import json
import logging
import os
import re
import struct
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)

_SCENARIO = "data/scenario/"
_LOOSE = ("", "resources/app", "package.nw", "www", "app")
_ZIPS = ("package.nw", "app.nw", "resources/app.nw")
_ASARS = ("resources/app.asar",)
_MAX_FILE = 8 * 1024 * 1024
_MAX_TOTAL = 96 * 1024 * 1024
_MAX_FILES = 5000
_MAX_HEADER = 64 * 1024 * 1024
_KEPT = 40                    # places kept per variable and kind (the count goes on)
_TEXT_MAX = 110
_UP = 2                       # folders above the save or the exe that are looked at
_CACHE: dict = {}
_CACHE_KEEP = 4

_VAR_RE = re.compile(r"(?<![\w.$])(f|sf)(?:\.([^\W\d][\w$]*)|\[\s*['\"]([^'\"\n]{1,64})['\"]\s*\])")
# (a line worth taking apart: it names a variable, or may open a script block)
_WORTH_RE = re.compile(_VAR_RE.pattern + "|[iI][sS][cC][rR][iI][pP][tT]", _VAR_RE.flags)
_CHAIN_RE = re.compile(r"(?:\.[^\W\d][\w$]*|\[[^\[\]\n]{0,64}\])*\s*")
_ASSIGN_RE = re.compile(r"(?:=(?![=>])|\+=|-=|\*=|/=|%=|\+\+|--)")
_TESTING = ("if", "elsif")


# ── where a game keeps its scenario ──────────────────────────────────────────────────────────────────────────

def _asar_index(path: str):
    """(where the files' bytes start, {name: (offset, size)}) of the scenario files of an asar archive, or None.
    Its head is four numbers - the second the size of what follows them, the fourth the length of the JSON that
    lists the files as nested folders, each file with its size and where it starts."""
    with open(path, "rb") as fh:
        head = fh.read(16)
        if len(head) < 16:
            return None
        _four, header_size, _inner, json_size = struct.unpack("<4I", head)
        if not 0 < json_size <= header_size <= _MAX_HEADER:
            return None
        listing = json.loads(fh.read(json_size).decode("utf-8"))
    base = 8 + header_size
    out = {}

    def walk(node, prefix):
        for name, entry in (node.get("files") or {}).items():
            if not isinstance(entry, dict):
                continue
            rel = prefix + name
            if "files" in entry:
                if _SCENARIO.startswith(rel + "/") or rel.startswith(_SCENARIO.rstrip("/")):
                    walk(entry, rel + "/")
            elif rel.startswith(_SCENARIO) and rel.lower().endswith(".ks") and "offset" in entry \
                    and not entry.get("unpacked"):
                out[rel] = (int(entry["offset"]), int(entry.get("size", 0)))

    walk(listing, "")
    return (base, out) if out else None


def _zip_names(path: str) -> list:
    with zipfile.ZipFile(path) as z:
        return [n for n in z.namelist() if n.startswith(_SCENARIO) and n.lower().endswith(".ks")]


def find_scripts(start) -> "tuple | None":
    """Where the scenario files of the game at *start* (its exe, its folder, or a save kept beside it) are:
    ("dir", folder holding data/scenario) | ("asar", file) | ("zip", file), or None when there are none - a
    save opened out of a backup, far from its game."""
    if not start:
        return None
    try:
        here = Path(start)
        if here.is_file():
            exe = here if here.suffix.lower() == ".exe" else None
            here = here.parent
        else:
            exe = None
        for depth in range(_UP + 1):
            if not here.is_dir():
                break
            for sub in _LOOSE:
                root = here / sub if sub else here
                if (root / "data" / "scenario").is_dir():
                    return ("dir", str(root))
            for rel in _ASARS:
                if (here / rel).is_file():
                    try:
                        if _asar_index(str(here / rel)):
                            return ("asar", str(here / rel))
                    except (OSError, ValueError, struct.error, UnicodeDecodeError):
                        pass
            packs = [here / rel for rel in _ZIPS]
            if depth == 0:          # (a program with the game joined to its end: only where the search starts -
                # further up, the programs are other games')
                packs += [exe] if exe is not None else sorted(here.glob("*.exe"))[:6]
            for pack in packs:
                try:
                    if pack.is_file() and zipfile.is_zipfile(pack) and _zip_names(str(pack)):
                        return ("zip", str(pack))
                except (OSError, zipfile.BadZipFile):
                    pass
            if here.parent == here:
                break
            here = here.parent
    except OSError as e:
        logger.debug(f"Could not look for the scenario of {start}: {e}")
    return None


def _texts(source):
    """(name below data/scenario, text) of every scenario file of *source* (find_scripts)."""
    kind, path = source
    total = 0
    if kind == "dir":
        root = os.path.join(path, "data", "scenario")
        count = 0
        for folder, _dirs, files in os.walk(root):
            for name in sorted(files):
                if not name.lower().endswith(".ks"):
                    continue
                full = os.path.join(folder, name)
                try:
                    size = os.path.getsize(full)
                    if size > _MAX_FILE or total + size > _MAX_TOTAL or count >= _MAX_FILES:
                        continue
                    with open(full, "rb") as fh:
                        raw = fh.read()
                except OSError:
                    continue
                total += size
                count += 1
                yield os.path.relpath(full, root).replace("\\", "/"), raw.decode("utf-8", errors="replace")
    elif kind == "asar":
        found = _asar_index(path)
        if not found:
            return
        base, files = found
        with open(path, "rb") as fh:
            for rel in sorted(files)[:_MAX_FILES]:
                offset, size = files[rel]
                if size > _MAX_FILE or total + size > _MAX_TOTAL:
                    continue
                fh.seek(base + offset)
                total += size
                yield rel[len(_SCENARIO):], fh.read(size).decode("utf-8", errors="replace")
    elif kind == "zip":
        with zipfile.ZipFile(path) as z:
            for rel in sorted(_zip_names(path))[:_MAX_FILES]:
                size = z.getinfo(rel).file_size
                if size > _MAX_FILE or total + size > _MAX_TOTAL:
                    continue
                total += size
                yield rel[len(_SCENARIO):], z.read(rel).decode("utf-8", errors="replace")


# ── reading a scenario ───────────────────────────────────────────────────────────────────────────────────────

def _attributes(body: str) -> dict:
    """{name: value} of a tag's attributes: ``exp="f.a = 1" cond=f.b>0 storage='x.ks'``. A value is quoted, or
    runs to the next space."""
    out = {}
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i].isspace():
            i += 1
        start = i
        while i < n and not body[i].isspace() and body[i] != "=":
            i += 1
        name = body[start:i].lower()
        while i < n and body[i].isspace():
            i += 1
        if i >= n or body[i] != "=":
            if name:
                out.setdefault(name, "")
            continue
        i += 1
        while i < n and body[i].isspace():
            i += 1
        if i < n and body[i] in "\"'`":
            quote = body[i]
            end = body.find(quote, i + 1)
            end = n if end < 0 else end
            value = body[i + 1:end]
            i = end + 1
        else:
            start = i
            while i < n and not body[i].isspace():
                i += 1
            value = body[start:i]
        if name:
            out.setdefault(name, value)
    return out


def _tags(line: str):
    """(name, attributes) of each tag of one scenario line: ``@name ...`` alone on the line, or every ``[name
    ...]`` in it. A ``]`` inside a quoted value does not end the tag; ``[[`` is a bracket to show, not a tag."""
    stripped = line.strip()
    if stripped.startswith("@"):
        name, _sep, rest = stripped[1:].partition(" ")
        yield name.strip().lower(), _attributes(rest)
        return
    i, n = 0, len(line)
    while i < n:
        if line[i] != "[":
            i += 1
            continue
        if line.startswith("[[", i):
            i += 2
            continue
        j = i + 1
        quote = ""
        while j < n:
            ch = line[j]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in "\"'`":
                quote = ch
            elif ch == "]":
                break
            j += 1
        body = line[i + 1:j]
        name, _sep, rest = body.strip().partition(" ")
        if name:
            yield name.lower(), _attributes(rest)
        i = j + 1


def _note(found: dict, scope: str, name: str, kind: str, where: str, text: str):
    entry = found[scope].setdefault(name, {"set": [], "test": [], "use": [], "n": {"set": 0, "test": 0, "use": 0}})
    entry["n"][kind] += 1
    places = entry[kind]
    text = " ".join(text.split())
    if len(text) > _TEXT_MAX:
        text = text[:_TEXT_MAX - 1] + "…"
    if len(places) < _KEPT and (where, text) not in [(p["where"], p["text"]) for p in places[-3:]]:
        places.append({"where": where, "text": text})


def _expression(found: dict, text: str, where: str, testing: bool):
    """Note every variable *text* (JavaScript: an exp, a cond, a line of a script block) names: set when an
    assignment follows it, tested when the tag decides on it, used otherwise."""
    for m in _VAR_RE.finditer(text):
        scope, name = m.group(1), m.group(2) or m.group(3)
        after = _CHAIN_RE.match(text, m.end()).end()
        if _ASSIGN_RE.match(text, after):
            kind = "set"
        else:
            kind = "test" if testing else "use"
        _note(found, scope, name, kind, where, text)


def read_scenario(name: str, text: str, found: dict) -> None:
    """Add what the scenario file *name* says to *found* ({"f": {...}, "sf": {...}}, see read_code)."""
    if "f." not in text and "f[" not in text:
        return                                         # (a file that names no variable says nothing here)
    in_script = in_comment = False
    label = ""
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if in_comment:
            if "*/" in stripped:
                in_comment = False
            continue
        if stripped.startswith("/*"):
            in_comment = "*/" not in stripped
            continue
        if not stripped or stripped.startswith(";"):
            continue
        if in_script:
            if stripped.lower().startswith(("[endscript", "@endscript")):
                in_script = False
            elif not stripped.startswith("//") and ("f." in stripped or "f[" in stripped):
                _expression(found, stripped, f"{name}:{number}" + (f" ({label})" if label else ""), False)
            continue
        if stripped.startswith("*"):
            label = stripped.split("|", 1)[0].strip()
            continue
        if stripped.startswith("#"):
            continue                                   # (who speaks)
        # Most lines are words to show and tags that name no variable: only a line that names one, or that may
        # open a script block, has its tags taken apart (a large game has millions of them).
        # (told by two plain searches first: the pattern itself is slow over millions of long lines)
        if "f." not in line and "f[" not in line:
            if "iscript" not in line.lower():
                continue
        elif not _WORTH_RE.search(line):
            continue
        where = f"{name}:{number}" + (f" ({label})" if label else "")
        for tag, attrs in _tags(line):
            if tag == "iscript":
                in_script = True
                continue
            for key, value in attrs.items():
                if not value:
                    continue
                if key == "cond":
                    _expression(found, value, where, True)
                elif key == "exp":
                    _expression(found, value, where, tag in _TESTING)
                elif value.startswith("&"):            # (an attribute worked out from a variable)
                    _expression(found, value[1:], where, False)


def _signature(source):
    kind, path = source
    try:
        if kind == "dir":
            root = os.path.join(path, "data", "scenario")
            stamp = [0, 0, 0.0]
            for folder, _dirs, files in os.walk(root):
                for name in files:
                    if name.lower().endswith(".ks"):
                        st = os.stat(os.path.join(folder, name))
                        stamp[0] += 1
                        stamp[1] += st.st_size
                        stamp[2] = max(stamp[2], st.st_mtime)
            return (kind, path.lower()) + tuple(stamp)
        st = os.stat(path)
        return (kind, path.lower(), st.st_size, st.st_mtime)
    except OSError:
        return None


def cached_code(source):
    """What read_code answered for *source* as it is now, or None when it was not read yet."""
    key = _signature(source)
    return _CACHE.get(key) if key is not None else None


def read_code(source) -> dict:
    """{"f": {name: entry}, "sf": {name: entry}, "files": n} from the game's scenario files (find_scripts), {}
    when they name no variable. An entry is {"set": [place], "test": [place], "use": [place], "n": {"set": how
    many in all, "test", "use"}}; a place {"where": "scene1.ks:120 (*start)", "text": the expression}."""
    key = _signature(source)
    if key is not None and key in _CACHE:
        return _CACHE[key]
    found = {"f": {}, "sf": {}}
    files = 0
    try:
        for name, text in _texts(source):
            files += 1
            read_scenario(name, text, found)
    except (OSError, ValueError, struct.error, zipfile.BadZipFile, KeyError) as e:
        logger.debug(f"Could not read the scenario of {source[1]}: {type(e).__name__}: {e}")
    code = dict(found, files=files) if (found["f"] or found["sf"]) else {}
    if key is not None:
        if len(_CACHE) >= _CACHE_KEEP:
            _CACHE.clear()
        _CACHE[key] = code
    logger.info(f"Read a TyranoScript game's scenario: {files} files, {len(found['f'])} game variables, "
                f"{len(found['sf'])} system variables")
    return code


def facts_for(scope: str, name: str, code: dict):
    """What the scenario says of the variable *name* of "f" or "sf" (read_code's entry), or None."""
    if not code or scope not in ("f", "sf"):
        return None
    return (code.get(scope) or {}).get(str(name))
