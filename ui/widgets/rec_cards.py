"""The Recommended tab's cards (core.recommend), and the overview a card opens.

A card is the game's cover, its name, whether it was played and the tags it shares with the game being looked at;
clicked, it opens GameOverviewDialog over the Add/Edit window - read only, and closing it leaves the tab as it was.
"""
import html
import logging
import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QTextBrowser,
                               QVBoxLayout)

from core.recommend import norm_tag
from i18n import t
from ui.helpers import scaled
from ui.styles.theme import palette

logger = logging.getLogger(__name__)

# A card's cover, at the library card's proportions (186 x 240), smaller.
_COVER_W0, _COVER_H0 = 132, 170


def _state_text(rec) -> str:
    if rec.not_installed:
        return t("add_game.recs_not_installed")
    if rec.played_hours <= 0:
        return t("add_game.recs_new")
    return t("add_game.recs_played", hours=f"{rec.played_hours:.0f}" if rec.played_hours >= 1 else "<1")


def _two_lines(label: QLabel, text: str, width: int) -> None:
    """*text* on at most two lines of *width* px in *label*'s font, the second cut with "…" when it runs over -
    never a line cut through the middle, as a label capped in height does."""
    from PySide6.QtGui import QFontMetrics
    fm = QFontMetrics(label.font())
    words = str(text or "").split()
    first = ""
    while words and fm.horizontalAdvance((first + " " + words[0]).strip()) <= width:
        first = (first + " " + words.pop(0)).strip()
    if not first and words:                 # (one word wider than the line: cut it there)
        label.setText(fm.elidedText(" ".join(words), Qt.TextElideMode.ElideRight, width))
        return
    rest = " ".join(words)
    label.setText(first + ("\n" + fm.elidedText(rest, Qt.TextElideMode.ElideRight, width) if rest else ""))


