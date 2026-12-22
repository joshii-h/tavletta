"""Small GTK helpers shared by the interface modules."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from tavletta.i18n import _  # noqa: E402


def rgba_to_hex(rgba: Gdk.RGBA) -> str:
    return "#%02x%02x%02x" % (
        round(rgba.red * 255),
        round(rgba.green * 255),
        round(rgba.blue * 255),
    )


def hex_to_rgba(value: str) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    if not rgba.parse(value):
        rgba.parse("#000000")
    return rgba


def combo_row(title: str, items, current: str, on_change) -> Adw.ComboRow:
    """A choice of (key, label) items; on_change(key) when another is chosen."""
    keys = [key for key, _label in items]
    model = Gtk.StringList.new([label for _key, label in items])
    row = Adw.ComboRow(title=title, model=model)
    row.set_selected(keys.index(current) if current in keys else 0)
    row.connect("notify::selected", lambda r, _p: on_change(keys[r.get_selected()]))
    return row


def grouped_combo_row(title: str, groups, current: str, on_change) -> Adw.ComboRow:
    """A choice of (key, label) items in groups of (heading, items), each
    group under its heading; on_change(key) when another is chosen."""
    keys = [key for _heading, items in groups for key, _label in items]
    row = Adw.ComboRow(title=title)
    set_groups(row, groups)
    row.set_selected(keys.index(current) if current in keys else 0)
    row.connect("notify::selected", lambda r, _p: on_change(keys[r.get_selected()]))
    return row


def set_groups(row: Adw.ComboRow, groups) -> None:
    """The row's items: (key, label) items in groups of (heading, items),
    each group under its heading (a list header, read out by screen
    readers before the group's first item); one group without a heading:
    a plain list."""
    if len(groups) == 1 and not groups[0][0]:
        row.set_header_factory(None)
        row.set_model(Gtk.StringList.new([label for _key, label in groups[0][1]]))
        return
    sections = Gio.ListStore(item_type=Gio.ListModel)
    for _heading, items in groups:
        sections.append(Gtk.StringList.new([label for _key, label in items]))
    starts, position = {}, 0
    for heading, items in groups:
        starts[position] = heading
        position += len(items)

    def bind(_factory, header: Gtk.ListHeader):
        header.get_child().set_label(starts.get(header.get_start(), ""))

    headers = Gtk.SignalListItemFactory()
    headers.connect(
        "setup",
        lambda _f, header: header.set_child(
            Gtk.Label(xalign=0, css_classes=["heading"], margin_top=6, margin_bottom=3)
        ),
    )
    headers.connect("bind", bind)
    row.set_header_factory(headers)
    row.set_model(Gtk.FlattenListModel(model=sections))


def color_button(value: str, on_change) -> Gtk.ColorDialogButton:
    button = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(with_alpha=False))
    button.set_rgba(hex_to_rgba(value))
    button.set_valign(Gtk.Align.CENTER)
    button.connect("notify::rgba", lambda b, _p: on_change(rgba_to_hex(b.get_rgba())))
    return button


def spin_row(title, value, lower, upper, step, digits, on_change, subtitle=None) -> Adw.SpinRow:
    row = Adw.SpinRow.new_with_range(lower, upper, step)
    row.set_title(title)
    if subtitle:
        row.set_subtitle(subtitle)
    row.set_digits(digits)
    row.set_value(value)
    row.connect("notify::value", lambda r, _p: on_change(r.get_value()))
    return row


def length_row(
    unit, title, mm, lower_mm, upper_mm, step_mm, on_change_mm, subtitle=None, digits=None
) -> Adw.SpinRow:
    """A spin row that shows a millimetre value in the chosen unit; digits:
    at least as many as the unit shows."""
    shown = unit.digits if step_mm < 1 or unit.key == "in" else 0
    digits = shown if digits is None else max(shown, digits)
    return spin_row(
        title,
        unit.to_display(mm, digits),
        unit.to_display(lower_mm, digits),
        unit.to_display(upper_mm, digits),
        unit.step(step_mm),
        digits,
        # a limit shown rounded may lie beyond it
        lambda v: on_change_mm(min(max(round(unit.from_display(v), 3), lower_mm), upper_mm)),
        subtitle=(subtitle % {"unit": unit.symbol}) if subtitle else unit.symbol,
    )


def flat_button(icon_name: str, tooltip: str, on_click) -> Gtk.Button:
    """A flat icon button, vertically centred in its row."""
    button = Gtk.Button(icon_name=icon_name, tooltip_text=tooltip)
    button.add_css_class("flat")
    button.set_valign(Gtk.Align.CENTER)
    button.connect("clicked", lambda _b: on_click())
    return button


def boxed_list(rows: Iterable[Gtk.Widget]) -> Gtk.ListBox:
    box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    box.add_css_class("boxed-list")
    for row in rows:
        box.append(row)
    return box


def fill_dialog(dialog: Adw.Dialog, content: Gtk.Widget, label: str, action) -> Gtk.Button:
    """The content below a header bar with Cancel and the button `label`,
    which calls action(); returns that button."""
    cancel = Gtk.Button(label=_("Cancel"))
    cancel.connect("clicked", lambda _b: dialog.close())
    button = Gtk.Button(label=label)
    button.add_css_class("suggested-action")
    button.connect("clicked", lambda _b: action())
    header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
    header.pack_start(cancel)
    header.pack_end(button)
    view = Adw.ToolbarView(content=content)
    view.add_top_bar(header)
    dialog.set_child(view)
    return button


def menu_item(name: str, action: str, target: str) -> Gio.MenuItem:
    """A menu item named by the user (a file, a column) for an action with
    a text. Menu labels take "_" as the mnemonic mark: "__" is an underscore."""
    item = Gio.MenuItem.new(name.replace("_", "__"), None)
    item.set_action_and_target_value(action, GLib.Variant.new_string(target))
    return item


def file_filters(
    name: str, mimes: Iterable[str] = (), suffixes: Iterable[str] = ()
) -> Gio.ListStore:
    """What a file dialog offers: one kind of files."""
    flt = Gtk.FileFilter(name=name)
    for mime in mimes:
        flt.add_mime_type(mime)
    for suffix in suffixes:
        flt.add_suffix(suffix)
    filters = Gio.ListStore.new(Gtk.FileFilter)
    filters.append(flt)
    return filters


def pick_local_file(
    window, dialog: Gtk.FileDialog, then: Callable[[Path], object], save: bool = False
) -> None:
    """Ask for a file to open (or to save to); then(path), nothing if
    cancelled, a toast for a file that is not on this computer."""

    def done(d, result):
        try:
            path = (d.save_finish if save else d.open_finish)(result).get_path()
        except GLib.Error:  # cancelled
            return
        if path:
            then(Path(path))
        else:
            window.toast(_("Only local files can be used"))

    (dialog.save if save else dialog.open)(window, None, done)


def switch_row(title: str, active: bool, on_change, subtitle: str | None = None) -> Adw.SwitchRow:
    row = Adw.SwitchRow(title=title, active=active)
    if subtitle:
        row.set_subtitle(subtitle)
    row.connect("notify::active", lambda r, _p: on_change(r.get_active()))
    return row


def expander(title: str, subtitle: str | None = None) -> Adw.ExpanderRow:
    """Options folded away in the sidebar (never inside another expander:
    further options of an element open as a page, see styles.py)."""
    row = Adw.ExpanderRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def toggle(icon_name: str, tooltip: str, active: bool, on_change) -> Gtk.ToggleButton:
    """A flat icon toggle; the tooltip is its accessible name too."""
    button = Gtk.ToggleButton(
        icon_name=icon_name, tooltip_text=tooltip, valign=Gtk.Align.CENTER, active=active
    )
    button.add_css_class("flat")
    button.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
    button.connect("toggled", lambda b: on_change(b.get_active()))
    return button
