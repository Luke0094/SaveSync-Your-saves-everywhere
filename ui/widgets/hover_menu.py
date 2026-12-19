"""SaveSync — a row of choices that opens under a button while the pointer rests on it.

What the card-view button of the library uses for "classic or wide cards": the choice belongs to the button it
qualifies, not to another button beside it. A child of the page rather than a window of its own, so it takes no
focus, needs no native popup, and goes away with the page. It stays open while the pointer is on the button or on
it (the small gap between the two included), and closes a moment after the pointer has left both.
"""
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QToolTip, QWidget

from ui.helpers import scaled
from ui.styles.theme import palette

_OPEN_DELAY_MS = 160        # a pointer only crossing the button does not open it
_POLL_MS = 90
_CLOSE_AFTER_MISSES = 3     # ~270 ms off both before it closes


class HoverChoices(QFrame):
    """*choices()* gives (text, tooltip, checked, callback) rows, asked again each time it opens."""

    def __init__(self, anchor: QWidget, host: QWidget, choices):
        super().__init__(host)
        self.setObjectName("hover_choices")
        self._anchor = anchor
        self._host = host
        self._choices = choices
        self._misses = 0
        self.hide()
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(4, 4, 4, 4)
        self._row.setSpacing(4)
        self._open_timer = QTimer(self)
        self._open_timer.setSingleShot(True)
        self._open_timer.timeout.connect(self._open)
        self._poll = QTimer(self)
        self._poll.setInterval(_POLL_MS)
        self._poll.timeout.connect(self._check_pointer)
        anchor.installEventFilter(self)

    # ── opening and closing ─────────────────────────────────────────────────

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self._anchor:
            kind = event.type()
            if kind == QEvent.Type.Enter and self._anchor.isEnabled():
                if not self.isVisible():
                    self._open_timer.start(_OPEN_DELAY_MS)
            elif kind == QEvent.Type.Leave:
                self._open_timer.stop()
            elif kind == QEvent.Type.ToolTip and (self.isVisible() or self._open_timer.isActive()):
                # The button's own tooltip would open over the row of choices, right where the pointer is going:
                # while the row is open (or about to), the row says what the tooltip would.
                QToolTip.hideText()
                return True
            elif kind in (QEvent.Type.Hide, QEvent.Type.EnabledChange):
                self.close_now()
        return False

    def _open(self):
        if not self._pointer_inside(anchor_only=True):
            return
        QToolTip.hideText()
        self._rebuild()
        self.adjustSize()
        self._place()
        self.raise_()
        self.show()
        self._misses = 0
        self._poll.start()

    def close_now(self):
        self._open_timer.stop()
        self._poll.stop()
        self.hide()

    def _place(self):
        below = self._anchor.mapTo(self._host, QPoint(0, self._anchor.height() + scaled(3, self)))
        x = min(below.x(), max(0, self._host.width() - self.width() - scaled(4, self)))
        self.move(max(0, x), below.y())

    def _pointer_inside(self, anchor_only: bool = False) -> bool:
        pos = QCursor.pos()
        try:
            a = QRect(self._anchor.mapToGlobal(QPoint(0, 0)), self._anchor.size())
        except RuntimeError:
            return False
        if a.contains(pos):
            return True
        if anchor_only or not self.isVisible():
            return False
        me = QRect(self.mapToGlobal(QPoint(0, 0)), self.size())
        # The gap between the button and the row counts as inside: crossing it must not close the row.
        bridge = QRect(QPoint(a.left(), a.bottom()), QPoint(a.right(), me.top()))
        return me.adjusted(-3, -3, 3, 3).contains(pos) or bridge.contains(pos)

    def _check_pointer(self):
        if not self._host.isVisible() or not self._anchor.isVisible():
            self.close_now()
            return
        if self._pointer_inside():
            self._misses = 0
            return
        self._misses += 1
        if self._misses >= _CLOSE_AFTER_MISSES:
            self.close_now()

    # ── content ─────────────────────────────────────────────────────────────

    def _rebuild(self):
        while self._row.count():
            item = self._row.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.setStyleSheet(
            f"QFrame#hover_choices{{background:{palette('bg_card')};border:1px solid {palette('border_hover')};"
            f"border-radius:6px;}}"
            f"QPushButton{{background:transparent;color:{palette('text')};border:1px solid transparent;"
            f"border-radius:4px;padding:3px 10px;font-size:{scaled(11, self)}px;}}"
            f"QPushButton:hover{{background:{palette('bg_button')};border-color:{palette('border_hover')};}}"
            f"QPushButton:checked{{color:{palette('accent')};border-color:{palette('accent')};"
            f"background:{palette('bg_button')};}}")
        for text, tip, checked, callback in self._choices():
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setChecked(bool(checked))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if tip:
                btn.setToolTip(tip)
            btn.clicked.connect(lambda _=False, cb=callback: self._pick(cb))
            self._row.addWidget(btn)

    def _pick(self, callback):
        self.close_now()
        callback()

    def refresh(self):
        """Re-read the choices while open (a language or format change)."""
        if self.isVisible():
            self._rebuild()
            self.adjustSize()
            self._place()
