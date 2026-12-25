"""The mascot flies away on click and always ends up back, visible, on its place."""
import pytest
from PySide6.QtTest import QTest

from app.mascot import MascotFlight


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(MascotFlight, "AWAY_MS", (20, 20))
    monkeypatch.setattr(MascotFlight, "TAKEOFF_MS", 30)
    monkeypatch.setattr(MascotFlight, "RETURN_MS", 30)


@pytest.mark.parametrize("seed", range(6))  # both return sides
def test_mascot_flies_and_comes_back(window, fast, seed):
    import random
    random.seed(seed)
    flight, label = window.mascot_flight, window.mascot_flight.label
    flight.start()
    assert flight.busy and label.away
    flight.start()  # ignored while away
    for _ in range(200):
        QTest.qWait(10)
        if not flight.busy:
            break
    assert not flight.busy
    assert not label.away
    assert not flight._sky.isVisible() and not flight._reef.isVisible()
