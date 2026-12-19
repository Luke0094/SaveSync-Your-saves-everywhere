"""Shared types and helpers for save-format adapters."""
import json
from dataclasses import dataclass
from pathlib import Path

_english_strings = None


def english(key: str, **params) -> str:
    """*key* in English, read straight from the English locale file.

    For what goes to the log, which stays one language whatever the player
    chose — and so needs no running app: the editor also runs headless."""
    global _english_strings
    if _english_strings is None:
        try:
            from i18n import _I18N_DIR
            with open(Path(_I18N_DIR) / "en.json", encoding="utf-8") as fh:
                _english_strings = json.load(fh)
        except Exception:
            _english_strings = {}
    val = _english_strings
    for part in key.split("."):
        val = val.get(part) if isinstance(val, dict) else None
    if not isinstance(val, str):
        return key
    try:
        return val.format(**params)
    except (KeyError, IndexError, ValueError):
        return val


class Phrase:
    """A phrase said twice: in English for the log, in the player's language for
    the window. Built from a locale key and the values to fill in; ``str()`` is
    the English, ``local()`` the player's."""

    def __init__(self, key: str, **params):
        self.key = key
        self.params = params

    def __str__(self) -> str:
        return english(self.key, **self.params)

    def local(self) -> str:
        from i18n import t
        said = t(self.key, **self.params)
        # t() hands the key back when there is nothing to say it with.
        return str(self) if said == self.key else said


class SaveEditorError(Exception):
    """Raised for a file we will not write back.

    The message is written in English because it is also what goes into the
    log. The few failures a player actually sees carry, as well, the name of
    the phrase to say it with and the values to fill in — so the window can
    put it in their own language while the log stays one language throughout.
    """

    def __init__(self, message: str, key: str = "", **params):
        super().__init__(message)
        self.key = key
        self.params = params


def explain(error) -> str:
    """What to show a person about *error*, in the language they chose."""
    from i18n import t
    key = getattr(error, "key", "")
    if not key:
        return str(error)
    # A value that is itself a Phrase (the reason a save cannot be edited) is
    # said in the player's language before it is put into the sentence.
    params = {k: (v.local() if isinstance(v, Phrase) else v)
              for k, v in getattr(error, "params", {}).items()}
    said = t(key, **params)
    # t() hands the key back when there is nothing to say it with; the
    # English message is a far better answer than a dotted key.
    return str(error) if said == key else said


@dataclass
class SaveField:
    """One editable value, addressed by its path inside the document."""
    path: tuple
    label: str
    kind: str            # "int" | "float" | "bool" | "str"
    value: object
    group: str = ""      # the container it sits in, for display


class _Format:
    """Base: decode bytes, expose fields, encode back."""
    name = ""
    engine = ""
    # True when re-encoding must reproduce the original bytes exactly. Binary
    # formats must; text and container formats are re-serialised (whitespace,
    # compression) and prove themselves by decoding to the same VALUES.
    verify_exact = True

    @classmethod
    def variants(cls):
        """Other ways this same reader could read a file. Empty by default.

        For formats whose layout is chosen by an engine VERSION NUMBER. A
        point release that moves a field leaves the reader looking at the
        right file with the wrong shape in mind, and the failure is
        indistinguishable from "this is not that format" — so a game updating
        can take its saves out of reach with nothing wrong but a number, and
        nothing to do about it until somebody ships a new threshold.

        A format that can be wrong that way yields ``(label, tweak)`` pairs
        here, where *tweak* is called with a fresh reader and overrides
        whatever the version would have decided. open_save tries them only
        AFTER reading the file as written has failed, and accepts one only if
        it passes the byte-exact round trip AND parse_is_plausible below.
        """
        return ()

    def parse_is_plausible(self) -> bool:
        """Whether this reader genuinely parsed the file it just rebuilt.

        Rebuilding a file byte-for-byte is the standard for writing to it, but
        it is not on its own proof of UNDERSTANDING: a reader that keeps
        whatever it could not parse as an opaque tail and writes it back
        unchanged reproduces the file exactly while having read almost none of
        it. That is harmless when the reader is right about the format and
        fatal when it is guessing, so an alternative reading has to answer
        this as well. Formats that never guess return True and are unaffected.
        """
        return True

    def load(self, data: bytes) -> None:
        raise NotImplementedError

    def dump(self) -> bytes:
        raise NotImplementedError

    def fields(self) -> list:
        raise NotImplementedError

    def set_field(self, path: tuple, value) -> None:
        raise NotImplementedError

    # ── new entries ──────────────────────────────────────────────────────────
    #
    # Only where a save keeps a plain table of id -> number (an RPG Maker party's bag: how many of item 12 it
    # holds) is an entry ADDED rather than changed: the game reads the table as it finds it, so a new id is a new
    # thing carried. Formats that cannot say so answer None / refuse.

    def find_container(self, tail: tuple):
        """The path of the first table whose labels end with *tail* (``("party", "_items")``), or None."""
        return None

    def table_at(self, path: tuple):
        """The table the value at *path* sits in, when it can take a new entry, or None.

        A table here is a container holding nothing but plain values of ONE kind - names to counts, ids to
        counts, a list of names - so a new entry is one more of the same and the game reads it as it reads the
        others. ``{"box": where the table is (for add_entry), "key": "str" | "int" | "index" (a list: added at
        the end), "kind": the values' kind, "taken": the keys it already has, as text}``.

        Only the shapes a collection takes (TABLE_KINDS): names or ids to numbers or flags (an inventory's counts,
        stats, unlocked scenes), and lists of names. A dict of words (a character's display settings) or a list of
        numbers (a colour, a position: fixed in length) is the game's own machinery, not something to add to."""
        return None

    def add_entry(self, container: tuple, key, value) -> None:
        raise SaveEditorError("this save cannot take new entries")

    def remove_entry(self, container: tuple, key) -> None:
        """Undo add_entry (a check after it failed)."""
        raise SaveEditorError("this save cannot take new entries")

    def find_list(self, tail: tuple):
        """The path of the first list whose labels end with *tail* (RPG Maker's switches and variables), or None."""
        return None

    def fill_slot(self, container: tuple, index, value) -> None:
        """Put *value* at *index* of the list at *container*, where it has nothing yet (null, or not that long):
        a switch or variable the game never set. Formats that cannot say so refuse."""
        raise SaveEditorError("this save cannot take new entries")

    def clear_slot(self, container: tuple, index) -> None:
        """Undo fill_slot."""
        raise SaveEditorError("this save cannot take new entries")

    def item_lists(self) -> list:
        """Lists of [object, count] rows that can take one more - an inventory keeping the game's own object per
        item (Ren'Py: core.engines.renpy.RenpySave.item_lists). ``[{"box", "label", "held": ids in it, "choices":
        [{"ref", "id", "name", "cls"}]}]``; [] for a format that keeps none."""
        return []

    def add_row(self, container, ref, count: int) -> None:
        raise SaveEditorError("this save cannot take new rows")

    def remove_row(self, container) -> None:
        """Undo add_row."""
        raise SaveEditorError("this save cannot take new rows")


