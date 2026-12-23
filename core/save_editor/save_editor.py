"""SaveSync — save-file editor.

Opens a save file, exposes the values inside it as an editable list, and
writes it back — with the original kept aside first, so any edit can be
undone.

This deliberately does NOT touch running processes: nothing is injected into
game memory, nothing is attached to, nothing is patched at runtime. It reads
and writes files at rest, the same thing a text editor does, which is both
the honest way to do it and the reason SaveSync cannot be mistaken for
something that tampers with programs.

Two rules the whole module is built around:

- **Never guess.** A format is either understood well enough to rebuild it
  byte-for-byte, or it is named and left alone (read-only). A half-understood
  binary format that is written back anyway produces a save the game refuses
  to load — and the player finds out hours later.
- **Prove the round trip.** Before any file is offered for editing, it is
  decoded and re-encoded, and the result must match the original exactly.
  If it does not, the file is still opened read-only when the format was
  recognised: values can be inspected, writing is refused. This catches
  every parsing gap without having to enumerate them.
"""
import logging
import os
import shutil
import time
from dataclasses import dataclass, field as _field
from datetime import datetime, timedelta
from pathlib import Path

from core.constants import USER_DATA_DIR, RESTORE_QUIET_SECONDS

from .base import SaveEditorError, Phrase, explain  # noqa: F401 — public via this module
from . import registry as registry_module
# Only the three this module names directly. Every other reader reaches it
# through the registry, which is the point of having one: adding a format
# does not add a line here.
from .alicesoft_format import AliceSoftFormat
from .json_format import JsonFormat
from .playerprefs_format import PlayerPrefsFormat

logger = logging.getLogger(__name__)

# Engines we can read AND rebuild exactly.
# Anything else is named for the player rather than silently mangled.
# Named for the player, and with what is actually missing for each — saying
# which is the difference between a limitation and a shrug.
#
# The engine is a name; the reason is a Phrase (a locale key under cheats.reason_*):
# English in the log, the player's language in the window.
_RECOGNISED_ONLY = {
    ".es3": ("Unity (Easy Save 3)", Phrase("cheats.reason_es3_key")),
    # AliceSoft .asd carries several things in the same container, and all
    # the ones with values in them open (see AliceSoftFormat). What reaches
    # here is one that has none to offer, or one that is encrypted.
    ".asd": ("AliceSoft System 4", Phrase("cheats.reason_alicesoft_asd")),  # i18n-ignore (engine name)
    ".vsf": ("AliceSoft System 4", Phrase("cheats.reason_alicesoft_vsf")),  # i18n-ignore (engine name)
    # RPG Developer Bakin — save slots open (BakinFormat); what reaches here
    # is the engine's two-chunk settings file, or a slot that did not read.
    ".sgs": ("RPG Developer Bakin", Phrase("cheats.reason_bakin_sgs")),
    # Classic MJR TADS 3 machine state — binary VM snapshot, not a value list.
    ".t3v": ("TADS", Phrase("cheats.reason_tads_t3v")),
}


def _is_alicesoft(data: bytes) -> bool:
    """An AliceSoft container this reader could not open.

    Reached only once AliceSoftFormat has already declined the file, so what
    is left is a numbered save slot, an encrypted one, or the smaller "CSD"
    container the engine keeps its common settings in. All of them are worth
    naming rather than calling a mystery. The CSD check carries the deflate
    marker that has to follow it, because three bytes alone would claim files
    that are nothing of the sort.
    """
    if data[:4] == b"GD\x01\x01":
        return True
    return data[:4] == b"CSD\x00" and data[16:17] == b"\x78"

_BACKUP_DIR = USER_DATA_DIR / "save_edits"
# How many copies of one save to keep before the oldest is dropped, and how
# long to keep them at all. Both are in Settings; these are what they start
# at, and what is used when there is no configuration to ask (the editor runs
# headless in tests, where reading the config would need a running app).
_DEFAULT_COPIES = 3
_DEFAULT_COPY_DAYS = 7


# ── Detection ────────────────────────────────────────────────────────────────
#
# What each format is, which extensions point at it, how it recognises itself
# from its own bytes and which engines prefer it all live in ONE description
# per format — see core.save_editor.registry. This module consumes that; it
# no longer carries a table of its own for any of it.

_BY_EXTENSION = registry_module.by_extension()


# Both live in the registry now — the content tests there need them, and
# importing them from where they are described keeps one definition. Re-bound
# here because open_save's error paths below still ask these questions.
_in_unreal_save_folder = registry_module.in_unreal_save_folder
_looks_encrypted_unreal = registry_module.looks_encrypted_unreal


def _candidates(path: Path, data: bytes, game_dir=None, engine: str = "") -> list:
    """Formats worth trying for this file, best guess first.

    Four passes, narrowest evidence first, and the order between them is the
    whole point:

    1. the ENGINE the library detected for the game, when it knows one — a
       Ren'Py install must not spend the open path on Easy Save / JSON probes;
    2. the file's EXTENSION;
    3. what the BYTES say, in registry order (most particular test first), so
       a file whose extension lies about it is still recognised;
    4. the generic shapes, which would otherwise claim files that belong to
       something more specific.

    Every one of those comes from core.save_editor.registry. Adding a format
    means describing it there — nothing in this function needs to know it
    exists.
    """
    out = []
    ext = path.suffix.lower()

    eng = (engine or "").strip()
    # The library's OWN answer wins over guessing again from the install
    # folder: it may have been detected off files that no longer sit beside
    # this exe (or the on-disk heuristic simply misses this game's layout),
    # and re-deriving it here regardless used to mean a game the library
    # already knew the engine for could still open "unsupported" — the
    # engine-preferred readers below were never even offered the file.
    if not eng and game_dir:
        try:
            from core.engines.game_engine import detect_engine
            # thorough=True: this runs once, for one folder, only when a
            # save is actually being opened — not the routine per-card
            # lookup the entry cap exists to protect, so there is nothing to
            # lose by scanning properly here.
            eng = detect_engine(game_dir=str(game_dir), thorough=True) or ""
        except Exception:
            eng = ""
    # A tuple, not a set: ENGINE_PREFERENCES' order (MZ before MV before
    # Marshal, for "rpgmaker" — the most-specific-first funnel this whole
    # function's docstring promises) is the entire reason this pass exists
    # separately from the sniffed-bytes pass below. A set here would still
    # dedup correctly but iterates in whatever order the classes happen to
    # hash into on THIS run — silently different across an unrelated code
    # change elsewhere in the process, which previously cost the file that
    # is not the first-tried reader's own two harmless-looking "could not
    # read it" warnings before the actually-correct reader was ever reached.
    engine_readers = tuple(registry_module.engine_preferences(eng)) if eng else ()
    # When the extension already names WHICH of this engine's several
    # readers applies (RPG Maker MV .rpgsave vs MZ .rmmzsave, sharing one
    # engine key but never one file), trying the others first is not "most
    # specific first" — it is a guaranteed-fail attempt on every single
    # open of that extension, logged every time as a routine-looking but
    # avoidable rejection. Move the extension-matched reader to the front;
    # the rest of the engine's preference order still follows unchanged.
    if ext in _BY_EXTENSION and _BY_EXTENSION[ext] in engine_readers:
        _preferred = _BY_EXTENSION[ext]
        engine_readers = (_preferred,) + tuple(
            c for c in engine_readers if c is not _preferred)
    out.extend(engine_readers)

    if ext in _BY_EXTENSION:
        out.append(_BY_EXTENSION[ext])

    # A reader that SEARCHES for a key or a seed (FormatSpec.expensive) must
    # never be reached on a cheap magic/tag-byte match alone — confirmed
    # directly: an unrelated AliceSoft save whose byte 8 happened to equal
    # Wolf LZ4's tag value launched a real, unbounded 2^32 seed search on a
    # file with nothing to do with Wolf RPG Editor, through this exact path.
    # It is still tried here when the ENGINE itself already confirms it
    # belongs (already in engine_readers above) — this only removes the
    # blind, no-confirmation route, matching how Pass 1/Pass 2 below and
    # recipe_format._candidate_readers already treat every expensive reader.
    expensive = registry_module.expensive_readers()
    engine_reader_set = set(engine_readers)
    for cls in registry_module.sniffed(path, data, ext):
        if cls in expensive and cls not in engine_reader_set:
            continue
        out.append(cls)

    out.extend(registry_module.lzstring_readers(data))
    out.extend(registry_module.fallback_readers())

    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


