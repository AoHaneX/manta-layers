"""Small zoom bar floating over the canvas: shows the zoom and sets it by click or drag.

The scale is logarithmic (each step is the same factor, like the wheel), top
is the maximum zoom. The window keeps it in step with the wheel and the menus.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QSlider, QStyle, QStyleOptionSlider, QToolButton, QVBoxLayout, QWidget

STEPS = 1000  # slider resolution


class JumpSlider(QSlider):
    """A slider whose handle jumps to the clicked point instead of paging."""

    wheeled = Signal(float)  # wheel notches (positive = up)

    def wheelEvent(self, event) -> None:  # noqa: N802 (Qt name)
        # Same step as the canvas (15 % a notch); the slider's own step is far finer.
        self.wheeled.emit(event.angleDelta().y() / 120)
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if event.button() == Qt.MouseButton.LeftButton:
            option = QStyleOptionSlider()
            self.initStyleOption(option)
            handle = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self)
            if not handle.contains(event.position().toPoint()):
                # Vertical: the pixel scale runs top (max) to bottom (min).
                span = self.height() - handle.height()
                pos = event.position().toPoint().y() - handle.height() // 2
                self.setValue(QStyle.sliderValueFromPosition(
                    self.minimum(), self.maximum(), pos, span, upsideDown=True))
        super().mousePressEvent(event)  # then a drag can go on from the new position


class ZoomBar(QWidget):
    """``zoom_requested(z)`` is emitted when the user asks for the zoom ``z`` (1.0 = 100 %).

    A child of the canvas viewport, kept at its top right corner; it has no
    background of its own, only its buttons and the track are drawn.
    """

    WIDTH = 36
    MARGIN = 12
    HEIGHT = 250

    zoom_requested = Signal(float)

    def __init__(self, min_zoom: float, max_zoom: float, parent=None) -> None:
        super().__init__(parent)
        self._min, self._range = min_zoom, math.log(max_zoom / min_zoom)
        self.setFixedWidth(self.WIDTH)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.plus = self._button("+", "Zoom avant", lambda: self._step(+1))
        self.slider = JumpSlider(Qt.Orientation.Vertical)
        self.slider.setObjectName("zoomSlider")
        self.slider.setFixedWidth(self.WIDTH)  # the track is centred in it
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # arrow keys must keep nudging the layer
        self.slider.setRange(0, STEPS)
        self.slider.setPageStep(STEPS // 20)
        self.slider.valueChanged.connect(lambda v: self.zoom_requested.emit(self._zoom(v)))
        self.slider.wheeled.connect(lambda n: self.zoom_requested.emit(self._zoom(self.slider.value()) * 1.15**n))
        self.minus = self._button("−", "Zoom arrière", lambda: self._step(-1))
        self.reset = self._button("100", "Revenir à 100 %", lambda: self.zoom_requested.emit(1.0))
        self.reset.setProperty("compact", True)  # four digits must fit
        layout.addWidget(self.reset)
        layout.addWidget(self.plus)
        layout.addWidget(self.slider, stretch=1)
        layout.addWidget(self.minus)
        if parent is not None:
            parent.installEventFilter(self)
            self._place()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 (Qt name)
        if event.type() == QEvent.Type.Resize:
            self._place()
        return False

    def _place(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        self.setFixedHeight(max(120, min(self.HEIGHT, parent.height() - 2 * self.MARGIN)))
        self.move(parent.width() - self.width() - self.MARGIN, self.MARGIN)
        self.raise_()

    def show_zoom(self, zoom: float) -> None:
        """Moves the handle to a zoom set elsewhere (wheel, menu...) without answering back."""
        self.slider.blockSignals(True)
        self.slider.setValue(self._value(zoom))
        self.slider.blockSignals(False)
        text = f"Zoom : {zoom * 100:.0f} %"
        self.slider.setToolTip(text)
        self.reset.setText(f"{zoom * 100:.0f}")

    def _button(self, text: str, tip: str, slot) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setToolTip(tip)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        button.setObjectName("zoomButton")
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setFixedSize(self.WIDTH, 28)  # same width as the track: everything lines up
        button.clicked.connect(slot)
        return button

    def _step(self, direction: int) -> None:
        self.zoom_requested.emit(self._zoom(self.slider.value()) * 1.2 ** direction)

    def _value(self, zoom: float) -> int:
        return round(STEPS * math.log(max(zoom, self._min) / self._min) / self._range)

    def _zoom(self, value: int) -> float:
        return self._min * math.exp(self._range * value / STEPS)
