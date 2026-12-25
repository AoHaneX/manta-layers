"""Click on the mascot: it flies off the top of the side panel, then swims back.

It comes back after a random delay, from below or from the left of the side
panel, behind the buttons, and settles on its place. The real label only turns
invisible meanwhile, so the layout never moves.
"""
from __future__ import annotations

import random

from PySide6.QtCore import QEasingCurve, QObject, QPoint, QPropertyAnimation, Qt, QTimer, Signal
from PySide6.QtWidgets import QLabel, QWidget


class MascotLabel(QLabel):
    """A label that tells when it is clicked."""

    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.away = False  # skips painting: cheaper than an opacity effect
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if not self.away:
            super().paintEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class MascotFlight(QObject):
    """Plays the take-off, the wait and the return of one MascotLabel."""

    AWAY_MS = (3000, 8000)  # random time spent away from the panel
    TAKEOFF_MS = 900
    RETURN_MS = 1600

    def __init__(self, label: MascotLabel, content: QWidget) -> None:
        super().__init__(label)
        self.label, self.content = label, content
        self.busy = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._return)
        label.clicked.connect(self.start)
        # Two flying copies built once: creating and styling a widget at click
        # time (the window has a big stylesheet) made the first frames stutter.
        # The take-off ghost lives in the panel's viewport: the panel's top edge
        # cuts it, so it never crosses the menu bar.
        viewport = content.parentWidget()
        assert viewport is not None, "the content must already be in the scroll area"
        self.viewport = viewport
        self._sky = self._make_ghost(viewport)
        self._reef = self._make_ghost(content)
        QTimer.singleShot(0, self._warm_up)

    def _make_ghost(self, parent: QWidget) -> QLabel:
        ghost = QLabel(parent)
        ghost.setPixmap(self.label.pixmap())
        ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        ghost.resize(ghost.pixmap().size())
        ghost.hide()
        return ghost

    def _warm_up(self) -> None:
        for ghost in (self._sky, self._reef):
            ghost.ensurePolished()

    def start(self) -> None:
        if self.busy:  # a click while it is away or flying does nothing
            return
        self.busy = True
        ghost = self._place(self._sky)
        ghost.raise_()
        self._set_away(True)
        start = ghost.pos()
        # Drifts a little sideways, then leaves above the panel's top edge.
        room = self.viewport.width() - ghost.width()
        end = QPoint(min(max(start.x() + random.randint(-60, 60), 0), max(0, room)), -ghost.height() - 10)
        self._fly(ghost, start, end, self.TAKEOFF_MS, QEasingCurve.Type.InQuad,
                  lambda: self._timer.start(random.randint(*self.AWAY_MS)))

    def _return(self) -> None:
        if not self.label.isVisible():  # panel folded meanwhile: nothing to show
            self._done()
            return
        ghost = self._place(self._reef)
        ghost.lower()  # behind the buttons
        home = ghost.pos()
        bottom = min(self.content.height(), self.viewport.height() - self.content.y())
        if random.random() < 0.5:  # from below, under the last button
            start = QPoint(random.randint(0, max(0, self.content.width() - ghost.width())), bottom)
        else:  # from the left edge, at any height of the visible panel
            start = QPoint(-ghost.width(), random.randint(home.y(), max(home.y(), bottom - ghost.height())))
        ghost.move(start)
        self._fly(ghost, start, home, self.RETURN_MS, QEasingCurve.Type.OutCubic, self._done)

    def _done(self) -> None:
        self._set_away(False)
        self.busy = False

    def _set_away(self, away: bool) -> None:
        self.label.away = away
        self.label.update()

    def _place(self, ghost: QLabel) -> QLabel:
        """Parks a ghost exactly over the real mascot and shows it."""
        pixmap = self.label.pixmap()
        offset = QPoint((self.label.width() - pixmap.width()) // 2, (self.label.height() - pixmap.height()) // 2)
        parent = ghost.parentWidget()
        assert parent is not None
        ghost.move(self.label.mapTo(parent, offset))
        ghost.show()
        return ghost

    def _fly(self, ghost: QLabel, start: QPoint, end: QPoint, ms: int, curve, on_end) -> None:
        animation = QPropertyAnimation(ghost, b"pos", ghost)
        animation.setStartValue(start)
        animation.setEndValue(end)
        animation.setDuration(ms)
        animation.setEasingCurve(curve)

        def finished() -> None:
            ghost.hide()
            animation.deleteLater()
            on_end()

        animation.finished.connect(finished)
        animation.start()