@dataclass
class SaveDocument:
    """A save file opened for viewing — and editing when the round trip holds.

    ``read_only`` is True when the format was recognised and values could be
    listed, but re-encoding does not rebuild the original bytes (or the
    equivalent value check for formats that never claim byte identity). The
    file is named and shown; writing is refused. That is the principle in
    the module docstring: reconstruct byte-for-byte, or name it and leave
    it alone — never a silent mangled write.
    """
    path: Path
    format_name: str
    engine: str
    fields: list = _field(default_factory=list)
    read_only: bool = False
    _fmt: object = None
    _original: bytes = b""
    # Set when the save is a registry key rather than a file — see open_save.
    _registry: str = ""
    # The values as they stand in the file, for the formats whose bytes
    # cannot be compared — see dirty_against_disk.
    _baseline: tuple = ()
    # What a registry key exports as right after this document wrote it, for
    # changed_on_disk. Empty everywhere else: for a file, _original already is
    # exactly what sits on disk.
    _disk: bytes = b""
    # The file's values for the rows show_more is not listing now, for when they are listed again.
    _unlisted: dict = _field(default_factory=dict)

    def set_value(self, path: tuple, value) -> None:
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        self._fmt.set_field(path, value)
        for f in self.fields:
            if f.path == path:
                f.value = value

    def find_container(self, tail: tuple):
        """See _Format.find_container: where a table of id -> number sits, None when there is none."""
        try:
            return self._fmt.find_container(tuple(tail))
        except Exception:
            return None

    def table_at(self, path: tuple):
        """See _Format.table_at: the table the value at *path* sits in, when it can take a new entry, or None."""
        if self.read_only:
            return None
        try:
            return self._fmt.table_at(tuple(path))
        except Exception:
            return None

    def add_entry(self, container: tuple, key, value) -> None:
        """A new ``key: value`` in the table at *container* (_Format.add_entry); the fields are read again.

        Proved before it is kept, since a new entry is the one edit that changes the save's SHAPE: every value
        there before must still be there, unchanged; exactly one value must be new - this one, under this key -;
        and the bytes the save would now be written as must read back to exactly those values. Anything else
        takes the entry back out and raises: nothing reaches the file."""
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        self._proved_add(lambda: self._fmt.add_entry(container, key, value),
                         lambda: self._fmt.remove_entry(container, key), key, value)

    def find_list(self, tail: tuple):
        """See _Format.find_list: where a list (RPG Maker's switches, its variables) sits, None when there is none."""
        try:
            return self._fmt.find_list(tuple(tail))
        except Exception:
            return None

    def fill_slot(self, container: tuple, index: int, value) -> None:
        """*value* where the list at *container* has nothing at *index* (_Format.fill_slot): a switch or variable
        the game never set. Proved as add_entry is - exactly one new value, this one, at this place."""
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        self._proved_add(lambda: self._fmt.fill_slot(container, int(index), value),
                         lambda: self._fmt.clear_slot(container, int(index)), int(index), value)

    def clear_slot(self, container: tuple, index: int) -> None:
        """Take back a fill_slot."""
        self._fmt.clear_slot(container, int(index))
        self.fields = self._fmt.fields()

    def item_lists(self) -> list:
        """See _Format.item_lists: [] for a save that cannot be rewritten, or that keeps no such list."""
        if self.read_only:
            return []
        try:
            return self._fmt.item_lists() or []
        except Exception:
            return []

    def add_row(self, container, ref, count: int) -> None:
        """One more [object, count] row in the list *container* (item_lists' "box"): proved as add_entry is -
        exactly one new value, the count, and every other value as it was."""
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        self._proved_add(lambda: self._fmt.add_row(container, ref, int(count)),
                         lambda: self._fmt.remove_row(container), None, int(count))

    def row_counts(self, container) -> dict:
        """{item key: label of its count} for the list *container* (item_lists' "box"); {} when unknown."""
        fn = getattr(self._fmt, "row_counts", None)
        try:
            return fn(container) if fn else {}
        except Exception:
            return {}

    def remove_row(self, container) -> None:
        """Take back an add_row."""
        self._fmt.remove_row(container)
        self.fields = self._fmt.fields()

    def _proved_add(self, do, undo, key, value) -> None:
        from collections import Counter
        before = [(f.label, f.kind, f.value) for f in self._fmt.fields()]
        try:
            do()
        except Exception as e:
            raise SaveEditorError(f"the new entry was refused: {e}", "cheats.err_add_refused") from e
        try:
            after = [(f.label, f.kind, f.value) for f in self._fmt.fields()]
            new = Counter(after) - Counter(before)
            if (Counter(before) - Counter(after)
                    or len(after) != len(before) + 1
                    or len(new) != 1):
                raise SaveEditorError("adding it would change other values of the save")
            (label, _kind, got), = new
            # (a list's new item goes at its end: no key to look for in its name)
            named = key is None or label.endswith(f".{key}") or label.endswith(f"[{key}]")
            if not named or got != value:
                raise SaveEditorError("the new entry did not come out as asked")
            self._check_rebuild(after)
        except Exception as e:
            undo()
            # (in the person's language for the window; the English reason stays in the log)
            raise SaveEditorError(f"the new entry was refused: {e}", "cheats.err_add_refused") from e
        self.fields = self._fmt.fields()

    def bag_room(self) -> dict:
        """{table: {number: name}} of the things a Wolf RPG game lists past the end of this save's bag tables
        (the game adds a thing's row the first time it hands it out); {} for any other save."""
        room = getattr(self._fmt, "bag_room", None)
        if room is None or self.read_only:
            return {}
        try:
            return room() or {}
        except Exception:
            return {}

    def grow_rows(self, table: str, number: int, value: int) -> None:
        """Give this save's bag *table* the rows it lacks up to the thing *number*, and that thing the count
        *value* (bag_room). Proved before it is kept: every value the save had is still there unchanged, the
        new ones are all zero but the one asked for, and the bytes it would write read back to exactly that."""
        if self.read_only:
            raise SaveEditorError("this save can be read but not rewritten safely", "cheats.err_read_only")
        # (by where each value is, not by its name: a value that was alone under its name gets its
        # coordinates added when a new row is called the same - what a fresh reading of the save calls it)
        before = {f.path: (f.kind, f.value) for f in self._fmt.fields()}
        try:
            self._fmt.grow_rows(table, int(number), int(value))
        except Exception as e:
            raise SaveEditorError(f"the new entry was refused: {e}", "cheats.err_add_refused") from e
        try:
            listed = self._fmt.fields()
            after = {f.path: (f.kind, f.value) for f in listed}
            new = [value_ for path, (_kind, value_) in after.items() if path not in before]
            if any(after.get(path) != was for path, was in before.items()) \
                    or len(after) != len(before) + len(new) or len(after) != len(listed) or not new:
                raise SaveEditorError("adding it would change other values of the save")
            if sorted(new) != sorted([0] * (len(new) - 1) + [int(value)]):
                raise SaveEditorError("the new rows did not come out as asked")
            self._check_rebuild([(f.label, f.kind, f.value) for f in listed])
        except Exception as e:
            self._fmt.shrink_rows()
            raise SaveEditorError(f"the new entry was refused: {e}", "cheats.err_add_refused") from e
        self.fields = self._fmt.fields()

    def shrink_rows(self) -> None:
        """Take back the last grow_rows."""
        self._fmt.shrink_rows()
        self.fields = self._fmt.fields()

    def more_values(self):
        """What this save can also list when asked - for a Wolf RPG save {"events": the common events that keep
        something in their own variables} -, None for a save with nothing of the kind."""
        fn = getattr(self._fmt, "more_values", None)
        if fn is None:
            return None
        try:
            return fn()
        except Exception:
            return None

    def prepare_more(self) -> None:
        """Read from the game's files what show_more will want, and touch nothing of this document: the slow
        part of the first listing, which can so be waited for away from the thread that paints."""
        fn = getattr(self._fmt, "prepare_more", None)
        if fn is None:
            return
        try:
            fn()
        except Exception as e:
            logger.debug(f"Save editor: could not read ahead for the extra values: {type(e).__name__}: {e}")

    def show_more(self, on: bool, keep=(), labels=()) -> None:
        """List what more_values counts, or stop listing it; the fields are read again. *keep* are the paths
        to go on listing either way (an edit waiting on them); *labels* rows to list whatever they hold.
        Nothing in the file changes: the same values are there, shown or not."""
        fn = getattr(self._fmt, "show_more", None)
        if fn is None:
            return
        fn(bool(on), keep=tuple(keep), labels=tuple(labels))
        self.fields = self._fmt.fields()
        if not self._baseline:
            return
        # What "unchanged" is compared with follows the list: a row that comes into it brings the value the
        # file has for it, one that leaves it takes its own away - and gives it back if it is listed again.
        known = dict(self._baseline)
        listed = {f.path for f in self.fields}
        base = []
        for f in self.fields:
            if f.path in known:
                base.append((f.path, known[f.path]))
            else:
                base.append((f.path, self._unlisted.pop(f.path, f.value)))
        for path, value in known.items():
            if path not in listed:
                self._unlisted[path] = value
        self._baseline = tuple(base)

    def remove_entry(self, container: tuple, key) -> None:
        """Take back an add_entry (an Apply that failed after it): the document is as it was before."""
        self._fmt.remove_entry(container, key)
        self.fields = self._fmt.fields()

    def _check_rebuild(self, expected: list) -> None:
        """The bytes this document would write, read again by a fresh reader of its format: they must give back
        exactly *expected* - ``(label, kind, value)`` of every value, in order."""
        data = self._fmt.dump()
        probe = type(self._fmt)()
        for attr in ("source_path", "game_dir", "_password", "_iv", "more_shown"):
            if hasattr(self._fmt, attr):
                setattr(probe, attr, getattr(self._fmt, attr))
        try:
            probe.load(data)
            again = [(f.label, f.kind, f.value) for f in probe.fields()]
        except Exception as e:
            raise SaveEditorError(f"the save would no longer read back ({e})") from e
        # (as a whole, not in order: Ren'Py lists the new value where the stream puts it, this document at the end)
        from collections import Counter
        if len(again) != len(expected) or Counter(again) != Counter(expected):
            raise SaveEditorError("the save would not read back as it was edited")

    def dirty_against_disk(self) -> bool:
        """Whether anything here differs from what is in the file.

        Comparing the bytes is right only for a format that rebuilds them
        exactly. The others re-encode — LZString picks a different packing,
        a zip is written afresh, JSON is spelled without its spacing — so an
        untouched save comes out as different bytes carrying identical
        values, and comparing bytes would call it modified when nobody
        modified it. For those the values are what is compared, which is
        what the question is actually asking.
        """
        if self.read_only:
            return False
        if getattr(self._fmt, "verify_exact", True):
            return self._fmt.dump() != self._original
        return self._value_snapshot() != self._baseline

    def _value_snapshot(self) -> tuple:
        return tuple((f.path, f.value) for f in self._fmt.fields())

    def changed_on_disk(self) -> bool:
        """Whether something else has rewritten the save since this document
        read it, or last wrote it.

        The document is a picture of the file taken at open, and save() writes
        that picture back with the edits on top. If the game wrote the file in
        between, an autosave is enough, everything it wrote is gone from the
        picture and would be overwritten. Ren'Py makes it worse: it renames
        ``auto-1`` to ``auto-2`` on every autosave, so the same path can now
        hold a different save altogether.

        Compared by bytes, not by timestamp: _original is exactly what was
        parsed, so a write landing between reading the file and noting its
        mtime cannot slip through. A save that exists but cannot be read right
        now (locked, no permission) counts as changed, since writing over what
        cannot be seen is the thing to avoid. A file that is simply GONE does
        not: nothing is there to overwrite, and save() writes it regardless
        (see backup_original) because the edit is fully known in memory.
        """
        try:
            if self._registry:
                from core.registry_saves import export_registry_key
                now = export_registry_key(self._registry)
            else:
                now = self.path.read_bytes()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if not now:
            return True
        return now != (self._disk or self._original)

    def save(self) -> Path:
        """Write the edits back, keeping the original first.

        Returns the path of the copy that was set aside — the thing "undo"
        needs — or None when there was nothing left to copy (see
        backup_original: the file this editor loaded from is gone from
        under it — renamed, moved, deleted by something else since load).
        The write itself still happens either way: the edit is fully known
        already, in memory, and a missing "before" copy is not a reason to
        refuse it.
        """
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        # Validate before spending a backup-rotation slot: dump() is a pure,
        # cheap splice (no I/O), and it's exactly where checks like TADS's
        # padding-overflow raise TadsError. Without this, a failing write
        # still ran backup_original first — copying the original aside and
        # pruning old backups past the cap — for a write that then never
        # happened, silently evicting a real backup on every failed retry.
        self._fmt.dump()
        if self._registry:
            # Nothing to copy aside on disk, so the copy IS the export: the
            # key exactly as it stands, written where a file's backup would
            # go. Restoring it is the same import that writing uses.
            backup = backup_original(self.path, self._original)
            self.write_without_backup()
            return backup
        backup = backup_original(self.path)
        self.write_without_backup()
        return backup

    def write_without_backup(self) -> None:
        """Write the edits with no copy taken.

        For the value-hold loop, which takes ONE copy when it starts and then
        rewrites the same file repeatedly — a copy per cycle would bury the
        original under near-identical files. Everything else must go through
        save(), which keeps the original first.

        Written to a temporary file and moved into place, so a game reading
        the save mid-write sees either the old file or the new one, never
        half of each.
        """
        if self.read_only:
            raise SaveEditorError(
                "this save can be read but not rewritten safely",
                "cheats.err_read_only")
        data = self._fmt.dump()
        if self._registry:
            from core.registry_saves import export_registry_key, import_registry_tree
            if not import_registry_tree(self._registry, data):
                raise SaveEditorError(
                    "the changes could not be written back to the registry")
            self._original = data
            self._baseline = self._value_snapshot()
            self._disk = export_registry_key(self._registry) or b""
            return
        tmp = self.path.with_suffix(self.path.suffix + ".savesync-tmp")
        tmp.write_bytes(data)
        tmp.replace(self.path)
        self._original = data
        self._baseline = self._value_snapshot()