def _cover_into(label: QLabel, entry, w: int, h: int) -> None:
    """The game's cover, framed as its library card frames it, else its program's icon."""
    try:
        from ui.widgets.game_items import _find_game_image, _make_pixmap, _show_placeholder
        px = _make_pixmap(_find_game_image(entry), w, h, getattr(entry, "cover_focus", "center") or "center")
        if px is not None and not px.isNull():
            label.setPixmap(px)
            return
        _show_placeholder(label, entry, min(w, h) // 2)
    except Exception as e:
        logger.debug(f"Recommended: no cover for {getattr(entry, 'name', '')!r} ({e})")


class RecCard(QFrame):
    """One recommended game. Emits *opened* with its Recommendation when clicked (or Enter / Space on it)."""

    opened = Signal(object)

    def __init__(self, rec, parent=None):
        super().__init__(parent)
        self._rec = rec
        self.setObjectName("cheats_field")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        cw, ch = scaled(_COVER_W0, self), scaled(_COVER_H0, self)
        pad = scaled(6, self)
        self.setFixedWidth(cw + 2 * pad)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(pad, pad, pad, pad)
        lay.setSpacing(scaled(3, self))
        cover = QLabel()
        cover.setFixedSize(cw, ch)
        cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cover.setObjectName("transparent_bg")
        _cover_into(cover, rec.entry, cw, ch)
        lay.addWidget(cover)
        name = str(getattr(rec.entry, "name", "") or "")
        # Every card the same height, whatever its name and tags: two lines for each, cut with "…".
        title = QLabel()
        title.setTextFormat(Qt.TextFormat.PlainText)
        bold = title.font()
        bold.setBold(True)
        title.setFont(bold)
        _two_lines(title, name, cw)
        title.setFixedHeight(title.fontMetrics().lineSpacing() * 2 + 2)
        title.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(title)
        state = QLabel(_state_text(rec))
        state.setObjectName("form_field_lbl")
        lay.addWidget(state)
        shared = QLabel()
        shared.setObjectName("form_field_lbl")
        shared.setTextFormat(Qt.TextFormat.PlainText)
        self.ensurePolished()
        shared.ensurePolished()
        _two_lines(shared, ", ".join(rec.shared), cw)
        shared.setFixedHeight(shared.fontMetrics().lineSpacing() * 2 + 2)
        shared.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(shared)
        self.setToolTip(f"{name}\n{t('add_game.recs_shared', tags=', '.join(rec.shared))}")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(lay.sizeHint().height())

    def recommendation(self):
        return self._rec

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.opened.emit(self._rec)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.opened.emit(self._rec)
            event.accept()
            return
        super().keyPressEvent(event)


def _links_html(store_url: str) -> str:
    from core.store_links import english_links
    urls = english_links(u for u in re.split(r"[,\s]+", store_url or "") if u.strip().lower().startswith(("http://", "https://")))
    out = []
    for u in urls:
        host = re.sub(r"^https?://(www\.)?", "", u).split("/", 1)[0]
        out.append(f'<a href="{html.escape(u, quote=True)}">{html.escape(host)}</a>')
    return " · ".join(out)


class GameOverviewDialog(QDialog):
    """A recommended game's overview, read only: cover, name, developer and year, whether it was played, its links,
    its tags (the ones it shares with the game being looked at stand out) and its description. Closing it returns
    to the recommendations just as they were."""

    def __init__(self, rec, seed_tags=(), parent=None):
        super().__init__(parent)
        entry = rec.entry
        name = str(getattr(entry, "name", "") or "")
        self.setWindowTitle(name)
        self.setModal(True)
        root = QVBoxLayout(self)
        root.setContentsMargins(scaled(16, self), scaled(16, self), scaled(16, self), scaled(12, self))
        root.setSpacing(scaled(12, self))

        top = QHBoxLayout()
        top.setSpacing(scaled(16, self))
        cw, ch = scaled(200, self), scaled(258, self)
        cover = QLabel()
        cover.setFixedSize(cw, ch)
        cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _cover_into(cover, entry, cw, ch)
        top.addWidget(cover, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setSpacing(scaled(6, self))
        heading = QLabel(name)
        heading.setObjectName("dialog_heading")
        heading.setWordWrap(True)
        heading.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        col.addWidget(heading)
        who = " · ".join(x for x in (str(getattr(entry, "developer", "") or "").strip(),
                                     str(getattr(entry, "release_year", "") or "").strip()[:10]) if x)
        if who:
            col.addWidget(self._line(who))
        try:
            from core.library import game_version
            version = str(game_version(entry) or "").strip()
        except Exception:
            version = ""
        state = _state_text(rec) + (f" · {version}" if version else "")
        col.addWidget(self._line(state))
        category = str(getattr(entry, "category", "") or "").strip()
        if category:
            col.addWidget(self._line(t("add_game.recs_category", category=category)))
        links = _links_html(getattr(entry, "store_url", "") or "")
        if links:
            lab = QLabel(links)
            lab.setOpenExternalLinks(True)
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            col.addWidget(lab)

        tags = [str(x).strip() for x in (getattr(entry, "tags", None) or []) if str(x).strip()]
        if tags:
            seed = {norm_tag(x) for x in seed_tags}
            accent = palette("accent")
            shared = [x for x in tags if norm_tag(x) in seed]
            rest = [x for x in tags if norm_tag(x) not in seed]
            parts = [f'<b style="color:{accent}">{html.escape(x)}</b>' for x in shared]
            parts += [html.escape(x) for x in rest]
            tl = QLabel(" · ".join(parts))
            tl.setWordWrap(True)
            tl.setTextFormat(Qt.TextFormat.RichText)
            tl.setToolTip(t("add_game.recs_shared", tags=", ".join(shared)) if shared else "")
            col.addWidget(tl)
        col.addStretch(1)
        top.addLayout(col, 1)
        root.addLayout(top)

        description = str(getattr(entry, "description", "") or "").strip()
        if description:
            text = QTextBrowser()
            text.setOpenExternalLinks(True)
            text.setPlainText(description)
            text.setMinimumHeight(scaled(90, self))
            text.setMaximumHeight(scaled(220, self))
            root.addWidget(text)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton(t("common.close"))
        close.setDefault(True)
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
        self.resize(scaled(640, self), self.sizeHint().height())

    def _line(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setObjectName("form_field_lbl")
        lab.setWordWrap(True)
        return lab

