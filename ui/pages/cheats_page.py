"""SaveSync — the save editor page.

Three steps, one at a time, with a way back from each:

1. pick a game (the library's own search, ghost hint and all);
2. pick one of that game's save files — beside them, the way into the copies
   SaveSync has kept of them;
3. edit the values inside it.

The kept copies have a panel of their own, reached from step 2: newest first,
each tagged with why it was kept (before an edit, or the file as it stood
just before a restore) and restorable or deletable from there.

Editing is done on files at rest. Nothing attaches to a running game and
nothing is written into one — see core/save_editor for why that boundary is
where it is.
"""
import logging
import re
from pathlib import Path

from typing import Optional
from PySide6.QtCore import Qt, QTimer, Signal, QThread
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
                               QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox,
                               QStackedWidget, QVBoxLayout, QWidget)

from core.library import get_library
from core.save_editor import (KIND_PRE_RESTORE, SaveEditorError, backup_kind,
                              backup_taken_at, delete_backup, describe,
                              explain, list_backups, open_save,
                              prune_backups, restore_backup)
from core.save_editor.links import FieldLinks, menu_rows
from i18n import t
from ui.helpers import ElidedLabel, PageScrollMixin, scaled
from ui.modal_helpers import warning_window_modal
from ui.styles.theme import palette, ThemedMixin
from ui.widgets.search_inputs import (SEARCH_DEBOUNCE_MS, ClearableLineEdit,
                                      GhostClearableLineEdit)
from ui.widgets.page_size import (PageSizeCombo, SCOPE_CHEATS_GAMES,
                                  SCOPE_CHEATS_SAVES, guarded_render,
                                  page_size)

logger = logging.getLogger(__name__)

# A save folder is walked this deep looking for files. Saves live in the
# folder or a slot subfolder; deeper than this and we are reading the game.
_SCAN_DEPTH = 3
# Files visited under ONE save path, and rows kept once they are all in.
# Two budgets rather than one: a game can have several save paths, and a
# single allowance let the first of them use the lot.
_MAX_PER_PATH = 400
_MAX_FILES = 600
# Subfolders under a save root that are never saves (logs, caches, crash
# dumps). Backup's own skip list is narrower — a confirmed archive may still
# want odd paths — but the editor list must not offer engine noise.
_EDITOR_SKIP_DIRS = frozenset({
    "cache", "caches", "log", "logs", "temp", "tmp", "crash", "crashes",
})
# Values shown on one page of the editor. The filter and the pager together
# are how the rest is reached, so nothing is ever hidden — only paged.
_PAGE_SIZE = 40
# From this many values on, listing a save again takes long enough for the please-wait sheet to go up at once.
_MANY_VALUES = 100_000

# Groups that have a name in plain words. Some formats already use these
# words — RPG Maker 2000/2003 calls its groups "switches" and "variables" —
# while RGSS writes its own class names into the save, which are accurate but
# not what a player calls them, so those are aliased onto the same words.
# Anything unlisted keeps the name the file gave it, which is the right answer
# for every other engine.
_GROUP_KEYS = frozenset({
    "switches", "variables", "self_switches", "party", "actors", "system",
    "screen", "troop", "map", "player", "inventory",
})
_GROUP_ALIASES = {
    "Game_Switches": "switches",
    "Game_Variables": "variables",
    "Game_SelfSwitches": "self_switches",
    "Game_Party": "party",
    "Game_Actors": "actors",
    "Game_System": "system",
    "Game_Screen": "screen",
    "Game_Troop": "troop",
    "Game_Map": "map",
    "Game_Player": "player",
}


# Where one name ends and the next begins, in a label. Formats join their
# parts differently — a dot for Ruby's ivars, a slash for Wolf's database —
# and both are places a shared prefix may be cut.
_SEPARATOR = re.compile(r"(\s*[./]\s*)")


def _group_label(group: str) -> str:
    key = _GROUP_ALIASES.get(group, group)
    return t(f"cheats.groups.{key}") if key in _GROUP_KEYS else group


def _short_labels(paths: list) -> dict:
    """A short name per folder that still tells them apart.

    A game's two save folders are very often both called the same thing —
    "SaveData" beside the game and "SaveData" under the user's profile — so
    naming them by their last part alone offers two identical choices. As
    much of the path is used as it takes to make every name different, and
    no more.
    """
    out = {}
    for depth in range(1, 6):
        # Rebuilt with Path rather than joined by hand: the first part of a
        # Windows path is the drive WITH its separator, and pasting one on
        # gives "C:\\\folder".
        out = {p: (str(Path(*Path(p).parts[-depth:])) if Path(p).parts else p)
               for p in paths}
        if len(set(out.values())) == len(paths):
            break
    return out


def _by_folder(files: list, when) -> list:
    """The same files, one folder at a time, each folder's newest first.

    A save path can hold folders of its own — a profile per player, a slot
    per character — and ordering everything under it by date alone shuffles
    them together exactly as mixing two save paths does. The folders come in
    order of the newest thing in them, so the one last written to is still
    the one at the top.
    """
    folders = {}
    for f in files:
        folders.setdefault(str(f.parent), []).append(f)
    for group in folders.values():
        group.sort(key=lambda f: (-when(f), f.name.lower()))
    order = sorted(folders.values(), key=lambda g: -when(g[0]))
    return [f for group in order for f in group]


