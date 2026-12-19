"""What a Ren'Py game's own scripts say about the variables its saves keep - read only when asked (the save
editor's "links from the game's code", optional like an RPG Maker game's names), from the .rpy files the game
ships. Many ship only the compiled .rpyc: then there is nothing to read, and nothing is said.

Two things, both by plain pattern over the text - nothing is imported or run:

  derived   a variable the game BUILDS from another, every time it needs it: ``inv_dict = {item[0].id: item[1]
            for item in inventory}`` (rebuilt when cooking). Editing it changes nothing lasting - the next build
            undoes it - and adding to it adds nothing: what the game keeps is the list it is built from.
  reads     the keys the code asks a table for: ``inv_dict.get('c07', 0)``, ``'c09' in want_list``,
            ``flags["met_anna"]``.
"""
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# name = { ... for x in source }  /  name = [ ... for x, y in source if ... ]   ($ lines and python blocks alike)
_DERIVED_RE = re.compile(
    r"^[ \t]*(?:\$[ \t]*)?(?:store\.)?([A-Za-z_]\w*)[ \t]*=[ \t]*[\{\[][^\n]*?\bfor[ \t]+[\w, \t()]+?[ \t]+in[ \t]+"
    r"(?:store\.)?([A-Za-z_]\w*)\b[^\n]*[\}\]][ \t]*(?:#[^\n]*)?$", re.MULTILINE)
_READ_RES = (
    re.compile(r"\b(?:store\.)?([A-Za-z_]\w*)\.get\(\s*['\"]([^'\"\n]{1,64})['\"]"),
    re.compile(r"\b(?:store\.)?([A-Za-z_]\w*)\[\s*['\"]([^'\"\n]{1,64})['\"]\s*\]"),
)
_IN_RE = re.compile(r"['\"]([^'\"\n]{1,64})['\"]\s+(?:not\s+)?in\s+(?:store\.)?([A-Za-z_]\w*)\b")

_MAX_FILE = 8 * 1024 * 1024
_MAX_TOTAL = 64 * 1024 * 1024
_CACHE: dict = {}


def game_dir_of(path) -> str:
    """The game's ``game`` folder holding its scripts, from a path inside the game (its program, a save in
    game/saves): the nearest folder named "game" with a .rpy in it, or ""."""
    if not path:
        return ""
    p = Path(str(path))
    candidates = [p] + list(p.parents)
    for c in candidates[:6]:
        for g in (c / "game", c) if c.name.lower() != "game" else (c,):
            try:
                if g.name.lower() == "game" and g.is_dir() and any(g.glob("*.rpy")):
                    return str(g)
            except OSError:
                continue
    return ""


def _scripts(game_dir: str):
    total = 0
    for root, dirs, files in os.walk(game_dir):
        # (translations repeat the game's lines in other languages; caches and saves hold no script)
        dirs[:] = [d for d in dirs if d.lower() not in ("tl", "cache", "saves", "images", "audio", "music")]
        for name in sorted(files):
            if not name.lower().endswith(".rpy"):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > _MAX_FILE or total + size > _MAX_TOTAL:
                continue
            total += size
            yield path


def read_code(game_dir: str) -> dict:
    """{"derived": {name: {"from": source, "where": "file:line"}}, "reads": {name: {key: "file:line"}}} from the
    game's scripts; {} when there are none to read."""
    if not game_dir or not os.path.isdir(game_dir):
        return {}
    derived, reads = {}, {}
    seen_any = False
    for path in _scripts(game_dir):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        seen_any = True
        rel = os.path.relpath(path, game_dir).replace("\\", "/")

        def line_of(pos, _text=text):
            return _text.count("\n", 0, pos) + 1

        for m in _DERIVED_RE.finditer(text):
            name, source = m.group(1), m.group(2)
            if name != source and name not in derived:
                derived[name] = {"from": source, "where": f"{rel}:{line_of(m.start())}"}
        for rx in _READ_RES:
            for m in rx.finditer(text):
                reads.setdefault(m.group(1), {}).setdefault(m.group(2), f"{rel}:{line_of(m.start())}")
        for m in _IN_RE.finditer(text):
            reads.setdefault(m.group(2), {}).setdefault(m.group(1), f"{rel}:{line_of(m.start())}")
    if not seen_any:
        return {}
    return {"derived": derived, "reads": reads}


def _signature(game_dir: str):
    try:
        newest = max((os.path.getmtime(p) for p in _scripts(game_dir)), default=0.0)
    except OSError:
        newest = 0.0
    return os.path.normcase(game_dir), newest


def cached_code(game_dir: str):
    """read_code's answer when it was read already and the scripts did not change since; None otherwise."""
    hit = _CACHE.get(os.path.normcase(game_dir or ""))
    if hit is None:
        return None
    sig, value = hit
    return value if sig == _signature(game_dir) else None


def read_code_cached(game_dir: str) -> dict:
    value = cached_code(game_dir)
    if value is None:
        value = read_code(game_dir)
        _CACHE[os.path.normcase(game_dir or "")] = (_signature(game_dir), value)
    return value


def facts_for(label: str, code: dict) -> list:
    """What the game's code says about the value *label* (``store.inv_dict.c28``): [{"rel": "derived" | "reads",
    "var", "from", "key", "where"}]."""
    if not code or not label.startswith("store."):
        return []
    parts = label.split(".")
    if len(parts) < 2:
        return []
    var = parts[1]
    key = parts[2] if len(parts) > 2 else ""
    out = []
    d = (code.get("derived") or {}).get(var)
    if d:
        out.append({"rel": "derived", "var": var, "from": d["from"], "key": key, "where": d["where"]})
    r = (code.get("reads") or {}).get(var) or {}
    if key and key in r:
        out.append({"rel": "reads", "var": var, "from": "", "key": key, "where": r[key]})
    return out