def describe(path) -> str:
    """The engine this file looks like, for a file we cannot edit."""
    known = _RECOGNISED_ONLY.get(Path(path).suffix.lower())
    return known[0] if known else ""


def why_not(path):
    """Why that file cannot be opened, in a few words: a Phrase, or "" for a file
    nothing is known about."""
    known = _RECOGNISED_ONLY.get(Path(path).suffix.lower())
    return known[1] if known else ""


def read_source(path) -> tuple:
    """The raw bytes behind *path*, whether it is a real file or one of the
    "registry:HKCU\\..." virtual paths Unity's PlayerPrefs use — plus the
    display Path and the registry string (empty for a real file). Returns
    ``(data, p, registry)``.

    Split out of open_save so a caller that wants to snapshot the untouched
    save BEFORE detection/decompression even attempts to look at it (see
    ui.pages.cheats_page._SaveLoadWorker) can get exactly the bytes about to
    be handed to a reader, without duplicating the registry-vs-file branch
    or repeating open_save's own empty/unreadable checks.
    """
    # Unity's PlayerPrefs are a save that is not a file: SaveSync proposes
    # them as "registry:HKCU\..." and backs them up already, so the same
    # export is what gets edited here. Everything downstream then works on
    # bytes exactly as it does for a file.
    from core.registry_saves import (export_registry_key, is_registry_path,
                                     registry_display)
    registry = str(path) if is_registry_path(str(path)) else ""
    if registry:
        p = Path(registry_display(registry).replace("\\", "/"))
        data = export_registry_key(registry)
        if not data:
            raise SaveEditorError(
                "that registry key could not be read, or holds nothing")
        return data, p, registry
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as e:
        raise SaveEditorError(f"cannot read {p.name}: {e}",
                              "cheats.err_cannot_read", name=p.name,
                              reason=str(e)) from e
    if not data:
        raise SaveEditorError("the file is empty", "cheats.err_empty")
    return data, p, registry


