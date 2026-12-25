"""The zoom bar follows the wheel and the menus, and drives the canvas back."""
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest


def _zoom(window):
    return window.canvas.transform().m11()


def test_wheel_moves_the_bar(window):
    bar, before = window.zoom_bar, window.zoom_bar.slider.value()
    window.canvas.zoom_by(1.15 ** 3)
    assert bar.slider.value() > before
    window.canvas.zoom_by(1.15 ** -6)
    assert bar.slider.value() < before


def test_bar_sets_the_canvas_zoom_without_looping(window):
    bar, requests = window.zoom_bar, []
    bar.zoom_requested.connect(requests.append)
    bar.slider.setValue(bar._value(2.0))
    assert _zoom(window) == pytest.approx(2.0, rel=0.01)
    assert len(requests) == 1  # the canvas answering must not re-trigger the bar


def test_click_on_the_track_jumps_there(window):
    slider = window.zoom_bar.slider
    window.show()
    QTest.qWait(50)
    top = QPoint(slider.width() // 2, 8)
    QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=top)
    assert _zoom(window) > 10  # near the top = a strong zoom, not one page step


def test_buttons_and_reset(window):
    bar = window.zoom_bar
    before = _zoom(window)
    bar.plus.click()
    assert _zoom(window) == pytest.approx(before * 1.2, rel=0.02)
    bar.reset.click()
    assert _zoom(window) == pytest.approx(1.0, rel=0.01)


def test_bar_keeps_the_keyboard_on_the_canvas(window):
    """After a click on the bar, the arrow keys must still nudge the layer, not move the slider."""
    from PySide6.QtWidgets import QApplication

    window.canvas.setFocus()
    slider = window.zoom_bar.slider
    QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(slider.width() // 2, slider.height() // 2))
    window.zoom_bar.plus.click()
    assert QApplication.focusWidget() is window.canvas


def test_wheel_over_the_bar_zooms_like_the_canvas(window):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    before = _zoom(window)
    pos = QPointF(10, 50)
    event = QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, 120), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(window.zoom_bar.slider, event)
    assert _zoom(window) == pytest.approx(before * 1.15, rel=0.02)
