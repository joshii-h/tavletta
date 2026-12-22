"""The label being edited, without its window: the label and its file, its
undo, whether it is saved, the selected elements, and who is told when it
changes. The sidebar, the preview and its editor, printing and the files
share the one Document of their window; nothing here knows GTK."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from pathlib import Path

from tavletta.backends import get_backend
from tavletta.editing import Editor
from tavletta.history import History, typing_key
from tavletta.model import MAX_COUNTER, Label, SheetChoice, element_id, new_id
from tavletta.sheets import Sheet, find
from tavletta.storage import saved_counter


@dataclass(frozen=True)
class Change:
    """What changed, for those who show the label."""

    rows: bool = False  # other elements or options: what lists them is built again
    elements: tuple[int, ...] = ()  # apply(): only these were edited, in place
    sizes: bool = False  # and their sizes changed, not only their positions


class Document:
    """Each change is announced to `on_change`, in the order they were
    added; `on_state` hears after that, and after saving, that the title
    (path, dirty) or what undo and redo can do may be another."""

    def __init__(self, label: Label):
        self.label = label
        self.history = History(label)
        self.on_change: list[Callable[[Change], None]] = []
        self.on_state: list[Callable[[], None]] = []
        # counts the labels opened or started here: undo replaces `label`, but
        # it stays the same document (whose counter a print moves on)
        self.number = 0
        self.path: Path | None = None
        self.dirty = False
        # a change undo cannot take back (the counter moved by printing, a
        # shipping label not saved yet): unsaved even at the saved step
        self.dirty_outside = False
        # the start label and "New label" take the width of the inserted tape
        self.adopts_tape = True
        # the selected elements by identity (model.element_id), the one chosen
        # last at the end: it survives undo and elements moving up or down
        self.selection: list[int] = []
        self.last_sheet: SheetChoice | None = None  # back to it after a single label
        self._geometries: dict[str, dict] = {}  # label size per printer model
        # counter_next as saved in self.path when it was opened or saved, and
        # the file's stat() then: a different value there means the command
        # line printed meanwhile (see sync_counter)
        self._saved_counter: int | None = None
        self._saved_stamp: tuple | None = None
        self.counter_edited = False  # the user changed the next number since

    # --- changes ---------------------------------------------------------------------

    def change(self, **kwargs) -> None:
        """Set fields of the label."""
        for key, value in kwargs.items():
            setattr(self.label, key, value)
        self.changed(typing_key("label", kwargs))

    def changed(self, key: str | None = None, rows: bool = False) -> None:
        """The label was changed, one step of undo. key: what changed, to
        join it with the step before (History.record); rows: see Change."""
        self.history.record(self.label, key)
        self._changed(Change(rows=rows))

    def _changed(self, change: Change, dirty: bool = True) -> None:
        self.dirty = dirty
        ids = self.ids()
        self.selection = [i for i in self.selection if i in ids]
        for tell in self.on_change:
            tell(change)
        self._state_changed()

    def _state_changed(self) -> None:
        for tell in self.on_state:
            tell()

    def undo(self) -> bool:
        return self._restore(self.history.undo())

    def redo(self) -> bool:
        return self._restore(self.history.redo())

    def _restore(self, label: Label | None) -> bool:
        if label is None:
            return False
        self.label = label
        self._changed(Change(rows=True), self.dirty_outside or not self.history.at_saved)
        return True

    # --- elements --------------------------------------------------------------------

    def add(self, element) -> None:
        self.label.elements.append(element)
        self.changed(rows=True)

    def duplicate(self, index: int) -> None:
        """A copy of an element, after it."""
        duplicate = copy.deepcopy(self.label.elements[index])
        new_id(duplicate)  # another element, not the same one twice
        self.label.elements.insert(index + 1, duplicate)
        self.changed(rows=True)

    def swap(self, index: int, target: int) -> None:
        items = self.label.elements
        items[index], items[target] = items[target], items[index]
        self.changed(rows=True)

    def remove(self, indices: Iterable[int]) -> None:
        """Remove some elements, one step of undo."""
        for index in sorted(set(indices), reverse=True):
            del self.label.elements[index]
        self.changed(rows=True)

    def apply(
        self, label: Label, indices: Iterable[int], key: str | None = None, sizes: bool = False
    ) -> bool:
        """An edit of some elements (tavletta.editing) as one step of undo;
        False if it changed nothing. Their fields are taken over in place,
        so what shows the elements keeps them and need not be built again
        (that takes seconds for a label of 50 elements)."""
        indices, elements = tuple(indices), self.label.elements
        if all(label.elements[i] == elements[i] for i in indices):  # clamped back: no step
            return False
        if not Editor(self.label, self.history).apply(label, key):
            return False
        for index in indices:
            for name in (f.name for f in fields(label.elements[index])):
                setattr(elements[index], name, getattr(label.elements[index], name))
        self._changed(Change(elements=indices, sizes=sizes))
        return True

    # --- selection -------------------------------------------------------------------

    def ids(self) -> list[int]:
        """The elements by identity (model.element_id), in the label's order."""
        return [element_id(e) for e in self.label.elements]

    def indices(self) -> list[int]:
        """The selected elements' indices, in the label's order."""
        return [i for i, ident in enumerate(self.ids()) if ident in self.selection]

    def primary(self) -> int | None:
        """The element chosen last: the sidebar's open one."""
        ids = self.ids()
        return next((ids.index(i) for i in reversed(self.selection) if i in ids), None)

    def select(self, indices: Iterable[int]) -> None:
        """Select these elements alone, the last one the open element."""
        ids = self.ids()
        self.selection = list(dict.fromkeys(ids[i] for i in indices))

    def toggle(self, index: int) -> None:
        """Add an element to the selection, or take it out."""
        ident = element_id(self.label.elements[index])
        if ident in self.selection:
            self.selection.remove(ident)
        else:
            self.selection.append(ident)

    # --- the file --------------------------------------------------------------------

    def open(
        self, label: Label, path: Path | None, adopts_tape: bool = False, unsaved: bool = False
    ) -> None:
        """Another label, opened from path or new (None); unsaved: made of
        something that would be lost (a shipping label)."""
        self.label = label
        self._fit_length()  # a file made for another printer
        self.number += 1
        self.adopts_tape = adopts_tape
        self.last_sheet = None  # another label: not its sheet
        self._geometries = {}
        self.selection = []
        self.history.reset(label)
        self._remember(path)
        self.dirty_outside = unsaved
        self._changed(Change(rows=True), dirty=unsaved)

    def saved(self, path: Path) -> None:
        self._remember(path)
        self.history.mark_saved()
        self.dirty = False
        self._state_changed()

    def _remember(self, path: Path | None) -> None:
        """The label in the file is as it is here: opened or just saved."""
        self.path = path
        self._saved_counter = self.label.counter_next if path else None
        self._saved_stamp = _stamp(path) if path else None
        self.counter_edited = self.dirty_outside = False

    @property
    def untouched(self) -> bool:
        """A new label nothing was done with yet: not even undone."""
        return self.adopts_tape and not (self.path or self.dirty or self.history.can_redo)

    def start_here(self) -> None:
        """The new label as it is now is what the user starts with: nothing
        to undo, nothing to save."""
        self.dirty = False
        self.history.reset(self.label)
        self._state_changed()

    # --- the counter -----------------------------------------------------------------

    def set_counter_next(self, value: int) -> None:
        """After printing: the counter of the next label, a change of the
        document that undo does not take back (it would print numbers again)."""
        self.label.counter_next = min(value, MAX_COUNTER)
        self.history.patch("counter_next", self.label.counter_next)
        self.dirty_outside = True
        self._changed(Change())

    def sync_counter(self) -> None:
        """Before printing and saving: if the file changed since it was
        opened or saved and its counter moved on (`tavletta print` printed
        from it), go on from there; numbers already printed are not printed
        again. A next number typed in here since then is kept as it is. The
        file is only read if its stat() changed: no reading on every print.
        The window does not lock the file (see cli.py); printing from both
        at the same moment is not covered."""
        if self.path is None:
            return
        stamp = _stamp(self.path)
        if stamp is None or stamp == self._saved_stamp:
            return
        self._saved_stamp = stamp
        saved = saved_counter(self.path)
        if saved is None or saved == self._saved_counter:
            return
        self._saved_counter = saved
        if saved > self.label.counter_next and not self.counter_edited:
            self.set_counter_next(saved)

    # --- the printer model and its sheets --------------------------------------------

    def switch_printer(self, backend_id: str) -> None:
        """Another printer model; switching back restores the size the label
        had on that one."""
        self._geometries[self.label.printer] = self.label.geometry()
        self.label.switch_printer(backend_id, self._geometries.get(backend_id))
        self._fit_length()
        self.changed(rows=True)

    def _fit_length(self) -> None:
        """A length the printer model does not take as the nearest it does:
        what the sidebar shows is what the label has, and a step of undo."""
        if get_backend(self.label.printer).capabilities.continuous:
            lower, upper = self.label.length_range()
            self.label.length_mm = min(max(self.label.length_mm, lower), upper)

    @property
    def sheet(self) -> Sheet | None:
        """The label sheet the label is printed on, if any (and known)."""
        choice = self.label.sheet
        if not choice or not get_backend(self.label.printer).capabilities.pages:
            return None
        return find(choice.id)

    def set_sheet(self, choice: SheetChoice | None) -> None:
        """Print on this sheet (the label takes its label size), or None:
        a single label again, in the size it had on the sheet."""
        if self.label.sheet:
            self.last_sheet = self.label.sheet
        self.label.sheet = choice
        self.label.use_sheet_size()
        self.changed(rows=True)

    def set_sheet_rotated(self, rotated: bool) -> None:
        if self.label.sheet and self.label.sheet.rotated != rotated:
            self.label.sheet.rotated = rotated
            self.label.use_sheet_size()
            self.changed()


def _stamp(path: Path) -> tuple | None:
    """What changes when the file is written: replaced (inode), size, time."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