def open_save(path, game_dir=None, progress=None, engine: str = "",
             full_sweep: bool = False, try_recipes: bool = False,
             cancel_token=None) -> SaveDocument:
    """Open *path* for editing, or explain why it cannot be.

    *game_dir* is where the game itself is installed, when that is known. A
    save does not always sit with its game — Unity puts them under the user's
    profile — and one format needs to look in the game's own files.

    *engine* is what the LIBRARY already knows this game is built with, when
    it knows one — trusted over re-detecting it from *game_dir* (see
    _candidates), since a caller with a library entry already has the more
    reliable answer.

    *full_sweep* puts the SEARCHING readers (Wolf RPG, Easy Save 3, encrypted
    Unreal — see registry.expensive_readers) into the last-resort blind pass
    too. They are left out of it by default, at real cost in minutes on a
    file that is not theirs, so this is for the one moment that cost is worth
    paying: offered to the user only after "unsupported" — see
    ui/pages/cheats_page.py — as the automatic alternative to picking the
    engine by hand.

    *try_recipes* asks a small, bounded battery of generic unwrap recipes to
    look at the file too (see recipe_format.RecipeFormat) — implies
    *full_sweep* regardless of which one the caller actually set. Tried at
    two points, both after detection proper has already run to completion
    and found nothing better: a file some reader understood but could not
    prove safe to write back (still returned as read-only if no recipe
    improves on it), and a file nothing recognised at all. Detection itself
    (_detect, below) knows nothing of this flag or of recipes — see
    try_recipe_battery, the only thing that does.

    *progress* is for the one format whose search can run long: it is called
    with the seconds elapsed and stops the search by returning False. Every
    other format ignores it.

    *cancel_token*, when given a ``core.engines.wolf_lz4.CancelToken``, lets
    the caller stop that same search immediately from another thread —
    *progress* returning False is only ever noticed between rounds, which
    can itself be a long wait; terminating the search's own worker pool
    directly is what actually cuts that short. Only Wolf LZ4 uses this
    today; every other format ignores it, same as progress.
    """
    data, p, registry = read_source(path)

    try:
        doc = _detect(p, data, registry, game_dir, progress, engine,
                       full_sweep or try_recipes, cancel_token)
    except SaveEditorError as exc:
        # Only the truly generic "nothing recognised this at all" raise
        # escalates — every other named raise below (a known format that is
        # understood but deliberately not editable) is not a mystery a
        # recipe could resolve, so it is left to propagate as it always did.
        if try_recipes and exc.key == "cheats.err_unreadable":
            recovered = try_recipe_battery(data, p, game_dir, registry)
            if recovered is not None:
                return recovered
        raise
    if try_recipes and doc.read_only:
        recovered = try_recipe_battery(data, p, game_dir, registry)
        if recovered is not None:
            return recovered
    return doc


def try_recipe_battery(data: bytes, p: Path, game_dir, registry: str):
    """Try the generic unwrap recipe battery and return a fully writable
    SaveDocument built from whatever it finds, or None when nothing a
    registered reader could confirm turned up.

    Called only from open_save, above — never from _detect, and never
    automatically: both call sites are gated on try_recipes having been
    explicitly asked for (see ui/pages/cheats_page.py for where that
    actually comes from). A hit still has to pass the same lock-direction
    proof (verify_value_round_trip) every other writable save does; a miss
    changes nothing about whatever open_save was about to do anyway (return
    a read-only doc, or raise).
    """
    from .recipe_format import RecipeFormat
    fmt = RecipeFormat()
    fmt.source_path = p
    try:
        fmt.load(data)
    except Exception:
        return None
    try:
        if not fmt.verify_value_round_trip():
            return None
    except Exception:
        return None
    fields = fmt.fields()
    if not fields:
        return None
    doc = SaveDocument(
        path=p, format_name=fmt.name, engine=(fmt.engine or ""),
        fields=fields, read_only=False, _fmt=fmt, _original=data,
        _registry=registry)
    doc._baseline = doc._value_snapshot()
    return doc


