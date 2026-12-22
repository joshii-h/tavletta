"""The label being edited, without a window (tavletta/ui/document.py)."""

from __future__ import annotations

import pytest

from tavletta.editing import move
from tavletta.model import Label, ShapeElement, TextElement
from tavletta.storage import save_label
from tavletta.ui.document import Change, Document


def texts(document) -> list[str]:
    return [e.text for e in document.label.elements]


@pytest.fixture
def document():
    return Document(Label(elements=[TextElement(text=t) for t in "abc"]))


@pytest.fixture
def told(document):
    """What the document announced, and whether it was dirty then."""
    changes = []
    document.on_change.append(lambda change: changes.append((change, document.dirty)))
    return changes


def test_a_length_the_printer_does_not_take_is_fitted_with_the_change(document):
    """In the step of undo that switches the model, not after it."""
    document.open(Label(printer="ptouch", length_mm=900, auto_length=False), None)
    document.switch_printer("vc500w")
    assert document.label.length_mm == 431
    document.undo()
    assert (document.label.printer, document.label.length_mm) == ("ptouch", 900)
    document.redo()
    assert (document.label.printer, document.label.length_mm) == ("vc500w", 431)
    document.open(Label(length_mm=900, auto_length=False), None)
    assert document.label.length_mm == 431 and not document.dirty


def test_undo_and_redo_go_back_to_the_saved_step(document, told, tmp_path):
    document.change(margin_mm=1.0)
    document.change(margin_mm=2.0)  # spinning on: the same step
    document.saved(tmp_path / "x.tavletta")
    document.add(TextElement(text="d"))
    assert document.dirty
    assert document.undo() and texts(document) == ["a", "b", "c"]
    assert not document.dirty
    assert document.undo() and document.dirty
    assert not document.undo()  # the start
    assert document.redo() and document.redo() and texts(document) == ["a", "b", "c", "d"]
    assert not document.redo()
    edits = [Change(), Change(), Change(rows=True)]
    assert [change for change, _dirty in told] == edits + [Change(rows=True)] * 4
    # who is told finds the document as it is from now on
    assert [dirty for _change, dirty in told[3:]] == [False, True, False, True]


def test_the_title_and_undo_are_told_after_each_change_and_on_saving(document, tmp_path):
    states = []
    document.on_state.append(lambda: states.append((document.dirty, document.history.can_undo)))
    document.change(background="#ff0000")
    document.saved(tmp_path / "x.tavletta")
    document.undo()
    assert states == [(True, True), (False, True), (True, False)]


def test_the_counter_of_a_print_is_not_undone_and_stays_unsaved(document):
    document.change(background="#ff0000")
    document.set_counter_next(7)
    document.undo()
    assert document.label.counter_next == 7 and document.dirty


def test_the_selection_follows_its_elements(document):
    document.select([2, 0])
    assert document.indices() == [0, 2] and document.primary() == 0
    document.swap(0, 1)
    assert document.indices() == [1, 2] and document.primary() == 1
    document.remove([1])  # "a", the one chosen last
    assert texts(document) == ["b", "c"]
    assert document.indices() == [1] and document.primary() == 1
    document.undo()  # it comes back, but not chosen
    assert texts(document) == ["b", "a", "c"] and document.indices() == [2]
    document.duplicate(2)  # another element: not chosen with the first
    assert document.indices() == [2]
    document.open(Label(), None)
    assert document.selection == [] and document.primary() is None


def test_an_edit_keeps_the_elements_and_names_them(told, document):
    document.label = Label(layout="free", elements=[ShapeElement(), ShapeElement()])
    kept = document.label.elements[1]
    assert document.apply(move(document.label, [1], 3, 4), [1])
    assert document.label.elements[1] is kept and (kept.x_mm, kept.y_mm) == (3, 4)
    assert told == [(Change(elements=(1,)), True)]
    assert not document.apply(move(document.label, [1], 0, 0), [1])  # nothing: no step
    document.undo()
    assert not document.history.can_undo and len(told) == 2


def test_another_label_starts_afresh(document, tmp_path):
    path = tmp_path / "x.tavletta"
    save_label(Label(counter_next=5), path)
    document.change(margin_mm=1.0)
    document.open(Label(counter_next=5), path)
    assert (document.number, document.dirty, document.history.can_undo) == (1, False, False)
    save_label(Label(counter_next=9, margin_mm=9.0), path)  # printed on the command line
    document.sync_counter()
    assert document.label.counter_next == 9 and document.dirty
    document.open(Label(), None, unsaved=True)  # a shipping label
    document.change(background="#ff0000")
    document.undo()
    assert document.number == 2 and document.dirty
