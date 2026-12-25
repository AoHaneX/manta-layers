"""Each history row shows the time of its action."""
import re


def test_history_rows_have_a_time(window):
    window.mutate("Ajouter un texte", lambda doc: doc.add_text("Bonjour"))
    window.mutate("Ajouter un texte", lambda doc: doc.add_text("Manta"))
    delegate = window.history.itemDelegate()
    assert delegate._time_text(0) == ""  # the initial document
    for row in (1, 2):
        assert re.fullmatch(r"\d\d:\d\d:\d\d", delegate._time_text(row))