def _detect(p: Path, data: bytes, registry: str, game_dir, progress,
            engine: str, full_sweep: bool, cancel_token=None) -> SaveDocument:
    """Everything open_save used to do directly, moved here unchanged in
    substance so that generic-unwrap escalation is reached only by
    open_save wrapping this function's result or exception — never from
    inside it. Raises SaveEditorError, same keys and messages as always."""
    def prepare(cls):
        """A reader, told where the file came from.

        A couple of formats need that: Wolf looks beside the save for the
        game's database, Easy Save 3 looks inside the game for its password.
        The verification below builds a SECOND reader, and it has to be given
        the same context — without it that reader cannot open what the first
        one just wrote, and a perfectly good save is rejected.
        """
        fmt = cls()
        if hasattr(fmt, "source_path"):
            fmt.source_path = p
        if game_dir and hasattr(fmt, "game_dir"):
            fmt.game_dir = game_dir
        if progress is not None and hasattr(fmt, "progress"):
            fmt.progress = progress
        if cancel_token is not None and hasattr(fmt, "cancel_token"):
            fmt.cancel_token = cancel_token
        return fmt

    def engine_label_for(cls, fmt):
        # fmt.engine, not cls.engine: a format whose class default is only
        # a shape ("Known save header") can say more once it has actually
        # seen the file — see StructHeaderFormat, which sets self.engine
        # from whichever known layout matched. Every other format's fmt.engine
        # already resolves to its own cls.engine when it never overrides it,
        # so this changes nothing for them.
        label = fmt.engine
        # When the library knows the game's engine, prefer that label for
        # formats that are shared across engines (plain JSON, key/value text)
        # so a WebGL or Java title is not shown as a generic "JSON" save.
        if registry_module.shared_across_engines(cls):
            try:
                from core.engines.game_engine import label as eng_label
                detected = (engine or "").strip()
                if not detected and game_dir:
                    from core.engines.game_engine import detect_engine
                    detected = detect_engine(game_dir=str(game_dir))
                if detected in ("webgl", "tads", "java"):
                    label = eng_label(detected) or label
            except Exception:
                pass
        return label

    def make_doc(cls, fmt, *, read_only=False):
        fields = fmt.fields()
        # Plain JSON (and WebGL shells that write it) can be a valid save with
        # no leaf values yet — e.g. {"saves": []}. Rejecting that made empty
        # but real save files look "unreadable".
        if not fields and cls is not JsonFormat and not issubclass(cls, JsonFormat):
            return None
        doc = SaveDocument(
            path=p, format_name=fmt.name, engine=engine_label_for(cls, fmt),
            fields=fields, read_only=read_only, _fmt=fmt, _original=data,
            _registry=registry)
        doc._baseline = doc._value_snapshot()
        return doc

    # A candidate that loaded but failed the round trip is kept aside while
    # later readers are still tried — a writable match must win. Only if
    # nothing writes safely do we return the named read-only document, so
    # the file is not demoted to "unrecognised" after we already understood it.
    readonly_doc = None

    def remember_readonly(cls, fmt, why: str):
        nonlocal readonly_doc
        if readonly_doc is not None:
            return
        doc = make_doc(cls, fmt, read_only=True)
        if doc is None:
            return
        logger.info(f"{p.name}: {cls.name} {why} — read-only")
        readonly_doc = doc

    tried = [PlayerPrefsFormat] if registry else _candidates(p, data, game_dir, engine)
    # Readers reached because the CALLER said this is the engine — the
    # library's own answer, or a person naming it directly via "Open as…"
    # (see ui/pages/cheats_page.py). A rejection there is not "this format
    # tried its luck and moved on" like the rest of the sweep; it is "the
    # one answer we were actually told turned out not to read", which is
    # worth seeing without turning on debug logging.
    named = set(registry_module.engine_preferences(engine)) if engine else set()

    for i, cls in enumerate(tried):
        fmt = prepare(cls)
        try:
            fmt.load(data)
        except Exception as e:
            # Every format is tried in turn, so a file that is not this one's
            # is entirely normal. Worth a line all the same: without it, a
            # mistake inside a reader is indistinguishable from a file that
            # simply was not that format.
            if cls in named:
                # Every format's load() wraps its own "this file simply is
                # not mine" case as SaveEditorError (see e.g.
                # RpgMakerMzFormat.load catching RpgMakerError) — that, and
                # ONLY that, is the routine, expected-to-happen rejection
                # an engine with more than one preferred reader in order
                # (RPG Maker's MZ/MV/Marshal trio) produces on every
                # reader except the one that actually matches. Anything
                # else escaping a reader — a TypeError, an AttributeError,
                # whatever a real bug in that reader throws — was never
                # caught and translated by the reader itself, so it is
                # NOT "try the next one and move on" material regardless
                # of how many readers are still queued: it stays a WARNING
                # every time, the same as the true last-reader-failed case
                # below, because something in that reader is actually
                # broken and downgrading it would bury that.
                more_named_left = any(c in named for c in tried[i + 1:])
                if isinstance(e, SaveEditorError) and more_named_left:
                    logger.info(
                        f"{p.name}: {cls.name} is not it — trying the next "
                        f"reader for {engine!r} ({type(e).__name__}: {e})")
                else:
                    logger.warning(
                        f"{p.name}: told this is {engine!r}, but {cls.name} "
                        f"could not read it ({type(e).__name__}: {e})")
            else:
                logger.debug(f"{p.name}: not {cls.name} ({type(e).__name__}: {e})")
            continue
        # A format that proved byte-exactness during load (json_format,
        # naninovel, tads_rec: they compared dump()==data on the file they
        # just saw) can skip a second dump. A class-level verify_exact=True
        # claim is NOT trusted on sight: the dump is proven byte-exact here
        # and now. When the claim does not hold on this file the format is
        # downgraded to the generic value round trip below instead of being
        # offered for editing unproven.
        exact = getattr(fmt, "verify_exact", False)
        if exact and "verify_exact" in fmt.__dict__:
            doc = make_doc(cls, fmt, read_only=False)
            if doc is not None:
                return doc
            continue
        if exact:
            try:
                if fmt.dump() == data:
                    doc = make_doc(cls, fmt, read_only=False)
                    if doc is not None:
                        return doc
            except Exception:
                pass
            fmt.verify_exact = False
            exact = False
        # Format-specific fast verify (e.g. Ren'Py: zip rebuild + log bytes,
        # without a second full pickle walk on tens of thousands of values).
        if hasattr(fmt, "verify_value_round_trip"):
            try:
                if not fmt.verify_value_round_trip():
                    remember_readonly(cls, fmt, "value round trip differs")  # i18n-ignore (log text)
                    continue
            except Exception:
                remember_readonly(cls, fmt, "value round trip failed")  # i18n-ignore (log text)
                continue
            doc = make_doc(cls, fmt, read_only=False)
            if doc is None:
                continue
            return doc
        # The round trip is the whole safety argument: if we cannot rebuild
        # what we just read, we do not understand the file well enough to
        # write to it, whatever the extension says.
        try:
            rebuilt = fmt.dump()
        except Exception:
            remember_readonly(cls, fmt, "dump failed after load")  # i18n-ignore (log text)
            continue
        # Asked of the reader, not of its class: a format can only know
        # which guarantee it can offer once it has seen the file. Naninovel
        # is the case — most of its saves are rebuilt byte for byte, and the
        # odd one written by a different build of the game is not.
        if not fmt.verify_exact:
            # Re-serialised formats differ in whitespace or compression, so
            # equality is checked where it means something: reading the
            # rebuilt bytes must give back the same values.
            try:
                probe = prepare(cls)
                # Reuse secrets the first reader already paid for (Easy Save
                # password hunt can unpack game archives).
                for attr in ("_password", "_iv"):
                    if hasattr(fmt, attr):
                        setattr(probe, attr, getattr(fmt, attr))
                probe.load(rebuilt)
                if ([(f.label, f.value) for f in probe.fields()]
                        != [(f.label, f.value) for f in fmt.fields()]):
                    remember_readonly(cls, fmt, "value round trip differs")  # i18n-ignore (log text)
                    continue
            except Exception:
                remember_readonly(cls, fmt, "value round trip failed")  # i18n-ignore (log text)
                continue
        elif rebuilt != data:
            remember_readonly(cls, fmt, "round trip differs")
            continue
        doc = make_doc(cls, fmt, read_only=False)
        if doc is None:
            continue
        return doc

    # ── Auto-resolution ──────────────────────────────────────────────────
    # Everything above read each format the way it is written TODAY. A format
    # whose layout is chosen by an engine version number can be wrong about a
    # build it has never seen — Unreal has moved the property tag, the GUID
    # and the version block between releases — and being wrong that way looks
    # exactly like "this file is not that format". So a game shipping a point
    # release could put its saves out of reach with nothing actually wrong,
    # and nothing to do about it until somebody wrote down a new threshold.
    #
    # The formats that can be wrong that way offer their other readings here
    # (see _Format.variants). This runs LAST, only where the answer would
    # otherwise have been read-only or unreadable, so no file that opens today
    # can be affected by it.
    #
    # Two gates, not one. The byte-exact round trip is the same standard every
    # reader in this module has to meet — but it is not by itself proof of
    # understanding, because a reader that carries what it could not parse as
    # an opaque tail rebuilds the file perfectly while having read almost none
    # of it. So a variant must ALSO say it genuinely parsed what it rebuilt.
    # A reading that passes both is as safe as one whose threshold happened to
    # be right, and is offered for editing on the same terms.
    def accepted(cls, fmt) -> bool:
        """The gate an auto-resolved reading has to pass. Two things, not one.

        The byte-exact round trip is the same standard every reader in this
        module meets — but on its own it is not proof of UNDERSTANDING: a
        reader that carries what it could not parse as an opaque tail
        reproduces the file perfectly while having read almost none of it. So
        the reader is also asked whether it genuinely parsed what it rebuilt.
        """
        try:
            if fmt.dump() != data:
                return False
            return bool(fmt.parse_is_plausible())
        except Exception:
            return False

    # Pass 1 — the formats already tried, read another way. For layouts chosen
    # by a version NUMBER: the thresholds are written from an engine's history,
    # so they are right about every build that existed when they were written
    # and can be wrong about the next one, and being wrong that way is
    # indistinguishable from "not that format".
    costly = registry_module.expensive_readers()
    for cls in tried:
        make_variants = getattr(cls, "variants", None)
        if not callable(make_variants):
            continue
        if cls in costly:
            # A reader that SEARCHES for a key pays that cost on every load,
            # and a variant list is a load per combination. UnrealEncryptedFormat
            # inherits GvasFormat's fifteen, and its own load() re-runs the
            # binary scan each time — one failed search over a game's modules
            # already runs into minutes, so the set of them would hang for the
            # best part of an hour. The layout question these variants answer
            # only arises once the bytes are readable anyway, and reaching that
            # point means the key was found.
            logger.debug(f"{p.name}: not retrying {cls.name} layouts — its "
                         f"reader searches for a key on every attempt")
            continue
        try:
            offered = list(make_variants())
        except Exception:
            continue
        for label, tweak in offered:
            fmt = prepare(cls)
            try:
                tweak(fmt)
                fmt.load(data)
            except Exception:
                continue
            if not accepted(cls, fmt):
                continue
            doc = make_doc(cls, fmt, read_only=False)
            if doc is None:
                continue
            logger.warning(
                f"{p.name}: read as {cls.name} with a layout its version did "
                f"not predict ({label}) — rebuilt byte-for-byte, so it is "
                f"offered for editing. A newer engine build is the usual cause.")
            return doc

    # Pass 2 — every OTHER reader there is, whatever pointed anywhere.
    #
    # Detection above works from what a file says about itself: its extension,
    # its magic, the engine of the game it belongs to. An engine update can
    # change any of those — a new container wrapper, a moved header field, a
    # magic that gained a byte — and then a save stops LOOKING like itself
    # while the reader that understands it is still sitting right here,
    # never offered because nothing pointed at it.
    #
    # Trying them all is only defensible because the gate does not care how a
    # reader was reached: it still has to rebuild the file byte-for-byte and
    # still has to have parsed it, and make_doc still refuses a reading with
    # no values in it. A reader reached this way is exactly as proven as one
    # reached by its own magic — which is the whole reason the round trip is
    # the standard rather than the extension.
    #
    # This is what makes version tolerance general rather than a per-format
    # favour: it applies to every reader in the registry, including ones added
    # later, with nothing to write down for each. The two that SEARCH for a key
    # are left out — worth minutes when something points at them, never on the
    # off-chance (see FormatSpec.expensive).
    already = set(tried)
    sweep_limit = registry_module.max_sweep_bytes()
    sweep = (registry_module.all_readers(include_expensive=full_sweep)
             if len(data) <= sweep_limit else ())
    if not sweep:
        logger.debug(
            f"{p.name}: {len(data) >> 20} MB is past the backup size limit "
            f"({sweep_limit >> 20} MB) — not trying every reader on it")
    for cls in sweep:
        if cls in already:
            continue
        fmt = prepare(cls)
        try:
            fmt.load(data)
        except Exception:
            continue
        if not accepted(cls, fmt):
            continue
        doc = make_doc(cls, fmt, read_only=False)
        if doc is None:
            continue
        logger.warning(
            f"{p.name}: nothing about this file pointed at {cls.name}, but "
            f"that reader rebuilt it byte-for-byte and parsed it — offering it "
            f"for editing. An engine changing its container or header is the "
            f"usual cause.")
        return doc

    if readonly_doc is not None:
        return readonly_doc

    known = describe(p)
    if known:
        reason = why_not(p)
        # The missing piece for some of these is not in the save at all — it
        # is in the GAME, and a save dropped in on its own arrives with no
        # game behind it. Then "cannot be opened" is not the whole answer:
        # adding the game is a step that gets somewhere, and leaving it out
        # hides it. Once the game IS known, the reader has already looked, so
        # the offer is dropped rather than repeated at someone who took it.
        if not game_dir:
            reason = _KEY_LIVES_IN_THE_GAME.get(p.suffix.lower(), reason)
        raise SaveEditorError(
            f"{p.name} looks like a {known} save, which SaveSync cannot edit "
            f"yet: {reason}",
            "cheats.err_known_not_editable", name=p.name, engine=known,
            reason=reason)
    # An Unreal save that GVAS could not read is worth saying so about, rather
    # than calling it unrecognised: the file IS one, and what stopped the
    # reader is something inside it rather than the format being a mystery.
    if data[:4] == b"GVAS":
        raise SaveEditorError(
            f"{p.name} is an Unreal Engine save, but SaveSync could not read "
            f"all the way through it",
            "cheats.err_unreal_new", name=p.name)
    # An encrypted Unreal save, which by then is one whose key was not found:
    # saying so is the difference between a file nobody can identify and one
    # that only needs its key.
    if _in_unreal_save_folder(p) and _looks_encrypted_unreal(data):
        from core.save_editor.crypt.unreal_crypt import KEY_FILE
        reason = Phrase("cheats.reason_unreal_key" if game_dir
                        else "cheats.reason_unreal_key_add_game", key_file=KEY_FILE)
        raise SaveEditorError(
            f"{p.name} is an Unreal Engine save, which SaveSync cannot edit "
            f"yet: {reason}",
            "cheats.err_known_not_editable", name=p.name,
            engine="Unreal Engine", reason=reason)
    # Artemis puts its settings, its across-playthroughs data and its slots
    # all into a .dat. Only the first opens; the other two are worth naming.
    if data[:3] == b"BOW":
        reason = Phrase("cheats.reason_artemis")
        raise SaveEditorError(
            f"{p.name} looks like an Artemis save, which SaveSync cannot edit "
            f"yet: {reason}",
            "cheats.err_known_not_editable", name=p.name, engine="Artemis",
            reason=reason)
    # AliceSoft puts the same container behind a .sav as often as behind a
    # .asd, and the extension map cannot see that. Its own header can.
    if _is_alicesoft(data):
        engine, reason = _RECOGNISED_ONLY[".asd"]
        raise SaveEditorError(
            f"{p.name} looks like a {engine} save, which SaveSync cannot edit "
            f"yet: {reason}",
            "cheats.err_known_not_editable", name=p.name, engine=engine,
            reason=reason)
    # Some engines encrypt their saves outright, and an encrypted file has
    # nothing in it to recognise — every byte is as likely as every other. The
    # only thing that can name one is the game it belongs to, which is what
    # the engine detector is for. Asked last, and only about a file nothing
    # else claimed, so it cannot take a save away from a reader that works.
    engine_said, have_game = _engine_that_encrypts(p, game_dir)
    if engine_said:
        reason = Phrase("cheats.reason_engine_encrypted" if have_game
                        else "cheats.reason_engine_encrypted_add_game")
        raise SaveEditorError(
            f"{p.name} looks like a {engine_said} save, which SaveSync cannot "
            f"edit yet: {reason}",
            "cheats.err_known_not_editable", name=p.name, engine=engine_said,
            reason=reason)
    raise SaveEditorError(f"{p.name} is not a save format SaveSync can read",
                          "cheats.err_unreadable", name=p.name)


