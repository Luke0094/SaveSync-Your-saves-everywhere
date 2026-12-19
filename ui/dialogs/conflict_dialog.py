"""
SaveSync - Sync Conflict Dialog
Shows local vs cloud save metadata and lets user choose resolution.
"""
from datetime import datetime
from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QFrame
)

from i18n import t
from ui.styles.theme import palette
from ui.helpers import (TopmostPinMixin, finalize_adaptive_dialog_size,
                        apply_game_friendly_flags, scaled)


class ConflictDialog(TopmostPinMixin, QDialog):
    """Shown when local and remote saves were both modified since last sync.

    Same window treatment as the save-confirmation panel: a conflict is a
    decision the user has to make, and it can surface while a game is in the
    foreground — a plain dialog would sit invisible behind it. So it stays on
    top without stealing the game's focus, and the caller backs it with the
    in-game blur vignette.
    """

    resolution = Signal(str)  # "local" | "cloud" | "both" | "homonym" | "cancel"

    def __init__(
        self,
        game_name: str,
        local_mtime: Optional[datetime],
        cloud_mtime: Optional[datetime],
        parent=None,
        show_homonym: bool = False,
        user_initiated: bool = False,
    ):
        super().__init__(parent)
        # *show_homonym*: the cloud copy was never reconciled with this game (not a divergence of the same saves), so it
        # can be a different game with the same title - the way out the notification's menu offers, offered here too.
        # *user_initiated*: opened by a click (the notification's button): the window takes the foreground once, so it
        # and the dimmed backdrop are in front of the game at once, not after a first click on the window.
        self._show_homonym = show_homonym
        self._user_initiated = user_initiated
        self._activated_once = False
        self.setWindowTitle(t("sync.conflict_title"))
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._topmost_timer = None
        apply_game_friendly_flags(self)
        self._choice: str = "local"
        self._build(game_name, local_mtime, cloud_mtime)
        self._panel_size = finalize_adaptive_dialog_size(
            self, min_w=440, min_h=320)

    def showEvent(self, event):
        super().showEvent(event)
        self.start_topmost_pin()
        if self._user_initiated and not self._activated_once:
            self._activated_once = True
            self.raise_()
            self.activateWindow()

    def closeEvent(self, event):
        self.stop_topmost_pin()
        super().closeEvent(event)

    def done(self, result):
        # exec() ends through done(), not closeEvent — stop the timer there
        # too so it never outlives the dialog.
        self.stop_topmost_pin()
        super().done(result)

    def _build(self, game_name: str, local_dt: Optional[datetime], cloud_dt: Optional[datetime]):
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel(t("sync.conflict_title"))
        title.setObjectName("dialog_heading")
        layout.addWidget(title)

        desc = QLabel(f"<b>{game_name}</b><br>{t('sync.conflict_desc')}")
        desc.setWordWrap(True)
        desc.setObjectName("dialog_desc")
        layout.addWidget(desc)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep)

        def _fmt(dt: Optional[datetime]) -> str:
            if not dt:
                return t("common.unknown")
            from i18n import format_dt
            return format_dt(dt, "%d %b %Y, %H:%M:%S")

        # Version cards
        cards_row = QHBoxLayout()
        cards_row.setSpacing(12)

        local_color = palette("info") or "#5a8fd6"
        cloud_color = palette("cloud") or "#9b8bd8"

        local_card = self._make_card(
            "💾", t("sync.local_version", date=_fmt(local_dt)), local_color
        )
        cloud_card = self._make_card(
            "☁", t("sync.cloud_version", date=_fmt(cloud_dt)), cloud_color
        )
        cards_row.addWidget(local_card)
        cards_row.addWidget(cloud_card)
        layout.addLayout(cards_row)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(sep2)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        keep_local = QPushButton(t("sync.keep_local"))
        keep_local.clicked.connect(lambda: self._resolve("local"))

        keep_cloud = QPushButton(t("sync.keep_cloud"))
        keep_cloud.setObjectName("primary_btn")
        keep_cloud.clicked.connect(lambda: self._resolve("cloud"))

        keep_both = QPushButton(t("sync.keep_both"))
        keep_both.clicked.connect(lambda: self._resolve("both"))

        btn_row.addWidget(keep_local)
        btn_row.addWidget(keep_both)
        if self._show_homonym:
            homonym = QPushButton(t("overlay.is_homonym"))
            homonym.setToolTip(t("sync.homonym_tooltip"))
            homonym.clicked.connect(lambda: self._resolve("homonym"))
            btn_row.addWidget(homonym)
        btn_row.addStretch()
        btn_row.addWidget(keep_cloud)
        layout.addLayout(btn_row)

    def _make_card(self, icon: str, text: str, color: str) -> QFrame:
        card = QFrame()
        card.setFrameShape(QFrame.Shape.NoFrame)
        card.setStyleSheet(f"""
            QFrame {{
                background: {palette('bg_card')};
                border: 1px solid {color}40;
                border-radius: 8px;
                padding: 12px;
            }}
        """)
        card_layout = QVBoxLayout(card)
        icon_lbl = QLabel(icon)
        fs = scaled(24, self)
        icon_lbl.setStyleSheet(f"font-size: {fs}px; color: {color};")
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text_lbl = QLabel(text)
        text_lbl.setObjectName("dialog_desc")
        text_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        text_lbl.setWordWrap(True)
        card_layout.addWidget(icon_lbl)
        card_layout.addWidget(text_lbl)
        return card

    def _resolve(self, choice: str):
        self._choice = choice
        self.resolution.emit(choice)
        self.accept()

    def reject(self):
        """Escape key / window close — emit cancelled so caller doesn't hang."""
        self._choice = "cancel"
        self.resolution.emit("cancel")
        super().reject()

    def get_choice(self) -> str:
        return self._choice
