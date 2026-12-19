"""
The GUI side of core.update_watch: the looks the library plans (one at a time, on a timer), the look the player
asks for from a card's menu, and the window that tells them a newer version is out - its OK is what marks it read.

The looks run on a thread of their own and write nothing there: the result comes back on the GUI thread
(UpdateWatchRunner.finished), where the card is updated and the next look planned.
"""
import html
import logging
import threading

from PySide6.QtCore import QObject, Qt, Signal

from i18n import t

logger = logging.getLogger(__name__)

TICK_MS = 10 * 60 * 1000          # how often "is a look due?" is asked: one game per tick, at most
FIRST_TICK_MS = 3 * 60 * 1000     # the first time, a while after start (the start has enough to do)

_SOURCE_NAMES = {"dlsite": "DLsite", "itch": "itch.io", "steam": "Steam", "forum": "F95zone"}


def source_name(source: str) -> str:
    if source.startswith("page:"):
        return source[5:]                   # (another site the store links name: its host)
    return _SOURCE_NAMES.get(source, source)


class UpdateWatchRunner(QObject):
    """One look at a time. *finished*: (game id, result of core.update_watch.check, asked by the player)."""

    finished = Signal(str, object, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._busy = False

    def busy(self) -> bool:
        return self._busy

    def start(self, entry, manual: bool = False, browser: bool = False) -> bool:
        """Look at *entry*'s pages. *manual*: asked from the card - the forum is read too, through the browser
        check only when *browser* (the player said yes to it). False when a look is already running."""
        if self._busy:
            return False
        from core import update_watch
        return self.start_snapshot(update_watch.snapshot(entry), manual, browser)

    def start_snapshot(self, snap: dict, manual: bool = False, browser: bool = False) -> bool:
        """The same look, from a snapshot (core.update_watch.snapshot) - the add/edit window's, which holds the
        version and pages as they are in the window, saved or not."""
        if self._busy:
            return False
        from core import update_watch
        self._busy = True

        def run():
            result = {"reached": [], "marks": {}, "found": None}
            try:
                if manual:
                    from core import browser_check
                    with browser_check.session(approved=browser) as session:
                        result = update_watch.check(snap, with_forum=True, manual=True)
                        result["walls"] = session.wall_sites
                else:
                    result = update_watch.check(snap)
            except Exception as e:
                logger.warning(f"Update check for {snap.get('name', '?')!r} failed: {e}")
            finally:
                self._busy = False
            try:
                self.finished.emit(snap["id"], result, manual)
            except RuntimeError:
                pass                # (the window that asked was closed meanwhile: nobody to tell)

        threading.Thread(target=run, name="update-watch", daemon=True).start()
        return True


def due_entry():
    """The library game whose look is due first, or None."""
    from core.library import get_library
    from core import update_watch
    try:
        games = get_library().all_games()
    except Exception:
        return None
    due = update_watch.due(games)
    return due[0] if due else None


def record_result(game_id: str, result: dict):
    """Write a look's *result* to the game (GUI thread) and plan the next one. Returns the entry, or None."""
    from core.library import get_library
    from core import update_watch
    lib = get_library()
    entry = lib.get_by_id(game_id)
    if entry is None:
        update_watch.forget(game_id)
        return None
    update_watch.schedule_next(game_id, bool(result.get("reached")))
    watch = update_watch.apply_result(entry, result)
    if watch != update_watch.watch_of(entry):
        entry = lib.update_game_fields(game_id, update_watch=watch) or entry
    return entry


def show_news(parent, entry) -> bool:
    """The "new version available" window for *entry*. OK marks it read: it is not shown again. True when read."""
    from core import update_watch
    from core.library import game_version, get_library
    news = update_watch.pending_news(entry)
    if news is None:
        return False
    ok, box = _news_box(parent, entry.name, game_version(entry), news, with_later=True)
    box.exec()
    if box.clickedButton() is not ok:
        return False
    get_library().update_game_fields(entry.id, update_watch=update_watch.dismissed(entry))
    return True


def _news_box(parent, name: str, card_version: str, news: dict, with_later: bool):
    """The window telling of *news* (a look's "found"): (its OK button, the box), not shown yet."""
    from PySide6.QtWidgets import QMessageBox
    lines = [t("update_watch.card_version", version=html.escape(card_version or "?"))]
    if news.get("version"):
        lines.append(t("update_watch.found_version", version=html.escape(news["version"]),
                       source=source_name(news.get("source", ""))))
    else:
        lines.append(t("update_watch.found_update", source=source_name(news.get("source", ""))))
    if news.get("title"):
        lines.append(f"<i>{html.escape(news['title'][:300])}</i>")
    if news.get("at"):
        lines.append(t("update_watch.found_at", date=html.escape(str(news["at"])[:10])))
    if news.get("url"):
        from core.store_links import dlsite_english
        url = html.escape(dlsite_english(news["url"]), quote=True)     # (one found before it was kept in English too)
        lines.append(f'<a href="{url}">{html.escape(t("update_watch.open_page"))}</a>')
    if with_later:
        lines.append(t("update_watch.ok_reads"))
    box = QMessageBox(parent)
    box.setWindowModality(Qt.WindowModality.WindowModal)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle(t("update_watch.title", name=name))
    box.setTextFormat(Qt.TextFormat.RichText)
    box.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
    box.setText("<br><br>".join(lines))
    ok = box.addButton(t("common.ok"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    if with_later:
        later = box.addButton(t("update_watch.later"), QMessageBox.ButtonRole.RejectRole)
        box.setEscapeButton(later)
    else:
        box.setEscapeButton(ok)
    return ok, box


def show_found(parent, name: str, card_version: str, news: dict) -> None:
    """A look's news told as it is, for a game not watched (or not in the library yet): nothing to mark read."""
    _ok, box = _news_box(parent, name, card_version, news, with_later=False)
    box.exec()


def show_nothing_new(parent, entry, result: dict) -> bool:
    """After a look the player asked for, with no news: what was looked at. When the forum's anti-bot check stood
    in the way, the offer to pass it in the browser - True when they take it (the caller looks again with it)."""
    from PySide6.QtWidgets import QMessageBox
    from ui.modal_helpers import message_box_window_modal
    reached = ", ".join(source_name(s) for s in result.get("reached") or []) or t("update_watch.nothing_reached")
    text = t("update_watch.nothing_new", sources=reached)
    walls = result.get("walls") or []
    if not walls:
        message_box_window_modal(parent, QMessageBox.Icon.Information, t("update_watch.title", name=entry.name),
                                 text, QMessageBox.StandardButton.Ok)
        return False
    Yes, No = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
    reply = message_box_window_modal(
        parent, QMessageBox.Icon.Question, t("update_watch.title", name=entry.name),
        text + "\n\n" + t("update_watch.forum_wall", sites=", ".join(walls)), Yes | No, default_button=No,
        button_texts={Yes: t("update_watch.forum_browser")})
    if reply != Yes:
        return False
    from ui.browser_check_prompt import confirm_privacy_note
    return confirm_privacy_note(parent)