# Engines whose saves are encrypted with a key that lives in the game, so
# that no amount of looking at the file will identify or open it.
_ENCRYPTING_ENGINES = ("srpgstudio",)

# What to say instead, for formats whose missing piece is inside the GAME,
# when SaveSync does not know where the game is.
#
# A separate sentence rather than a line tacked onto the usual one, because
# the usual one is not true in this case: _RECOGNISED_ONLY says the password
# "is not in the game's files", and with no game to look in, nothing looked.
# Saying so, and naming the step that would fix it, is the difference between
# a dead end and an instruction.
_KEY_LIVES_IN_THE_GAME = {
    ".es3": Phrase("cheats.reason_es3_in_game"),
}


def _engine_that_encrypts(path: Path, game_dir=None) -> tuple:
    """(engine name, whether the game itself was found) for an encrypted save.

    ("", False) for every other file.

    The game folder is used when it is known, and the save's own folder is
    tried when it is not — these engines keep their saves under the game, so
    the detector's walk upward usually reaches it either way. Which of the two
    answered matters: the key to one of these saves is inside the game's own
    program file, so a game SaveSync cannot see is a game whose saves it could
    not open even once it knows how. Saying which case it is turns a dead end
    into something the player can act on — add the game, and the executable
    comes with it.
    """
    from core.engines.game_engine import detect_engine, label
    if game_dir:
        engine = detect_engine(game_dir=str(game_dir))
        if engine in _ENCRYPTING_ENGINES:
            return label(engine), True
    engine = detect_engine(game_dir=str(path.parent))
    if engine in _ENCRYPTING_ENGINES:
        return label(engine), bool(game_dir)
    return "", False


