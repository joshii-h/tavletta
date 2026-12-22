"""The keyboard focus over a rebuilt sidebar: undo and redo build its rows
again, and what had the focus gets it back (remember(), restore()); the text
fields' own undo is off, the window's counts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from gi.repository import Adw, Gtk

from tavletta.model import element_id

if TYPE_CHECKING:
    from tavletta.ui.window import Window

FIELD = "field:"  # widget names of the text fields undo gives the focus back to


def remember(window: Window):
    """What holds the focus, to find it again in the rebuilt sidebar: a
    named text field, or a row by its element, page, kind, title and
    place, and the button in it that had the focus; None for none."""
    widget = window.get_focus()
    field = _focused_field(widget)
    if field:
        return ("field", *field)
    row, button = _row_and_button(widget)
    if row is None:
        return None
    page = window.sidebar_nav.get_visible_page()
    element, scope = _scope_of(window, row, page)
    rows = _same_rows(scope, row)
    if row not in rows:
        return None
    if button is not None:
        buttons = _descendants(row, type(button))
        place = (type(button), buttons.index(button)) if button in buttons else None
    else:
        place = None
    cursor = row.get_position() if isinstance(row, Gtk.Editable) else -1
    return (
        "row",
        page.get_title(),
        element,
        type(row),
        row.get_title(),
        rows.index(row),
        place,
        cursor,
    )


def _scope_of(window: Window, row, page) -> tuple[int, Gtk.Widget]:
    """The element whose row holds a row of the sidebar (0: none) and
    the widget to look in."""
    if page is window.sidebar_root:
        for index, element_row in enumerate(window.elements_group.rows):
            if row is element_row or row.is_ancestor(element_row):
                return element_id(window.label.elements[index]), element_row
    return 0, page


def restore(window: Window, key) -> None:
    """The focus back to what remember() found."""
    if key[0] == "field":
        _focus_field(window.sidebar_nav, key[1], key[2])
        return
    _kind, page_title, element, cls, title, place, button, cursor = key
    scope = _scope_for(window, page_title, element)
    rows = [r for r in _rows(scope) if type(r) is cls and r.get_title() == title] if scope else []
    if place >= len(rows):
        return
    _focus_in(rows[place], button, cursor)


def _scope_for(window: Window, page_title: str, element: int):
    """Where to look for a row again: the page shown (if it is the one),
    within the row of the element of that identity."""
    page = window.sidebar_nav.get_visible_page()
    if page.get_title() != page_title:
        return None
    if not element:
        return page
    ids = [element_id(e) for e in window.label.elements]
    return window.elements_group.rows[ids.index(element)] if element in ids else None


def _focused_field(widget) -> tuple[str, int] | None:
    """The text field (elements.py names them) that holds the focus and the
    cursor's place in it; None for any other widget."""
    while widget is not None:
        name = widget.get_name() or ""
        if name.startswith(FIELD):
            return name, _cursor(widget)
        widget = widget.get_parent()
    return None


def _cursor(widget) -> int:
    if isinstance(widget, Gtk.TextView):
        buffer = widget.get_buffer()
        return buffer.get_iter_at_mark(buffer.get_insert()).get_offset()
    if isinstance(widget, Gtk.Editable):
        return widget.get_position()
    return -1


def _focus_field(root, name: str, cursor: int = -1) -> bool:
    """Give the focus back to the text field of that name, the cursor where
    it was (or at the end if the text is shorter now)."""
    child = root.get_first_child()
    while child:
        if (child.get_name() or "") == name:
            child.grab_focus()
            if isinstance(child, Gtk.TextView):
                buffer = child.get_buffer()
                end = buffer.get_char_count()
                buffer.place_cursor(
                    buffer.get_iter_at_offset(min(cursor, end) if cursor >= 0 else end)
                )
            elif isinstance(child, Gtk.Editable):
                end = len(child.get_text())
                child.set_position(min(cursor, end) if cursor >= 0 else -1)
            return True
        if _focus_field(child, name, cursor):
            return True
        child = child.get_next_sibling()
    return False


# buttons in a row that can hold the focus (a colour button, a switch …)
FOCUS_BUTTONS = (
    Gtk.ColorDialogButton,
    Gtk.FontDialogButton,
    Gtk.MenuButton,
    Gtk.Switch,
    Gtk.ToggleButton,
    Gtk.Button,
)


def _row_and_button(widget):
    """The row a focused widget lies in, and the outermost button around it
    inside that row (None if the row itself or its field has the focus)."""
    button = None
    while widget is not None and not isinstance(widget, Adw.PreferencesRow):
        if isinstance(widget, FOCUS_BUTTONS):
            button = widget
        widget = widget.get_parent()
    return widget, button


def _focus_in(row, button, cursor: int) -> None:
    """The focus to a row, or to the button in it (its kind, its place)."""
    if button is not None:
        buttons = _descendants(row, button[0])
        if button[1] < len(buttons):
            buttons[button[1]].grab_focus()
        return
    row.grab_focus()
    if cursor >= 0 and isinstance(row, Gtk.Editable):
        row.set_position(cursor)


def _same_rows(scope, row) -> list:
    return [r for r in _rows(scope) if type(r) is type(row) and r.get_title() == row.get_title()]


def _descendants(root, cls) -> list:
    found = []
    child = root.get_first_child()
    while child:
        if type(child) is cls:
            found.append(child)
        found += _descendants(child, cls)
        child = child.get_next_sibling()
    return found


def _rows(root) -> list:
    """The rows of the sidebar or a page, in order."""
    found = []
    child = root.get_first_child()
    while child:
        if isinstance(child, Adw.PreferencesRow):
            found.append(child)
        found += _rows(child)
        child = child.get_next_sibling()
    return found


def no_field_undo(root) -> None:
    """The text fields' own undo off, in spin rows too: the window's undo
    is the one that counts (History)."""
    child = root.get_first_child()
    while child:
        if isinstance(child, Gtk.TextView):
            child.get_buffer().set_enable_undo(False)
        elif isinstance(child, Gtk.Text):
            child.set_enable_undo(False)
        no_field_undo(child)
        child = child.get_next_sibling()