# What a table's values may be (_Format.table_at), by its kind of key.
TABLE_KINDS = {"str": ("int", "float", "bool"), "int": ("int", "float", "bool"), "index": ("str",)}


def _leading_group(label: str) -> str:
    """The container a value sits in, when its own name says so.

    Some formats keep their values flat and have nothing to group by. Naming
    the group after the engine, as this used to, produced one category holding
    every value — which is not a category, just a second word for "all".
    Saying there is no grouping is the truthful answer, and the selector then
    keeps out of the way.
    """
    head, sep, _rest = label.partition(".")
    return head if sep else ""


def _unique(names: list) -> list:
    """The same names, with the repeats numbered so each one is its own.

    A held value is found again by its label, and one that turns up twice is
    skipped rather than guessed at — so a format that repeats a name would
    quietly refuse to hold any of them. Only the repeats are numbered; names
    that were already unique are left as they are.
    """
    seen = {}
    for name in names:
        seen[name] = seen.get(name, 0) + 1
    out, count = [], {}
    for name in names:
        if seen[name] == 1:
            out.append(name)
            continue
        count[name] = count.get(name, 0) + 1
        out.append(f"{name} #{count[name]}")
    return out


def _paired_dict(node) -> list:
    """A dictionary written as two parallel lists, or [].

    Unity's own JSON writer cannot express a dictionary, so everything that
    uses one — and Naninovel's variables are the case in point — comes out
    as ``{"keys": [...], "values": [...]}``. Read literally that gives rows
    called "values.0" and "values.1"; read as the pairing it is, it gives
    rows called by the names the game uses.
    """
    if not isinstance(node, dict) or set(node) != {"keys", "values"}:
        return []
    keys, values = node["keys"], node["values"]
    if not isinstance(keys, list) or not isinstance(values, list):
        return []
    if len(keys) != len(values) or not all(isinstance(k, str) for k in keys):
        return []
    return list(zip(keys, values))


def _walk(node, prefix=(), group="") -> list:
    """Every scalar leaf of a JSON-shaped structure, with its path."""
    out = []
    pairs = _paired_dict(node)
    if pairs:
        depth = len(prefix) + 2          # the path of the value itself
        for i, (name, val) in enumerate(pairs):
            found = _walk(val, prefix + ("values", i), group)
            for f in found:
                # The value itself takes the name it is filed under. Anything
                # nested INSIDE it keeps its own trail after that name, so a
                # structure under one key stays distinguishable.
                tail = [str(p) for p in f.path[depth:]]
                f.label = ".".join([name] + tail)
            out.extend(found)
        return out
    if isinstance(node, dict):
        for key, val in node.items():
            out.extend(_walk(val, prefix + (key,), group or str(key)))
    elif isinstance(node, list):
        for i, val in enumerate(node):
            out.extend(_walk(val, prefix + (i,), group))
    else:
        if isinstance(node, bool):
            kind = "bool"
        elif isinstance(node, int):
            kind = "int"
        elif isinstance(node, float):
            kind = "float"
        elif isinstance(node, str):
            kind = "str"
        else:
            return out          # null and anything exotic: shown by nobody
        label = ".".join(str(p) for p in prefix)
        out.append(SaveField(prefix, label, kind, node, group))
    return out