# ── Keeping the original ─────────────────────────────────────────────────────

def _slot_dir(path: Path, create: bool = True) -> Path:
    """Where copies of *path* are kept.

    Only creating it when something is about to be WRITTEN there. Reading is
    the common case — the editor asks about every save it lists — and a read
    that creates a folder left one empty directory behind per save file ever
    looked at, hundreds of them, none of which pruning could ever tidy.
    """
    # Keyed by the full path so two games' "save1.json" never collide.
    import hashlib
    key = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:12]
    d = _BACKUP_DIR / key
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


# What a kept copy was taken FOR. It rides in the copy's own file name, ahead of
# the "__", so it can never disagree with the file it describes and needs no
# second file to stay in step with it — list_backups already finds copies by
# that name.
KIND_EDIT = ""                    # before an edit or a hold — the ordinary copy
KIND_PRE_RESTORE = "pre_restore"  # the file as it was just before a restore
_KIND_MARKS = {KIND_PRE_RESTORE: "~pre"}


def backup_kind(backup) -> str:
    """Why *backup* (a path from list_backups) was kept: KIND_PRE_RESTORE for
    the safety copy a restore takes of what it is about to overwrite,
    KIND_EDIT for everything else — including copies made before this was
    recorded, which is exactly what the empty mark on an old name means."""
    head = Path(backup).name.split("__", 1)[0]
    for kind, mark in _KIND_MARKS.items():
        if mark in head:
            return kind
    return KIND_EDIT


def backup_taken_at(backup) -> datetime:
    """When *backup* was put aside, read from its own name.

    list_backups reports a copy's modification time, and copy2 carries the
    ORIGINAL file's time across — so that is when the state it holds was last
    written, not when the copy was kept. For a pre-restore copy the two can be
    weeks apart, and sorting by the first buried a restore point taken a
    minute ago under everything older. Falls back to the modification time
    for a name that does not carry a stamp.
    """
    b = Path(backup)
    head = b.name.split("__", 1)[0]
    try:
        return datetime.strptime(head[:19], "%Y%m%d_%H%M%S_%f")
    except ValueError:
        pass
    try:
        return datetime.fromtimestamp(b.stat().st_mtime)
    except OSError:
        return datetime.min


def backup_original(path, contents: bytes = None, kind: str = KIND_EDIT) -> Path:
    """Put a dated copy of *path* aside and return where it went, or None
    when there was nothing to copy.

    *contents* is for a save that is not a file — a registry key, whose
    "original" is the export taken when it was opened. Everything else about
    keeping copies, naming them and pruning them is the same either way.

    *kind* says why the copy is being taken (see backup_kind). It is only
    written into a copy that is actually created: a current state that is
    byte-identical to one already kept hands that one back unchanged, since
    two files with the same bytes are not a second restore point.

    *path* itself missing, with *contents* not given either, returns None
    rather than raising: the file an editor loaded from can be renamed or
    removed by something else after the fact — a person tidying up a copy
    they marked ``.broken`` by hand is exactly this case — and that is not
    a reason to block the actual write save() is about to make, which is
    already fully known in memory. Only "also keep a copy of what used to
    be there" has nothing left to do; restore_backup already leans on this
    same distinction (see its own ``if t.exists():`` guard) rather than
    calling this unconditionally.

    Skips taking a new copy that would be byte-identical to ANY already
    kept for *path*, not just the most recent one. save() calls this
    before every write — the "clean state" snapshot it exists to protect —
    so Apply with nothing actually changed since the last save, or the
    first save right after a restore with no further edits, would
    otherwise pile up duplicate copies. Checking only the newest missed
    the case where the content that's now on disk matches an OLDER slot
    instead: restore slot 2, decide that was the wrong one, restore slot 1
    — the file now matches slot 1 again, which is no longer the newest
    entry in the list, so comparing against only the newest would still
    have created a fresh duplicate of it.
    """
    p = Path(path)
    if contents is None and not p.exists():
        logger.warning(f"No original to keep for {p.name} — it was not "
                       f"there any more when the write was about to happen")
        return None
    existing = list_backups(p)
    if existing:
        try:
            current = contents if contents is not None else p.read_bytes()
            for old_file, _when in existing:
                if old_file.read_bytes() == current:
                    return old_file
        except OSError:
            pass
    d = _slot_dir(p)
    # Milliseconds AND a collision guard: saving and then undoing happen
    # within the same second, and a second-resolution name would have the
    # undo's copy overwrite the pristine original it exists to protect.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    mark = _KIND_MARKS.get(kind, "")
    dest = d / f"{stamp}{mark}__{p.name}"
    n = 1
    while dest.exists():
        dest = d / f"{stamp}{mark}-{n}__{p.name}"
        n += 1
    if contents is None:
        shutil.copy2(p, dest)
    else:
        dest.write_bytes(contents)
    (d / "origin.txt").write_text(str(p), encoding="utf-8")
    prune_backups(p)
    # Routine — this runs on every open and every save now, so at INFO it
    # drowned out everything else in the log for no actionable reason. A
    # failed snapshot (below, and this function's own OSError paths) is
    # the only outcome anyone needs to see.
    logger.debug(f"Kept the original of {p.name} at {dest.name}")
    return dest


def copy_policy() -> tuple:
    """How many copies to keep of one save, and for how many days.

    Both numbers apply to each KIND of copy on its own (see prune_backups): a
    save keeps that many copies taken before an edit AND that many taken before
    a restore."""
    try:
        from core.config_manager import get_config
        cfg = get_config()
        return (max(1, int(cfg.get("save_edit_copies", _DEFAULT_COPIES))),
                max(1, int(cfg.get("save_edit_copy_days", _DEFAULT_COPY_DAYS))))
    except Exception:
        # No configuration to ask — headless, or before the app is up.
        return _DEFAULT_COPIES, _DEFAULT_COPY_DAYS