def _save_files(entry) -> list:
    """Every file under a game's save paths: one path at a time, newest first.

    Each path is walked on a budget of its own. A game often has more than
    one — Ren'Py keeps a copy beside the game and another under the user's
    profile — and with a single shared allowance the first path could use it
    all and leave the second showing nothing.

    **The paths are kept apart.** A game with two save folders usually has
    the same file names in both, and ordering the whole lot by date alone
    interleaves them: the same six names twice over, in no order anyone can
    follow. Each path's files are listed together instead, in the order the
    paths themselves are recorded, so picking a save means picking a folder
    and then a save in it.

    Within a path the newest comes first, and files written in the same
    second — which a game saving several at once produces constantly — are
    put in name order rather than in whatever order the folder happened to
    hand them over.

    The cap on how many are shown is shared out between the paths rather
    than spent in order. Grouping otherwise lets the first folder eat the
    whole allowance and leave a later one showing nothing at all — which the
    old date-ordered list never did, since it drew the newest from wherever
    they were. Whatever a path does not use goes back to the others, so a
    game with one folder is capped exactly as before.
    """
    from core.backup import _BACKUP_SKIP_DIRS, _is_skip_file
    from core.registry_saves import is_registry_path, registry_has_values

    skip_dirs = _BACKUP_SKIP_DIRS | _EDITOR_SKIP_DIRS

    def when(f: Path) -> float:
        try:
            return f.stat().st_mtime
        except OSError:
            return 0.0

    def walk(base: Path, depth: int, budget: list, found: list):
        if depth > _SCAN_DEPTH or budget[0] <= 0:
            return
        try:
            for child in sorted(base.iterdir()):
                if budget[0] <= 0:
                    return
                if child.is_dir():
                    if child.name.lower() in skip_dirs:
                        continue
                    from core.skip_dirs import is_renpy_sync_mirror
                    if child.name.lower() == "sync" and is_renpy_sync_mirror(child):
                        continue
                    walk(child, depth + 1, budget, found)
                elif child.is_file():
                    # Same noise rules as backup: .log / .cache / stem "log", …
                    if _is_skip_file(child):
                        continue
                    found.append(child)
                    budget[0] -= 1
        except OSError:
            return

    groups, seen = [], set()
    for raw in (entry.save_paths or []):
        # A Unity game's save is often not a file: PlayerPrefs live in the
        # registry, and SaveSync already records those as save paths. They
        # are offered here like any other save — open_save knows the
        # difference — but only when the key actually holds something.
        if is_registry_path(str(raw)):
            if registry_has_values(str(raw)):
                found = [Path(str(raw))]
            else:
                continue
        else:
            p = Path(raw)
            if p.is_file():
                if _is_skip_file(p):
                    continue
                found = [p]
            elif p.is_dir():
                found = []
                walk(p, 0, [_MAX_PER_PATH], found)
            else:
                continue
        found = _by_folder(found, when)
        kept = []
        for f in found:
            key = str(f).lower()
            if key not in seen:
                seen.add(key)
                kept.append(f)
        if kept:
            groups.append(kept)

    if not groups:
        return []
    # An equal share each, then round after round of one more apiece for
    # whoever still has files, until the allowance runs out. A path with
    # little in it simply stops asking, and what it did not take is there
    # for the others.
    share = max(1, _MAX_FILES // len(groups))
    taken = [min(share, len(g)) for g in groups]
    spare = _MAX_FILES - sum(taken)
    while spare > 0 and any(t < len(g) for t, g in zip(taken, groups)):
        for i, g in enumerate(groups):
            if spare <= 0:
                break
            if taken[i] < len(g):
                taken[i] += 1
                spare -= 1
    out = []
    for n, g in zip(taken, groups):
        out.extend(g[:n])
    return out


def _file_sig(path, data=None):
    """What a save file IS right now: (mtime, size, content hash), or None
    when it cannot be read.

    The mtime alone is not enough to say "the document in memory still
    matches this file": a restore puts an older copy back with ITS mtime (the
    kept copy's, or the backup's), which can equal the one the document was
    loaded under while the contents are entirely different — and the editor
    then redisplayed the old values. The hash settles it. Past 64 MB the
    hash is skipped (reading it would cost more than it saves).

    *data* is the bytes a document was actually parsed from (or last wrote),
    hashed instead of reading the file again. Reading it again after the parse
    leaves a window for an autosave to land in, and the signature would then
    describe the NEW file next to values from the OLD one: every later check
    says "unchanged" and the screen stays stale."""
    try:
        st = Path(path).stat()
        sig = (st.st_mtime_ns, st.st_size)
        if st.st_size > 64 * 1024 * 1024:
            return sig
        import hashlib
        h = hashlib.blake2b(digest_size=16)
        if data is not None:
            h.update(data)
        else:
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
        return sig + (h.hexdigest(),)
    except OSError:
        return None


class _Row(QFrame, ThemedMixin):
    """A clickable line — a game, a save file, a kept copy."""

    clicked = Signal()

    def __init__(self, title: str, detail: str = "", where: str = "",
                 engine: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("cheats_row")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 7, 12, 7)
        row.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(6)
        self._title = ElidedLabel(title, own_tooltip=False)
        self._title.setObjectName("cheats_row_title")
        # Maximum: sit at the name's natural width so the engine label
        # follows the text, not the far edge next to the paths column.
        # (Ignored + stretch 1 shoved "· Engine" against the detail.)
        self._title.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        title_row.addWidget(self._title, 0)
        if engine:
            eng = QLabel(f"· {engine}")
            eng.setObjectName("cheats_row_engine")
            eng.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            title_row.addWidget(eng, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)
        titles.addLayout(title_row)
        # Where the file is, under the name. Only when it is needed to tell
        # two rows apart: a game with several save paths has the same save
        # names in each of them, and without this the list reads as the same
        # file repeated rather than as one file per folder.
        if where:
            self._where = ElidedLabel(where)
            self._where.setObjectName("cheats_row_where")
            titles.addWidget(self._where)
        row.addLayout(titles, 1)
        self._detail = QLabel(detail)
        self._detail.setObjectName("cheats_row_detail")
        row.addWidget(self._detail)
        # Tip on the whole row: the title label is only as wide as its text
        # (Maximum), so hovering the stretch / engine / detail would miss it.
        self.setToolTip(title)

    def add_button(self, text: str, handler) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("cheats_row_btn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(handler)
        self.layout().addWidget(btn)
        return btn

    def add_icon_button(self, icon: str, tooltip: str, handler) -> QPushButton:
        btn = QPushButton(icon)
        btn.setObjectName("icon_btn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(scaled(30, self), scaled(28, self))
        btn.setToolTip(tooltip)
        btn.clicked.connect(handler)
        self.layout().addWidget(btn)
        return btn

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _DropZone(QFrame, ThemedMixin):
    """Somewhere to drop a save file, or click to go and find one.

    A game does not have to be in the library to have its save edited. Plenty
    are not worth adding — a RAGS game needs a pile of scripts around it just
    to start — and the save is the only part anyone wants anyway.
    """

    chosen = Signal(str)          # a file was dropped
    browse = Signal()             # the zone was clicked

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("cheats_drop")
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(scaled(58, self))
        self._hot = False
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 8, 14, 8)
        self._label = QLabel(t("cheats.drop_hint"))
        self._label.setObjectName("cheats_drop_label")
        self._label.setWordWrap(True)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._label, 1)
        self._sty(self, self._look)

    def _look(self) -> str:
        edge = palette("accent") if self._hot else palette("border")
        fill = palette("bg_input") if self._hot else "transparent"
        return (f"QFrame#cheats_drop{{border:1px dashed {edge};border-radius:6px;"
                f"background:{fill};}}"
                f"QLabel#cheats_drop_label{{color:{palette('text_muted')};"
                f"font-size:{scaled(11, self)}px;background:transparent;border:none;}}")

    def retranslate(self):
        self._label.setText(t("cheats.drop_hint"))

    # ── the gestures ─────────────────────────────────────────────────────────

    @staticmethod
    def _first_file(mime) -> str:
        for url in mime.urls() if mime.hasUrls() else ():
            local = url.toLocalFile()
            if local and Path(local).is_file():
                return local
        return ""

    def _glow(self, on: bool) -> None:
        if self._hot != on:
            self._hot = on
            self._sty(self, self._look)

    def dragEnterEvent(self, event):
        if self._first_file(event.mimeData()):
            self._glow(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self._glow(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self._glow(False)
        path = self._first_file(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.chosen.emit(path)
        else:
            event.ignore()

    def mousePressEvent(self, event):
        """Clicking the zone opens the file picker.

        The half of this widget's own description that was never implemented:
        the label says "click to choose one", the cursor is a pointing hand,
        and the page connects `browse` to its picker — but nothing ever
        emitted it, so the click landed on a frame that quietly did nothing
        and the only way in was drag-and-drop.
        """
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            self.browse.emit()
            return
        super().mousePressEvent(event)

# How long a save open may run before the "please wait" overlay says more
# than that — see _open_editor_body / _on_save_load_progress. Past this it
# is very likely a real search (a seed brute force, unpacking archives,
# scanning a binary for a key), not just the ordinary case of opening a
# file, so it is worth being explicit that this specific open is the slow
# kind rather than leaving the person wondering if the app has stalled.
_DECRYPT_HINT_AFTER_S = 3.0


class _PageJumpEdit(QLineEdit):
    """The pager's own "page n of m · t values" text, doubling as the page
    jump control — no separate spinbox sitting beside it repeating the same
    number. Looks like a plain label at rest (see #cheats_page_lbl: no
    border, no background).

    Only the page NUMBER is ever actually editable, not the whole
    sentence: a QIntValidator (set by _pager) keeps every other character
    out as it's typed, and focusing the field swaps the descriptive text
    out for just the bare current page number first — so what's on screen
    while editing is a clean number, never "page 3 of 1112 · 44,464
    values" with a digit poked into the middle of it. The full sentence
    comes back through the caller's own render, via editingFinished
    (Enter, or simply clicking away) — see _jump_from_label.
    """

    def focusInEvent(self, event):
        super().focusInEvent(event)
        m = re.search(r"\d+", self.text())
        if m:
            self.setText(m.group())
        self.selectAll()


class _SaveLoadWorker(QThread):
    finished = Signal(object, object)  # (doc, exception)
    progress = Signal(float)

    def __init__(self, path: Path, game_dir: Optional[Path], parent=None, engine: str = "",
                 full_sweep: bool = False, try_recipes: bool = False, entry=None,
                 prune_after: bool = False, more=None):
        super().__init__(parent)
        self._path = path
        # (whether to list the values a save lists only when asked, the labels being held): done here once the
        # save is open, under the sheet that is already up, not by the page on the thread that paints.
        self._more = more
        self.more_listed = False
        self._game_dir = game_dir
        self._engine = engine
        # The game the save belongs to, when its engine is not on record yet: worked out in run(), not by the
        # page - detect_engine reads the install folder, and on the GUI thread that was a wait with the sheet
        # already up and its count standing still.
        self._entry = entry
        # Apply the kept-copies rules to every save once this one is open (see run).
        self._prune_after = prune_after
        self._full_sweep = full_sweep
        self._try_recipes = try_recipes
        self._is_cancelled = False
        # Only Wolf LZ4's search ever looks at this (see open_save's own
        # cancel_token docstring) — built unconditionally anyway since it
        # costs nothing before something actually registers a pool with
        # it, and cancel() below needs somewhere to signal regardless of
        # which format ends up being the one that's searching. From a
        # module of its own: the Wolf one loads numpy and numba, which on
        # this (the GUI) thread held the window for seconds on the first
        # save opened in a session.
        from core.engines.cancel_token import CancelToken
        self._cancel_token = CancelToken()

    def cancel(self):
        self._is_cancelled = True
        # Stops a Wolf LZ4 search immediately (terminates its worker pool)
        # instead of leaving it to notice _is_cancelled at its next
        # scheduled check, which — see the module this token comes from —
        # can otherwise be a long wait of its own on a slow chunk.
        self._cancel_token.cancel()

    def run(self):
        # NOT lowered to idle priority, deliberately. This thread runs Python,
        # so it takes the GIL — and a thread the OS does not schedule cannot
        # give it back: with a game on every core an idle-priority load never
        # finished (measured: no result in two minutes, against ~11 s at
        # normal priority), and the GUI thread, waiting on the GIL, stalled
        # for seconds at a time. That is the save editor "unresponsive while a
        # game runs" — the sheet never left and Minimize barely reacted.
        # Sharing the CPU fairly costs the game far less than that. Every
        # other worker in the app follows the same rule.
        # The garbage collector is held off for the whole load and run once at the end (core.gc_hold): parsing
        # a save makes millions of objects, the collector ran a full pass over the process again and again
        # because of them - GIL held, so the window and the sheet's count stopped each time, for up to seconds
        # on a large save - and found nothing, since none of it is garbage.
        # The answer is handed over only once that closing pass is done: emitted before, the page would start
        # drawing the save while the pass still held everything.
        from core.gc_hold import gc_held
        with gc_held() as hold:
            doc, err = self._run(hold)
        self.finished.emit(doc, err)
        if self._prune_after and not self._is_cancelled:
            # The rules for the copies the editor keeps ("delete after N days"), over every save it has copies
            # of: several hundred folders to go through. Here, after the answer has been handed over - it used
            # to run on the GUI thread before the sheet was even shown.
            try:
                from core.save_editor import prune_all
                prune_all()
            except Exception:
                logger.debug("Save editor: the kept copies could not be gone through", exc_info=True)

    def _run(self, hold) -> tuple:
        """The load itself: (document, None) or (None, the error)."""
        from time import monotonic
        start_mono = monotonic()
        last_emit = 0.0

        def _prog_tick(elapsed=0.0):
            nonlocal last_emit
            now = monotonic()
            # Throttle progress events to max 2Hz (every 500ms) to prevent event-loop saturation and UI lag during scrolling
            if now - last_emit >= 0.5:
                last_emit = now
                self.progress.emit(now - start_mono)
                hold.check()
            return not self._is_cancelled

        if not self._engine and self._entry is not None:
            try:
                from core.engines.game_engine import engine_for_game
                self._engine = engine_for_game(self._entry) or ""
            except Exception:
                logger.debug("Save editor: the game's engine could not be worked out", exc_info=True)

        # A copy of the untouched bytes, taken BEFORE detection ever tries
        # to decompress/parse them — not after a reader claims success.
        # Decompression is the risky step this exists to protect against;
        # gating the safety copy on "this turned out to be readable" would
        # defeat the point of having one. No copy means no editor either
        # (see read_source's own docstring for why the bytes are read
        # here, once, rather than trusted to still match what open_save
        # reads moments later): a raised SaveEditorError here reaches
        # _on_save_load_finished exactly like any other open failure, and
        # nothing is ever opened for editing on top of a failed snapshot.
        try:
            from core.save_editor import read_source, backup_original
            data, p, registry = read_source(self._path)
            snapshot = backup_original(p, data)
            if snapshot is None:
                raise SaveEditorError(
                    f"could not set aside a safety copy of {p.name} before opening it",
                    "cheats.err_snapshot_failed", name=p.name)
        except Exception as exc:
            return None, exc

        try:
            doc = open_save(self._path, game_dir=self._game_dir, progress=_prog_tick,
                            engine=self._engine, full_sweep=self._full_sweep,
                            try_recipes=self._try_recipes,
                            cancel_token=self._cancel_token)
            if self._is_cancelled:
                return None, SaveEditorError(t("cheats.loading_cancelled"))
            self._list_more(doc)
            return doc, None
        except Exception as exc:
            return None, exc

    def _list_more(self, doc) -> None:
        """The values *doc* lists only when asked (a Wolf RPG save's common events' own variables), when the
        page's tick is on - and, ticked or not, the ones being held. Nobody else has the document yet."""
        if self._more is None:
            return
        on, held = self._more
        try:
            if doc.more_values() is not None and (on or held):
                doc.show_more(bool(on), labels=tuple(held))
            self.more_listed = True
        except Exception as e:
            logger.warning(f"Save editor: could not list the common events' own variables: {e}")


# Where the answer to "show this game's switch and variable names?" is kept,
# per game (see core.save_editor.crypt.game_keys.store_value): "yes" or "no".
_NAMES_KIND = "rpgm_names"
_NAMES_ANSWER = "show"


class _NamesWorker(QThread):
    """Reads an RPG Maker game's switch and variable names off the GUI thread.

    Usually a small JSON or Marshal file, but it can be one entry of a packed
    archive several hundred megabytes long, whose directory has to be walked
    to find it — on a cold disk that is worth keeping off the page."""
    done = Signal(object)                  # {"variables": {...}, "switches": {...}} or {}

    def __init__(self, source, parent=None):
        super().__init__(parent)
        self._source = source

    def run(self):
        try:
            from core.engines.rpgmaker_names import read_names
            from core.gc_hold import gc_held
            with gc_held():                # (see core.gc_hold: parsing must not stall the window)
                names = read_names(self._source)
        except Exception as e:             # display only: never fatal
            logger.debug(f"Save editor: could not read the game's names: {e}")
            names = {}
        self.done.emit(names)


class _GameLinksWorker(QThread):
    """Reads how an RPG Maker game ties its variables and switches to its items (read_game_links) off the GUI
    thread: it goes through every map of the game, which on a large one takes a few seconds."""
    done = Signal(object)

    def __init__(self, source, parent=None, reader=None):
        super().__init__(parent)
        self._source = source
        self._reader = reader            # (another engine's reader: Ren'Py's scripts, see _load_code_links)

    def run(self):
        try:
            from core.gc_hold import gc_held
            with gc_held():                # (see core.gc_hold: every map of the game is parsed here)
                if self._reader is not None:
                    links = self._reader(self._source)
                else:
                    from core.engines.rpgmaker_names import read_game_links
                    links = read_game_links(self._source)
        except Exception as e:             # display only: never fatal
            logger.debug(f"Save editor: could not read the game's links: {e}")
            links = {}
        self.done.emit(links)


_CODE_LINKS_ANSWER = "code_links"        # (per game, with the names' answer: the links from its code on or off)


def _read_renpy_code(game_dir) -> dict:
    """{"renpy": what the game's scripts say} for _GameLinksWorker, or {} when there are no scripts to read."""
    from core.engines.renpy_code import read_code_cached
    code = read_code_cached(game_dir)
    return {"renpy": code} if code else {}


def _read_tyrano_code(source) -> dict:
    """{"tyrano": what the game's scenario files say of its variables} for _GameLinksWorker, or {} when they
    name none (core.engines.tyrano_code.read_code)."""
    from core.engines.tyrano_code import read_code
    found = read_code(source)
    return {"tyrano": found} if found else {}


def _read_wolf_code(game) -> dict:
    """{"wolf": how the game's events tie its things to its variables} for _GameLinksWorker, or {} when they
    hand out none (core.engines.wolf_links.read_links)."""
    from core.engines.wolf_links import read_links
    found = read_links(game)
    return {"wolf": found} if found else {}


class CheatsPage(PageScrollMixin, QWidget, ThemedMixin):
    """Pick a game, pick a save, edit what is inside it."""

    STEP_PICK, STEP_SAVES, STEP_EDIT, STEP_RESTORE = 0, 1, 2, 3

    def __init__(self, parent=None):
        super().__init__(parent)

        self._entry = None
        # The restore panel: every kept copy of the game's saves, newest kept
        # first, as (kept_at, modified, copy, target, kind).
        self._restore_items = []
        self._restore_page = 0
        self._saves_subtitle = ""   # the saves step's, put back on the way out
        self._saves_stale = False   # a restore changed files under that list
        self._doc = None
        self._editors = {}          # field path -> widget, for the page shown
        self._pending = {}          # every edit made, whatever page it was on
        # New entries to put into the save's tables on Apply: {"box", "key", "value", "show", "bag"} - "bag" the
        # RPG Maker party's table a thing picked by name goes in (_open_bag_picker), "box" any other table
        # (_open_add_entry). See SaveDocument.add_entry for what is proved before any of it is written.
        self._pending_adds = []
        self._held = {}             # locked values (🔒 stays until cleared)
        self._hold = None
        self._hold_armed = False    # True after Apply — loop may run when playing
        self._page = 0
        self._prefix = ""           # the part every row of a group repeats
        self._loose = None          # a save opened without a game behind it
        self._all_files = []        # every save found, one folder at a time
        self._files = []            # the save list, newest first
        self._file_page = 0
        self._games_page = 0        # the library list has its own page number
        # Async row insert (same idea as library cards): gen invalidates
        # in-flight pumps when a newer list starts.
        self._row_insert_gen = 0
        self._row_insert_queue: list = []
        self._row_insert_chunk = 16
        self._row_insert_on_done = None
        self._deferred_busy = None
        self._save_load_worker = None
        self._save_load_busy = None
        self._save_load_gen = 0
        self._loaded_path = None
        self._loaded_sig = None     # (mtime, size, content hash) the doc was read from
        self._links = None          # which values the save stores twice (see core.save_editor.links)
        self._links_doc = None      # the document _links was built for
        # RPG Maker: what the game calls its switches and variables, by row
        # label — shown beside the number, never instead of it (the label is
        # what holds and links find a value by). See _maybe_offer_names.
        self._names = {}
        self._names_doc = None      # the document _names was read for
        self._names_raw = None      # what the game's files said (read_names), for where it shows a variable
        self._names_plan = None     # (doc, (source, game root) or None), see _names_plan_for
        self._names_offered_doc = None  # the document already asked about
        self._names_workers = []    # reads still running, kept alive until they finish
        self._code_links = None     # how the game's code ties values to items (read_game_links), when asked for
        self._code_links_doc = None
        self._focus_path = None     # the row to bring into view once a page has drawn
        self._render_gen = 0        # bumped per page drawn, so a late scroll can tell it is stale
        self._load_notice = None
        self._hold_watch = QTimer(self)
        self._hold_watch.setInterval(1000)
        self._hold_watch.timeout.connect(self._watch_hold_game)

        # Searches wait for a pause in typing, like the library's: both lists
        # are rebuilt from scratch, and watching them redraw between two
        # letters of one word is what this is for. See SEARCH_DEBOUNCE_MS.
        self._games_search_timer = QTimer(self)
        self._games_search_timer.setSingleShot(True)
        self._games_search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._games_search_timer.timeout.connect(self._apply_game_search)
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._filter_timer.timeout.connect(self._apply_field_filter_now)

        # Idle timer: release the loaded save doc from RAM if untouched and no
        # hold is running. The delay follows the machine — 10 minutes was the
        # rule for every PC, and a weak one should let go sooner (see
        # core.concurrency.idle_document_release_s). Re-read on each restart
        # of the timer, so it tracks a tier that moved.
        self._idle_save_timer = QTimer(self)
        self._idle_save_timer.timeout.connect(self._on_idle_save_timeout)

        # Watches an open in progress: an empty editor with nothing loading for
        # it is a page nobody can get out of (see _check_load_alive).
        self._load_watch = QTimer(self)
        self._load_watch.setInterval(1000)
        self._load_watch.timeout.connect(self._check_load_alive)
        self._stuck_ticks = 0

        self._build()
        # Shell only — game rows fill on first on_page_enter (async chunks).
        # Like the library: once filled, keep the UI for the whole session
        # (switching to Settings and back must not rebuild).
        self._pending_initial_load = True
        self.show_step(self.STEP_PICK, refresh_pick=False)

    # ── Construction ─────────────────────────────────────────────────────────

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 24)
        root.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(10)
        self._back_btn = QPushButton("←")
        self._back_btn.setObjectName("cheats_back")
        self._back_btn.setFixedSize(scaled(28, self), scaled(28, self))
        self._back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back_btn.clicked.connect(self._go_back)
        head.addWidget(self._back_btn)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self._title = QLabel(t("cheats.title"))
        self._title.setObjectName("page_title")
        self._subtitle = QLabel(t("cheats.subtitle"))
        self._subtitle.setObjectName("cheats_subtitle")
        titles.addWidget(self._title)
        titles.addWidget(self._subtitle)
        head.addLayout(titles, 1)
        root.addLayout(head)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_pick())
        self._stack.addWidget(self._build_saves())
        self._stack.addWidget(self._build_edit())
        self._stack.addWidget(self._build_restore())
        root.addWidget(self._stack, 1)

    def _scroller(self):
        area = QScrollArea()
        area.setObjectName("cheats_scroll")
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        body.setObjectName("transparent_bg")
        col = QVBoxLayout(body)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)
        col.addStretch(1)
        area.setWidget(body)
        self._register_page_scroll(area, list_content=True)
        return area, col

    def _build_pick(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(10)
        self._search = GhostClearableLineEdit()
        self._search.setPlaceholderText(t("cheats.search_placeholder"))
        self._search.setFixedHeight(scaled(32, self))
        self._search.setObjectName("list_search")
        self._search.textChanged.connect(self._on_game_search_changed)
        # ↓ or a click on the hint takes the game it is pointing at, the same
        # gesture as the library's tag search.
        self._search.ghost_accepted.connect(self._accept_ghost)
        self._search.returnPressed.connect(self._accept_ghost)
        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        search_row.addWidget(self._search, 1)
        col.addLayout(search_row)
        self._games_area, self._games_col = self._scroller()
        col.addWidget(self._games_area, 1)
        # Own page size on the pager row (with ← n/m →), not beside search.
        self._games_size_combo = PageSizeCombo(
            SCOPE_CHEATS_GAMES, self._on_games_page_size_changed)
        (bar, self._games_first, self._games_prev, self._games_page_lbl,
         self._games_next, self._games_last) = self._pager(
            self._games_size_combo)
        self._games_first.clicked.connect(lambda: self._jump_games(0))
        self._games_prev.clicked.connect(lambda: self._step_games(-1))
        self._games_next.clicked.connect(lambda: self._step_games(1))
        self._games_last.clicked.connect(lambda: self._jump_games(-1))
        self._games_page_lbl.editingFinished.connect(
            lambda: self._jump_from_label(
                self._games_page_lbl, self._jump_games))
        col.addLayout(bar)
        self._drop = _DropZone()
        self._drop.chosen.connect(self._open_loose)
        self._drop.browse.connect(self._browse_for_save)
        col.addWidget(self._drop)
        return page

    def _build_saves(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(8)
        # The kept copies are not listed here: a game with a few saves and a
        # few edits each fills a fixed-height strip, and the strip is no place
        # to read what a copy is or to be sure which one a click restores.
        # One line says how many there are; the button opens their own panel.
        kept_row = QHBoxLayout()
        kept_row.setSpacing(10)
        self._kept_lbl = QLabel(t("cheats.kept_copies"))
        self._kept_lbl.setObjectName("section_header")
        kept_row.addWidget(self._kept_lbl)
        self._kept_summary = QLabel("")
        self._kept_summary.setObjectName("form_hint")
        self._kept_summary.setWordWrap(True)
        kept_row.addWidget(self._kept_summary, 1)
        self._restore_open_btn = QPushButton(t("cheats.open_restore"))
        self._restore_open_btn.setObjectName("cheats_row_btn")
        self._restore_open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._restore_open_btn.clicked.connect(self._open_restore_panel)
        kept_row.addWidget(self._restore_open_btn)
        col.addLayout(kept_row)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._files_lbl = QLabel(t("cheats.pick_save"))
        self._files_lbl.setObjectName("section_header")
        head.addWidget(self._files_lbl)
        head.addStretch(1)
        # A game can save into more than one folder, and the list runs to
        # hundreds. Narrowing it to one folder is the difference between
        # paging through all of them and looking where you know it is. Same
        # untouched QComboBox as the editor's, for the same reason: the theme
        # already dresses it in both light and dark.
        self._folder_combo = QComboBox()
        self._folder_combo.setMaximumWidth(scaled(320, self))
        self._folder_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._folder_combo.currentIndexChanged.connect(self._apply_folder)
        head.addWidget(self._folder_combo)
        col.addLayout(head)
        self._files_area, self._files_col = self._scroller()
        col.addWidget(self._files_area, 1)
        # A game with several save paths has every save listed once per path,
        # so even a modest folder runs to a hundred rows. Same pager as the
        # editor's, so the two read the same way. Page size sits on this row.
        self._saves_size_combo = PageSizeCombo(
            SCOPE_CHEATS_SAVES, self._on_saves_page_size_changed)
        (bar, self._file_first, self._file_prev, self._file_page_lbl,
         self._file_next, self._file_last) = self._pager(
            self._saves_size_combo)
        self._file_first.clicked.connect(lambda: self._jump_saves(0))
        self._file_prev.clicked.connect(lambda: self._step_saves(-1))
        self._file_next.clicked.connect(lambda: self._step_saves(1))
        self._file_last.clicked.connect(lambda: self._jump_saves(-1))
        self._file_page_lbl.editingFinished.connect(
            lambda: self._jump_from_label(
                self._file_page_lbl, self._jump_saves))
        col.addLayout(bar)
        return page

    @staticmethod
    def _pager(size_combo=None):
        """The « ← n/m → » strip: the layout and its widgets.

        Each list that needs one keeps its own, with its own page number: a
        counter shared between the save list and the editor would jump about
        as you moved from one to the other and back. Optional *size_combo*
        sits on the right of the same row.

        *first*/*last* jump straight to either end — one step with ← / →
        each is a lot of clicks on a save with tens of thousands of values.
        *lbl* (a ``_PageJumpEdit``, not a plain label) IS the page jump
        control — no separate spinbox duplicating the same number beside
        it, and a QIntValidator here keeps it a NUMBER field, not the
        whole sentence made freely editable: focusing it swaps the
        descriptive text for just the current page number, typing can
        only ever produce digits, and that call site's editingFinished
        handler (Enter, or simply clicking away) jumps there. Looks
        exactly like the label it replaces at rest — see #cheats_page_lbl's
        border/background in the stylesheets.
        """
        bar = QHBoxLayout()
        bar.setSpacing(8)
        first, prev = QPushButton("«"), QPushButton("←")
        nxt, last = QPushButton("→"), QPushButton("»")
        for btn in (first, prev, nxt, last):
            btn.setObjectName("cheats_pager")
            btn.setFixedSize(scaled(28, btn), scaled(24, btn))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        lbl = _PageJumpEdit("")
        lbl.setObjectName("cheats_page_lbl")
        lbl.setFrame(False)
        # Only a page NUMBER can ever be typed — this only ever touches
        # actual keystrokes/paste, never the descriptive text a render()
        # sets programmatically (setText bypasses a validator entirely),
        # so "page 3 of 1112 · …" still displays fine at rest.
        lbl.setValidator(QIntValidator(1, 999_999_999, lbl))
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Keep "pagina n di m · …" readable — without Minimum the page-size
        # combo used to compress this label until the numbers clipped.
        lbl.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        bar.addStretch(1)
        bar.addWidget(first)
        bar.addWidget(prev)
        bar.addWidget(lbl)
        bar.addWidget(nxt)
        bar.addWidget(last)
        bar.addStretch(1)
        if size_combo is not None:
            bar.addWidget(size_combo)
        return bar, first, prev, lbl, nxt, last

    @staticmethod
    def _jump_from_label(edit, jump) -> None:
        """Parse a page number out of *edit*'s own text and hand it to
        *jump* (0-based) — shared by all three pagers' editingFinished, so
        this fires on Enter AND on simply clicking away.

        _PageJumpEdit's own focusInEvent already swaps the field down to
        just the bare page number before anyone can type — the validator
        set in _pager keeps it that way — so this is normally reading a
        clean number, not picking one out of a sentence. The regex search
        (rather than a plain int() on the whole field) is a second line of
        defence, not the mechanism: nothing currently reaches this with
        anything else in the field, but failing closed on the rare case it
        somehow did is cheap and exact int() is not. No digits at all is
        not a page to guess at — left alone, and the caller's own next
        render restores the descriptive text regardless of whether a jump
        happened.
        """
        m = re.search(r"\d+", edit.text())
        if not m:
            return
        page = max(1, int(m.group()))
        jump(page - 1)
        edit.clearFocus()

    @staticmethod
    def _fit_page_label(edit) -> None:
        """Grow *edit* to fit its OWN current text — called right after
        every setText() with the descriptive "page n of m · t values"
        sentence. A QLineEdit's sizeHint (Minimum size policy set in
        _pager, so it can grow but never shrinks below it) is a fixed,
        content-independent default, unlike the QLabel this field
        replaced — which sized itself to whatever text it was given
        automatically. Left alone, a longer sentence than that default
        (a locale whose wording simply runs longer, or a page/count high
        enough to add digits) just gets clipped inside the same fixed
        width instead of the field actually growing to show it."""
        width = edit.fontMetrics().horizontalAdvance(edit.text())
        edit.setMinimumWidth(width + scaled(16, edit))

    def _build_edit(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(8)
        bar = QHBoxLayout()
        # A save is not one long list, it is a handful of things the engine
        # keeps separately — switches, variables, the party. Offering them
        # apart is the difference between fifteen thousand rows and the two
        # dozen anyone came here for.
        # No stylesheet of its own. The theme already dresses QComboBox in
        # both light and dark — hover, focus, the arrow, the drop-down list —
        # and a per-widget sheet overrode only some of that, so the box came
        # out with the wrong padding and radius and no room for its arrow.
        # Letting the theme have it keeps the two in step for good.
        self._group_combo = QComboBox()
        self._group_combo.setMaximumWidth(scaled(190, self))
        self._group_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._group_combo.currentIndexChanged.connect(self._apply_group)
        bar.addWidget(self._group_combo)
        self._field_filter = ClearableLineEdit()
        self._field_filter.setObjectName("list_search")
        self._field_filter.setFixedHeight(scaled(30, self))
        self._field_filter.textChanged.connect(self._apply_field_filter)
        # Search by field NAME or by current VALUE. With thousands of values
        # the name is often unknown ("which flag is party gold?"), but the
        # number showing in-game is not — so a small toggle on the left of
        # the field switches what the text matches against.
        self._filter_by_value = False
        self._filter_mode_btn = self._field_filter.add_leading_button(
            "Aa", t("cheats.filter_mode_name"))
        self._filter_mode_btn.clicked.connect(self._toggle_filter_mode)
        self._sync_filter_mode()
        bar.addWidget(self._field_filter, 1)
        # An optional second search that narrows the first: with thousands of
        # near-identical rows one search is rarely enough. It splits the same
        # bar rather than adding a row, has its own name/value switch, and
        # either keeps what holds the text or drops it. Hidden until asked for.
        self._filter2_shown = False
        self._filter2_by_value = False
        self._filter2_combo = QComboBox()
        self._filter2_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._filter2_combo.setMaximumWidth(scaled(200, self))
        self._fill_filter2_combo()
        self._filter2_combo.currentIndexChanged.connect(self._on_filter2_combo)
        self._field_filter2 = ClearableLineEdit()
        self._field_filter2.setObjectName("list_search")
        self._field_filter2.setFixedHeight(scaled(30, self))
        self._field_filter2.textChanged.connect(self._apply_field_filter)
        self._filter2_mode_btn = self._field_filter2.add_leading_button("Aa")
        self._filter2_mode_btn.clicked.connect(self._toggle_filter2_mode)
        # Both fields sit straight in the bar with the same stretch, so they
        # split what is left evenly; wrapped in a box together with the choice,
        # the second one would have paid for the choice's width alone.
        for edit in (self._field_filter, self._field_filter2):
            edit.setMinimumWidth(scaled(130, self))
        self._filter2_combo.setVisible(False)
        self._field_filter2.setVisible(False)
        bar.addWidget(self._filter2_combo)
        bar.addWidget(self._field_filter2, 1)
        self._filter2_toggle = QPushButton("+")
        self._filter2_toggle.setObjectName("cheats_pager")
        self._filter2_toggle.setFixedSize(scaled(30, self), scaled(30, self))
        self._filter2_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._filter2_toggle.clicked.connect(self._toggle_filter2)
        bar.addWidget(self._filter2_toggle)
        self._sync_filter2()
        self._save_btn = QPushButton(t("cheats.apply"))
        self._save_btn.setObjectName("form_primary_btn")
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.clicked.connect(self._apply_edits)
        bar.addWidget(self._save_btn)
        col.addLayout(bar)
        # After following a link to a value the search and group are paused, so
        # the target can be seen wherever it is. This is the way back to them.
        self._jump_back = None      # the view to return to, see _goto_field
        self._jump_bar = QWidget()
        jump = QHBoxLayout(self._jump_bar)
        jump.setContentsMargins(0, 0, 0, 0)
        jump.setSpacing(10)
        self._jump_back_btn = QPushButton(t("cheats.jump_back"))
        self._jump_back_btn.setObjectName("form_link_btn")
        self._jump_back_btn.setFlat(True)
        self._jump_back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._jump_back_btn.setToolTip(t("cheats.jump_back_tip"))
        self._jump_back_btn.clicked.connect(self._go_back_to_results)
        jump.addWidget(self._jump_back_btn)
        self._jump_note = QLabel("")
        self._jump_note.setObjectName("form_hint")
        jump.addWidget(self._jump_note, 1)
        self._jump_bar.setVisible(False)
        col.addWidget(self._jump_bar)
        self._edit_hint = QLabel("")
        self._edit_hint.setObjectName("form_hint")
        self._edit_hint.setWordWrap(True)
        # Under Apply, to the right of the hint: how the rows are ordered.
        # Themed like the group selector, no sheet of its own.
        hint_row = QHBoxLayout()
        hint_row.setSpacing(10)
        hint_row.addWidget(self._edit_hint, 1)
        self._sort_combo = QComboBox()
        self._sort_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fill_sort_combo()
        self._sort_combo.currentIndexChanged.connect(self._apply_sort)
        hint_row.addWidget(self._sort_combo, 0, Qt.AlignmentFlag.AlignTop)
        col.addLayout(hint_row)
        # Shown only over a read-only reading (see _on_save_load_finished):
        # an explicit, opt-in offer to try the generic unwrap recipe
        # battery on this same file, in case it does better than whatever
        # reader already understood it well enough to read but not to
        # trust writing back. Never shown over a save the recipe battery
        # itself already produced — retrying a retry offers nothing.
        self._recipe_retry_btn = QPushButton(t("cheats.try_recipes_readonly"))
        self._recipe_retry_btn.setObjectName("form_link_btn")
        self._recipe_retry_btn.setFlat(True)
        self._recipe_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._recipe_retry_btn.setVisible(False)
        self._recipe_retry_btn.clicked.connect(self._retry_with_recipes)
        col.addWidget(self._recipe_retry_btn)
        # RPG Maker only: show or hide the names the game gives its switches
        # and variables, once the one-time question has been answered (see
        # _maybe_offer_names). Hidden for every other save.
        self._names_btn = QPushButton(t("cheats.names_show"))
        self._names_btn.setObjectName("form_link_btn")
        self._names_btn.setFlat(True)
        self._names_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._names_btn.setVisible(False)
        self._names_btn.clicked.connect(self._toggle_names)
        # RPG Maker only, with the game's names read: put in the party's bag an item, weapon or armor it does
        # not carry yet, picked by name (_open_bag_picker). Written on Apply, like every other edit.
        names_row = QHBoxLayout()
        names_row.setSpacing(12)
        # The party's own rows, without looking for them in a list of tens of thousands: the button narrows
        # the list to them and puts a strip of tabs under this row - what the party has in common (its gold),
        # one tab per character with its own level, HP and bonuses, then its items, weapons and armors
        # (_toggle_party). For every save that keeps a party the editor knows: RPG Maker's of every generation,
        # and a Ren'Py inventory.
        self._party_view = ""
        self._party_btn = QPushButton(t("cheats.party_view"))
        self._party_btn.setObjectName("form_link_btn")
        self._party_btn.setFlat(True)
        self._party_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._party_btn.setToolTip(t("cheats.party_view_tip"))
        self._party_btn.setVisible(False)
        self._party_btn.clicked.connect(self._toggle_party)
        names_row.addWidget(self._party_btn, 0)
        names_row.addWidget(self._names_btn, 0)
        self._bag_btn = QPushButton(t("cheats.bag_add"))
        self._bag_btn.setObjectName("form_link_btn")
        self._bag_btn.setFlat(True)
        self._bag_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bag_btn.setToolTip(t("cheats.bag_add_tip"))
        self._bag_btn.setVisible(False)
        self._bag_btn.clicked.connect(self._open_bag_picker)
        names_row.addWidget(self._bag_btn, 0)
        # Ren'Py: put in a list of [item, count] rows (an inventory keeping the game's own object per item) an item
        # it does not have yet (_open_rows_picker). Written on Apply, like every other edit.
        self._rows_btn = QPushButton(t("cheats.rows_add"))
        self._rows_btn.setObjectName("form_link_btn")
        self._rows_btn.setFlat(True)
        self._rows_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rows_btn.setToolTip(t("cheats.rows_add_tip"))
        self._rows_btn.setVisible(False)
        self._rows_btn.clicked.connect(lambda: self._open_rows_picker())
        names_row.addWidget(self._rows_btn, 0)
        # RPG Maker, with the game's names read: give a value to a switch or variable the game never set - it has no
        # row, since the save keeps nothing (nil / null) where it would be (_open_slot_picker). Written on Apply.
        self._slots_btn = QPushButton(t("cheats.slots_add"))
        self._slots_btn.setObjectName("form_link_btn")
        self._slots_btn.setFlat(True)
        self._slots_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._slots_btn.setToolTip(t("cheats.slots_add_tip"))
        self._slots_btn.setVisible(False)
        self._slots_btn.clicked.connect(lambda: self._open_slot_picker())
        names_row.addWidget(self._slots_btn, 0)
        # RPG Maker MV/MZ: the links read from the game's own code (its events and database) - which variable or
        # switch gives or shows which item. Optional, like the names: it reads every map (_toggle_code_links).
        self._code_btn = QPushButton(t("cheats.code_links_show"))
        self._code_btn.setObjectName("form_link_btn")
        self._code_btn.setFlat(True)
        self._code_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._code_btn.setVisible(False)
        self._code_btn.clicked.connect(self._toggle_code_links)
        names_row.addWidget(self._code_btn, 0)
        names_row.addStretch(1)
        # A "+" is kept for what a player collects (_table_worth_adding). The save itself is sometimes the
        # thing to repair - a field an update expects, a flag an event never set -, so a tick puts the "+"
        # back beside every table that can take an entry. Remembered across saves and games.
        self._add_all_check = QCheckBox(t("cheats.add_everywhere"))
        self._add_all_check.setToolTip(t("cheats.add_everywhere_tip"))
        self._add_all_check.setCursor(Qt.CursorShape.PointingHandCursor)
        try:
            from core.config_manager import get_config
            self._add_all_check.setChecked(bool(get_config().get("cheats_add_everywhere", False)))
        except Exception:
            pass
        self._add_all_check.setVisible(False)
        self._add_all_check.toggled.connect(self._add_everywhere_toggled)
        names_row.addWidget(self._add_all_check, 0)
        # A Wolf RPG save also keeps every common event's own variables - work values for the most part, tens
        # of thousands of them - so they are listed only with this tick (SaveDocument.show_more), and then only
        # the ones that say something. Remembered across saves and games.
        self._more_check = QCheckBox(t("cheats.wolf_commons", n=0))
        self._more_check.setToolTip(t("cheats.wolf_commons_tip"))
        self._more_check.setCursor(Qt.CursorShape.PointingHandCursor)
        try:
            from core.config_manager import get_config
            self._more_check.setChecked(bool(get_config().get("cheats_wolf_common_vars", False)))
        except Exception:
            pass
        self._more_check.setVisible(False)
        self._more_check.toggled.connect(self._more_toggled)
        names_row.addWidget(self._more_check, 0)
        col.addLayout(names_row)
        from PySide6.QtWidgets import QTabBar
        self._party_tabs = QTabBar()
        self._party_tabs.setObjectName("cheats_party_tabs")
        self._party_tabs.setExpanding(False)
        self._party_tabs.setDrawBase(False)
        self._party_tabs.setUsesScrollButtons(True)
        self._party_tabs.setElideMode(Qt.TextElideMode.ElideRight)
        self._party_tabs.setVisible(False)
        self._party_tabs_sig = None
        self._party_tabs.currentChanged.connect(self._party_tab_chosen)
        col.addWidget(self._party_tabs)
        self._bag_pending_row = QWidget()
        bp = QHBoxLayout(self._bag_pending_row)
        bp.setContentsMargins(0, 0, 0, 0)
        bp.setSpacing(8)
        self._bag_pending_lbl = QLabel("")
        self._bag_pending_lbl.setObjectName("cheats_holding")
        self._bag_pending_lbl.setWordWrap(True)
        bp.addWidget(self._bag_pending_lbl, 1)
        clear_adds = QPushButton(t("cheats.bag_pending_clear"))
        clear_adds.setObjectName("form_link_btn")
        clear_adds.setFlat(True)
        clear_adds.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_adds.clicked.connect(self._clear_bag_adds)
        bp.addWidget(clear_adds, 0)
        self._bag_pending_row.setVisible(False)
        col.addWidget(self._bag_pending_row)
        self._hold_lbl = QLabel("")
        self._hold_lbl.setObjectName("cheats_holding")
        self._hold_lbl.setVisible(False)
        col.addWidget(self._hold_lbl)
        self._fields_area, self._fields_col = self._scroller()
        col.addWidget(self._fields_area, 1)

        # A save can hold hundreds of values; one endless scroll is not a
        # list anyone reads. The filter narrows what is paged, so a search
        # and a page number are the same tool.
        (pager, self._first_btn, self._prev_btn, self._page_lbl,
         self._next_btn, self._last_btn) = self._pager()
        self._first_btn.clicked.connect(lambda: self._jump_page(0))
        self._prev_btn.clicked.connect(lambda: self._step_page(-1))
        self._next_btn.clicked.connect(lambda: self._step_page(1))
        self._last_btn.clicked.connect(lambda: self._jump_page(-1))
        self._page_lbl.editingFinished.connect(
            lambda: self._jump_from_label(self._page_lbl, self._jump_page))
        col.addLayout(pager)
        return page

    def _build_restore(self) -> QWidget:
        """The kept copies of a game's saves, on a panel of their own."""
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(8)
        self._restore_hint = QLabel(t("cheats.restore_panel_hint"))
        self._restore_hint.setObjectName("form_hint")
        self._restore_hint.setWordWrap(True)
        col.addWidget(self._restore_hint)
        head = QHBoxLayout()
        head.setSpacing(8)
        self._restore_lbl = QLabel(t("cheats.kept_copies"))
        self._restore_lbl.setObjectName("section_header")
        head.addWidget(self._restore_lbl)
        head.addStretch(1)
        # A game keeps copies of several save files; one file's history is
        # what anyone opens this for. Same untouched QComboBox as the save
        # list's folder filter, for the same reason (the theme dresses it).
        self._restore_file_combo = QComboBox()
        self._restore_file_combo.setMaximumWidth(scaled(320, self))
        self._restore_file_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._restore_file_combo.currentIndexChanged.connect(
            self._apply_restore_filter)
        head.addWidget(self._restore_file_combo)
        col.addLayout(head)
        self._restore_area, self._restore_col = self._scroller()
        col.addWidget(self._restore_area, 1)
        (bar, self._restore_first, self._restore_prev, self._restore_page_lbl,
         self._restore_next, self._restore_last) = self._pager()
        self._restore_first.clicked.connect(lambda: self._jump_restore(0))
        self._restore_prev.clicked.connect(lambda: self._step_restore(-1))
        self._restore_next.clicked.connect(lambda: self._step_restore(1))
        self._restore_last.clicked.connect(lambda: self._jump_restore(-1))
        self._restore_page_lbl.editingFinished.connect(
            lambda: self._jump_from_label(
                self._restore_page_lbl, self._jump_restore))
        col.addLayout(bar)
        return page

    # ── Steps ────────────────────────────────────────────────────────────────

    def show_step(self, step: int, *, refresh_pick: bool = True):
        self._stack.setCurrentIndex(step)
        if step != self.STEP_EDIT:
            self._aux_busy_drop()               # (a read for the save on screen: nothing to cover elsewhere)
        self._back_btn.setVisible(step != self.STEP_PICK)
        if step == self.STEP_PICK:
            self._subtitle.setText(t("cheats.subtitle"))
            if refresh_pick:
                self._refresh_games()
        elif step == self.STEP_EDIT and getattr(self, "_fields_incomplete", False):
            # A cancelled field-row build left the current page short —
            # re-entering the editor for the same open doc is otherwise
            # the one path that does not naturally re-render it (unlike
            # STEP_PICK above, or STEP_SAVES, which only shows through
            # picking a game and so already rebuilds fresh every time).
            self._fields_incomplete = False
            self._render_page()
        self._sync_title()

    def _sync_title(self):
        if self._stack.currentIndex() == self.STEP_PICK or self._entry is None:
            self._title.setText(t("cheats.title"))
        else:
            self._title.setText(self._entry.name)

    def _browse_for_save(self):
        from ui.widgets.file_pickers import pick_file
        path = pick_file(self, t("cheats.open_save"))
        if path:
            self._open_loose(path)

    def _open_loose(self, path: str):
        """A save chosen on its own, with no game behind it."""
        self._entry = None
        self._loose = Path(path)
        self._open_editor(self._loose)

    def _go_back(self):
        step = self._stack.currentIndex()
        if step == self.STEP_RESTORE:
            self._cancel_row_insert()
            if self._saves_stale:
                # A restore rewrote files under the list this returns to:
                # read it again, the order and the times have moved.
                if self._entry is not None:
                    self._open_game(self._entry)
                elif self._loose is not None:
                    self._show_loose(self._loose)
                else:
                    self.show_step(self.STEP_PICK)
                return
            self.show_step(self.STEP_SAVES)
            self._subtitle.setText(self._saves_subtitle)
            self._refresh_kept_summary()
            self._render_saves_page()
            return
        if step == self.STEP_EDIT:
            # A load still actively showing its "please wait" overlay must
            # not be left to land after we've already navigated away — see
            # _abandon_in_flight_save_load's own docstring for exactly the
            # bug that leaves. A SHELVED load is deliberately left running
            # (respect_shelved defaults to True) — that is the point of
            # shelving it in the first place.
            self._abandon_in_flight_save_load()
            # Edits typed but never applied are not kept for the next visit.
            self._pending = {}
            self._pending_adds = []
            # Walking away from the editor stops holding: a loop rewriting a
            # file for a screen nobody is looking at is not something to
            # leave running.
            self._held = {}
            self._hold_armed = False
            self._stop_hold()
            self._hold_watch.stop()
            self._sync_hold_label()
            if self._entry is None:
                # Picked on its own, so back means that file and the copies
                # kept of it, not a game list it never came from.
                if self._loose is not None:
                    self._show_loose(self._loose)
                else:
                    self._doc = None
                    self.show_step(self.STEP_PICK)
                return
            self._open_game(self._entry)
        else:
            self._entry = None
            self._loose = None
            self._search.clear()
            self.show_step(self.STEP_PICK)

    # ── Step 1: pick a game ──────────────────────────────────────────────────

    def _matches(self) -> list:
        q = self._search.text().strip().casefold()
        games = sorted(get_library().all_games(), key=lambda g: g.name.casefold())
        if not q:
            return games
        starts = [g for g in games if g.name.casefold().startswith(q)]
        rest = [g for g in games if q in g.name.casefold() and g not in starts]
        return starts + rest

    def _on_game_search_changed(self, _text: str = ""):
        """The search text changed: re-list after a pause in typing, at once
        when it was emptied (there is no word left to wait for the end of)."""
        # The painted completion hint belongs to the text before this
        # keystroke; leaving it up until the list catches up would show a
        # completion of something no longer typed.
        self._search.set_ghost("")
        if not self._search.text().strip():
            self._games_search_timer.stop()
            self._apply_game_search()
            return
        self._games_search_timer.start()

    def _apply_game_search(self):
        """A new search is a new list — page 2 of the old one means nothing."""
        self._games_page = 0
        self._refresh_games()

    def _on_games_page_size_changed(self, _size: int):
        self._games_page = 0
        self._refresh_games()

    def _step_games(self, delta: int):
        self._games_page += delta
        self._refresh_games()

    def _jump_games(self, index: int):
        self._games_page = index if index >= 0 else 1 << 30
        self._refresh_games()

    def _refresh_games(self):
        # The list is built from the text as it stands now, so whatever was
        # waiting to build it is done.
        self._games_search_timer.stop()
        with guarded_render(SCOPE_CHEATS_GAMES):
            self._refresh_games_inner()

    def _refresh_games_inner(self):
        self._clear(self._games_col)
        found = self._matches()
        q = self._search.text().strip()
        # The ghost mirrors the first match, exactly like the tag search:
        # painted, never inserted, so typing is never fought with.
        if q and found and found[0].name.casefold().startswith(q.casefold()) \
                and len(found[0].name) > len(q):
            self._search.set_ghost(found[0].name[len(q):])
        else:
            self._search.set_ghost("")
        # Paged rather than cut off at a fixed 200: a library past that lost
        # its tail with nothing said, and the rows here are cheap enough that
        # the only reason to limit them is how far anyone wants to scroll.
        per_page = page_size(SCOPE_CHEATS_GAMES)
        pages = max(1, (len(found) + per_page - 1) // per_page)
        self._games_page = max(0, min(self._games_page, pages - 1))
        start = self._games_page * per_page
        self._games_page_lbl.setText(t("cheats.page_of_games",
                                       page=self._games_page + 1,
                                       pages=pages, total=len(found)))
        self._fit_page_label(self._games_page_lbl)
        self._games_first.setEnabled(self._games_page > 0)
        self._games_prev.setEnabled(self._games_page > 0)
        self._games_next.setEnabled(self._games_page < pages - 1)
        self._games_last.setEnabled(self._games_page < pages - 1)
        if not found:
            self._cancel_row_insert()
            self._add_note(self._games_col, t("cheats.no_games"))
            return
        from core.engines.game_engine import engine_for_game, engine_display
        jobs = []
        for g in found[start:start + per_page]:
            def _build(g=g):
                n = len(g.save_paths or [])
                # engine_for_game, not the raw stored field: it falls back to
                # detecting off the exe on disk when nothing was saved yet —
                # the same live check _open_game (below) and the library page
                # already do, so a game the library shows an engine for
                # doesn't turn up "Unknown" here just because nothing was
                # ever written to entry.engine.
                detected_eng = engine_for_game(g)
                # Same "Unknown" placeholder the Add/Edit Game engine field
                # shows when empty — a blank engine used to mean nothing was
                # written here at all, as if the row had no opinion on it.
                eng = engine_display(detected_eng) if detected_eng else t("common.unknown")
                row = _Row(g.name, t("cheats.n_paths", count=n) if n else
                           t("cheats.no_paths"), engine=eng)
                row.clicked.connect(lambda e=g: self._open_game(e))
                return self._games_col, row
            jobs.append(_build)
        self._begin_async_rows(jobs)


    def _accept_ghost(self):
        self._games_search_timer.stop()      # opening a game: nothing left to re-list
        found = self._matches()
        if found:
            self._open_game(found[0])

    # ── Step 2: the game's saves ─────────────────────────────────────────────

    def open_for_game(self, game_id: str) -> bool:
        """Jump straight to a game — the library's context menu and the
        in-game shortcut both land here."""
        entry = get_library().get_by_id(game_id)
        if entry is None:
            return False
        self._open_game(entry)
        return True

    def ensure_loaded(self):
        """Kick initial load when user navigates to CheatsPage."""
        self.on_page_enter()

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, "_pending_initial_load", False):
            self.on_page_enter()

    def on_page_enter(self):
        """First visit fills the pick list; later visits keep the last step
        — except a loaded document is re-validated against disk here first.

        The file behind it can change from OUTSIDE this page entirely (the
        Backups page restoring the whole save folder, cloud sync pulling a
        different version, the game's own autosave, or this page's OWN hold
        loop having been quietly re-applying values the whole time — see
        SaveHold) while this tab was not the active one, and nothing else
        on this page would ever notice: _open_editor's own staleness check
        only runs when a file is explicitly clicked again, not when this
        tab simply regains focus — so returning to a save already open in
        STEP_EDIT could otherwise go on showing values from before whatever
        changed it, indefinitely.

        Refreshed IN PLACE (via _open_editor on the same path) rather than
        dropped back to the save list — a stale view is still wrong, but
        losing your place every time you glance at another tab is its own
        kind of broken. _open_editor always clears _held/_hold_armed for
        what is, from its own point of view, an ordinary re-open; those are
        restored right after so a lock already armed before you left keeps
        being shown as held, and _hold_watch resumes checking on its own
        usual schedule (see _watch_hold_game) instead of silently going
        quiet until the next manual Apply.
        """
        if (self._doc is not None and self._loaded_path is not None
                and self._stack.currentIndex() == self.STEP_EDIT):
            sig = _file_sig(self._loaded_path)
            if sig is None or sig != self._loaded_sig:
                self._reload_keeping_holds()
                return
        if self._entry is not None or self._stack.currentIndex() != self.STEP_PICK:
            return
        QTimer.singleShot(0, self._enter_after_paint)

    def _reload_keeping_holds(self):
        """Open the loaded save again from disk without losing the lock marks.

        _open_editor always clears _held/_hold_armed for what is, from its own
        point of view, an ordinary re-open; they are put back right after, so
        a lock armed before the reload keeps being shown as held and
        _hold_watch resumes on its usual schedule. Unapplied edits are dropped
        (_open_editor empties _pending): their paths point into a document
        that is no longer the file's.
        """
        held_snapshot = dict(self._held)
        armed_snapshot = self._hold_armed
        # Not a no-op open even if the signature happens to match (a save past
        # the hashing limit is compared by mtime and size alone): the caller
        # has already decided the file is not what is on screen.
        self._loaded_sig = None
        self._open_editor(self._loaded_path)
        self._held = held_snapshot
        self._hold_armed = armed_snapshot
        if self._held and self._hold_armed:
            self._hold_watch.start()

    def _confirm_reload_after_outside_write(self) -> bool:
        """Tell the person the save was rewritten under the editor, and ask
        whether to reload it. True when they chose to."""
        from PySide6.QtWidgets import QMessageBox
        from ui.modal_helpers import question_window_modal
        reply = question_window_modal(
            self, t("cheats.title"),
            t("cheats.changed_on_disk", name=Path(self._loaded_path).name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            {QMessageBox.StandardButton.Yes: t("cheats.changed_reload")},
        )
        return reply == QMessageBox.StandardButton.Yes

    def _busy_holding_in_game(self) -> bool:
        """The one condition that must never lose a loaded document: the game
        is running AND a hold is actively re-applying values into it."""
        return bool(self._playing() and self._hold is not None
                    and self._hold.is_running())

    def has_loaded_document(self) -> bool:
        """A save is open in the editor (asked by the memory sweep — see
        MainWindow._release_idle_documents)."""
        return self._doc is not None

    def in_use(self) -> bool:
        """Someone is working here: a save open, or a load they are waiting
        on (shelved or not). A page in this state is never wiped from under
        them just because a game started or exited."""
        return (self._doc is not None
                or getattr(self, "_save_load_busy", None) is not None
                or self._stack.currentIndex() == self.STEP_EDIT)

    def _reset_idle_save_timer(self):
        """(Re)start the idle release countdown when a document is loaded and
        no hold is running against a live game."""
        if getattr(self, "_doc", None) is not None and not self._busy_holding_in_game():
            from core.concurrency import idle_document_release_s
            self._idle_save_timer.setInterval(idle_document_release_s() * 1000)
            self._idle_save_timer.start()
        else:
            self._idle_save_timer.stop()

    def release_idle_document(self) -> bool:
        """Let go of the loaded save now, if it is safe to. True if released.

        Public so the background memory sweep can ask for it when the machine
        is genuinely short of RAM, instead of waiting out the countdown — a
        loaded save is the largest thing this page holds by choice (the
        original bytes plus the parsed structure). Same guard as the timer,
        so pressure can never take a document a running hold is writing to.
        """
        if getattr(self, "_doc", None) is None or self._busy_holding_in_game():
            return False
        self._on_idle_save_timeout()
        return True

    def _on_idle_save_timeout(self):
        """Release the loaded save document from RAM once it has gone
        untouched for the tier's idle window and no hold is running."""
        is_actively_holding_in_game = self._busy_holding_in_game()
        if getattr(self, "_doc", None) is not None and not is_actively_holding_in_game:
            logger.info("CheatsPage: idle window reached outside active game, releasing save document from memory.")
            self._cancel_row_insert()
            self._stop_hold()
            self._hold_watch.stop()
            self._doc = None
            self._links = self._links_doc = None
            self._drop_names()
            self._drop_jump_back()
            self._pending.clear()
            self._editors.clear()
            self._clear(self._fields_col)
            if self._entry is not None:
                self.show_step(self.STEP_SAVES)
            else:
                self.show_step(self.STEP_PICK)
            try:
                from ui.helpers import trim_process_memory
                trim_process_memory()
            except Exception:
                pass

    def on_page_leave(self):
        """Clean up in-flight pumps and active holds when user switches to another tab.
        Shelved save-loads in the sidebar continue running uninterrupted."""
        self._cancel_row_insert()
        self._stop_hold()
        self._hold_watch.stop()
        self._reset_idle_save_timer()
        busy = getattr(self, "_save_load_busy", None)
        is_shelved = busy is not None and getattr(busy, "_shelved", False)
        if not is_shelved:
            worker = getattr(self, "_save_load_worker", None)
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:
                    pass
                self._save_load_worker = None
            self._stop_deferred_busy()

    def wipe_and_reload(self):
        """Wipe save editor state and prune old save structures from memory."""
        self._cancel_row_insert()
        self._stop_hold()
        self._hold_watch.stop()
        self._doc = None
        self._loaded_path = None
        self._loaded_sig = None
        self._drop_names()
        self._pending.clear()
        self._held.clear()
        self._editors.clear()
        self._all_files.clear()
        self._files.clear()
        self._entry = None
        self._loose = None
        # Hard reset (deep idle / switching games — see this method's own
        # docstring): even a deliberately-shelved load should not survive
        # this one, unlike _go_back's ordinary "the person navigated away".
        self._abandon_in_flight_save_load(respect_shelved=False)
        self._close_load_notice()
        if hasattr(self, "_folder_combo"):
            self._folder_combo.blockSignals(True)
            self._folder_combo.clear()
            self._folder_combo.blockSignals(False)
        if hasattr(self, "_group_combo"):
            self._group_combo.blockSignals(True)
            self._group_combo.clear()
            self._group_combo.blockSignals(False)
        self._clear(self._games_col)
        self._clear(self._restore_col)
        self._clear(self._files_col)
        self._clear(self._fields_col)
        self._restore_items = []
        self._restore_page = 0
        self._saves_stale = False
        self._pending_initial_load = True
        self.show_step(self.STEP_PICK, refresh_pick=False)
        if self.isVisible():
            self.on_page_enter()

    def _enter_after_paint(self):
        if self._entry is not None or self._stack.currentIndex() != self.STEP_PICK:
            return
        self._pending_initial_load = False
        try:
            from core.monitor import get_monitor
            playing = get_monitor().currently_playing()
        except Exception as e:
            logger.debug(f"Could not read the running game: {e}")
            playing = []
        if playing:
            self._open_game(playing[0])
        else:
            self._refresh_games()


    def _open_game(self, entry):
        self._entry = entry
        self._loose = None
        from core.engines.game_engine import engine_for_game, label as engine_label
        eng = engine_label(engine_for_game(entry))
        self._show_saves(_save_files(entry),
                         t("cheats.pick_save_engine", engine=eng) if eng
                         else t("cheats.pick_save_hint"))

    def _show_loose(self, path: Path):
        """The saves screen for one file that came in on its own.

        Worth having rather than sending the back arrow straight to the game
        list: this is where the copies SaveSync kept of that file live, and
        without it an edit made to a loose save could not be undone.
        """
        self._entry = None
        self._loose = Path(path)
        self._show_saves([self._loose], t("cheats.pick_save_hint"))

    def _show_saves(self, files, subtitle: str):
        self._doc = None
        self._all_files = list(files)
        self._files = list(files)
        self._file_page = 0
        self._saves_subtitle = subtitle
        self._saves_stale = False
        self.show_step(self.STEP_SAVES)
        self._subtitle.setText(subtitle)
        self._fill_folders()
        # Arriving here is what applies the copy rules — "delete after N days"
        # has to hold for a save nobody has edited since, and writing is the
        # only other moment they run. Once per visit, not once per page turn:
        # paging back and forth is not a reason to go over the disk again.
        for f in self._files[:page_size(SCOPE_CHEATS_SAVES)]:
            prune_backups(f)
        self._refresh_kept_summary()
        self._render_saves_page()

    def _fill_folders(self):
        """Offer the folders these saves came from, in the order they appear.

        Only when there is more than one: a single folder makes the choice
        meaningless, and a control with one option in it is furniture.
        """
        combo = self._folder_combo
        folders = list(dict.fromkeys(str(f.parent) for f in self._all_files))
        combo.blockSignals(True)
        combo.clear()
        if len(folders) > 1:
            counts = {}
            for f in self._all_files:
                counts[str(f.parent)] = counts.get(str(f.parent), 0) + 1
            combo.addItem(t("cheats.all_folders"), "")
            names = _short_labels(folders)
            for where in folders:
                combo.addItem(
                    f"{names[where]} · "
                    f"{t('cheats.n_saves_in', count=counts[where])}", where)
                combo.setItemData(combo.count() - 1, where,
                                  Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(0)
        combo.blockSignals(False)
        combo.setVisible(len(folders) > 1)

    def _apply_folder(self):
        """Narrow the list to one folder, or widen it back to all of them."""
        where = self._folder_combo.currentData()
        self._files = ([f for f in self._all_files if str(f.parent) == where]
                       if where else list(self._all_files))
        self._file_page = 0
        self._render_saves_page()

    def _on_saves_page_size_changed(self, _size: int):
        self._file_page = 0
        self._render_saves_page()

    def _render_saves_page(self):
        with guarded_render(SCOPE_CHEATS_SAVES):
            self._render_saves_page_inner()

    def _render_saves_page_inner(self):
        """One page of the save list.

        Rows insert in QTimer chunks (library-style) so switching into this
        step never freezes on a long page. The kept copies are not listed
        here — see _open_restore_panel.
        """
        self._clear(self._files_col)
        files = self._files
        per_page = page_size(SCOPE_CHEATS_SAVES)
        pages = max(1, (len(files) + per_page - 1) // per_page)
        self._file_page = max(0, min(self._file_page, pages - 1))
        start = self._file_page * per_page
        shown = files[start:start + per_page]

        self._file_page_lbl.setText(t("cheats.page_of_saves",
                                      page=self._file_page + 1,
                                      pages=pages, total=len(files)))
        self._fit_page_label(self._file_page_lbl)
        self._file_first.setEnabled(self._file_page > 0)
        self._file_prev.setEnabled(self._file_page > 0)
        self._file_next.setEnabled(self._file_page < pages - 1)
        self._file_last.setEnabled(self._file_page < pages - 1)

        jobs = []
        if not files:
            no_paths = self._entry is not None and not (self._entry.save_paths
                                                        or [])
            note = t("cheats.no_paths_yet" if no_paths else "cheats.no_saves")

            def _empty_files(note=note):
                lbl = QLabel(note)
                lbl.setObjectName("empty_hint")
                lbl.setWordWrap(True)
                return self._files_col, lbl

            jobs.append(_empty_files)
        else:
            show_where = len({f.parent for f in files}) > 1
            for f in shown:
                def _file_row(f=f, show_where=show_where):
                    known = describe(f)
                    detail = known or f.suffix.lower().lstrip(".") or ""
                    row = _Row(f.name, detail,
                               str(f.parent) if show_where else "")
                    row.setToolTip(f"{f.name}\n{f}")
                    row.clicked.connect(lambda p=f: self._open_editor(p))
                    return self._files_col, row
                jobs.append(_file_row)

        self._begin_async_rows(jobs)

    def _step_saves(self, delta: int):
        self._file_page += delta
        self._render_saves_page()

    def _jump_saves(self, index: int):
        self._file_page = index if index >= 0 else 1 << 30
        self._render_saves_page()

    # ── Step 2b: the kept copies ─────────────────────────────────────────────

    _STAMP_FMT = "%d/%m/%Y %H:%M"

    def _collect_restore_items(self) -> list:
        """Every copy kept of every save in the list, newest KEPT first.

        Reads the whole list, not just the page on show: the panel is the one
        place to find a copy, so it cannot be limited to the saves that
        happen to be on screen. The cost is a look in one folder per save —
        most of which do not exist (nothing was ever edited) and answer at
        once.
        """
        items = []
        for f in self._all_files:
            for copy, modified in list_backups(f):
                items.append((backup_taken_at(copy), modified, copy, f,
                              backup_kind(copy)))
        items.sort(key=lambda it: it[0], reverse=True)
        self._restore_items = items
        return items

    def _refresh_kept_summary(self, rescan: bool = True):
        """The one line on the saves step: how many copies, and the way in.

        *rescan* False when the caller has just read the copies itself.
        """
        if rescan:
            self._collect_restore_items()
        n = len(self._restore_items)
        self._kept_summary.setText(
            t("cheats.kept_summary", count=n) if n else t("cheats.no_kept"))
        self._restore_open_btn.setVisible(n > 0)

    def _open_restore_panel(self):
        self._restore_page = 0
        self._collect_restore_items()
        self._fill_restore_files()
        self.show_step(self.STEP_RESTORE)
        self._subtitle.setText(t("cheats.restore_subtitle"))
        self._render_restore_page()

    def _fill_restore_files(self, keep: str = ""):
        """Offer the saves that have copies, when more than one does.

        *keep* is the file that was selected before a refresh, so restoring or
        deleting a copy does not throw the person back to "all files".
        """
        combo = self._restore_file_combo
        counts = {}
        for it in self._restore_items:
            counts[str(it[3])] = counts.get(str(it[3]), 0) + 1
        combo.blockSignals(True)
        combo.clear()
        if len(counts) > 1:
            combo.addItem(t("cheats.all_files"), "")
            for where, n in counts.items():
                name = Path(where).name
                combo.addItem(f"{name} · {t('cheats.n_copies_of', count=n)}", where)
                combo.setItemData(combo.count() - 1, where,
                                  Qt.ItemDataRole.ToolTipRole)
            idx = combo.findData(keep) if keep else 0
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)
        combo.setVisible(len(counts) > 1)

    def _apply_restore_filter(self):
        self._restore_page = 0
        self._render_restore_page()

    def _render_restore_page(self):
        with guarded_render(SCOPE_CHEATS_SAVES):
            self._render_restore_page_inner()

    def _render_restore_page_inner(self):
        self._clear(self._restore_col)
        where = self._restore_file_combo.currentData()
        view = [it for it in self._restore_items
                if not where or str(it[3]) == where]
        per_page = page_size(SCOPE_CHEATS_SAVES)
        pages = max(1, (len(view) + per_page - 1) // per_page)
        self._restore_page = max(0, min(self._restore_page, pages - 1))
        start = self._restore_page * per_page
        shown = view[start:start + per_page]

        self._restore_page_lbl.setText(t("cheats.page_of_copies",
                                         page=self._restore_page + 1,
                                         pages=pages, total=len(view)))
        self._fit_page_label(self._restore_page_lbl)
        self._restore_first.setEnabled(self._restore_page > 0)
        self._restore_prev.setEnabled(self._restore_page > 0)
        self._restore_next.setEnabled(self._restore_page < pages - 1)
        self._restore_last.setEnabled(self._restore_page < pages - 1)

        if not view:
            def _empty(note=t("cheats.no_kept")):
                lbl = QLabel(note)
                lbl.setObjectName("empty_hint")
                lbl.setWordWrap(True)
                return self._restore_col, lbl
            self._begin_async_rows([_empty])
            return

        show_folder = len({str(it[3].parent) for it in view}) > 1
        jobs = []
        for it in shown:
            def _copy_row(it=it, show_folder=show_folder):
                kept_at, modified, copy, target, kind = it
                tag = t("cheats.tag_pre_restore" if kind == KIND_PRE_RESTORE
                        else "cheats.tag_before_edit")
                kept = t("cheats.kept_at", when=kept_at.strftime(self._STAMP_FMT))
                row = _Row(target.name, modified.strftime(self._STAMP_FMT),
                           f"{kept} · {target.parent}" if show_folder else kept,
                           engine=tag)
                row.setToolTip(f"{copy}\n{t('cheats.copy_state_tip')}")
                row.add_button(
                    t("cheats.restore"),
                    lambda _=False, c=copy, tg=target, w=modified:
                        self._restore(c, tg, w))
                row.add_icon_button(
                    "🗑", t("cheats.delete_kept"),
                    lambda _=False, c=copy, w=modified: self._delete_kept(c, w))
                return self._restore_col, row
            jobs.append(_copy_row)
        self._begin_async_rows(jobs)

    def _step_restore(self, delta: int):
        self._restore_page += delta
        self._render_restore_page()

    def _jump_restore(self, index: int):
        self._restore_page = index if index >= 0 else 1 << 30
        self._render_restore_page()

    def _refresh_restore_panel(self):
        """Read the copies again and redraw, staying on the same file."""
        keep = self._restore_file_combo.currentData() or ""
        self._collect_restore_items()
        self._fill_restore_files(keep)
        self._render_restore_page()
        self._refresh_kept_summary(rescan=False)

    def _restore(self, copy: Path, target: Path, when=None):
        from PySide6.QtWidgets import QMessageBox
        from ui.modal_helpers import question_window_modal
        when_str = when.strftime(self._STAMP_FMT) if when else copy.name
        reply = question_window_modal(
            self, t("cheats.title"),
            t("cheats.restore_confirm", name=target.name, when=when_str),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            restore_backup(copy, target)
        except SaveEditorError as e:
            warning_window_modal(self, t("cheats.title"), explain(e))
            return
        except OSError as e:
            logger.error(f"Restore failed for {target.name}: {e}")
            warning_window_modal(self, t("cheats.title"),
                                 t("cheats.write_failed", error=str(e)))
            return
        # Drop any document held for this file: the bytes on disk just changed
        # under it, and the editor must reopen from the restored file rather
        # than redisplay what was in memory before the restore.
        if getattr(self, "_loaded_path", None) == Path(target).resolve():
            self._doc = None
            self._loaded_path = None
            self._loaded_sig = None
            self._drop_names()
        # Stay on the panel: the file as it stood before this restore is now
        # the first row of the list, tagged, one click from undoing it. The
        # save list behind it is read again on the way back.
        self._saves_stale = True
        self._subtitle.setText(t("cheats.restored", name=target.name))
        self._refresh_restore_panel()

    def _delete_kept(self, copy: Path, when):
        from PySide6.QtWidgets import QMessageBox
        from ui.modal_helpers import question_window_modal
        reply = question_window_modal(
            self, t("cheats.title"),
            t("cheats.delete_kept_question", when=when.strftime(self._STAMP_FMT)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_backup(copy)
        except SaveEditorError as e:
            warning_window_modal(self, t("cheats.title"), explain(e))
            return
        self._subtitle.setText(t("cheats.deleted_kept"))
        self._refresh_restore_panel()

    # ── Step 3: the editor ───────────────────────────────────────────────────

    def _game_dir(self):
        """Where this game is installed, when that is known.

        A save does not always live with its game — Unity writes them under
        the user's profile — and one format has to look in the game's own
        files to open the save at all. Without a library entry (a loose
        save), the save's OWN folder still works as a starting point:
        detect_engine walks UP from whatever it is given (see
        core.engines.game_engine.detect_engine), so a save kept inside or
        near the install folder is found the same way a library game's exe
        would find it — engine detection is not exclusive to the library.
        """
        exe = getattr(self._entry, "exe_path", "") if self._entry else ""
        anchor = exe or (str(self._loose) if self._loose else "")
        if not anchor:
            return None
        try:
            parent = Path(anchor).parent
            return parent if parent.is_dir() else None
        except (OSError, ValueError):
            return None

    def _playing(self) -> str:
        """The name of the game this save belongs to, if it is running now.

        A running game holds its own copy of the state in memory: an edit
        made underneath it is not seen until the save is loaded, and is
        written over the moment the game saves again. Worth saying, and only
        worth saying when it is actually true of THIS game.
        """
        try:
            from core.monitor import get_monitor
            running = get_monitor().currently_playing()
        except Exception as e:
            logger.debug(f"Could not read the running games: {e}")
            return ""
        if self._entry is not None:
            return next((g.name for g in running if g.id == self._entry.id), "")
        # A save opened on its own belongs to whichever running game keeps it.
        if self._loose is None:
            return ""
        try:
            here = self._loose.resolve()
        except OSError:
            return ""
        for g in running:
            for raw in (g.save_paths or []):
                try:
                    root = Path(raw).resolve()
                except OSError:
                    continue
                if here == root or root in here.parents:
                    return g.name
        return ""

    def _abandon_in_flight_save_load(self, respect_shelved: bool = True):
        """Cancel any save load still in flight and make sure it can never
        act again, even after this call returns.

        ``worker.cancel()`` is cooperative, not immediate — the docstring
        on ``_SaveLoadWorker.cancel`` is explicit that a search can still
        be mid-round for a couple more seconds — so its ``finished``
        signal WILL still fire later. Without bumping ``_save_load_gen``
        here too, that late arrival passes ``_on_save_load_finished``'s
        own staleness check (which compares against exactly this counter)
        and is treated as a normal, current completion: it overwrites
        ``self._doc`` and forces ``show_step(STEP_EDIT)`` again, for
        whatever page the person navigated to in the meantime. That is
        the exact shape of a real bug this method exists to close: back
        out of the editor while a load is still running, land wherever
        "back" was supposed to go, and get yanked into a half-populated
        editor a moment later because the abandoned load finished after
        all. Every caller that leaves STEP_EDIT (or wipes the page's
        state outright) needs this, not just the one that starts a new
        load — see ``_go_back`` and ``wipe_and_reload``.

        *respect_shelved*: a load put in the sidebar (``BusyOverlay``'s
        shelvable mode) is DELIBERATELY left running so the rest of the
        app stays usable while it finishes — that is the entire point of
        shelving, and leaving the editor page is not supposed to cancel
        it. True (the default — right for ``_go_back``, an ordinary
        "the person navigated away") leaves a shelved load completely
        alone: worker, overlay and generation counter untouched, so
        ``_on_save_load_finished`` still treats its eventual arrival as
        current and does what shelved completion already correctly does
        (updates the sidebar notice, does not force ``STEP_EDIT`` — see
        that method's own ``shelved`` handling). False is for an actual
        hard reset (``wipe_and_reload``, run on deep idle / switching
        games) where even a shelved load should not survive.
        """
        busy = getattr(self, "_save_load_busy", None)
        if respect_shelved and busy is not None and getattr(busy, "_shelved", False):
            return
        worker = getattr(self, "_save_load_worker", None)
        if worker is not None:
            try:
                worker.cancel()
            except Exception:
                pass
            self._save_load_worker = None
        if busy is not None:
            try:
                busy.close_overlay()
            except Exception:
                pass
            self._save_load_busy = None
        self._save_load_gen = getattr(self, "_save_load_gen", 0) + 1

    def _open_editor(self, path: Path, forced_engine: str = "", full_sweep: bool = False,
                     try_recipes: bool = False):
        resolved_path = Path(path).resolve()
        # Fast path: if the document for this exact save file is already in memory
        # and has not been modified externally, display it immediately without reloading!
        # Skipped for a forced-engine/full-sweep/recipe retry — that fast path
        # would just hand back the same state instead of trying again.
        # (The file is read and hashed only when the answer can be yes: for any other
        # save it was a whole read of the file on this thread, before anything showed.)
        same_doc = (not forced_engine and not full_sweep and not try_recipes
                    and self._doc is not None
                    and getattr(self, "_loaded_path", None) == resolved_path)
        sig = _file_sig(resolved_path) if same_doc else None
        if (same_doc
                and sig is not None  # unreadable (locked mid-write): always reload
                and getattr(self, "_loaded_sig", None) == sig):
            # Same bytes as the document in memory — but anything the person
            # typed and never applied belongs to the last visit, not this one.
            self._close_load_notice()
            self._pending = {}
            self._pending_adds = []
            self._page = 0
            self._apply_doc_header(resolved_path)
            self._reset_filters()
            self._render_page()
            self.show_step(self.STEP_EDIT)
            # A load that finished in the sidebar and is opened from the list
            # lands here, not in _on_save_load_finished: its question about
            # the game's names has not been asked yet.
            self._sync_names_btn()
            QTimer.singleShot(0, lambda d=self._doc: self._maybe_offer_names(d))
            return

        # If a DIFFERENT save file was open previously, purge old structures/AST from memory
        if getattr(self, "_loaded_path", None) != resolved_path:
            self._doc = None
            self._loaded_path = None
            self._loaded_sig = None
            # (and the kept-copies rules are applied once it is open, by the load's own thread: see
            # _SaveLoadWorker.run - not here, where it held the page before the sheet could be shown)
            self._prune_after_load = True

        # Not respect_shelved: this is about to become the tracked worker
        # and overlay regardless (both fields are about to be overwritten
        # below), so a shelved load left alone here would just be orphaned
        # under a gen this new load is about to reuse — see
        # _abandon_in_flight_save_load's own docstring. Starting a genuinely
        # new load always needs a fresh generation of its own.
        self._abandon_in_flight_save_load(respect_shelved=False)
        gen = self._save_load_gen

        # Enter the edit step immediately so the page never feels frozen,
        # then open the save on the next event-loop turn.
        self._cancel_row_insert()
        self._stop_hold()
        self._hold_watch.stop()
        self._pending = {}
        self._pending_adds = []
        self._held = {}
        self._hold_armed = False
        self._page = 0
        self._doc = None
        self._loaded_path = None
        self._loaded_sig = None
        # A previous shelved load may still be showing its "Loaded" notice —
        # a fresh open starts clean.
        self._close_load_notice()
        self._subtitle.setText(t("common.please_wait"))
        self._edit_hint.setText("")
        self._recipe_retry_btn.setVisible(False)
        self._drop_names()
        self._save_btn.setEnabled(False)
        self._reset_filters()
        self._group_combo.blockSignals(True)
        self._group_combo.clear()
        self._group_combo.blockSignals(False)
        self.show_step(self.STEP_EDIT)
        self._stuck_ticks = 0
        self._load_watch.start()
        QTimer.singleShot(0, lambda p=resolved_path, g=gen:
                          self._open_editor_body(p, g, forced_engine, full_sweep, try_recipes))

    def _retry_with_recipes(self):
        """The read-only escalation: "this file was read, but SaveSync
        isn't sure it's safe to write back — try to break its obfuscation?"
        — see cheats.try_recipes_readonly, shown only over a read-only
        reading. Reuses the exact same load path the unsupported-file
        menu's own recipe item does, so both escalations share one code
        path end to end (see open_save's try_recipes contract)."""
        path = getattr(self, "_loaded_path", None)
        if path is None:
            return
        self._open_editor(path, full_sweep=True, try_recipes=True)

    def _show_unsupported_dialog(self, path: Path, message: str):
        """The "not a save format SaveSync can read" notice, with its manual
        escape hatch attached to its OWN button rather than chained after a
        second, disconnected popup — a QMessageBox has to close on any
        button click before anything else can show, which is exactly what
        made "Open as…" feel like two unrelated dialogs instead of one menu
        opening off the button that offers it. Same icon-and-text layout a
        QMessageBox uses, just a plain QDialog underneath so "Open as…" can
        pop its QMenu straight from itself while the notice is still up.
        """
        from PySide6.QtWidgets import QStyle

        dlg = QDialog(self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(t("cheats.title"))
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(20, 20, 20, 16)
        outer.setSpacing(16)

        body = QHBoxLayout()
        body.setSpacing(16)
        icon_lbl = QLabel()
        icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
        icon_px = scaled(32, self)
        icon_lbl.setPixmap(icon.pixmap(icon_px, icon_px))
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignTop)
        body.addWidget(icon_lbl, 0)
        lbl = QLabel(message)
        lbl.setWordWrap(True)
        lbl.setMinimumWidth(scaled(340, self))
        lbl.setMaximumWidth(scaled(420, self))
        body.addWidget(lbl, 1)
        outer.addLayout(body)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        open_btn = QPushButton(t("cheats.open_as"))
        open_btn.setMinimumWidth(scaled(90, self))
        open_btn.clicked.connect(
            lambda: self._exec_unsupported_menu(path, open_btn, dlg))
        btn_row.addWidget(open_btn)
        ok_btn = QPushButton(t("common.ok"))
        ok_btn.setMinimumWidth(scaled(90, self))
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(ok_btn)
        outer.addLayout(btn_row)

        dlg.exec()

    def _exec_unsupported_menu(self, path: Path, anchor_btn, dlg):
        """Both ways forward, in one menu anchored right under the "Open
        as…" button that raised it: check the few readers the automatic
        pass leaves out for cost, or name the engine directly and skip
        guessing. Picking either closes the notice dialog and retries."""
        from PySide6.QtWidgets import QMenu
        from core.engines.game_engine import known_engines, label as engine_label

        def _pick(retry):
            dlg.accept()
            retry()

        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu{{background:{palette('bg_card')};color:{palette('text')};"
            f"border:1px solid {palette('border_hover')};border-radius:6px;padding:4px;}}"
            f"QMenu::item{{padding:5px 14px;border-radius:4px;font-size:{scaled(11, self)}px;}}"
            f"QMenu::item:selected{{background:{palette('accent')};color:{palette('accent_text')};}}"
        )
        menu.addAction(
            t("cheats.try_full_sweep"),
            lambda checked=False, p=path: _pick(
                lambda: self._open_editor(p, full_sweep=True)))
        menu.addAction(
            t("cheats.try_recipes"),
            lambda checked=False, p=path: _pick(
                lambda: self._open_editor(p, full_sweep=True, try_recipes=True)))
        menu.addSeparator()
        for eng in known_engines():
            menu.addAction(
                engine_label(eng) or eng,
                lambda checked=False, e=eng, p=path: _pick(
                    lambda: self._open_editor(p, forced_engine=e)))
        menu.exec(anchor_btn.mapToGlobal(anchor_btn.rect().bottomLeft()))

    def _open_editor_body(self, path: Path, gen: int = 0, forced_engine: str = "",
                          full_sweep: bool = False, try_recipes: bool = False):
        if gen != getattr(self, "_save_load_gen", 0):
            return
        try:
            self._start_save_load(path, gen, forced_engine, full_sweep, try_recipes)
        except Exception:
            # Runs off a timer, where an exception is swallowed — and the
            # please-wait sheet, already up, would then count seconds for a
            # load that never started, with buttons wired to nothing.
            logger.exception(f"Save editor: could not start loading {Path(path).name}")
            self._abandon_in_flight_save_load(respect_shelved=False)
            self._close_stray_sheets()
            self._leave_empty_editor()

    def _close_stray_sheets(self, keep=None):
        """Take down every please-wait sheet over this page except *keep*. A
        sheet nobody is tracking has no worker behind it and buttons that act
        on nothing: whatever it was for is gone."""
        from ui.widgets.busy_overlay import BusyOverlay
        for sheet in self.findChildren(BusyOverlay):
            if sheet is keep:
                continue
            try:
                sheet.close_overlay()
            except RuntimeError:
                pass

    def _leave_empty_editor(self):
        """Back out of an editor that has nothing in it, to the list the person
        came from."""
        self._doc = None
        self._load_watch.stop()
        self._stuck_ticks = 0
        self.show_step(self.STEP_SAVES if getattr(self, "_files", None)
                       else self.STEP_PICK)

    def _check_load_alive(self):
        """Once a second while an open is in progress: an editor with no save in
        it and no worker running for it, for three ticks running, is stuck — the
        person would sit on "please wait" with nothing coming. Whatever went
        wrong (the worker never started, its result was lost), they are handed
        back to the list and the log says so."""
        if self._stack.currentIndex() != self.STEP_EDIT or self._doc is not None:
            self._load_watch.stop()
            self._stuck_ticks = 0
            return
        worker = getattr(self, "_save_load_worker", None)
        if worker is not None and worker.isRunning():
            self._stuck_ticks = 0
            return
        self._stuck_ticks += 1
        if self._stuck_ticks < 3:
            return           # a result already on its way lands well inside this
        logger.warning("Save editor: an open is on screen but nothing is loading "
                       "for it — returning to the list")
        self._abandon_in_flight_save_load(respect_shelved=False)
        self._close_stray_sheets()
        self._leave_empty_editor()

    def _start_save_load(self, path: Path, gen: int, forced_engine: str,
                         full_sweep: bool, try_recipes: bool):
        # Only one open is ever legitimate at this point: anything already
        # over the page is left over from one that no longer is.
        self._close_stray_sheets()

        from ui.widgets.busy_overlay import BusyOverlay
        overlay = BusyOverlay(self, t("common.please_wait"), shelvable=True)
        overlay._reveal_after_s = 0
        # Registered BEFORE it is shown: reveal() pumps the event loop, and
        # whatever runs inside that pass (a game launching or exiting wipes
        # this page via wipe_and_reload) can only close a sheet it can find.
        # A sheet registered afterwards was invisible to it, and outlived the
        # wipe that should have taken it down.
        self._save_load_busy = overlay
        overlay.reveal()
        if gen != getattr(self, "_save_load_gen", 0):
            # The page was reset while the sheet was being shown — nothing is
            # left to load for, and no worker was ever started.
            if getattr(self, "_save_load_busy", None) is overlay:
                self._save_load_busy = None
            try:
                overlay.close_overlay()
            except Exception:
                pass
            return
        # Most opens land in a second or two even for a format whose unlock
        # can, in the worst case, search (Wolf LZ4's seed formula, a quick
        # Easy Save 3 / Unreal key hit) — the generic "please wait" covers
        # that. Past _DECRYPT_HINT_AFTER_S, this is very likely the actual
        # expensive path (formula miss + brute force, unpacking a game's
        # archives, scanning a binary for a key), which can run minutes —
        # worth saying so explicitly rather than leaving the same one-line
        # message sitting there unchanged. See _on_save_load_progress.
        overlay._decrypt_hint_shown = False

        # An explicit "open as..." choice wins over everything else — the
        # user is answering the question auto-detection couldn't. Otherwise
        # the library's own answer, when there is one — see open_save()'s
        # docstring: trusted over re-detecting it from game_dir, which is
        # what left a game the library already knew the engine for opening
        # its own saves as "unsupported".
        # (An engine not on record is worked out by the worker, from the game's folder: never on this thread.)
        known_engine = forced_engine or (getattr(self._entry, "engine", "") or "").strip()
        prune_after = bool(self.__dict__.pop("_prune_after_load", False))
        worker = _SaveLoadWorker(path, self._game_dir(), self, engine=known_engine,
                                 full_sweep=full_sweep, try_recipes=try_recipes,
                                 entry=None if known_engine else self._entry, prune_after=prune_after,
                                 more=(hasattr(self, "_more_check") and self._more_check.isChecked(),
                                       tuple(self._held)))
        self._save_load_worker = worker
        import time as _time
        worker._t0 = _time.monotonic()
        logger.info(f"Save editor: loading {Path(path).name} "
                    f"(engine={known_engine or 'auto'}, gen={gen})")

        overlay.on_shelve = lambda: self._shelved_load_start(overlay, worker)
        # Registering on_cancel (rather than wiring the button straight to
        # worker.cancel) is what tells the overlay someone else owns
        # closing it — worker.cancel() only asks the search to stop; it can
        # still be mid-round for a couple more seconds, and the overlay now
        # stays up saying so instead of vanishing early (see
        # BusyOverlay._on_cancel). _on_save_load_finished closes it for
        # real once worker.finished actually arrives, cancelled or not.
        overlay.on_cancel = lambda: self._cancel_save_load(worker, overlay, gen)
        worker.progress.connect(lambda el: self._on_save_load_progress(el, overlay))
        worker.finished.connect(
            lambda doc, err, p=path, ov=overlay, wk=worker, g=gen, fe=forced_engine, tr=try_recipes: (
                self._on_save_load_finished(doc, err, p, ov, wk, g, fe, tr)
            ))
        worker.start()

    # How long a cancelled load may keep the sheet up waiting for its worker
    # to confirm. Cooperative cancelling is normally quick; this is the bound
    # for when it is not — a starved or blocked worker must not keep the page
    # covered for good.
    _CANCEL_GRACE_MS = 3000

    def _cancel_save_load(self, worker, overlay, gen: int):
        """Cancel this load, and hand the page back if the worker is slow to
        confirm. The sheet stays up saying "cancelling" for the grace period
        (see BusyOverlay._on_cancel), then the load is abandoned outright: the
        generation moves on, so a late result is ignored, and the saves list
        comes back."""
        try:
            worker.cancel()
        except Exception:
            pass

        def _release():
            if gen != getattr(self, "_save_load_gen", 0):
                return                      # already finished or replaced
            if getattr(self, "_save_load_busy", None) is not overlay:
                return
            logger.warning("Save load did not confirm its cancel in time — "
                           "releasing the page")
            self._abandon_in_flight_save_load(respect_shelved=False)
            self.show_step(self.STEP_SAVES)

        QTimer.singleShot(self._CANCEL_GRACE_MS, _release)

    def _on_save_load_progress(self, elapsed: float, overlay):
        if (overlay is not None and not getattr(overlay, "_decrypt_hint_shown", True)
                and elapsed >= _DECRYPT_HINT_AFTER_S):
            overlay._decrypt_hint_shown = True
            overlay.set_base_text(t("common.please_wait_decrypt"))
        if overlay is not None and not getattr(overlay, "_shelved", False):
            overlay.tick(elapsed)
        elif overlay is not None and getattr(overlay, "_shelved", False):
            self._shelved_load_tick(elapsed)

    def _on_save_load_finished(self, doc, err, path: Path, overlay, worker, gen: int = 0,
                               forced_engine: str = "", try_recipes: bool = False):
        if gen != getattr(self, "_save_load_gen", 0):
            try:
                overlay.close_overlay()
            except Exception:
                pass
            # Only the registrations that are THIS load's: a newer load may
            # already own the fields, and a finished worker / closed sheet
            # left in them is what the next abandon would trip over.
            if getattr(self, "_save_load_worker", None) is worker:
                self._save_load_worker = None
            if getattr(self, "_save_load_busy", None) is overlay:
                self._save_load_busy = None
            return

        shelved = getattr(overlay, "_shelved", False)
        cancelled = getattr(overlay, "_cancelled", False) or getattr(worker, "_is_cancelled", False)
        import time as _time
        logger.info(
            f"Save editor: {Path(path).name} "
            f"{'cancelled' if cancelled else 'failed: ' + str(err) if err is not None else 'loaded'}"
            f" after {_time.monotonic() - getattr(worker, '_t0', _time.monotonic()):.1f}s")
        try:
            overlay.close_overlay()
        except Exception:
            pass
        self._save_load_busy = None
        self._save_load_worker = None
        notice = getattr(self, "_load_notice", None)

        if err is not None or doc is None:
            self._doc = None
            self._loaded_path = None
            self._loaded_sig = None
            if notice is not None:
                notice.hide_cancel()
                notice.finish(
                    t("cheats.loading_cancelled")
                    if cancelled
                    else t("cheats.loading_failed"),
                    hide_after_ms=4000)
            if err is not None and not cancelled and not shelved:
                # "err_unreadable" is the one genuine "nothing recognised
                # this at all" case — the others (empty file, can't read,
                # a KNOWN format SaveSync deliberately won't edit, …) have
                # a specific reason a different engine wouldn't fix, so the
                # offer to try one only makes sense here.
                if getattr(err, "key", "") == "cheats.err_unreadable":
                    self._show_unsupported_dialog(path, explain(err))
                else:
                    warning_window_modal(self, t("cheats.title"), explain(err))
            self.show_step(self.STEP_SAVES)
            return

        # The untouched-file safety copy already happened in the worker
        # thread, BEFORE decompression/detection ever ran (see
        # _SaveLoadWorker.run) — a failure there raised and reached this
        # method through the same err-is-not-None branch above, so doc
        # being non-None here already means a snapshot exists.
        self._doc = doc
        self._loaded_path = path
        # From the bytes the document was parsed from, not a fresh read of the
        # file: see _file_sig.
        self._loaded_sig = _file_sig(path, getattr(doc, "_original", None))
        if not getattr(worker, "more_listed", False):
            self._list_more(doc)
        self._build_links(doc)
        self._names_from_memory(doc)
        # A manual pick or full sweep that worked is worth remembering: the
        # next save from this game should not need the same detour. Only
        # when it actually says something auto-detection didn't already
        # have right — a shared/generic reader (plain JSON, key=value text)
        # names no engine of its own, and re-guessing from that would be a
        # downgrade, not a correction.
        if self._entry is not None:
            from core.save_editor import registry as _fmt_registry
            learned = forced_engine or _fmt_registry.engine_of(type(doc._fmt))
            if learned and learned != (self._entry.engine or ""):
                self._entry.engine = learned
                get_library().update_game(self._entry)
        if notice is not None and shelved:
            notice.hide_cancel()
            notice.finish(t("cheats.loading_done", name=path.name),
                          hide_after_ms=0)
            notice.set_activatable(True)
        self._apply_doc_header(path, try_recipes)
        self._reset_filters()
        self._fill_groups()
        self._render_page()
        self._reset_idle_save_timer()
        self._sync_names_btn()
        if not shelved:
            self.show_step(self.STEP_EDIT)
            # After the editor is up, not before: the question is about rows
            # the person can see. A load finished in the sidebar asks when it
            # is opened instead (on_sidebar_notice_clicked, _open_editor).
            QTimer.singleShot(0, lambda d=doc: self._maybe_offer_names(d))


    def _apply_doc_header(self, path: Path, try_recipes: bool = False):
        """Subtitle, hint and Apply state for the document now on screen."""
        ro = bool(getattr(self._doc, "read_only", False))
        from core.save_editor.recipe_format import RecipeFormat
        is_recipe_doc = isinstance(getattr(self._doc, "_fmt", None), RecipeFormat)
        if ro:
            self._subtitle.setText(t("cheats.editing_read_only",
                                     name=path.name, engine=self._doc.engine))
            hint = t("cheats.read_only_hint", engine=self._doc.engine)
            # try_recipes was already asked for on THIS load and still came
            # back read-only — the escalation ran and found nothing better,
            # which is worth saying rather than looking identical to never
            # having tried.
            if try_recipes:
                hint = f"{t('cheats.recipes_no_better')} {hint}"
            self._edit_hint.setText(hint)
            # Never offered over a save the recipe battery itself already
            # produced — retrying a retry offers nothing.
            self._recipe_retry_btn.setVisible(not is_recipe_doc)
        else:
            self._subtitle.setText(t("cheats.editing",
                                     name=path.name, engine=self._doc.engine))
            self._edit_hint.setText(t("cheats.edit_hint"))
            self._recipe_retry_btn.setVisible(False)
        self._save_btn.setEnabled(not ro)
        self._save_btn.setToolTip(
            t("cheats.read_only_hint", engine=self._doc.engine) if ro else "")


    # ── shelved load: report in the sidebar notice instead of the sheet ────

    def set_load_notice(self, notice):
        """The sidebar BatchProgressNotice that reports shelved loads."""
        self._load_notice = notice

    def on_sidebar_notice_clicked(self):
        """Clicked sidebar notice: restore please-wait if still loading, or open editor if done."""
        worker = getattr(self, "_save_load_worker", None)
        busy = getattr(self, "_save_load_busy", None)
        if (worker is not None and worker.isRunning()) or (busy is not None and getattr(busy, "_shelved", False) and self._doc is None):
            self._unshelve_load()
        elif self._doc is not None:
            self.show_step(self.STEP_EDIT)
            self._close_load_notice()
            QTimer.singleShot(0, lambda d=self._doc: self._maybe_offer_names(d))


    def reopen_loaded_save(self):
        self.on_sidebar_notice_clicked()

    def _unshelve_load(self):
        """Bring the Please Wait overlay back onto the screen."""
        self.show_step(self.STEP_EDIT)
        if self._save_load_busy is not None:
            self._save_load_busy.unshelve()
        notice = getattr(self, "_load_notice", None)
        if notice is not None:
            notice.hide()

    def _shelved_load_start(self, busy, worker=None):
        """The sheet was put away — return to saves list and hand reporting to the sidebar notice."""
        if self._entry is not None:
            self.show_step(self.STEP_SAVES)
        elif self._loose is not None:
            self._show_loose(self._loose)
        else:
            self.show_step(self.STEP_PICK)

        notice = getattr(self, "_load_notice", None)
        if notice is None:
            return
        notice.show_indeterminate(t("cheats.loading_side"))
        notice.set_activatable(True)
        def _cancel_and_abort():
            if worker is not None:
                worker.cancel()
            busy._on_cancel()
        notice.set_cancel(t("common.cancel_search"), _cancel_and_abort, min_seconds=30)

    def _shelved_load_tick(self, elapsed):
        notice = getattr(self, "_load_notice", None)
        if notice is None:
            return
        notice.check_cancel_elapsed(elapsed)
        sec = int(elapsed)
        if sec != getattr(self, "_last_shelved_sec", -1):
            self._last_shelved_sec = sec
            notice.set_indeterminate_text(
                f"{t('cheats.loading_side')} ({sec}s)")


    def _close_load_notice(self):
        notice = getattr(self, "_load_notice", None)
        if notice is not None:
            notice.hide_cancel()
            notice.finish(hide_after_ms=0)
            notice.hide()



    # ── the value list, a page at a time ─────────────────────────────────────

    def _visible_fields(self, ignore_filters: bool = False) -> list:
        """The fields the chosen group and the filters leave, across the whole
        save — the pager walks THIS list, so narrowing narrows the pages
        rather than hiding rows inside them.

        *ignore_filters* is the whole save in the chosen order: where a value
        sits when nothing is searched for (see _goto_field)."""
        fields = self._doc.fields
        if ignore_filters:
            return self._sorted_fields(fields)
        if self._party_view:
            fields = self._party_fields(self._party_view)
        group = self._group_combo.currentData() or ""
        if group:
            fields = [f for f in fields if f.group == group]
        q = self._field_filter.text().strip().casefold()
        if q:
            fields = self._holding(fields, q, self._filter_by_value, True)
        # The second search narrows the first. Empty text filters nothing —
        # for "does not contain" that matters: "" is in every string, so an
        # empty one would otherwise hide every row.
        if self._filter2_shown:
            q2 = self._field_filter2.text().strip().casefold()
            if q2:
                keep = self._filter2_combo.currentData() != "not"
                fields = self._holding(fields, q2, self._filter2_by_value, keep)
        return self._sorted_fields(fields)

    def _holding(self, fields: list, q: str, by_value: bool, keep: bool) -> list:
        """The *fields* whose name (or value) holds *q* — or, with *keep*
        False, the ones that do not.

        The value is matched AS IT IS IN THE SAVE, not the unsaved edit: a
        filter has to keep its set stable while you change values inside it,
        or the row you just edited drops out from under you on the next
        repaint.

        A name the game gives a switch or variable (see _maybe_offer_names)
        counts as part of the row's name: searching "gold" finds the variable
        the game calls "Gold found" — and "does not hold" leaves it out. The
        same for the name of the thing a number counts (core.save_editor.links)."""
        if by_value:
            return [f for f in fields if (q in str(f.value).casefold()) == keep]
        names = self._names if self._names_doc is self._doc else None
        links = self._links if (self._links is not None and self._links_doc is self._doc) else None
        if not names and links is None:
            return [f for f in fields if (q in f.label.casefold()) == keep]
        # ...and so does what the value is a number of, when it is kept under another object's name (the hover
        # says it: _row_tooltip): searching "chocolate" finds the count stored under the inventory.
        names = names or {}

        def hit(f) -> bool:
            if q in f.label.casefold() or q in names.get(f.label, "").casefold():
                return True
            return links is not None and f.kind in ("int", "float") and q in self._who_of(f).casefold()
        return [f for f in fields if hit(f) == keep]

    def _sorted_fields(self, fields: list) -> list:
        """*fields* in the order chosen in the sort box (the save's own order
        by default). Quantity sorts on the value AS IT IS IN THE SAVE, for the
        same reason the value filter does: an unsaved edit must not move its
        own row. Values that are not numbers go last, in their own order."""
        mode = self._sort_combo.currentData() or ""
        if not mode:
            return fields
        if mode.startswith("name"):
            return sorted(fields, key=lambda f: f.label.casefold(),
                          reverse=mode.endswith("desc"))
        numeric, other = [], []
        for f in fields:
            v = f.value
            if isinstance(v, (bool, int, float)):
                numeric.append((float(v), f))
            else:
                other.append(f)
        numeric.sort(key=lambda p: p[0], reverse=mode.endswith("desc"))
        return [f for _, f in numeric] + other

    def _fill_sort_combo(self):
        cur = self._sort_combo.currentData() or ""
        self._sort_combo.blockSignals(True)
        self._sort_combo.clear()
        for key, data in (("cheats.sort_default", ""),
                          ("cheats.sort_name_asc", "name_asc"),
                          ("cheats.sort_name_desc", "name_desc"),
                          ("cheats.sort_qty_desc", "qty_desc"),
                          ("cheats.sort_qty_asc", "qty_asc")):
            self._sort_combo.addItem(t(key), data)
        idx = self._sort_combo.findData(cur)
        self._sort_combo.setCurrentIndex(max(0, idx))
        self._sort_combo.setToolTip(t("cheats.sort_tooltip"))
        self._sort_combo.blockSignals(False)

    def _apply_sort(self):
        self._page = 0
        self._render_page()
        self._reset_idle_save_timer()

    def _fill_groups(self):
        """One entry per group the save actually has, in the order it keeps
        them. Read off the document rather than from a list of engines, so a
        format nobody anticipated still gets a selector that works.
        """
        groups = []
        for f in self._doc.fields:
            if f.group and f.group not in groups:
                groups.append(f.group)
        # If nearly every value is its own category, they are not categories.
        # A save that is one flat list of flags would otherwise offer
        # thousands of entries holding one value each.
        if len(groups) * 2 > len(self._doc.fields):
            groups = []
        self._group_combo.blockSignals(True)
        self._group_combo.clear()
        self._group_combo.addItem(t("cheats.all_groups"), "")
        for g in groups:
            self._group_combo.addItem(_group_label(g), g)
        # With one group there is nothing to choose between.
        self._group_combo.setVisible(len(groups) > 1)
        self._group_combo.blockSignals(False)

    def _apply_group(self):
        self._drop_jump_back()
        self._page = 0
        self._render_page()

    def _row_prefix(self) -> str:
        """What every row of the chosen group would repeat, so it can come off.

        The group's own name always does. Beyond that, an engine tends to keep
        a whole category in one container — RPG Maker's switches and its
        variables each live in an ivar called ``data`` — and that repeats on
        every row too. It is worked out from the group rather than from the
        rows the filter left, so names do not shift about as you type.
        """
        group = self._group_combo.currentData() or ""
        if not group:
            return ""
        labels = [f.label for f in self._doc.fields if f.group == group]
        if not labels:
            return ""
        # Cut only where a name is actually divided, so nothing is chopped
        # mid-word. Each separator of the first label is tried in turn and the
        # longest one every label shares wins — never the last piece, or the
        # rows would be left with no name at all.
        parts = _SEPARATOR.split(labels[0])    # name, sep, name, sep, name
        best = ""
        for i in range(1, len(parts) - 1, 2):
            token = "".join(parts[:i + 1])
            if not all(lab.startswith(token) for lab in labels):
                break
            best = token
        return best

    def _render_page(self, focus=None):
        """Draw the page. *focus* is the path of a row to bring into view and
        put the cursor in once the page has drawn (see _goto_field); every
        other render clears whatever an earlier one was waiting to show."""
        self._focus_path = focus
        self._render_gen += 1
        # This draws from the text as it stands, so a re-list still waiting for
        # a pause in typing is done — and must not fire afterwards and send the
        # page back to its first page (a jump to a linked value, say).
        self._filter_timer.stop()
        self._clear(self._fields_col)
        self._editors = {}
        # Cancels any row-insertion job still in flight from a PREVIOUS
        # render — _begin_async_rows below does this too, but only once
        # this function actually reaches it. The early return just below
        # skips that, and without cancelling here first, an old job's
        # remaining chunks keep landing (via their own queued QTimer ticks)
        # in the column that was just cleared, resurfacing rows a moment
        # after a later, real render already drew the current ones —
        # visible as fields duplicated in the list.
        self._cancel_row_insert()
        if self._doc is None:
            # Reachable mid-reload: _open_editor's own reset clears _doc
            # before the fresh document is back, but along the way it also
            # clears widgets (e.g. the field filter) whose signals are
            # still connected to this same render path — a filter box that
            # had text in it fires textChanged on .clear(), landing here
            # with nothing loaded yet. Nothing to show until the load
            # finishes and calls this again.
            return
        fields = self._visible_fields()
        self._prefix = self._row_prefix()      # once, not once per row
        pages = max(1, (len(fields) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        self._page = max(0, min(self._page, pages - 1))
        start = self._page * _PAGE_SIZE
        self._page_lbl.setText(t("cheats.page_of", page=self._page + 1,
                                 pages=pages, total=len(fields)))
        self._fit_page_label(self._page_lbl)
        self._first_btn.setEnabled(self._page > 0)
        self._prev_btn.setEnabled(self._page > 0)
        self._next_btn.setEnabled(self._page < pages - 1)
        self._last_btn.setEnabled(self._page < pages - 1)
        if not fields:
            self._cancel_row_insert()
            self._add_note(self._fields_col, t("cheats.no_values"))
            self._sync_hold_label()
            return
        jobs = []
        for f in fields[start:start + _PAGE_SIZE]:
            def _field(f=f):
                return self._fields_col, self._field_row(f)
            jobs.append(_field)
        self._begin_async_rows(jobs, on_done=self._rows_ready)

    def _rows_ready(self):
        """A page of values has finished drawing."""
        self._sync_hold_label()
        path, self._focus_path = self._focus_path, None
        if path is not None:
            # Rows keep changing height for a moment after they are inserted
            # (fonts and styles settle), and the scroll area sizes its content
            # a turn after the layout does. One scroll lands short of a row far
            # down a long page, so the position is asserted a few times over
            # the first half second, and given up on if the page is redrawn.
            gen = self._render_gen
            for delay in (0, 60, 160, 320, 500):
                QTimer.singleShot(
                    delay, lambda p=path, g=gen: self._reveal_row(p, g))

    def _reveal_row(self, path, gen: int):
        if gen != self._render_gen:
            return
        entry = self._editors.get(path)
        if entry is None:
            return
        editor = entry[0]
        try:
            area = self._fields_area
            body = area.widget()
            if body is not None and body.layout() is not None:
                body.layout().activate()
            area.ensureWidgetVisible(editor, 0, scaled(90, self))
            if not editor.hasFocus():
                editor.setFocus(Qt.FocusReason.OtherFocusReason)
        except RuntimeError:
            pass            # the page was redrawn again in the meantime

    def _view_state(self) -> dict:
        """What narrows the list and where it is paged to, as the person left it."""
        return {
            "text": self._field_filter.text(),
            "by_value": self._filter_by_value,
            "shown2": self._filter2_shown,
            "text2": self._field_filter2.text(),
            "by_value2": self._filter2_by_value,
            "not2": self._filter2_combo.currentData() == "not",
            "group": self._group_combo.currentData() or "",
            "party": self._party_view,
            "page": self._page,
        }

    def _goto_field(self, target, origin=None):
        """Show the row for *target* wherever the searches, the group or the
        page have put it out of sight, and keep a way back.

        The searches and the group are paused, not thrown away: they are
        remembered, and ``_go_back_to_results`` puts them back and returns to
        *origin*, the row the link was followed from. Following a link from
        the view a jump already led to keeps the FIRST way back, so a chain of
        links still returns to where it began."""
        fields = self._visible_fields(ignore_filters=True)
        pos = next((i for i, f in enumerate(fields) if f.path == target.path), None)
        if pos is None:
            return
        dest_page = pos // _PAGE_SIZE
        if self._jump_back is None:
            state = self._view_state()
            state["origin"] = origin.path if origin is not None else None
            narrowed = (state["text"].strip() or state["group"] or state["party"]
                        or (state["shown2"] and state["text2"].strip()))
            # Nothing to return to when the view was the whole list on this page.
            if narrowed or state["page"] != dest_page:
                self._jump_back = state
        for edit in (self._field_filter, self._field_filter2):
            edit.blockSignals(True)
            edit.clear()
            edit.blockSignals(False)
        self._group_combo.blockSignals(True)
        self._group_combo.setCurrentIndex(0)
        self._group_combo.blockSignals(False)
        self._party_view = ""
        self._sync_party_btn()
        self._show_jump_bar()
        self._page = dest_page
        self._render_page(focus=target.path)
        self._reset_idle_save_timer()

    def _show_jump_bar(self):
        st = self._jump_back
        self._jump_bar.setVisible(st is not None)
        if st is None:
            return
        paused = st["text"].strip() or st["group"] or st.get("party") or (
            st["shown2"] and st["text2"].strip())
        self._jump_note.setText(t("cheats.jump_note") if paused else "")

    def _drop_jump_back(self):
        """Forget the way back to an earlier view: the person has taken the
        list over themselves, or it belongs to a document no longer open."""
        self._jump_back = None
        self._jump_bar.setVisible(False)

    def _go_back_to_results(self):
        """Put back the searches, group and mode paused by a jump, and return
        to the row the link was followed from."""
        st, self._jump_back = self._jump_back, None
        self._jump_bar.setVisible(False)
        if st is None or self._doc is None:
            return
        self._filter_by_value = st["by_value"]
        self._filter2_by_value = st["by_value2"]
        self._filter2_combo.blockSignals(True)
        self._filter2_combo.setCurrentIndex(
            max(0, self._filter2_combo.findData("not" if st["not2"] else "has")))
        self._filter2_combo.blockSignals(False)
        self._set_filter2_shown(st["shown2"], render=False)
        self._sync_filter_mode()
        self._sync_filter2()
        for edit, text in ((self._field_filter, st["text"]),
                           (self._field_filter2, st["text2"] if st["shown2"] else "")):
            edit.blockSignals(True)
            edit.setText(text)
            edit.blockSignals(False)
        self._group_combo.blockSignals(True)
        self._group_combo.setCurrentIndex(
            max(0, self._group_combo.findData(st["group"])))
        self._group_combo.blockSignals(False)
        self._party_view = st.get("party", "") if st.get("party", "") in self._party_index() else ""
        self._sync_party_btn()
        # Where the origin row is NOW, not the page number it had: an Apply in
        # between can change which rows a value search holds, and the order may
        # have been changed while the jump was showing.
        origin = st.get("origin")
        fields = self._visible_fields()
        pos = next((i for i, f in enumerate(fields) if f.path == origin), None) \
            if origin is not None else None
        if pos is not None:
            self._page = pos // _PAGE_SIZE
            self._render_page(focus=origin)
        else:
            self._page = st["page"]
            self._render_page()
        self._reset_idle_save_timer()

    # ── values the save stores twice ─────────────────────────────────────────

    def _build_links(self, doc):
        """Work out which values of *doc* are copies of each other. A hint, so
        a failure here only means no link buttons, never a save that won't open."""
        self._links, self._links_doc = None, None
        try:
            aliases = getattr(getattr(doc, "_fmt", None), "aliases", None)
            self._links = FieldLinks(doc.fields, aliases() if callable(aliases) else ())
            self._links_doc = doc
        except Exception as e:
            logger.debug(f"Save editor: could not look for linked values: {e}")
            self._links = None

    def _links_for(self, f) -> list:
        if self._links is None or self._links_doc is not self._doc:
            return []
        try:
            return self._links.for_field(f)
        except Exception:
            return []

    def _link_button(self, f, partners) -> QPushButton:
        btn = QPushButton("🔗")
        btn.setObjectName("cheats_hold_btn")          # the padlock's look, beside it
        btn.setFixedSize(scaled(24, self), scaled(24, self))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(t("cheats.linked_tip_name" if f.kind == "str" else "cheats.linked_tip") if partners
                       else t("cheats.game_links_tip"))
        btn.clicked.connect(
            lambda _=False, fld=f, b=btn, ps=partners: self._show_links(b, fld, ps))
        return btn

    def _show_links(self, btn, f, partners):
        """The OTHER places that keep this value, each a way to jump to its row, under a heading that says WHAT it
        is (``Item A · k1``) - a bag of ids is unreadable without it. The row that was clicked is not listed:
        the person is looking at it. The likely copies come first; the ones recognised only by their numbers (a
        partial copy) are listed apart, under a heading that says so. A number also lists the rows that name the
        thing; a row that names a thing lists the numbers that hold how many of it there are."""
        links = getattr(self, "_links", None)
        rows = menu_rows(partners, self._pending)
        strong = [r for r in rows if r["tier"] == "strong"]
        weak = [r for r in rows if r["tier"] != "strong"]
        who = ""
        named = []
        if links is not None:
            try:
                who = links.who_is(f)
                if f.kind != "str":
                    named = menu_rows(links.names_of(f), self._pending)
            except Exception:
                who, named = "", []
        by_name = f.kind == "str"
        menu = QMenu(self)
        menu.setToolTipsVisible(True)

        def add(group, heading):
            menu.addAction(heading).setEnabled(False)
            menu.addSeparator()
            for r in group:
                act = menu.addAction(f"{r['label']}   =   {r['value']}")
                act.setToolTip(r["tip"])
                act.triggered.connect(
                    lambda _=False, tgt=r["field"], src=f: self._goto_field(tgt, src))

        if strong:
            if by_name:
                head = t("cheats.linked_qty_who", who=who) if who else t("cheats.linked_qty")
            else:
                head = t("cheats.linked_title_who", who=who) if who else t("cheats.linked_title")
            add(strong, head)
        if weak:
            if strong:
                menu.addSeparator()
            add(weak, t("cheats.linked_maybe"))
        if named:
            if strong or weak:
                menu.addSeparator()
            add(named, t("cheats.linked_names"))
        game = self._game_links_of(f)
        if game:
            if strong or weak or named:
                menu.addSeparator()
            self._add_game_links(menu, f, game)
        if self._tally_of(f) or self._renpy_facts_of(f):
            if strong or weak or named or game:
                menu.addSeparator()
            self._add_rows_links(menu, f)
        wolf = self._wolf_links_of(f)
        if wolf:
            if strong or weak or named:
                menu.addSeparator()
            self._add_wolf_links(menu, f, wolf)
        scenario = self._tyrano_facts_of(f)
        if scenario:
            if strong or weak or named:
                menu.addSeparator()
            self._add_tyrano_facts(menu, f, scenario)
        if strong or weak or named:
            menu.addSeparator()
            menu.addAction(t("cheats.linked_hint")).setEnabled(False)
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _add_game_links(self, menu, f, links):
        """The "In the game" part of the link menu: one line per thing the game ties this row to, saying how; a
        way to its row when the save has one, to add it to the bag when it is a thing not carried yet."""
        menu.addAction(t("cheats.game_links_title")).setEnabled(False)
        menu.addSeparator()
        by_thing = {}
        for link in links:
            by_thing.setdefault(tuple(link["to"]), []).append(link)
        for thing, ties in by_thing.items():
            table, ident = thing
            what = t(f"cheats.thing_{table}", id=ident)
            if ties[0].get("name"):
                what = f"{what} · {ties[0]['name']}"
            parts = []
            for tie in ties:
                where = f" ({', '.join(tie['where'][:2])})" if tie.get("where") else ""
                parts.append(t(f"cheats.game_link_{tie['rel']}", cond=tie.get("cond", ""),
                               text=tie.get("text", "")) + where)
            target = self._row_of_thing(thing)
            text = f"{what}: " + "; ".join(parts)
            if target is not None:
                act = menu.addAction(f"{text}   =   {self._pending.get(target.path, target.value)}")
                act.triggered.connect(lambda _=False, tgt=target, src=f: self._goto_field(tgt, src))
            elif table in ("items", "weapons", "armors") and not self._bag_btn.isHidden() \
                    and not getattr(self._doc, "read_only", False):
                act = menu.addAction(f"{text}   —   {t('cheats.game_link_add')}")
                act.triggered.connect(lambda _=False, tb=table, nm=ties[0].get("name", ""):
                                      self._open_bag_picker(tb, nm))
            elif table in ("switches", "variables") and table in self._slot_tables(self._doc) \
                    and int(ident) not in self._slot_set(self._doc, table):
                act = menu.addAction(f"{text}   —   {t('cheats.slots_link_set')}")
                act.triggered.connect(lambda _=False, tb=table, i=ident: self._open_slot_picker(tb, f"#{i}"))
            else:
                act = menu.addAction(f"{text}   —   {t('cheats.game_link_absent')}")
                act.setEnabled(False)
            act.setToolTip(text)

    # ── what an RPG Maker game calls its switches and variables ──────────────
    #
    # The save keeps them by number; the names are in the game's own data
    # (core.engines.rpgmaker_names). Display only: shown beside the label and
    # matched by the name search, never written into the label, which is what
    # holds, links and the round-trip check identify a value by.

    def _drop_names(self):
        """Forget the names and everything about the document they were for —
        no reference to it is left here, so releasing it really frees it."""
        self._names = {}
        self._names_doc = None
        self._names_plan = None
        self._names_offered_doc = None
        self._code_links, self._code_links_doc = None, None
        self._code_links_offered_doc = None
        self._wolf_plan_memo = None
        if hasattr(self, "_names_btn"):
            self._names_btn.setVisible(False)
        if hasattr(self, "_code_btn"):
            self._code_btn.setVisible(False)

    def _who_of(self, f) -> str:
        """What the thing *f* holds a number of is called (core.save_editor.links), '' when nothing says."""
        if self._links is None or self._links_doc is not self._doc:
            return ""
        try:
            return self._links.who_is(f)
        except Exception:
            return ""

    def _row_tooltip(self, f, game_name: str = "") -> str:
        lines = [f.label]
        if game_name:
            lines.append(t("cheats.row_tip_game_name", name=game_name))
        who = self._who_of(f) if f.kind in ("int", "float") else ""
        if who and who.split(" · ")[0] not in f.label:
            lines.append(t("cheats.row_tip_who", who=who))
        return "\n".join(lines)

    def _game_name_of(self, f) -> str:
        name = self._names.get(f.label, "") if (self._names and self._names_doc is self._doc) else ""
        return name or self._party_hint_of(f)

    def _game_links_of(self, f) -> list:
        """How the game ties this row to others (core.engines.rpgmaker_names.game_links_for): a variable to the item
        an event gives when it reaches a value, or whose text shows it - and back. [] unless the links from the
        game's code were asked for (_toggle_code_links); the names of the things when the names are on too."""
        if not self._code_links or self._code_links_doc is not self._doc or "renpy" in self._code_links \
                or "wolf" in self._code_links or "tyrano" in self._code_links:
            return []
        names = self._names_raw if (self._names and self._names_doc is self._doc) else None
        from core.engines.rpgmaker_names import game_links_for
        try:
            return game_links_for(f.label, self._code_links, names, self._names_family(self._doc))
        except Exception:
            return []

    # ── links from the game's code (optional, like the names) ───────────────

    def _code_links_plan(self, doc):
        """The names' source, when the game's code can be read for links (RPG Maker MV/MZ and XP/VX/VX Ace, the
        game's data found from the card or from the save's own folder - loose files or, for the older three, the
        game's archive; Ren'Py, the .rpy scripts of its game folder), else None - a save opened on its own, far
        from its game, has none."""
        if doc is not None and self._is_renpy(doc):
            game_dir = self._renpy_game_dir(doc)
            return (("renpy", game_dir), game_dir) if game_dir else None
        if doc is not None and self._is_wolf(doc):
            return self._wolf_plan(doc)[0]
        if doc is not None and self._is_tyrano(doc):
            source = self._tyrano_source(doc)
            return (("tyrano", source), source[1]) if source else None
        plan = self._names_plan_for(doc) if doc is not None else None
        if plan is None:
            return None
        try:
            from core.engines.rpgmaker_names import can_read_links
            return plan if can_read_links(plan[0]) else None
        except Exception:
            return None

    def _code_links_answer(self, root) -> str:
        try:
            from core.save_editor.crypt.game_keys import stored_value
            return stored_value(_NAMES_KIND, root, _CODE_LINKS_ANSWER)
        except Exception:
            return ""

    def _store_code_links_answer(self, root, yes: bool):
        try:
            from core.save_editor.crypt.game_keys import store_value
            store_value(_NAMES_KIND, root, _CODE_LINKS_ANSWER, "yes" if yes else "no")
        except Exception as e:
            logger.debug(f"Save editor: could not remember the code links answer: {e}")

    def _sync_code_btn(self):
        if not hasattr(self, "_code_btn"):
            return
        doc = self._doc
        plan = self._code_links_plan(doc)
        if plan is None:
            self._code_btn.setVisible(False)
            return
        on = self._code_links_doc is doc and self._code_links is not None
        self._code_btn.setText(t("cheats.code_links_hide" if on else "cheats.code_links_show"))
        self._code_btn.setToolTip("" if on else t("cheats.code_links_tip_wolf" if self._is_wolf(doc)
                                                  else "cheats.code_links_tip_tyrano" if self._is_tyrano(doc)
                                                  else "cheats.code_links_tip"))
        self._code_btn.setVisible(True)

    def _auto_code_links(self, doc):
        """A game that asked for the links from its code before gets them again, without a word. Once per
        document."""
        if doc is None or getattr(self, "_code_links_offered_doc", None) is doc:
            return
        self._code_links_offered_doc = doc
        plan = self._code_links_plan(doc)
        if plan is not None and self._code_links_answer(plan[1]) == "yes":
            self._load_code_links(doc, plan[0], quiet=True)
        self._sync_code_btn()

    def _toggle_code_links(self):
        doc = self._doc
        plan = self._code_links_plan(doc)
        if plan is None:
            self._sync_code_btn()
            return
        self._reset_idle_save_timer()
        if self._code_links_doc is doc and self._code_links is not None:
            self._store_code_links_answer(plan[1], False)
            self._code_links, self._code_links_doc = None, None
            if getattr(self, "_rows_memo", None) is not None:
                self._rows_memo[2].clear()
            self._sync_code_btn()
            self._render_page()
            return
        self._store_code_links_answer(plan[1], True)
        self._load_code_links(doc, plan[0], quiet=False)

    def _load_code_links(self, doc, source, quiet: bool):
        if isinstance(source, tuple) and source and source[0] == "renpy":
            from core.engines.renpy_code import cached_code
            code = cached_code(source[1])
            if code is not None:
                self._code_links_arrived(doc, {"renpy": code} if code else {}, quiet)
                return
            self._start_links_worker(_GameLinksWorker(source[1], self, reader=_read_renpy_code), doc, quiet)
            return
        if isinstance(source, tuple) and source and source[0] == "wolf":
            from core.engines.wolf_links import cached_links
            found = cached_links(source[1])
            if found is not None:
                self._code_links_arrived(doc, {"wolf": found} if found else {}, quiet)
                return
            self._start_links_worker(_GameLinksWorker(source[1], self, reader=_read_wolf_code), doc, quiet)
            return
        if isinstance(source, tuple) and source and source[0] == "tyrano":
            from core.engines.tyrano_code import cached_code as cached_scenario
            code = cached_scenario(source[1])
            if code is not None:
                self._code_links_arrived(doc, {"tyrano": code} if code else {}, quiet)
                return
            self._start_links_worker(_GameLinksWorker(source[1], self, reader=_read_tyrano_code), doc, quiet)
            return
        from core.engines.rpgmaker_names import cached_game_links
        links = cached_game_links(source)
        if links is not None:
            self._code_links_arrived(doc, links, quiet)
            return
        self._start_links_worker(_GameLinksWorker(source, self), doc, quiet)

    def _start_links_worker(self, worker, doc, quiet: bool):
        """Run *worker* for *doc*'s links, under the page's "please wait" (at once when the button asked for
        them; after a moment for a game that gets them by itself, so that a quick read shows nothing)."""
        self._code_btn.setEnabled(False)
        self._aux_busy_begin(t("cheats.code_links_loading"), delay_ms=300 if quiet else 0)

        def _arrived(links, d=doc, q=quiet):
            self._aux_busy_end()                # (before the answer: it may have something to say in a window)
            self._code_links_arrived(d, links, q)

        self._names_workers.append(worker)
        worker.done.connect(_arrived)
        worker.finished.connect(lambda w=worker: self._names_worker_gone(w))
        worker.start()

    def _code_links_arrived(self, doc, links, quiet: bool):
        self._code_btn.setEnabled(True)
        if doc is not self._doc:
            return
        if not links:
            self._sync_code_btn()
            if not quiet:
                from ui.modal_helpers import information_window_modal
                information_window_modal(self, t("cheats.code_links_title"),
                                         t("cheats.code_links_none_wolf" if self._is_wolf(doc)
                                           else "cheats.code_links_none_tyrano" if self._is_tyrano(doc)
                                           else "cheats.code_links_none"))
            return
        self._code_links, self._code_links_doc = links, doc
        if getattr(self, "_rows_memo", None) is not None:
            self._rows_memo[2].clear()      # (which list a table counts: the code may say it now)
        self._sync_code_btn()
        self._render_page()

    # ── TyranoScript: what the game's scenario says of a variable ───────────────────────────────────────────
    #
    # A TyranoScript save keeps the game's variables by the names its scenario files use (f.love, sf.cleared).
    # Read on request (core.engines.tyrano_code), the scenario says where each is set, where the game decides
    # on it and where it is only read: listed on the row's 🔗, the first places of each with the line itself.

    _TYRANO_SHOWN = 6

    @staticmethod
    def _is_tyrano(doc) -> bool:
        return hasattr(getattr(doc, "_fmt", None), "variable_of")

    def _tyrano_source(self, doc):
        """Where the scenario files of *doc*'s game are (tyrano_code.find_scripts): from the card's program, or
        from the save's own folder. None for a save far from its game. Worked out once per document."""
        memo = getattr(self, "_tyrano_source_memo", None)
        if memo is not None and memo[0] is doc:
            return memo[1]
        found = None
        try:
            from core.engines.tyrano_code import find_scripts
            exe = getattr(self._entry, "exe_path", "") if self._entry else ""
            found = (find_scripts(exe) if exe else None) or find_scripts(getattr(doc, "path", "") or "")
        except Exception as e:
            logger.debug(f"Save editor: no scenario files for this TyranoScript save: {e}")
        self._tyrano_source_memo = (doc, found)
        return found

    def _tyrano_facts_of(self, f):
        """What the scenario says of the variable the row *f* is, or is part of (tyrano_code.facts_for); None
        unless the links from the game's code were asked for and name it."""
        links = self._code_links if self._code_links_doc is self._doc else None
        if not links or "tyrano" not in links:
            return None
        try:
            from core.engines.tyrano_code import facts_for
            hit = self._doc._fmt.variable_of(f.path)
            return facts_for(hit[0], hit[1], links["tyrano"]) if hit else None
        except Exception:
            return None

    def _add_tyrano_facts(self, menu, f, entry):
        """The "In the game" part of the link menu for a TyranoScript row (_tyrano_facts_of)."""
        scope, name = self._doc._fmt.variable_of(f.path)
        menu.addAction(t("cheats.tyrano_title", var=f"{scope}.{name}")).setEnabled(False)
        menu.addSeparator()
        for kind in ("set", "test", "use"):
            places, total = entry[kind], entry["n"][kind]
            if not total:
                continue
            menu.addAction(t(f"cheats.tyrano_{kind}", n=total)).setEnabled(False)
            for place in places[:self._TYRANO_SHOWN]:
                act = menu.addAction(f"      {place['where']}   {place['text']}")
                act.setEnabled(False)
            if total > min(len(places), self._TYRANO_SHOWN):
                menu.addAction("      " + t("cheats.wolf_more_places",
                                            n=total - min(len(places), self._TYRANO_SHOWN))).setEnabled(False)

    # ── Wolf RPG: what the game's events tie the party's things to ──────────────────────────────────────────
    #
    # The editor's basic system gives an item by calling a common event with the item's number and how many
    # (core.engines.wolf_links). The row counting a thing lists where that happens, and under each place the
    # values it hangs on - the variable a branch tests, the event's own variable set beside it, which is how a
    # chest remembers it was opened - each a way to that value's row. The row of such a value lists the
    # things, the other way round.

    _WOLF_SHOWN = 12

    @staticmethod
    def _is_wolf(doc) -> bool:
        return hasattr(getattr(doc, "_fmt", None), "bag_things")

    def _wolf_plan(self, doc) -> tuple:
        """((("wolf", the game's data), its folder) | None, {path: (table, number)}, {path: a variable's key},
        {a thing or a key: its row}) for a Wolf RPG save: its game, found from the save's own folder or from
        the card, the rows counting the party's things and the rows of the game's variables. Worked out once
        per document."""
        memo = getattr(self, "_wolf_plan_memo", None)
        if memo is not None and memo[0] is doc and memo[2] is doc.fields:
            return memo[1]
        plan, things, values, rows = None, {}, {}, {}
        if not getattr(doc, "_registry", ""):
            try:
                from core.save_editor.crypt.wolf import find_game
                things = doc._fmt.bag_things()
                values = doc._fmt.value_things()
                game = find_game(doc.path, self._game_dir()) if things else None
                if game is not None:
                    plan = (("wolf", game), str(game.folder))
                by_path = {fld.path: fld for fld in doc.fields}
                for known in (things, values):
                    for path, key in known.items():
                        if path in by_path:
                            rows.setdefault(key, by_path[path])
            except Exception as e:
                logger.debug(f"Save editor: no game data for this Wolf RPG save's links: {e}")
        answer = (plan, things, values, rows)
        self._wolf_plan_memo = (doc, answer, doc.fields)
        return answer

    def _wolf_links_of(self, f):
        """{"places": where the game gives or takes the thing the row *f* counts} or {"uses": the things
        handed out on the variable *f* is} (wolf_links.read_links), None unless the links from the game's
        code were asked for and say something of this row."""
        links = self._code_links if self._code_links_doc is self._doc else None
        if not links or "wolf" not in links:
            return None
        _plan, things, values, _rows = self._wolf_plan(self._doc)
        thing = things.get(f.path)
        if thing is not None:
            places = links["wolf"]["things"].get(thing)
            return {"places": places} if places else None
        key = values.get(f.path)
        if key is not None:
            uses = links["wolf"]["values"].get(key)
            return {"uses": uses} if uses else None
        return None

    @staticmethod
    def _wolf_value_label(key) -> str:
        """What a variable the save has no row for would be listed as."""
        if key[0] == "variables":
            return f"Variables / {key[1]}"
        if key[0] == "spare":
            return f"Spare variables {key[1]} / {key[2]}"
        return f"Map events / {key[1]} / event {key[2]} / {key[3]}"

    def _add_wolf_links(self, menu, f, found):
        """The "In the game" part of the link menu for a Wolf RPG row (_wolf_links_of)."""
        rows = self._wolf_plan(self._doc)[3]
        menu.addAction(t("cheats.game_links_title")).setEnabled(False)
        menu.addSeparator()

        def way(text, key):
            """One line leading to the row of *key*, or saying the save has none."""
            target = rows.get(key)
            if target is None or target is f:
                act = menu.addAction(text if target is f else f"{text}   —   {t('cheats.game_link_absent')}")
                act.setEnabled(False)
            else:
                act = menu.addAction(f"{text}   =   {self._pending.get(target.path, target.value)}")
                act.triggered.connect(lambda _=False, tgt=target, src=f: self._goto_field(tgt, src))
            act.setToolTip(text)

        def label_of(key) -> str:
            target = rows.get(key)
            return target.label if target is not None else self._wolf_value_label(key)

        if "places" in found:
            places = found["places"]
            for place in places[:self._WOLF_SHOWN]:
                text = t("cheats.wolf_given_at" if place["amount"] > 0 else "cheats.wolf_taken_at",
                         n=abs(place["amount"]), where=place["where"])
                if place["times"] > 1:
                    text += f"  (×{place['times']})"
                menu.addAction(text).setEnabled(False)
                for key, test in place["when"]:
                    way("      " + t("cheats.wolf_when", label=label_of(key), test=test), key)
                for key, number in place["then"]:
                    way("      " + t("cheats.wolf_then", label=label_of(key), value=number), key)
            more = len(places) - self._WOLF_SHOWN
        else:
            uses = found["uses"]
            for use in uses[:self._WOLF_SHOWN]:
                table, number = use["thing"]
                target = rows.get(use["thing"])
                parts = target.label.split(" / ") if target is not None else []
                thing = parts[1] if len(parts) >= 3 else t(f"cheats.thing_{table}", id=number)
                gives = "gives" if use["amount"] > 0 else "takes"
                if use["rel"] == "when":
                    text = t(f"cheats.wolf_use_when_{gives}", test=use["test"], n=abs(use["amount"]), thing=thing,
                             where=use["where"])
                else:
                    text = t(f"cheats.wolf_use_then_{gives}", value=use["number"], n=abs(use["amount"]),
                             thing=thing, where=use["where"])
                way(text, use["thing"])
            more = len(uses) - self._WOLF_SHOWN
        if more > 0:
            menu.addAction(t("cheats.wolf_more_places", n=more)).setEnabled(False)

    def _row_of_thing(self, thing):
        """The row of the switch, variable or bag thing *thing* ((table, id)) in this save, or None."""
        doc = self._doc
        if getattr(self, "_things_doc", None) is not doc:
            from core.engines.rpgmaker_names import thing_of
            index = {}
            family = self._names_family(doc)
            for fld in getattr(doc, "fields", None) or []:
                hit = thing_of(fld.label, family)
                if hit is not None and hit not in index:
                    index[hit] = fld
            self._things_index, self._things_doc = index, doc
        return self._things_index.get(tuple(thing))

    # ── Ren'Py: lists of [item, count] rows, and the tables counting the same items ─────────────────────────
    #
    # A game may keep what is carried as store.inventory, rows of [the game's object for the item, count], and an item
    # is in no row until it is first picked up. store.counts counts the same items by id, but the game only
    # BUILDS it from the inventory (when cooking): a change there is undone, an entry added there adds nothing. So
    # a table counting the items of such a list leads to the list - the item's row when there is one, the list's
    # picker otherwise - and the game's code, when read (optional, _toggle_code_links), says it is rebuilt.

    @staticmethod
    def _is_renpy(doc) -> bool:
        return (getattr(doc, "engine", "") or "") == "Ren'Py" or (getattr(doc, "format_name", "") or "") == "Ren'Py"

    def _renpy_game_dir(self, doc) -> str:
        memo = getattr(self, "_renpy_dir_memo", None)
        if memo is not None and memo[0] is doc:
            return memo[1]
        from core.engines.renpy_code import game_dir_of
        found = ""
        try:
            exe = getattr(self._entry, "exe_path", "") if self._entry else ""
            found = game_dir_of(exe) if exe else ""
            if not found:
                found = game_dir_of(getattr(doc, "path", "") or "")
        except Exception:
            found = ""
        self._renpy_dir_memo = (doc, found)
        return found

    def _item_lists(self) -> list:
        doc = self._doc
        memo = getattr(self, "_rows_memo", None)
        if memo is None or memo[0] is not doc:
            lists = []
            if doc is not None and not getattr(doc, "read_only", False) and self._is_renpy(doc):
                try:
                    lists = doc.item_lists()
                except Exception:
                    lists = []
            memo = self._rows_memo = (doc, lists, {})
        return memo[1]

    def _renpy_facts_of(self, f) -> list:
        links = self._code_links if self._code_links_doc is self._doc else None
        if not links or "renpy" not in links:
            return []
        from core.engines.renpy_code import facts_for
        try:
            return facts_for(f.label, links["renpy"])
        except Exception:
            return []

    def _tally_of(self, f):
        """When *f* counts one item of a list of rows (store.counts.a12 of store.inventory): {"list": that
        list's item_lists entry, "key": the item's key, "choice": the item when the list can take it, "count":
        the label its count is listed under when the list has it}; else None."""
        lists = self._item_lists()
        if not lists or f.kind not in ("int", "float") or "." not in f.label:
            return None
        parent, key = f.label.rsplit(".", 1)
        cache = self._rows_memo[2]
        if parent not in cache:
            kids = cache.get(None)
            if kids is None:            # (every table's keys, in one pass over the save: it has 100 000 values)
                kids = cache[None] = {}
                for x in self._doc.fields:
                    if "." in x.label:
                        up, k = x.label.rsplit(".", 1)
                        kids.setdefault(up, []).append(k)
            siblings = kids.get(parent, [])
            facts = self._renpy_facts_of(f)
            built_from = next((fa["from"] for fa in facts if fa["rel"] == "derived"), "")
            found = None
            for info in lists:
                if info["label"] == parent:
                    continue
                if built_from and info["label"] != f"store.{built_from}":
                    continue
                ids = set(info["held"]) | {c["key"] for c in info["choices"]}
                hits = sum(1 for k in siblings if k in ids)
                if siblings and (built_from or hits >= max(2, 0.6 * len(siblings))):
                    found = info
                    break
            cache[parent] = (found, self._doc.row_counts(found["box"]) if found else {})
        found, counts = cache[parent]
        if found is None:
            return None
        choice = next((c for c in found["choices"] if c["key"] == key), None)
        if choice is None and key not in counts:
            return None
        return {"list": found, "key": key, "choice": choice, "count": counts.get(key)}

    def _add_rows_links(self, menu, f):
        """The part of the link menu for a table counting a list's items (see above): what the game's code says
        about it, when read, and the item's own row in the list - or a way to add it there."""
        facts = self._renpy_facts_of(f)
        tally = self._tally_of(f)
        shown = False
        for fa in facts:
            if fa["rel"] == "derived":
                text = t("cheats.code_rebuilt", var=fa["var"], src=fa["from"], where=fa["where"])
            else:
                text = t("cheats.code_reads", var=fa["var"], item=fa["key"], where=fa["where"])
            menu.addAction(text).setEnabled(False)
            shown = True
        if tally is None:
            return shown
        label = tally["list"]["label"]
        if not facts:
            menu.addAction(t("cheats.tally_title", list=label)).setEnabled(False)
        menu.addSeparator()
        name = tally["choice"]["name"] if tally["choice"] else tally["key"]
        target = None
        if tally["count"]:
            target = next((x for x in self._doc.fields if x.label == tally["count"]), None)
        if target is not None:
            act = menu.addAction(f"{t('cheats.tally_in_list', list=label, name=name)}   =   "
                                 f"{self._pending.get(target.path, target.value)}")
            act.triggered.connect(lambda _=False, tgt=target, src=f: self._goto_field(tgt, src))
        elif tally["choice"] is not None and not self._rows_pending(tally["list"], tally["key"]):
            act = menu.addAction(f"{t('cheats.tally_not_in_list', list=label, name=name)}   —   "
                                 f"{t('cheats.tally_add')}")
            act.triggered.connect(lambda _=False, box=tally["list"]["box"], k=tally["key"]:
                                  self._open_rows_picker(box, k))
        else:
            act = menu.addAction(t("cheats.tally_pending" if tally["choice"] is not None else "cheats.tally_absent",
                                   list=label, name=name))
            act.setEnabled(False)
        return True

    def _rows_pending(self, info, key) -> bool:
        return any(a.get("rows") == info["box"] and str(a.get("key")) == str(key) for a in self._pending_adds)

    def _sync_rows_btn(self):
        if hasattr(self, "_rows_btn"):
            self._rows_btn.setVisible(bool(self._item_lists()))
        self._sync_add_all_check()

    def _sync_add_all_check(self):
        """The "+ on every table" tick, for a save whose format can take new entries at all."""
        if not hasattr(self, "_add_all_check"):
            return
        doc = self._doc
        fmt = getattr(doc, "_fmt", None)
        can = False
        if doc is not None and fmt is not None and not getattr(doc, "read_only", False):
            from core.save_editor.base import _Format
            can = getattr(type(fmt), "table_at", None) is not _Format.table_at
        self._add_all_check.setVisible(can)
        self._sync_more_check()

    def _add_everywhere(self) -> bool:
        return hasattr(self, "_add_all_check") and self._add_all_check.isChecked()

    # ── the values a save lists only when asked (a Wolf RPG save's common events' own variables) ────────────

    def _more_events(self, doc) -> int:
        """How many common events of *doc* keep something of their own; 0 for a save with nothing of the kind."""
        more = getattr(doc, "more_values", None)
        try:
            found = more() if callable(more) else None
        except Exception:
            found = None
        return int((found or {}).get("events", 0) or 0)

    def _sync_more_check(self):
        if not hasattr(self, "_more_check"):
            return
        n = self._more_events(self._doc) if self._doc is not None else 0
        self._more_check.setText(t("cheats.wolf_commons", n=n))
        self._more_check.setVisible(n > 0)

    def _list_more(self, doc, on=None, keep=()) -> bool:
        """Have *doc* list its extra values when the tick says so (or as *on* says) - and, ticked or not, the
        ones being held, which a save just read finds again by their names. False when it failed."""
        on = (hasattr(self, "_more_check") and self._more_check.isChecked()) if on is None else on
        more = getattr(doc, "more_values", None)
        if not callable(more) or more() is None:
            return True
        held = tuple(self._held)
        if not on and not held and not keep and not getattr(getattr(doc, "_fmt", None), "more_shown", None):
            return True
        try:
            doc.show_more(bool(on), keep=keep, labels=held)
            return True
        except Exception as e:
            logger.warning(f"Save editor: could not list the common events' own variables: {e}")
            return False

    def _more_toggled(self, on: bool):
        try:
            from core.config_manager import get_config
            get_config().set("cheats_wolf_common_vars", bool(on))
        except Exception as e:
            logger.debug(f"Save editor: could not remember the common events' tick: {e}")
        doc = self._doc
        if doc is None or not self._more_events(doc):
            return
        self._reset_idle_save_timer()
        # A value typed and not applied yet, or one being held, stays listed: nothing is ever written to a
        # row that is not shown.
        held = set(self._held)
        keep = list(self._pending) + [f.path for f in doc.fields if f.label in held]
        from ui.widgets.busy_overlay import busy_over
        with busy_over(self, t("common.please_wait")) as sheet:
            if sheet is not None and len(doc.fields) >= _MANY_VALUES:
                sheet.reveal()             # (a save this size: every step below holds this thread for a while)
            if on:
                # The game's names for these variables are read from its files the first time: seconds on a
                # large game. Waited for on another thread, so the sheet shows and counts meanwhile - a block
                # that held this one would end before the sheet was ever painted.
                self._wait_covered(sheet, doc.prepare_more)
            self._list_more(doc, bool(on), keep)
            self._build_links(doc)
            group = self._group_combo.currentData() or ""
            self._fill_groups()
            at = self._group_combo.findData(group) if group else -1
            if at >= 0:
                self._group_combo.blockSignals(True)
                self._group_combo.setCurrentIndex(at)
                self._group_combo.blockSignals(False)
            self._render_page()

    @staticmethod
    def _wait_covered(sheet, work) -> None:
        """Run *work* on another thread and wait for it here, keeping the please-wait *sheet* painted and its
        seconds counting (BusyOverlay.tick: no input reaches the page under it). *work* must touch nothing the
        page shows - it reads ahead, into a cache."""
        if sheet is None:
            work()
            return
        import threading
        import time
        failed = []

        def run():
            try:
                work()
            except Exception as e:                 # (reading ahead only: what needs it will say so itself)
                failed.append(e)

        thread = threading.Thread(target=run, name="savesync-read-ahead", daemon=True)
        started = time.monotonic()
        thread.start()
        while thread.is_alive():
            thread.join(0.03)
            if thread.is_alive():
                sheet.tick(time.monotonic() - started)
        if failed:
            logger.debug(f"Save editor: reading ahead failed: {failed[0]}")

    def _add_everywhere_toggled(self, on: bool):
        try:
            from core.config_manager import get_config
            get_config().set("cheats_add_everywhere", bool(on))
        except Exception as e:
            logger.debug(f"Save editor: could not remember the '+ on every table' tick: {e}")
        if self._doc is not None:
            self._reset_idle_save_timer()
            self._render_page()

    def _open_rows_picker(self, start_box=None, start_key: str = ""):
        """Put in a list of [item, count] rows (Ren'Py: store.inventory) an item it does not have yet, picked by
        name among the game's own objects (core.engines.renpy.RenpySave.item_lists). Written on Apply."""
        lists = self._item_lists()
        if not lists:
            return
        self._reset_idle_save_timer()
        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        dlg = QDialog(self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(t("cheats.rows_title"))
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(10)
        def offered(info) -> list:
            """What the list *info* can still take: its choices, less what it holds or is about to."""
            return [c for c in info["choices"]
                    if c["key"] not in info["held"] and not self._rows_pending(info, c["key"])]

        # Both numbers, each called what it is: how many items the list holds, and how many the picker offers
        # for it - the entries of the list below. It used to show the first alone, as "(13 items)", over a
        # list of the seventy it does NOT hold.
        kind = QComboBox()
        for info in lists:
            kind.addItem(t("cheats.rows_list", list=info["label"], held=len(info["held"]), n=len(offered(info))),
                         info["box"])
        if start_box is not None and kind.findData(start_box) >= 0:
            kind.setCurrentIndex(kind.findData(start_box))
        outer.addWidget(kind)
        note = QLabel(t("cheats.rows_note"))
        note.setWordWrap(True)
        note.setObjectName("cheats_holding")
        outer.addWidget(note)
        search = QLineEdit()
        search.setPlaceholderText(t("cheats.bag_filter"))
        search.setClearButtonEnabled(True)
        outer.addWidget(search)
        listing = QListWidget()
        listing.setMinimumSize(scaled(380, self), scaled(320, self))
        outer.addWidget(listing, 1)
        shown_lbl = QLabel("")
        shown_lbl.setObjectName("cheats_holding")
        outer.addWidget(shown_lbl)
        empty = QLabel(t("cheats.bag_none_left"))
        empty.setObjectName("cheats_holding")
        empty.setVisible(False)
        outer.addWidget(empty)
        qty_row = QHBoxLayout()
        qty_row.addWidget(QLabel(t("cheats.bag_qty")))
        qty = QSpinBox()
        qty.setRange(1, 9999)
        qty.setValue(1)
        qty_row.addWidget(qty)
        qty_row.addStretch(1)
        outer.addLayout(qty_row)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton(t("common.cancel"))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton(t("cheats.bag_add_ok"))
        ok.setDefault(True)
        ok.setEnabled(False)
        ok.clicked.connect(dlg.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        def fill():
            box = kind.currentData()
            info = next((d for d in lists if d["box"] == box), None)
            listing.clear()
            q = search.text().strip().casefold()
            shown = 0
            can_take = offered(info) if info else []
            for c in can_take:
                text = f"{c['name']}   (#{c['id']})   ·   {c['cls']}" if c["id"] else f"{c['name']}   ·   {c['cls']}"
                if q and q not in text.casefold():
                    continue
                it = QListWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, c)
                it.setToolTip(c.get("global", ""))
                listing.addItem(it)
                shown += 1
                if start_key and c["key"] == start_key and listing.currentItem() is None:
                    listing.setCurrentItem(it)
            empty.setVisible(shown == 0 and not q)
            shown_lbl.setText(t("cheats.pick_shown", shown=shown, total=len(can_take)))
            shown_lbl.setVisible(bool(can_take))
            ok.setEnabled(listing.currentItem() is not None)

        kind.currentIndexChanged.connect(lambda _i: fill())
        search.textChanged.connect(lambda _t: fill())
        listing.currentItemChanged.connect(lambda cur, _prev: ok.setEnabled(cur is not None))
        listing.itemDoubleClicked.connect(lambda _it: dlg.accept())
        fill()
        if dlg.exec() != QDialog.DialogCode.Accepted or listing.currentItem() is None:
            return
        c = listing.currentItem().data(Qt.ItemDataRole.UserRole)
        self._pending_adds.append({"rows": kind.currentData(), "bag": "", "box": None, "ref": c["ref"],
                                   "key": c["key"], "value": int(qty.value()),
                                   "show": f"{c['name']} ×{int(qty.value())}"})
        self._sync_bag_btn()

    @staticmethod
    def _names_family(doc) -> str:
        """Which game data can name this save's values: "json" for MV/MZ,
        "marshal" for XP/VX/Ace, "lcf" for 2000/2003, "" when the reader does not say."""
        fmt = getattr(doc, "_fmt", None)
        try:
            from core.save_editor.json_format import JsonFormat
            from core.save_editor.lcf_format import LcfFormat
            from core.save_editor.rubymarshal_format import RubyMarshalFormat
        except Exception:
            return ""
        if isinstance(fmt, LcfFormat):
            return "lcf"
        if isinstance(fmt, RubyMarshalFormat):
            return "marshal"
        if isinstance(fmt, JsonFormat):
            return "json"
        return ""

    def _names_plan_for(self, doc):
        """``(source, game root)`` of the file that names *doc*'s switches and
        variables, or None. Worked out once per document: a handful of file
        checks, but asked about on every visit."""
        memo = self._names_plan
        if memo is not None and memo[0] is doc:
            return memo[1]
        plan = None
        if doc is not None and not getattr(doc, "_registry", ""):
            try:
                from core.engines import rpgmaker_names as rn
                if rn.has_named_rows(doc.fields, self._names_family(doc)):
                    source = rn.find_names_source(
                        self._game_dir(), doc.path, self._names_family(doc))
                    if source is not None:
                        plan = (source, rn.game_root(source))
            except Exception as e:
                logger.debug(f"Save editor: no names for this save's values: {e}")
        self._names_plan = (doc, plan)
        return plan

    @staticmethod
    def _names_answer(root) -> str:
        """"yes", "no", or "" when this game was never asked."""
        try:
            from core.save_editor.crypt.game_keys import stored_value
            return stored_value(_NAMES_KIND, root, _NAMES_ANSWER)
        except Exception:
            return ""

    @staticmethod
    def _store_names_answer(root, yes: bool):
        try:
            from core.save_editor.crypt.game_keys import store_value
            store_value(_NAMES_KIND, root, _NAMES_ANSWER, "yes" if yes else "no")
        except Exception as e:
            logger.debug(f"Save editor: could not remember the names answer: {e}")

    def _names_from_memory(self, doc):
        """Put on names already read, before *doc* is first drawn.

        For a game that said yes and whose data is still in memory — another
        save of it, or this one reopened after the game rewrote it — so its
        rows do not flash up as bare numbers first."""
        plan = self._names_plan_for(doc)
        if plan is None or not self._names_wanted(plan):
            return
        from core.engines.rpgmaker_names import cached_names, names_for_fields
        raw = cached_names(plan[0])
        labels = names_for_fields(doc.fields, raw, self._names_family(doc)) if raw else {}
        if labels:
            self._names, self._names_doc, self._names_raw = labels, doc, raw
            self._names_offered_doc = doc
        self._auto_code_links(doc)

    def _names_wanted(self, plan) -> bool:
        """Whether the names go on without a question: the game said yes, or it was never asked and its names
        sit in a plain data file (System.json, System.rvdata2...) - read as it is, nothing to decode, so
        nothing to ask. Only names packed in the game's encrypted archive are asked about first."""
        answer = self._names_answer(plan[1])
        if answer:
            return answer == "yes"
        from core.engines.rpgmaker_names import needs_decoding
        return not needs_decoding(plan[0])

    def _maybe_offer_names(self, doc):
        """Name this RPG Maker save's switches and variables.

        The save itself never has them - it keeps every switch and variable
        by number only - so they come from the game's data. In a plain file
        they are simply read. Packed in the game's encrypted archive, decoding
        it is asked first, once per GAME, and remembered against it: yes
        reads the names silently from then on, no leaves the numbers and
        offers the button to change one's mind. Hiding them (the same button)
        is remembered too. Only ever for the document on screen, once."""
        if doc is None or doc is not self._doc:
            return
        if self._stack.currentIndex() != self.STEP_EDIT:
            return
        if self._names_doc is doc or self._names_offered_doc is doc:
            return
        plan = self._names_plan_for(doc)
        if plan is None:
            if self._is_renpy(doc):
                self._auto_code_links(doc)          # (no names to offer; the scripts' links, when asked before)
                self._sync_bag_btn()
            return
        source, root = plan
        # Before the question: it runs its own event loop, and whatever lands
        # in it (the sidebar notice, a reopen) must not ask a second time.
        self._names_offered_doc = doc
        self._auto_code_links(doc)
        answer = self._names_answer(root)
        if answer == "no":
            self._sync_names_btn()
            return
        from core.engines.rpgmaker_names import needs_decoding
        if not answer and not needs_decoding(source):
            self._load_names(doc, source, quiet=True)       # (a plain file: nothing to decode, nothing to ask)
            return
        if answer != "yes":
            yes = self._ask_names(source)
            self._store_names_answer(root, yes)
            if doc is not self._doc:
                return               # the page moved on while the question was up
            if not yes:
                self._sync_names_btn()
                return
        self._load_names(doc, source, quiet=(answer == "yes"))

    def _ask_names(self, source) -> bool:
        from PySide6.QtWidgets import QMessageBox
        from ui.modal_helpers import question_window_modal
        # (only ever for names packed in the encrypted archive: see _maybe_offer_names)
        text = t("cheats.names_ask_archive", file=Path(source[1]).name)
        reply = question_window_modal(
            self, t("cheats.names_title"), text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
            button_texts={QMessageBox.StandardButton.Yes: t("cheats.names_yes"),
                          QMessageBox.StandardButton.No: t("cheats.names_no")})
        return reply == QMessageBox.StandardButton.Yes

    def _load_names(self, doc, source, quiet: bool):
        """Read the names for *doc* — off the GUI thread unless they are
        already in memory — and show them. *quiet*: say nothing if there turn
        out to be none, for a read nobody asked for just now."""
        from core.engines.rpgmaker_names import cached_names
        raw = cached_names(source)
        if raw is not None:
            self._names_arrived(doc, raw, quiet)
            return
        worker = _NamesWorker(source, self)
        self._names_workers.append(worker)
        # (usually a small file read in no time, so the sheet waits a moment before showing: see _aux_busy_begin)
        self._aux_busy_begin(t("cheats.names_loading"), delay_ms=300)

        def _arrived(names, d=doc, q=quiet):
            self._aux_busy_end()
            self._names_arrived(d, names, q)

        worker.done.connect(_arrived)
        # Released on QThread.finished, not on done: done is emitted from
        # inside run(), and deleting a thread still returning from it aborts.
        worker.finished.connect(lambda w=worker: self._names_worker_gone(w))
        worker.start()

    def _names_worker_gone(self, worker):
        try:
            self._names_workers.remove(worker)
        except ValueError:
            pass
        worker.deleteLater()

    def _names_arrived(self, doc, raw, quiet: bool):
        if doc is not self._doc:
            return
        from core.engines.rpgmaker_names import names_for_fields
        labels = names_for_fields(doc.fields, raw, self._names_family(doc)) if raw else {}
        if not labels:
            self._sync_names_btn()
            if not quiet:
                from ui.modal_helpers import information_window_modal
                information_window_modal(self, t("cheats.names_title"),
                                         t("cheats.names_none"))
            return
        self._names, self._names_doc, self._names_raw = labels, doc, raw
        self._sync_names_btn()
        self._render_page()

    def _sync_names_btn(self):
        """The show/hide button: there when names are on screen (to hide
        them) or this game said no (to take it back); gone otherwise."""
        self._sync_bag_btn()
        self._sync_code_btn()
        doc = self._doc
        plan = self._names_plan_for(doc) if doc is not None else None
        if plan is not None and self._names_doc is doc and self._names:
            self._names_btn.setText(t("cheats.names_hide"))
            self._names_btn.setToolTip("")
            self._names_btn.setVisible(True)
            return
        if plan is not None and self._names_answer(plan[1]) == "no":
            from core.engines.rpgmaker_names import needs_decoding
            self._names_btn.setText(t("cheats.names_show"))
            self._names_btn.setToolTip(t(
                "cheats.names_show_tip_archive" if needs_decoding(plan[0])
                else "cheats.names_show_tip"))
            self._names_btn.setVisible(True)
            return
        self._names_btn.setVisible(False)

    # ── the party's own rows, one click away ──────────────────────────────────────────────────────────────────
    #
    # A save lists everything the game keeps - every event of every map among it - and what a player comes for is
    # a handful of rows of it: the party's gold, a member's level, the potions. The button narrows the list to
    # those, by kind; the searches and the sort keep working inside it. Which rows they are is the engine's own
    # layout (core.engines.rpgmaker_names.party_rows) or, for Ren'Py, the counts of its inventories' rows.

    _PARTY_KEYS = (("general", "cheats.party_general"), ("items", "cheats.party_items"),
                   ("weapons", "cheats.party_weapons"), ("armors", "cheats.party_armors"))

    def _party_data(self) -> dict:
        """{"views": {key: [rows]} in the order of the tabs - "general", "actor:<id>" per character, "items",
        "weapons", "armors" -, "actors": {key: {"id", "name", "in_party"}}, "equips": {label: table}} for the
        save on screen; the views empty when it keeps no party."""
        doc = self._doc
        empty = {"views": {}, "actors": {}, "equips": {}}
        if doc is None:
            return empty
        # (for the list of rows as it is: an entry added on Apply makes the document read them all again)
        memo = getattr(self, "_party_memo", None)
        if memo is not None and memo[0] is doc and memo[1] is doc.fields:
            return memo[2]
        data = {"views": {}, "actors": {}, "equips": {}}
        try:
            if self._is_renpy(doc):
                # (the carried items: item_lists puts its best guess of that list first - the others are a shop's
                # stock, a chest, a snapshot of the inventory)
                for info in self._item_lists():
                    wanted = {label for label in doc.row_counts(info["box"]).values() if label}
                    rows = [f for f in doc.fields if f.label in wanted]
                    if rows:
                        data["views"]["items"] = rows
                        break
            else:
                from core.engines.rpgmaker_names import party_rows
                fmt = getattr(doc, "_fmt", None)
                if hasattr(fmt, "party_views"):
                    # (Wolf RPG: the reader knows its own tables - it gives the paths of their values)
                    by_path = {f.path: f for f in doc.fields}
                    found = {}
                    for view, paths in fmt.party_views().items():
                        if view == "actors":
                            found[view] = [dict(a, rows=[by_path[p] for p in a["rows"] if p in by_path])
                                           for a in paths]
                        else:
                            found[view] = [by_path[p] for p in paths if p in by_path]
                else:
                    party = fmt.party() if hasattr(fmt, "party") else None
                    found = party_rows(doc.fields, self._names_family(doc), party)
                if found.get("general"):
                    data["views"]["general"] = found["general"]
                for actor in found.get("actors", ()):
                    key = f"actor:{actor['id']}"
                    data["views"][key] = actor["rows"]
                    data["actors"][key] = actor
                for view in ("items", "weapons", "armors"):
                    if found.get(view):
                        data["views"][view] = found[view]
                data["equips"] = found.get("equips", {})
        except Exception as e:
            logger.debug(f"Save editor: the party's rows could not be told apart ({e})")
            data = empty
        self._party_memo = (doc, doc.fields, data)
        return data

    def _party_index(self) -> dict:
        """{view: [rows]} of the party views the save on screen has, in the order of the tabs."""
        return self._party_data()["views"]

    def _party_fields(self, view: str) -> list:
        """The rows of the party view *view*, [] when there is no such view."""
        return list(self._party_index().get(view, ())) if view else []

    def _party_title(self, view: str) -> str:
        """What the tab of *view* is called: the kind of rows, or the character's name - as the save has it,
        else as the game's database does (2000/2003, with the names on), else its number."""
        actor = self._party_data()["actors"].get(view)
        if actor is None:
            return t(dict(self._PARTY_KEYS).get(view, "cheats.party_items"))
        name = actor["name"]
        if not name and self._names and self._names_doc is self._doc:
            name = str((self._names_raw or {}).get("actors", {}).get(actor["id"], "") or "")
        return name or t("cheats.party_actor", n=actor["id"])

    def _sync_party_btn(self):
        if not hasattr(self, "_party_btn"):
            return
        index = self._party_index()
        if self._party_view and self._party_view not in index:
            self._party_view = ""
        self._party_btn.setVisible(bool(index))
        self._party_btn.setText(t("cheats.party_whole_save" if self._party_view else "cheats.party_view"))
        self._party_btn.setToolTip("" if self._party_view else t("cheats.party_view_tip"))
        self._sync_party_tabs()

    def _sync_party_tabs(self):
        """The strip of tabs as the party views are now, shown while one of them is on."""
        tabs = getattr(self, "_party_tabs", None)
        if tabs is None:
            return
        index = self._party_index()
        actors = self._party_data()["actors"]
        titles = {view: self._party_title(view) for view in index}
        # (two characters of one name - a hero and its other form - are told apart by their numbers)
        twice = {title for title in titles.values() if list(titles.values()).count(title) > 1}
        for view, title in titles.items():
            if title in twice and view in actors:
                titles[view] = f"{title} #{actors[view]['id']}"
        # (the number on each tab is the number of rows the list then shows)
        wanted = [(view, t("cheats.party_entry", view=titles[view], n=len(rows)),
                   bool(view in actors and not actors[view]["in_party"])) for view, rows in index.items()]
        tabs.blockSignals(True)
        try:
            if wanted != self._party_tabs_sig:
                self._party_tabs_sig = wanted
                while tabs.count():
                    tabs.removeTab(0)
                for view, title, away in wanted:
                    at = tabs.addTab(title)
                    tabs.setTabData(at, view)
                    if away:
                        tabs.setTabToolTip(at, t("cheats.party_away_tip"))
            for at in range(tabs.count()):
                if tabs.tabData(at) == self._party_view:
                    tabs.setCurrentIndex(at)
                    break
        finally:
            tabs.blockSignals(False)
        tabs.setVisible(bool(self._party_view) and tabs.count() > 0)

    def _party_tab_chosen(self, at: int):
        view = self._party_tabs.tabData(at) if at >= 0 else None
        if view and view != self._party_view and self._party_view:
            self._set_party_view(view)

    def _toggle_party(self):
        """The party's rows instead of the whole save, and back."""
        index = self._party_index()
        if not index:
            self._sync_party_btn()
            return
        self._set_party_view("" if self._party_view else next(iter(index)))

    def _party_hint_of(self, f) -> str:
        """What a row of a character is, when its label does not say: the parameter a bonus adds to ("Attack
        bonus" beside param_plus.2), or the weapon or armor an equipment slot's number stands for."""
        label = f.label
        if "lus" not in label and "_mod" not in label and "equips" not in label and "_id" not in label:
            return ""
        family = self._names_family(self._doc)
        if not family:
            return ""
        try:
            from core.engines.rpgmaker_names import stat_key
            key = stat_key(label, family)
            if key:
                return t("cheats.stat_bonus", stat=t("cheats.stat_" + key))
            table = self._party_data()["equips"].get(label)
            if table and self._names and self._names_doc is self._doc:
                return str((self._names_raw or {}).get(table, {}).get(int(f.value), "") or "")
        except Exception:
            pass
        return ""

    def _set_party_view(self, view: str):
        """Narrow the list to the party's rows of kind *view* ("" for the whole save again)."""
        self._reset_idle_save_timer()
        self._drop_jump_back()
        self._party_view = view if (not view or view in self._party_index()) else ""
        if self._party_view:
            # (the rows of a view sit in several of the save's own groups: a group chosen before would hide them)
            self._group_combo.blockSignals(True)
            self._group_combo.setCurrentIndex(0)
            self._group_combo.blockSignals(False)
        self._sync_party_btn()
        self._page = 0
        self._render_page()

    # ── the party's bag: things it does not carry yet ─────────────────────────
    #
    # An RPG Maker save keeps the party's items, weapons and armors as a table of id -> how many. A thing the
    # party has never had is simply not in it, so the editor has no row to change: it is ADDED, by the name the
    # game's database gives it (core.engines.rpgmaker_names), and written on Apply with every other edit. Only
    # here: a Ren'Py inventory, say, keeps a whole object per item, which a new count alone would not make.

    _BAG_TABLES = (("items", "cheats.bag_items"), ("weapons", "cheats.bag_weapons"), ("armors", "cheats.bag_armors"))

    def _bag_container(self, doc, table: str):
        """The path of the party's *table* in *doc*, whichever RPG Maker laid it out (see bag_tails), or None."""
        from core.engines.rpgmaker_names import bag_tails
        for tail in bag_tails(self._names_family(doc), table):
            cont = doc.find_container(tail)
            if cont is not None:
                return cont
        return None

    def _bag_names(self, doc) -> dict:
        """{table: {id: name}} for the bag tables this save has and the game names; {} when there are none.
        For a Wolf RPG save, the things its game lists past the end of the save's tables (SaveDocument.bag_room):
        the others have their row already, whatever its count."""
        if doc is None or getattr(doc, "read_only", False):
            return {}
        if self._is_wolf(doc):
            memo = getattr(self, "_wolf_room_memo", None)
            if memo is None or memo[0] is not doc or memo[1] is not doc.fields:
                memo = self._wolf_room_memo = (doc, doc.fields, doc.bag_room())
            return memo[2]
        if self._names_doc is not doc or not self._names:
            return {}
        plan = self._names_plan_for(doc)
        if plan is None:
            return {}
        from core.engines.rpgmaker_names import cached_names
        raw = cached_names(plan[0]) or {}
        out = {}
        for table, _key in self._BAG_TABLES:
            if raw.get(table) and self._bag_container(doc, table) is not None:
                out[table] = raw[table]
        return out

    def _sync_bag_btn(self):
        if not hasattr(self, "_bag_btn"):
            return
        self._bag_btn.setVisible(bool(self._bag_names(self._doc)))
        self._sync_rows_btn()
        self._sync_party_btn()
        if hasattr(self, "_slots_btn"):
            self._slots_btn.setVisible(bool(self._slot_tables(self._doc)))
        adds = getattr(self, "_pending_adds", [])
        if adds:
            listed = ", ".join(a["show"] for a in adds)
            self._bag_pending_lbl.setText(t("cheats.bag_pending", list=listed))
        self._bag_pending_row.setVisible(bool(adds))

    def _clear_bag_adds(self):
        self._pending_adds = []
        self._sync_bag_btn()

    _SLOT_TABLES = (("switches", "cheats.slots_switches"), ("variables", "cheats.slots_variables"))

    def _slot_tables(self, doc) -> dict:
        """{"switches" | "variables": (where the list is, {id: name})} for the RPG Maker save *doc*, with the game's
        names read; {} otherwise. Only the ids the game names (its System file's list): the engine sets no other."""
        if doc is None or getattr(doc, "read_only", False) or self._names_doc is not doc or not self._names:
            return {}
        plan = self._names_plan_for(doc)
        if plan is None:
            return {}
        memo = getattr(self, "_slots_memo", None)
        if memo is not None and memo[0] is doc:
            return memo[1]
        from core.engines.rpgmaker_names import cached_names, slot_tails
        raw = cached_names(plan[0]) or {}
        out = {}
        for table, _key in self._SLOT_TABLES:
            if not raw.get(table):
                continue
            for tail in slot_tails(self._names_family(doc), table):
                cont = doc.find_list(tail)
                if cont is not None:
                    out[table] = (cont, raw[table])
                    break
        self._slots_memo = (doc, out)
        return out

    def _slot_set(self, doc, table) -> set:
        """The ids of *table* that have a value in the save, or are about to."""
        from core.engines.rpgmaker_names import thing_of
        have = set()
        family = self._names_family(doc)
        for f in doc.fields:
            hit = thing_of(f.label, family)
            if hit is not None and hit[0] == table:
                have.add(int(hit[1]))
        have |= {int(a["key"]) for a in self._pending_adds if a.get("slot_table") == table}
        return have

    def _open_slot_picker(self, start_table: str = "", start_filter: str = ""):
        """Give a value to a switch or variable this save has none for (the game never set it): picked by its name
        in the game, or by its number. Proved and written on Apply (SaveDocument.fill_slot)."""
        doc = self._doc
        tables = self._slot_tables(doc)
        if not tables:
            return
        self._reset_idle_save_timer()
        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        dlg = QDialog(self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(t("cheats.slots_title"))
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(10)
        kind = QComboBox()
        for table, key in self._SLOT_TABLES:
            if table in tables:
                kind.addItem(t(key), table)
        if start_table and kind.findData(start_table) >= 0:
            kind.setCurrentIndex(kind.findData(start_table))
        outer.addWidget(kind)
        note = QLabel(t("cheats.slots_note"))
        note.setWordWrap(True)
        note.setObjectName("cheats_holding")
        outer.addWidget(note)
        search = QLineEdit()
        search.setPlaceholderText(t("cheats.slots_filter"))
        search.setClearButtonEnabled(True)
        outer.addWidget(search)
        if start_filter:
            search.setText(start_filter)
        listing = QListWidget()
        listing.setMinimumSize(scaled(380, self), scaled(300, self))
        outer.addWidget(listing, 1)
        empty = QLabel(t("cheats.slots_none_left"))
        empty.setObjectName("cheats_holding")
        empty.setVisible(False)
        outer.addWidget(empty)
        value_row = QHBoxLayout()
        value_lbl = QLabel(t("cheats.slots_value"))
        value_row.addWidget(value_lbl)
        number = QSpinBox()
        number.setRange(-99_999_999, 99_999_999)       # (the editors' own bounds for a variable)
        number.setValue(1)
        value_row.addWidget(number)
        on_lbl = QLabel(t("cheats.slots_on"))
        value_row.addWidget(on_lbl)
        value_row.addStretch(1)
        outer.addLayout(value_row)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton(t("common.cancel"))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton(t("cheats.slots_ok"))
        ok.setDefault(True)
        ok.setEnabled(False)
        ok.clicked.connect(dlg.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        def fill():
            table = kind.currentData()
            is_var = table == "variables"
            number.setVisible(is_var)
            on_lbl.setVisible(not is_var)
            listing.clear()
            q = search.text().strip().casefold().lstrip("#")
            names = tables[table][1] if table in tables else {}
            have = self._slot_set(doc, table)
            shown = 0
            for ident, name in sorted(names.items()):
                if ident in have:
                    continue
                text = f"#{ident}   {name}" if name else f"#{ident}"
                if q and q not in text.casefold() and q != str(ident):
                    continue
                it = QListWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, (ident, name))
                listing.addItem(it)
                shown += 1
                if q.isdigit() and int(q) == ident:
                    listing.setCurrentItem(it)          # (asked by its number: that one, not one containing it)
            if listing.count() == 1:
                listing.setCurrentRow(0)
            empty.setVisible(shown == 0 and not q)
            ok.setEnabled(listing.currentItem() is not None)

        kind.currentIndexChanged.connect(lambda _i: fill())
        search.textChanged.connect(lambda _t: fill())
        listing.currentItemChanged.connect(lambda cur, _prev: ok.setEnabled(cur is not None))
        listing.itemDoubleClicked.connect(lambda _it: dlg.accept())
        fill()
        if dlg.exec() != QDialog.DialogCode.Accepted or listing.currentItem() is None:
            return
        table = kind.currentData()
        ident, name = listing.currentItem().data(Qt.ItemDataRole.UserRole)
        value = int(number.value()) if table == "variables" else True
        what = name or t(f"cheats.thing_{table}", id=ident)
        shown_value = value if table == "variables" else t("cheats.slots_on_short")
        self._pending_adds.append({"slot": tables[table][0], "slot_table": table, "bag": "", "box": None,
                                   "key": int(ident), "value": value, "show": f"{what} = {shown_value}"})
        self._sync_bag_btn()

    def _open_bag_picker(self, start_table: str = "", start_filter: str = ""):
        doc = self._doc
        tables = self._bag_names(doc)
        if not tables:
            return
        self._reset_idle_save_timer()
        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        dlg = QDialog(self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(t("cheats.bag_title"))
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(10)
        from core.engines.rpgmaker_names import is_divider_name

        def held(table) -> set:
            """The ids already in the bag, or about to be."""
            cont = None if self._is_wolf(doc) else self._bag_container(doc, table)
            # (by the label's last step: a Ruby path ends in the pair's index, not the thing's id)
            have = {f.label.rsplit(".", 1)[-1] for f in doc.fields if cont is not None and f.path[:-1] == cont}
            have |= {str(a["key"]) for a in self._pending_adds if a.get("bag") == table}
            return have

        def offered(table) -> list:
            """[(id, name)] the party can still be given: the game's things of *table* it does not carry (a
            row in the bag, whatever its count, is edited where it is), less the database's dividers -
            "-----Recovery Items", "■■■ Chapter 1 ■■■" - which are headings between groups, not things."""
            have = held(table)
            return [(item_id, name) for item_id, name in sorted(tables.get(table, {}).items())
                    if str(item_id) not in have and not is_divider_name(name)]

        # (the number beside each kind is the number of entries the list below then has)
        kind = QComboBox()
        for table, key in self._BAG_TABLES:
            if table in tables:
                kind.addItem(t("cheats.bag_kind_n", kind=t(key), n=len(offered(table))), table)
        if start_table and kind.findData(start_table) >= 0:
            kind.setCurrentIndex(kind.findData(start_table))
        outer.addWidget(kind)
        search = QLineEdit()
        search.setPlaceholderText(t("cheats.bag_filter"))
        search.setClearButtonEnabled(True)
        outer.addWidget(search)
        if start_filter:
            search.setText(start_filter)
        listing = QListWidget()
        listing.setMinimumSize(scaled(360, self), scaled(320, self))
        outer.addWidget(listing, 1)
        shown_lbl = QLabel("")
        shown_lbl.setObjectName("cheats_holding")
        outer.addWidget(shown_lbl)
        empty = QLabel(t("cheats.bag_none_left"))
        empty.setObjectName("cheats_holding")
        empty.setVisible(False)
        outer.addWidget(empty)
        qty_row = QHBoxLayout()
        qty_row.addWidget(QLabel(t("cheats.bag_qty")))
        qty = QSpinBox()
        qty.setRange(1, 99)             # (the engines' own most of one thing: maxItems / max_item_number)
        qty.setValue(1)
        qty_row.addWidget(qty)
        qty_row.addStretch(1)
        outer.addLayout(qty_row)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton(t("common.cancel"))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton(t("cheats.bag_add_ok"))
        ok.setDefault(True)
        ok.setEnabled(False)
        ok.clicked.connect(dlg.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        def fill():
            table = kind.currentData()
            listing.clear()
            q = search.text().strip().casefold()
            can_take = offered(table)
            shown = 0
            for item_id, name in can_take:
                text = f"{name}   (#{item_id})"
                # (by its name, or by its number as the rows show it: "#41")
                if q and q not in text.casefold():
                    continue
                it = QListWidgetItem(text)
                it.setData(Qt.ItemDataRole.UserRole, (item_id, name))
                listing.addItem(it)
                shown += 1
            if listing.count() == 1:
                listing.setCurrentRow(0)
            empty.setVisible(shown == 0 and not q)
            shown_lbl.setText(t("cheats.pick_shown", shown=shown, total=len(can_take)))
            shown_lbl.setVisible(bool(can_take))
            ok.setEnabled(listing.currentItem() is not None)

        kind.currentIndexChanged.connect(lambda _i: fill())
        search.textChanged.connect(lambda _t: fill())
        listing.currentItemChanged.connect(lambda cur, _prev: ok.setEnabled(cur is not None))
        listing.itemDoubleClicked.connect(lambda _it: dlg.accept())
        fill()
        if dlg.exec() != QDialog.DialogCode.Accepted or listing.currentItem() is None:
            return
        item_id, name = listing.currentItem().data(Qt.ItemDataRole.UserRole)
        self._pending_adds.append({"bag": kind.currentData(), "box": None, "key": item_id,
                                   "value": int(qty.value()), "show": f"{name} ×{int(qty.value())}",
                                   "wolf": self._is_wolf(doc)})
        self._sync_bag_btn()

    def _table_of(self, f):
        """SaveDocument.table_at for *f*, worked out once per table and document (a page lists many of one)."""
        doc = self._doc
        if doc is None or getattr(doc, "read_only", False):
            return None
        memo = getattr(self, "_table_memo", None)
        if memo is None or memo[0] is not doc:
            memo = self._table_memo = (doc, {})
        parent = f.path[:-1] if len(f.path) > 1 else f.path
        if len(f.path) > 1 and parent in memo[1]:
            return memo[1][parent]
        info = doc.table_at(f.path)
        if len(f.path) > 1:
            memo[1][parent] = info
        return info

    # ── where a "+" is worth showing ──────────────────────────────────────────────────────────────────────────
    #
    # A format answers table_at for any container of plain values of one kind, which is what a table IS - and
    # also what most of a save's machinery looks like: an event's {width, height}, a move command's {code,
    # indent}, an actor's experience by class, the two cells of a [name, count] row, a list of quest texts. A "+"
    # beside each of those (a quarter of the rows of some saves) offers to add a third cell to a pair, or a
    # field the game never reads. It is kept for what a player collects: the party's bag, tables keyed by ids,
    # flags and names the game keeps ONE list of - not one per event, per actor, per place.

    # RPG Maker's own tables by id that are not collections: an actor's experience per class, the turns left of
    # the states it has, an interpreter's branches by depth. The engine adds to them itself, when it needs to.
    _ENGINE_TABLES = frozenset({"_exp", "exp", "_stateTurns", "state_turns", "states_turn", "_stateSteps",
                                "state_steps", "_buffTurns", "buff_turns", "_branch", "branch"})
    # Named numbers that are ONE thing, in any engine: a position, a colour, a size, a serialiser's own wrapper
    # ({"instanceID": 0}, {"ticks": ...}). Seen on real Unity saves (2026-12): three quarters of the "+" of a
    # save sat beside the r, g, b, a of its characters' colours.
    _RECORD_HAS = (frozenset("xy"), frozenset("rgb"), frozenset({"width", "height"}), frozenset({"min", "max"}))
    _RECORD_IN = (frozenset("xyzw"), frozenset("rgba"),
                  frozenset({"x", "y", "w", "h", "width", "height", "left", "top", "right", "bottom", "refreshrate"}),
                  frozenset({"min", "max", "value", "current"}))
    _RECORD_ALONE = frozenset({"instanceid", "ticks", "value__", "m_fileid", "m_pathid"})
    # ...and a block of settings, by what its table is called: a new name there is one the game never reads.
    _RECORD_WORDS = ("setting", "config", "option", "preference", "prefs", "resolution", "keybind")
    # The same table in this many places is a part of each of them (every event's, every actor's), not a list.
    _REPEATED_TABLE = 3

    @staticmethod
    def _label_parent(label: str) -> str:
        """The label of the container a value's own label puts it in ("a.b.3" and "a.b[3]" are in "a.b")."""
        if label.endswith("]") and "[" in label and label[label.rindex("[") + 1:-1].isdigit():
            return label[:label.rindex("[")]
        return label.rsplit(".", 1)[0] if "." in label else ""

    @staticmethod
    def _label_shape(label: str) -> str:
        """*label* with every step that says WHICH of several alike things it is written "#": a number (a place
        in a list, an id), the id an object carries ("Quest[q1]" → "Quest[#]") and the step before it when it
        is that same id ("quests.q1.Quest[q1]" → "quests.#.Quest[#]", how a table of objects reads)."""
        steps = label.split(".")
        out = []
        for i, step in enumerate(steps):
            named = re.match(r"^(.*)\[([^\[\]]+)\]$", step)
            if step.isdigit():
                out.append("#")
            elif named:
                out.append(f"{named.group(1)}[#]")
                if i and steps[i - 1] == named.group(2):
                    out[-2] = "#"
            else:
                out.append(re.sub(r"\[\d+\]", "[#]", step))
        return ".".join(out)

    def _table_stats(self) -> dict:
        """{"shapes": {a table's shape: how many containers have it}, "prose": {tables holding a sentence}}, for
        the document on screen, in one pass over its values."""
        doc = self._doc
        memo = getattr(self, "_table_stats_memo", None)
        if memo is not None and memo[0] is doc and memo[2] is doc.fields:
            return memo[1]
        parents, prose = set(), set()
        for x in getattr(doc, "fields", None) or []:
            parent = self._label_parent(x.label)
            parents.add(parent)
            if x.kind == "str" and parent not in prose:
                v = x.value
                if isinstance(v, str) and (len(v) > 48 or any(ch.isspace() for ch in v.strip())):
                    prose.add(parent)
        shapes = {}
        for parent in parents:
            shape = self._label_shape(parent)
            shapes[shape] = shapes.get(shape, 0) + 1
        stats = {"shapes": shapes, "prose": prose}
        self._table_stats_memo = (doc, stats, doc.fields)
        return stats

    def _table_worth_adding(self, f, info) -> bool:
        """Whether one more entry in the table *f* sits in is something to offer (see above). The party's bag
        and a table counting an inventory's items are settled before this is asked."""
        table = self._label_parent(f.label)
        steps = table.split(".") if table else []
        last = steps[-1] if steps else ""
        stats = self._table_stats()
        shape = self._label_shape(table)
        # (a number or an object's id in the label after its first step - "events.12.flags",
        # "quests.q1.Quest[q1].steps": the table belongs to one of several alike things)
        inside_many = "#" in shape.split(".")[1:] or "[#]" in shape
        if inside_many and stats["shapes"].get(shape, 0) >= self._REPEATED_TABLE:
            return False
        if (getattr(self._doc, "engine", "") or "").startswith("RPG Maker"):
            if last in self._ENGINE_TABLES:
                return False
            # RPG Maker names its things by number: a table of them is keyed by ids ("17", "35,1,A"), and an
            # object with named fields is a record of the engine's or of a plugin's, whatever its values are.
            keys = [k for k in info["taken"] if not k.startswith("@")]
            if info["key"] == "str" and not all(k[:1].isdigit() for k in keys):
                return False
            return True
        if info["key"] == "str" and self._is_record(info["taken"], table):
            return False
        if info["key"] == "index":
            # A list of names (unlocked scenes, days, places) takes one more name. A list inside a list is a row
            # of a table - [who, how much] -, and a list of sentences is the game's text.
            if last.isdigit() or table in stats["prose"]:
                return False
        return True

    def _is_record(self, taken, table: str) -> bool:
        """Whether a table of named numbers is one record (see _RECORD_HAS) and not a collection: by its keys,
        or by its name. A table keyed by ids ("100001", "17_3") is always a collection."""
        keys = {str(k).lower() for k in taken}
        if not keys or all(k[:1].isdigit() for k in keys):
            return False
        if keys <= self._RECORD_ALONE:
            return True
        if any(has <= keys and keys <= within for has, within in zip(self._RECORD_HAS, self._RECORD_IN)):
            return True
        name = table.lower()
        return any(word in name for word in self._RECORD_WORDS)

    def _add_entry_button(self, f):
        """The "+" of a row: one more entry in the table the value sits in, typed in (_open_add_entry) - a name
        or a number and its value, or a value at the end of a list. None where there is nothing to add that
        way, and where a button of its own already adds by name: the party's bag ("+ Add to the inventory",
        which lists the game's things the party does not carry - beside the count of one it does carry, a "+"
        opening that same list read as "one more of this") and a Ren'Py inventory ("Add to an inventory"). With
        the "+ on every table" tick, beside every value whose table can take an entry, those included."""
        info = self._table_of(f)
        if info is None:
            return None
        from core.engines.rpgmaker_names import _BAG_RE
        bag = None if self._add_everywhere() else _BAG_RE.search(f.label)
        if self._add_everywhere():
            pass                            # (asked for beside every table that can take an entry)
        elif bag:
            memo = getattr(self, "_bag_memo", None)
            state = (self._doc, self._names_doc, len(self._names))
            if memo is None or memo[0] != state:
                memo = self._bag_memo = (state, self._bag_names(self._doc))
            if bag.group(1) in memo[1]:
                return None                 # (the bag's own button does it, by name)
        elif self._tally_of(f) is not None:
            return None                     # (a table only counting a list's items: "Add to an inventory")
        else:
            memo = getattr(self, "_table_worth_memo", None)
            if memo is None or memo[0] is not self._doc:
                memo = self._table_worth_memo = (self._doc, {})
            verdicts = memo[1]
            if info["box"] not in verdicts:
                verdicts[info["box"]] = self._table_worth_adding(f, info)
            if not verdicts[info["box"]]:
                return None
        btn = QPushButton("+")
        btn.setObjectName("cheats_hold_btn")
        btn.setFixedSize(scaled(24, self), scaled(24, self))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(t("cheats.add_entry_tip", table=self._table_label(f, info)))
        btn.clicked.connect(lambda _c=False, fld=f, inf=info: self._open_add_entry(fld, inf))
        return btn

    @staticmethod
    def _table_label(f, info) -> str:
        """The table's own name: the value's label without its last step (its key, or its place in the list)."""
        label = f.label
        if info["key"] == "index" and label.endswith("]") and "[" in label:
            return label[:label.rindex("[")]
        return label.rsplit(".", 1)[0] if "." in label else label

    def _open_add_entry(self, f, info):
        """One more entry in the table *f* sits in: a key (a name, or a number) and a value of the kind the table
        holds, or just a value at the end of a list. Written on Apply, proved first (SaveDocument.add_entry)."""
        doc = self._doc
        if doc is None:
            return
        self._reset_idle_save_timer()
        table = self._table_label(f, info)
        dlg = QDialog(self)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setWindowTitle(t("cheats.add_entry_title"))
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(10)
        where = QLabel(t("cheats.add_entry_where", table=table))
        where.setWordWrap(True)
        where.setMinimumWidth(scaled(360, self))
        outer.addWidget(where)
        key_edit = key_spin = None
        if info["key"] == "str":
            outer.addWidget(QLabel(t("cheats.add_entry_key")))
            key_edit = QLineEdit()
            outer.addWidget(key_edit)
        elif info["key"] == "int":
            outer.addWidget(QLabel(t("cheats.add_entry_key")))
            key_spin = QSpinBox()
            key_spin.setRange(0, 2_147_483_647)
            taken = [int(k) for k in info["taken"] if k.lstrip("-").isdigit()]
            key_spin.setValue(max(taken, default=0) + 1)
            outer.addWidget(key_spin)
        else:
            note = QLabel(t("cheats.add_entry_index"))
            note.setObjectName("cheats_holding")
            outer.addWidget(note)
        outer.addWidget(QLabel(t("cheats.add_entry_value")))
        kind = info["kind"]
        if kind == "bool":
            value_w = QCheckBox()
            value_w.setChecked(True)
        elif kind == "int":
            value_w = QSpinBox()
            value_w.setRange(-2_147_483_648, 2_147_483_647)
            value_w.setValue(1)
        elif kind == "float":
            value_w = QDoubleSpinBox()
            value_w.setDecimals(4)
            value_w.setRange(-1e12, 1e12)
            value_w.setValue(1.0)
        else:
            value_w = QLineEdit()
        outer.addWidget(value_w)
        problem = QLabel("")
        problem.setObjectName("cheats_holding")
        problem.setWordWrap(True)
        problem.setVisible(False)
        outer.addWidget(problem)
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton(t("common.cancel"))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton(t("cheats.bag_add_ok"))
        ok.setDefault(True)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        queued = {str(a["key"]) for a in self._pending_adds if a.get("box") == info["box"]}

        def key_now():
            if key_edit is not None:
                return key_edit.text().strip()
            if key_spin is not None:
                return int(key_spin.value())
            return None

        renpy = getattr(doc, "engine", "") == "Ren'Py"

        def check():
            k = key_now()
            msg = ""
            if info["key"] == "str" and not k:
                msg = t("cheats.add_entry_need_key")
            elif renpy and isinstance(k, str) and k.startswith("_"):
                msg = t("cheats.add_entry_underscore")      # (Ren'Py keeps such names for itself)
            elif k is not None and (str(k) in info["taken"] or str(k) in queued):
                msg = t("cheats.add_entry_taken")
            elif kind == "str" and not value_w.text().strip():
                msg = t("cheats.add_entry_need_value")
            problem.setText(msg)
            problem.setVisible(bool(msg))
            ok.setEnabled(not msg)

        for sig in ((key_edit.textChanged,) if key_edit is not None else ()) + \
                ((key_spin.valueChanged,) if key_spin is not None else ()) + \
                ((value_w.textChanged,) if kind == "str" else ()):
            sig.connect(lambda *_a: check())
        ok.clicked.connect(dlg.accept)
        check()
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        key = key_now()
        if kind == "bool":
            value = bool(value_w.isChecked())
        elif kind == "int":
            value = int(value_w.value())
        elif kind == "float":
            value = float(value_w.value())
        else:
            value = value_w.text()
        shown = f"{table}.{key} = {value}" if key is not None else f"{table} + {value}"
        self._pending_adds.append({"bag": "", "box": info["box"], "key": key, "value": value, "show": shown})
        self._sync_bag_btn()

    def _toggle_names(self):
        doc = self._doc
        plan = self._names_plan_for(doc) if doc is not None else None
        if plan is None:
            self._names_btn.setVisible(False)
            return
        source, root = plan
        self._reset_idle_save_timer()
        if self._names_doc is doc and self._names:
            self._store_names_answer(root, False)
            self._names, self._names_doc = {}, None
            self._sync_names_btn()
            self._render_page()
            return
        self._store_names_answer(root, True)
        self._names_offered_doc = doc
        self._load_names(doc, source, quiet=False)

    def _field_row(self, f) -> QWidget:
        row = QFrame()
        row.setObjectName("cheats_field")
        line = QHBoxLayout(row)
        line.setContentsMargins(12, 5, 12, 5)
        line.setSpacing(10)
        # With a group chosen every row would open with the same prefix, which
        # is noise. It comes off the text only: the hold key and the tooltip
        # stay the full label, because that is what identifies the value.
        shown = f.label
        if self._prefix and shown.startswith(self._prefix):
            shown = shown[len(self._prefix):]
        # What the game itself calls this switch or variable, beside the
        # number rather than instead of it: the label stays the identity.
        # Part of the shown text, so a row too narrow for it still has it
        # whole in the tooltip ElidedLabel puts up when it shortens one.
        game_name = self._game_name_of(f)
        if game_name:
            shown = f"{shown} — {game_name}"
        elif f.kind in ("int", "float"):
            # What a number counts, when the save keeps it under another object (Ren'Py: an inventory slot whose
            # item is listed elsewhere, see core.save_editor.links): the item, beside the bare path.
            who = self._who_of(f).split(" · ")[0]
            if who and who not in f.label:
                shown = f"{shown} — {who}"
        # The hover says everything the row is known by, whether or not the row is wide enough to show it: the
        # whole label, the game's own name for it (RPG Maker), and what it is when the value belongs to a named
        # thing kept elsewhere (an inventory's count stored under the item's name: core.save_editor.links).
        # On the row, not the label: a label shows no tip of its own (own_tooltip=False), so the row's comes up.
        name = ElidedLabel(shown, own_tooltip=False)
        name.setObjectName("cheats_field_name")
        row.setToolTip(self._row_tooltip(f, game_name))
        line.addWidget(name, 1)
        line.addWidget(self._editor_for(f))

        # A number the save keeps in a second place: the way to it, because the
        # game usually reads one copy and rebuilds the other, and changing the
        # wrong one looks exactly like the editor not working.
        partners = self._links_for(f)
        if partners or self._game_links_of(f) or self._tally_of(f) or self._renpy_facts_of(f) \
                or self._wolf_links_of(f) or self._tyrano_facts_of(f):
            line.addWidget(self._link_button(f, partners))

        # The table this value sits in, when it can take one more entry (SaveDocument.table_at): a way to add one
        # beside it - by name from the game's own list for an RPG Maker party's bag, typed in for any other.
        add_btn = self._add_entry_button(f)
        if add_btn is not None:
            line.addWidget(add_btn)

        # Open/closed padlock. Marks stay selected; the re-apply loop runs
        # only while THIS game is running (see _watch_hold_game).
        # Read-only documents cannot be written, so the lock is inert — showing
        # it as a usable control would promise a rewrite that will never run.
        marked = f.label in self._held
        hold = QPushButton("🔒" if marked else "🔓")
        hold.setObjectName("cheats_hold_btn")
        hold.setCheckable(True)
        hold.setFixedSize(scaled(24, self), scaled(24, self))
        hold.setChecked(marked)
        if getattr(self._doc, "read_only", False):
            hold.setEnabled(False)
            hold.setCursor(Qt.CursorShape.ArrowCursor)
            hold.setToolTip(t("cheats.hold_tip_read_only"))
        else:
            hold.setCursor(Qt.CursorShape.PointingHandCursor)
            hold.setToolTip(t("cheats.hold_tip"))
            hold.toggled.connect(
                lambda on, fld=f, btn=hold: self._toggle_hold(fld, on, btn))
        line.addWidget(hold)
        return row

    def _step_page(self, delta: int):
        self._page += delta
        self._render_page()
        self._reset_idle_save_timer()

    def _jump_page(self, index: int):
        """Go straight to page *index* (0-based) — or the last page, for
        any negative index, without needing the page count up front:
        _render_page's own clamp finds it. Backs «, », and the editable
        page number alike."""
        self._page = index if index >= 0 else 1 << 30
        self._render_page()
        self._reset_idle_save_timer()

    def _editor_for(self, f):
        # An edit made on one page must survive turning to another, so every
        # change is recorded as it happens: the widgets are rebuilt per page,
        # the pending values are not.
        current = self._pending.get(f.path, f.value)
        if f.kind == "bool":
            w = QCheckBox()
            w.setChecked(bool(current))
            w.toggled.connect(lambda v, p=f.path: self._remember(p, bool(v)))
        elif f.kind == "int":
            w = QSpinBox()
            w.setRange(-2_147_483_648, 2_147_483_647)
            w.setValue(int(current))
            w.valueChanged.connect(lambda v, p=f.path: self._remember(p, int(v)))
        elif f.kind == "float":
            w = QDoubleSpinBox()
            w.setDecimals(4)
            w.setRange(-1e12, 1e12)
            w.setValue(float(current))
            w.valueChanged.connect(lambda v, p=f.path: self._remember(p, float(v)))
        else:
            w = QLineEdit(str(current))
            w.setMinimumWidth(scaled(180, self))
            w.textChanged.connect(lambda v, p=f.path: self._remember(p, v))
        w.setObjectName("cheats_value")
        if getattr(self._doc, "read_only", False):
            w.setEnabled(False)
            w.setToolTip(t("cheats.read_only_hint", engine=self._doc.engine))
        self._editors[f.path] = (w, f.kind)
        return w

    def _remember(self, path, value):
        self._pending[path] = value
        self._reset_idle_save_timer()
        # A held field's target tracks what you type, so Apply picks up the
        # latest value rather than whatever was held before — but this is
        # bookkeeping only. It is NOT pushed into a currently-running hold:
        # nothing this page does should reach the file before Apply says so.
        label = next((f.label for f in self._doc.fields if f.path == path), "")
        if label in self._held:
            self._held[label] = value

    def _apply_field_filter(self, text: str):
        """Either search changed: re-list after a pause in typing, at once when
        the field was emptied (there is no word left to wait for the end of).
        The page is rebuilt from scratch, and a save can hold tens of thousands
        of values to look through, so doing it between two letters of one word
        is wasted work the person can watch happen."""
        # Typing in either search is the person taking the list back: a way
        # back to what it showed before a jump is no longer wanted.
        self._drop_jump_back()
        self._reset_idle_save_timer()
        if not text.strip():
            self._filter_timer.stop()
            self._apply_field_filter_now()
            return
        self._filter_timer.start()

    def _apply_field_filter_now(self):
        self._page = 0
        self._render_page()

    @staticmethod
    def _sync_mode(btn, edit, by_value: bool):
        """Reflect a search's name/value mode on its toggle and placeholder."""
        btn.setText("#" if by_value else "Aa")
        btn.setToolTip(t("cheats.filter_mode_value") if by_value
                       else t("cheats.filter_mode_name"))
        edit.setPlaceholderText(t("cheats.filter_by_value") if by_value
                                else t("cheats.filter_by_name"))

    def _sync_filter_mode(self):
        self._sync_mode(self._filter_mode_btn, self._field_filter,
                        getattr(self, "_filter_by_value", False))

    def _toggle_filter_mode(self):
        self._filter_by_value = not getattr(self, "_filter_by_value", False)
        self._sync_filter_mode()
        self._drop_jump_back()
        if self._field_filter.text().strip():
            self._page = 0
            self._render_page()

    # ── the second search ────────────────────────────────────────────────────

    def _fill_filter2_combo(self):
        cur = self._filter2_combo.currentData() or "has"
        self._filter2_combo.blockSignals(True)
        self._filter2_combo.clear()
        self._filter2_combo.addItem(t("cheats.filter2_has"), "has")
        self._filter2_combo.addItem(t("cheats.filter2_not"), "not")
        self._filter2_combo.setCurrentIndex(max(0, self._filter2_combo.findData(cur)))
        self._filter2_combo.blockSignals(False)

    def _sync_filter2(self):
        self._sync_mode(self._filter2_mode_btn, self._field_filter2,
                        self._filter2_by_value)
        self._filter2_toggle.setText("−" if self._filter2_shown else "+")
        self._filter2_toggle.setToolTip(
            t("cheats.filter2_remove") if self._filter2_shown
            else t("cheats.filter2_add"))

    def _toggle_filter2(self):
        self._set_filter2_shown(not self._filter2_shown)

    def _set_filter2_shown(self, shown: bool, render: bool = True):
        """Show or hide the second search. Hiding it empties it, so a search
        nobody can see does not go on narrowing the list."""
        had_effect = self._filter2_shown and bool(self._field_filter2.text().strip())
        self._filter2_shown = shown
        self._filter2_combo.setVisible(shown)
        self._field_filter2.setVisible(shown)
        if not shown:
            self._field_filter2.blockSignals(True)
            self._field_filter2.clear()
            self._field_filter2.blockSignals(False)
        self._sync_filter2()
        self._drop_jump_back()
        if shown:
            self._field_filter2.setFocus()
        elif render and had_effect and self._doc is not None:
            self._page = 0
            self._render_page()

    def _toggle_filter2_mode(self):
        self._filter2_by_value = not self._filter2_by_value
        self._sync_filter2()
        self._drop_jump_back()
        if self._field_filter2.text().strip() and self._doc is not None:
            self._page = 0
            self._render_page()

    def _on_filter2_combo(self, _i: int):
        self._drop_jump_back()
        if self._filter2_shown and self._field_filter2.text().strip() \
                and self._doc is not None:
            self._page = 0
            self._render_page()
            self._reset_idle_save_timer()

    def _reset_filters(self):
        """Empty both searches, quietly, and forget any jump to return from.
        For a different document, or the same one read afresh: neither the
        text nor a saved way back means anything there."""
        for edit in (self._field_filter, self._field_filter2):
            edit.blockSignals(True)
            edit.clear()
            edit.blockSignals(False)
        self._party_view = ""
        self._sync_party_btn()
        self._drop_jump_back()

    def _apply_edits(self):
        if self._doc is None or getattr(self._doc, "read_only", False):
            return
        self._reset_idle_save_timer()
        # Pause an active hold across the write: both write this same file.
        was_holding = self._hold is not None and self._hold.is_running()
        if was_holding:
            self._hold.stop()
        # Before anything is written, and before the typed edits are put into
        # the document, so cancelling leaves both exactly as they were. The
        # game may have saved since this was opened (an autosave is enough,
        # and Ren'Py shifts auto-1 to auto-2 on every one); writing now would
        # put the older copy back over it.
        if self._doc.changed_on_disk():
            logger.info(f"Save editor: {Path(self._loaded_path).name} changed "
                        f"on disk since it was opened — not applying")
            if self._confirm_reload_after_outside_write():
                self._reload_keeping_holds()
            elif was_holding and self._hold is not None:
                self._hold.start()
            return
        from ui.widgets.busy_overlay import busy_over
        added = bool(self._pending_adds)
        done_adds = []
        try:
            # New things in the party's bag first (_open_bag_picker): adding to a table moves no other value's path.
            # Each is proved before it is kept (SaveDocument.add_entry): the save must still read back exactly.
            # (a Wolf table grows up to the thing asked for: the lowest first, so each is one step of its own)
            for add in sorted(self._pending_adds, key=lambda a: int(a["key"]) if a.get("wolf") else -1):
                if add.get("wolf"):
                    with busy_over(self, t("common.please_wait")):
                        self._doc.grow_rows(add["bag"], add["key"], add["value"])
                    done_adds.append(("wolf", None))
                    continue
                if add.get("rows") is not None:
                    with busy_over(self, t("common.please_wait")):
                        self._doc.add_row(add["rows"], add["ref"], add["value"])
                    done_adds.append(("rows", add["rows"]))
                    continue
                if add.get("slot") is not None:
                    with busy_over(self, t("common.please_wait")):
                        self._doc.fill_slot(add["slot"], add["key"], add["value"])
                    done_adds.append(("slot", (add["slot"], add["key"])))
                    continue
                cont = add["box"] if add.get("box") is not None else self._bag_container(self._doc, add["bag"])
                if cont is None:
                    raise SaveEditorError(f"no {add.get('bag')} table in this save")
                with busy_over(self, t("common.please_wait")):
                    self._doc.add_entry(cont, add["key"], add["value"])
                done_adds.append((cont, add["key"]))
            for path, value in self._pending.items():
                self._doc.set_value(path, value)
            # Copying the original aside and re-encoding can be a second or
            # two on a large save; cover the window while it happens.
            with busy_over(self, t("common.please_wait")):
                kept = self._doc.save()
        except Exception as e:
            # Nothing was written: the additions come back out of the document too, so a second Apply starts from
            # the file as it is.
            for cont, key in reversed(done_adds):
                try:
                    if cont == "wolf":
                        self._doc.shrink_rows()
                    elif cont == "rows":
                        self._doc.remove_row(key)
                    elif cont == "slot":
                        self._doc.clear_slot(*key)
                    else:
                        self._doc.remove_entry(cont, key)
                except Exception:
                    pass
            logger.error(f"Saving edits failed: {e}")
            warning_window_modal(self, t("cheats.title"),
                                 t("cheats.write_failed", error=explain(e)))
            if was_holding and self._hold is not None:
                self._hold.start()
            return
        # kept is None when there was nothing left to copy aside — the file
        # this doc loaded from was already gone (renamed, moved) by the
        # time save() ran; see backup_original's own docstring. The write
        # itself still happened, so this is still a real "applied", just
        # named from the doc's own loaded path rather than the copy.
        applied_name = kept.name if kept is not None else self._loaded_path.name
        # The file just changed on purpose; the document in memory is its new
        # truth. Without this the next visit saw a different signature and
        # reloaded, and a restore that brought back the old bytes could look
        # like "unchanged" to a stale signature.
        self._loaded_sig = _file_sig(self._loaded_path, self._doc._original)
        self._subtitle.setText(t("cheats.applied", name=applied_name))
        running = self._playing()
        # Marks persist across game stop/start; the loop needs Apply first,
        # then runs only while THIS game is up.
        if self._held:
            for f in self._doc.fields:
                if f.label in self._held:
                    self._held[f.label] = self._pending.get(f.path, f.value)
            self._hold_armed = True
            if running:
                self._start_hold()
            else:
                self._stop_hold()
            self._hold_watch.start()
            self._sync_hold_label()
        elif was_holding and self._hold is not None:
            self._hold.start()
        if running and not (self._hold is not None and self._hold.is_running()):
            warning_window_modal(self, t("cheats.title"),
                                 t("cheats.reload_warning", name=running))
        if added:
            # The file now has rows the page has never listed: read it again (and check it again) to show them.
            self._pending_adds = []
            QTimer.singleShot(0, self._reload_keeping_holds)

    # ── holding values ───────────────────────────────────────────────────────

    def _toggle_hold(self, field, on: bool, btn=None):
        """Toggle a lock mark. Marks stay; the file loop needs Apply + game running."""
        if self._doc is None or getattr(self._doc, "read_only", False):
            if btn is not None:
                btn.blockSignals(True)
                btn.setChecked(False)
                btn.blockSignals(False)
            return
        if on:
            self._held[field.label] = self._pending.get(field.path, field.value)
            if btn is not None:
                btn.setText("🔒")
        else:
            self._held.pop(field.label, None)
            if btn is not None:
                btn.setText("🔓")
            # Unlocking the LAST field stops the loop outright rather than
            # leaving it running against nothing — that is a safety stop,
            # not a new enforcement, so it does not wait on Apply. Unlocking
            # one of SEVERAL held fields is left running unchanged (still
            # enforcing whatever the last Apply set) until Apply says so —
            # same rule as a value edit: nothing reaches the file early.
            if not self._held:
                self._hold_armed = False
                self._stop_hold()
                self._hold_watch.stop()
        self._sync_hold_label()

    def _start_hold(self):
        from core.save_editor import SaveHold

        if (not self._hold_armed or not self._held
                or not self._playing() or self._doc is None
                or getattr(self._doc, "read_only", False)):
            return
        if self._hold is not None:
            self._hold.set_values(self._held)
            if not self._hold.is_running():
                self._hold.start()
            return
        # (opened each round as this document was: with the game's folder and the engine it was read as)
        engine = (getattr(self._entry, "engine", "") or "").strip()
        if not engine:
            try:
                from core.save_editor import registry as _fmt_registry
                engine = _fmt_registry.engine_of(type(self._doc._fmt)) or ""
            except Exception:
                pass
        self._hold = SaveHold(self._doc.path, self._held, self, game_dir=self._game_dir(), engine=engine)
        self._hold.reapplied.connect(lambda _n: self._sync_hold_label())
        self._hold.failed.connect(self._on_hold_failed)
        self._hold.start()

    def _stop_hold(self):
        if self._hold is not None:
            self._hold.stop()
            self._hold.deleteLater()
            self._hold = None

    def _watch_hold_game(self):
        """Pause/resume the re-apply loop with the game; keep the lock marks."""
        if not self._held or not self._hold_armed:
            self._stop_hold()
            if not self._held:
                self._hold_watch.stop()
            self._sync_hold_label()
            return
        if self._stack.currentIndex() != self.STEP_EDIT or self._doc is None:
            return
        if self._playing():
            if self._hold is None or not self._hold.is_running():
                self._start_hold()
            self._sync_hold_label()
            return
        # Game closed: stop checking the file, leave locks selected.
        if self._hold is not None:
            self._stop_hold()
            self._sync_hold_label()

    def _on_hold_failed(self, message: str):
        self._stop_hold()
        self._sync_hold_label()
        warning_window_modal(self, t("cheats.title"),
                             t("cheats.hold_failed", error=message))

    def _sync_hold_label(self):
        active = self._hold is not None and self._hold.is_running()
        if not self._held:
            self._hold_lbl.setText("")
            self._hold_lbl.setVisible(False)
            return
        if active:
            rounds = self._hold.rounds
            self._hold_lbl.setText(t("cheats.holding", count=len(self._held),
                                     rounds=rounds))
        else:
            self._hold_lbl.setText(t("cheats.hold_pending", count=len(self._held)))
        self._hold_lbl.setVisible(True)

    # ── Small helpers ────────────────────────────────────────────────────────

    def _stop_deferred_busy(self):
        busy = getattr(self, "_deferred_busy", None)
        if busy is not None:
            busy.close()
            self._deferred_busy = None

    # ── "please wait" while the game's own files are read for the save on screen ─────────────────────────────
    #
    # The names of its switches, variables and items, and the links from its code, are read by a worker (every
    # map of the game for the links: seconds on a large one) and the rows are drawn again when they arrive. With
    # nothing on screen meanwhile but a greyed button, the click on "Show links from the game's code" looked like
    # it had done nothing. One sheet for however many of those reads run at once, counted, with the seconds.

    def _aux_busy_alive(self) -> bool:
        busy = getattr(self, "_aux_busy", None)
        try:
            return bool(busy is not None and busy.alive() and not busy._overlay._closed)
        except (RuntimeError, AttributeError):
            return False

    def _aux_busy_begin(self, text: str = "", delay_ms: int = 0) -> None:
        self._aux_busy_n = getattr(self, "_aux_busy_n", 0) + 1
        if self._aux_busy_alive():
            return
        self._aux_busy = None
        try:
            if not self.isVisible() or self._stack.currentIndex() != self.STEP_EDIT:
                return
            # (one sheet over the page at a time: this one covers the rows being drawn under it as well)
            self._stop_deferred_busy()
            from ui.widgets.busy_overlay import DeferredBusy
            self._aux_busy = DeferredBusy(self, text or t("common.please_wait"), delay_ms=delay_ms)
        except Exception as e:                  # never let the sheet break the read
            logger.debug(f"Save editor: no please-wait for a read of the game's files ({e})")
            self._aux_busy = None

    def _aux_busy_end(self) -> None:
        self._aux_busy_n = max(0, getattr(self, "_aux_busy_n", 0) - 1)
        if self._aux_busy_n == 0:
            self._aux_busy_drop()

    def _aux_busy_drop(self) -> None:
        busy = self.__dict__.get("_aux_busy")
        self._aux_busy = None
        if busy is not None:
            try:
                busy.close()
            except Exception:
                pass

    def _cancel_row_insert(self):
        """Invalidate any in-flight chunk pump and drop the please-wait.

        If real work was actually thrown away (the queue was not already
        empty) AND this was the field-row list specifically, the page is
        left knowing the current page of fields is incomplete — see
        show_step, which re-renders it when the edit step is re-entered.
        The game list (STEP_PICK) and save list (STEP_SAVES) this same gen
        counter also covers already self-heal: re-entering either re-runs
        the action that built them in the first place (_refresh_games(),
        picking a game), not just a bare step switch."""
        had_pending_work = bool(getattr(self, "_row_insert_queue", None))
        was_field_rows = self._row_insert_on_done is not None
        self._row_insert_gen = getattr(self, "_row_insert_gen", 0) + 1
        self._row_insert_queue = []
        self._row_insert_on_done = None
        self._stop_deferred_busy()
        if had_pending_work and was_field_rows:
            self._fields_incomplete = True

    def _begin_async_rows(self, jobs: list, on_done=None):
        """Insert list rows in QTimer chunks (same pattern as library cards).

        Each *job* is a zero-arg callable returning ``(column, widget)``.
        Please-wait covers the pump when the page is visible (delay 0).
        """
        self._cancel_row_insert()
        gen = self._row_insert_gen
        self._row_insert_queue = list(jobs)
        self._row_insert_on_done = on_done
        from core.concurrency import library_insert_chunk_size
        cs = library_insert_chunk_size()
        # Match library: never one blocking pump for the whole page.
        self._row_insert_chunk = cs if cs > 0 else 16
        if not self._row_insert_queue:
            if callable(on_done):
                on_done()
            return
        if self.isVisible() and not self._aux_busy_alive():
            from ui.widgets.busy_overlay import DeferredBusy
            self._deferred_busy = DeferredBusy(
                self, t("common.please_wait"), delay_ms=200)
            self._deferred_busy.set_on_cancel(self._cancel_row_insert)
        QTimer.singleShot(0, lambda g=gen: self._async_row_step(g))


    def _async_row_step(self, gen: int):
        if gen != getattr(self, "_row_insert_gen", 0):
            return
        queue = getattr(self, "_row_insert_queue", None) or []
        if not queue:
            self._finish_row_insert(gen)
            return
        chunk_n = getattr(self, "_row_insert_chunk", 0) or len(queue)
        chunk = queue[:chunk_n]
        del queue[:chunk_n]
        self._row_insert_queue = queue
        for build in chunk:
            if gen != getattr(self, "_row_insert_gen", 0):
                return
            try:
                col, widget = build()
            except Exception as e:
                logger.debug(f"Save-editor row build failed: {e}")
                continue
            if col is None or widget is None:
                continue
            try:
                self._insert(col, widget)
            except RuntimeError:
                return
        if gen != getattr(self, "_row_insert_gen", 0):
            return
        if self._row_insert_queue:
            QTimer.singleShot(0, lambda g=gen: self._async_row_step(g))
            return
        self._finish_row_insert(gen)

    def _finish_row_insert(self, gen: int):
        if gen != getattr(self, "_row_insert_gen", 0):
            return
        done = self._row_insert_on_done
        self._row_insert_on_done = None
        self._stop_deferred_busy()
        if callable(done):
            try:
                done()
            except Exception as e:
                logger.debug(f"Save-editor row on_done failed: {e}")

    def _insert(self, col: QVBoxLayout, widget: QWidget):
        col.insertWidget(col.count() - 1, widget)

    def _clear(self, col: QVBoxLayout):
        """Empty a list, without any of it becoming a window of its own.

        Detaching a widget from its parent promotes it to a top-level window,
        and it stays one until deleteLater comes round — a real window the
        system can draw. Opening a heavy save takes long enough for that to
        happen, and what appears is a piece of the editor, a lone text field
        or a single row, flashing on screen by itself. Hiding it instead
        leaves the parent as it was: the layout gives a hidden widget no
        room, so the list empties just the same.
        """
        if col is None:
            return
        while col.count() > 1:
            item = col.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
            sub = item.layout()
            if sub is not None:
                while sub.count() > 0:
                    sitem = sub.takeAt(0)
                    sw = sitem.widget() if sitem else None
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()

    def _add_note(self, col: QVBoxLayout, text: str):
        lbl = QLabel(text)
        lbl.setObjectName("empty_hint")
        lbl.setWordWrap(True)
        self._insert(col, lbl)

    def update_locale(self):
        self._title.setText(t("cheats.title"))
        self._subtitle.setText(t("cheats.subtitle"))
        self._search.setPlaceholderText(t("cheats.search_placeholder"))
        self._sync_filter_mode()
        self._fill_filter2_combo()
        self._sync_filter2()
        self._jump_back_btn.setText(t("cheats.jump_back"))
        self._jump_back_btn.setToolTip(t("cheats.jump_back_tip"))
        self._show_jump_bar()
        self._fill_sort_combo()
        self._save_btn.setText(t("cheats.apply"))
        self._sync_names_btn()
        self._kept_lbl.setText(t("cheats.kept_copies"))
        self._restore_lbl.setText(t("cheats.kept_copies"))
        self._restore_hint.setText(t("cheats.restore_panel_hint"))
        self._restore_open_btn.setText(t("cheats.open_restore"))
        self._files_lbl.setText(t("cheats.pick_save"))
        self._games_size_combo.update_locale()
        self._saves_size_combo.update_locale()
        self._drop.retranslate()
        if self._stack.currentIndex() == self.STEP_SAVES:
            self._refresh_kept_summary(rescan=False)
            self._render_saves_page()
        elif self._stack.currentIndex() == self.STEP_RESTORE:
            self._subtitle.setText(t("cheats.restore_subtitle"))
            self._fill_restore_files(self._restore_file_combo.currentData() or "")
            self._render_restore_page()
        if self._doc is not None:
            # The category names are translated too, so they have to be
            # rebuilt rather than left in the language they were made in.
            self._fill_groups()
            self._render_page()
        self.show_step(self._stack.currentIndex())