def prune_backups(path) -> int:
    """Apply both rules to the copies kept of *path*; returns how many went.

    Each KIND of copy (backup_kind) has its own list with the same two rules:
    the copies taken before an edit, and the copies taken before a restore.
    They used to share one, so a few restores pushed every "before edit" copy
    out — the ones that undo the edit itself. With the default of 3 a save now
    keeps up to 3 + 3.

    The newest copy of a kind is never dropped, whatever its age. Age alone
    could otherwise clear the lot — leaving an edit with nothing to undo it
    with, which is the one thing these copies exist to prevent.

    A copy's age is counted from when it was PUT ASIDE (backup_taken_at), not
    from its modification time: copy2 gives the copy the original's, so a save
    the game had last written ten days ago produced a copy that was "ten days
    old" the moment it existed — a restore, which keeps the current file
    first, then pruned that very safety copy straight away, and could take the
    copy being restored with it.
    """
    keep, days = copy_policy()
    p = Path(path)
    try:
        # list_backups is newest-kept first; a kind's list reversed is oldest first.
        by_kind = {}
        for f, _ in list_backups(p):
            by_kind.setdefault(backup_kind(f), []).append(f)
    except OSError:
        return 0
    cutoff = datetime.now() - timedelta(days=days)
    gone = 0
    for newest_first in by_kind.values():
        kept = newest_first[::-1]
        dropped = 0
        # Oldest first, and never the last one standing.
        for old in kept[:-1]:
            too_many = len(kept) - dropped > keep
            too_old = backup_taken_at(old) < cutoff
            if not (too_many or too_old):
                continue
            try:
                old.unlink()
                dropped += 1
            except OSError:
                pass
        gone += dropped
    if gone:
        logger.info(f"Dropped {gone} old copies of {p.name} "
                    f"(keeping {keep}, for {days} days)")
    return gone


def prune_all() -> int:
    """Apply the rules to every save the editor has kept copies of.

    Run once when the app starts. Without it the age rule would only hold for
    saves somebody happens to open again — edit a file today, never look at
    that game again, and its copies would sit there for good, which is not
    what "delete after seven days" says. Each slot folder remembers the file
    it belongs to, so they can all be found from here.
    """
    gone = 0
    try:
        slots = list(_BACKUP_DIR.iterdir())
    except OSError:
        return 0
    for slot in slots:
        if not slot.is_dir():
            continue
        try:
            origin = (slot / "origin.txt").read_text(encoding="utf-8").strip()
        except OSError:
            # A folder with nothing in it and no origin: left behind by an
            # older version, which made one for every save it merely LOOKED
            # at. rmdir refuses a folder holding anything, so this can only
            # ever remove the empty ones.
            try:
                slot.rmdir()
            except OSError:
                pass
            continue
        if origin:
            try:
                gone += prune_backups(Path(origin))
            except OSError:
                continue
    if gone:
        logger.info(f"Cleared {gone} old save-editor copies at startup")
    return gone


def _kept_order(backup) -> tuple:
    """Sort key for "which was put aside later": the stamp in the copy's name,
    then the collision counter two copies taken in the same millisecond get
    ("...-1__name" is the LATER of the pair, though it sorts before its
    sibling as text)."""
    head = Path(backup).name.split("__", 1)[0]
    n = 0
    if "-" in head[19:]:
        try:
            n = int(head[19:].rsplit("-", 1)[1])
        except ValueError:
            n = 0
    return backup_taken_at(backup), n


def list_backups(path) -> list:
    """Copies kept for *path*, newest KEPT first, as (file, modified).

    *modified* is the copy's modification time — when the state it holds was
    last written (copy2 carries the original's across), which is what a person
    reads as "the save from ...". The ORDER is by when the copy was put aside
    instead (backup_taken_at): a restore point taken a moment ago belongs at
    the top even when the file it holds was last written weeks earlier.
    """
    p = Path(path)
    out = []
    d = _slot_dir(p, create=False)
    if not d.is_dir():
        return []
    try:
        for f in d.glob(f"*__{p.name}"):
            try:
                out.append((f, datetime.fromtimestamp(f.stat().st_mtime)))
            except OSError:
                continue
    except OSError:
        return []
    return sorted(out, key=lambda item: _kept_order(item[0]), reverse=True)


# file → epoch seconds of the last restore this process did onto it. In memory
# on purpose: it answers "is the player still stepping through restore points",
# and forgetting it across a restart errs towards taking the copy.
_LAST_RESTORE: dict = {}


def _restore_key(target) -> str:
    return os.path.normcase(os.path.abspath(str(target)))


def seconds_since_restore(target):
    """Seconds since *target* was last restored in this session, or None."""
    stamp = _LAST_RESTORE.get(_restore_key(target))
    return None if stamp is None else max(0.0, time.time() - stamp)


def restore_backup(backup, target) -> None:
    """Put a kept copy back.

    The file being replaced is kept first, same call and same list as
    every other snapshot (backup_original) — restoring an OLDER copy used
    to discard whatever the CURRENT file held with nothing to undo it: if
    the player had edited and saved since the copy they're restoring was
    taken, that later state was never itself captured (a kept copy is
    taken before the NEXT write, not after this one), so it was simply
    gone. Now it survives as its own entry in the same list the restore
    panel already shows, tagged KIND_PRE_RESTORE so it reads as what it
    is — one restore point, backup or pre-restoration, no second
    mechanism. It is listed with the others but counted apart from them:
    prune_backups keeps the same number of each kind, so restoring never
    costs a "before edit" copy its place. backup_original's own dedup means
    this is a no-op
    disk-wise on a restore that changes nothing (e.g. restoring the copy
    already matching what's on disk).

    A failure here (OSError) propagates and the restore does NOT proceed
    — same "don't spend the write until the copy of what it's about to
    overwrite actually succeeded" rule save() follows for backup_original,
    not a softer one just because this call site is new. Losing the
    ability to protect the current state is not a reason to destroy it
    anyway.

    Not repeated inside RESTORE_QUIET_SECONDS of the last restore of the same
    file, whatever the file looks like now. Byte-identity alone (above) covers
    a restore onto a state that is still one of the kept copies, but the game
    rewrites a save the moment it is loaded (a persistent file, a timestamp),
    so the file read back no longer matches ANY copy and every step through the
    list used to add a pre-restore copy of the state the previous step had just
    put there. Within that window the file is what the last restore wrote, not
    something to protect. A restore after it has passed — the player loaded the
    save, played on, now wants to go back — takes its copy as before.
    """
    b, t = Path(backup), Path(target)
    if not b.is_file():
        raise SaveEditorError("that copy is no longer there",
                              "cheats.err_copy_gone")
    try:
        payload = b.read_bytes()
    except OSError as e:
        raise SaveEditorError("that copy could not be read",
                              "cheats.err_copy_gone") from e
    since = seconds_since_restore(t)
    if since is not None and since < RESTORE_QUIET_SECONDS:
        logger.info(f"No pre-restore copy of {t.name}: it was restored "
                    f"{since:.0f}s ago (quiet window {RESTORE_QUIET_SECONDS}s)")
    else:
        backup_original(t, kind=KIND_PRE_RESTORE)
    # write_bytes rather than copy2: the restored file must read as a fresh
    # write. copy2 would carry the copy's old mtime across, making the restore
    # look like nothing changed to everything that keys off mtime — the
    # editor's (path, mtime) reload cache, the watcher, the backup manager's
    # mtime preflight. os.utime as a belt-and-braces stamp (no O_CREAT open
    # that could fail on a save the game still holds).
    t.write_bytes(payload)
    try:
        os.utime(t, None)
    except OSError:
        pass
    # Only a restore that happened counts as the one the next is measured from.
    _LAST_RESTORE[_restore_key(t)] = time.time()
    logger.info(f"Restored {t.name} from {b.name}")


def delete_backup(backup) -> None:
    """Drop one kept copy on request, outside the usual age/count rules.

    Nothing else references a kept copy by path once it is listed (see
    list_backups — a plain glob of the slot folder, no index to update),
    so removing the file is the whole operation.
    """
    b = Path(backup)
    try:
        b.unlink()
    except FileNotFoundError:
        pass        # already gone — the requested end state either way
    except OSError as e:
        raise SaveEditorError("that copy could not be deleted",
                              "cheats.err_copy_gone") from e
    logger.info(f"Deleted kept copy {b.name}")
