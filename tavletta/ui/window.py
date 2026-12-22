"""The main window: builds the widgets and wires the document
(ui/document.py), the preview and the controllers together."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from tavletta import imageformats, report  # noqa: E402
from tavletta.backends import get_backend  # noqa: E402
from tavletta.backends.base import Backend  # noqa: E402
from tavletta.i18n import _, docs_url  # noqa: E402
from tavletta.model import (  # noqa: E402
    CodeElement,
    Label,
    ShapeElement,
    SymbolElement,
    TextElement,
    element_id,
)
from tavletta.settings import PrinterSettings, Settings  # noqa: E402
from tavletta.texts import (  # noqa: E402
    image_from_path,
    unknown_file_text,
)
from tavletta.ui import editor, shortcuts  # noqa: E402
from tavletta.ui.data import DATA_SUFFIXES, STEPS, DataGroup, DataSource  # noqa: E402
from tavletta.ui.document import Change, Document  # noqa: E402
from tavletta.ui.elements import ElementsGroup  # noqa: E402
from tavletta.ui.files import Files  # noqa: E402
from tavletta.ui.label_group import LabelGroup  # noqa: E402
from tavletta.ui.preview import Preview  # noqa: E402
from tavletta.ui.printer import Printer  # noqa: E402
from tavletta.ui.printing import PrintFlow  # noqa: E402
from tavletta.ui.renderer import PreviewRenderer  # noqa: E402
from tavletta.ui.symbols import SymbolChooser  # noqa: E402
from tavletta.ui.variables import CounterGroup  # noqa: E402
from tavletta.units import Unit, unit_for  # noqa: E402


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Tavletta")
        self.set_default_size(1200, 760)
        self.settings = Settings.load()
        self.document = Document(Label(elements=[TextElement(text=_("Label"))]))
        self.document.on_change.append(self._on_change)  # first: the sidebar's rows
        self.document.on_state.append(self._show_state)
        self.expand_index = -1
        self.last_dialog = None
        # a toast that undoes the last step (offer_undo()), while it is the last
        self._undo_toast: Adw.Toast | None = None
        self._groups: list[Gtk.Widget] = []
        self._subpage: tuple[int, str] = (0, "")  # the open page: element id, title
        # the controllers come first: the layout and the sidebar use them
        self.printer = Printer(self)
        self.print_flow = PrintFlow(self)
        self.files = Files(self)
        self.data = DataSource(self)

        self.toasts = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(self._build_header())
        self.banner = Adw.Banner(revealed=False)  # printer stage while printing
        self.banner.connect("button-clicked", lambda _b: self.print_flow.stop())
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(self._build_body())
        self.toasts.set_child(toolbar)
        self.set_content(self.toasts)

        self._install_actions()
        self._install_drop_target()
        self.connect("close-request", self._on_close_request)
        # a search or query still running must not touch a closed window's
        # settings (they would overwrite those of a newer window)
        self.connect("destroy", lambda _window: self._shut_down())

        self.rebuild_sidebar()
        self._show_state()
        self.update_rows()
        self.renderer.schedule()
        if not GLib.getenv("TAVLETTA_SCREENSHOT"):
            self.printer.refresh()
            if not self.printer.found_all:  # none of the last minute's search
                self.printer.find_all()

    # --- layout --------------------------------------------------------------

    def _build_header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()
        self.window_title = Adw.WindowTitle(title="Tavletta")
        header.set_title_widget(self.window_title)

        open_button = Gtk.Button(icon_name="document-open-symbolic", tooltip_text=_("Open"))
        open_button.set_action_name("win.open")
        header.pack_start(open_button)

        self.template_menu = Gio.Menu()
        templates = Gtk.MenuButton(
            icon_name="view-list-bullet-symbolic",
            tooltip_text=_("Templates"),
            menu_model=self.template_menu,
        )
        templates.connect("notify::active", self._on_templates_menu)
        header.pack_start(templates)

        save_button = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save"))
        save_button.set_action_name("win.save")
        header.pack_start(save_button)

        for icon, tip, action in (
            ("edit-undo-symbolic", _("Undo"), "win.undo"),
            ("edit-redo-symbolic", _("Redo"), "win.redo"),
        ):
            button = Gtk.Button(icon_name=icon, tooltip_text=tip, action_name=action)
            header.pack_start(button)
        header.pack_start(editor.arrange_button(self))

        header.pack_end(
            Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self._main_menu())
        )

        self.print_button = Gtk.Button(label=_("Print"))
        self.print_button.add_css_class("suggested-action")
        self.print_button.set_action_name("win.print")
        header.pack_end(self.print_button)
        return header

    @staticmethod
    def _main_menu() -> Gio.Menu:
        menu = Gio.Menu()
        menu.append(_("New label"), "win.new")
        menu.append(_("Shipping label…"), "win.shipping")
        menu.append(_("Save as…"), "win.save-as")
        menu.append(_("Save as template…"), "win.save-template")
        menu.append(_("Data for serial labels…"), "win.choose-data")
        menu.append(_("Forget allowed data files"), "win.forget-data")
        menu.append(_("Export PNG…"), "win.export")
        if shortcuts.available():
            menu.append(_("Keyboard shortcuts"), "win.shortcuts")
        menu.append(_("Help"), "win.help")
        menu.append(_("Report a problem…"), "win.report")
        menu.append(_("About Tavletta"), "app.about")
        return menu

    def _build_body(self) -> Gtk.Widget:
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)
        paned.set_position(720)

        self.preview = Preview()
        self.renderer = PreviewRenderer(self)
        self.editor = editor.PreviewEditor(self)
        paned.set_start_child(self.preview)

        side_scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        side_scroller.set_size_request(420, -1)
        self.sidebar = Adw.PreferencesPage()
        side_scroller.set_child(self.sidebar)
        # further options of an element open as pages of their own (styles.py)
        self.sidebar_nav = Adw.NavigationView()
        self.sidebar_root = Adw.NavigationPage(title=_("Label"), child=side_scroller, tag="root")
        self.sidebar_nav.add(self.sidebar_root)
        paned.set_end_child(self.sidebar_nav)
        return paned

    def push_subpage(self, title: str, subtitle: str, rows, element=None) -> Adw.NavigationPage:
        """A page of further options in the sidebar; rows(group) fills it.
        Its header names the element (subtitle, plain text), its back button
        returns. A rebuilt sidebar opens it again (rebuild_sidebar)."""
        header = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        header.set_title_widget(Adw.WindowTitle(title=title, subtitle=subtitle))
        group = Adw.PreferencesGroup()
        rows(group)
        page = Adw.PreferencesPage()
        page.add(group)
        toolbar = Adw.ToolbarView(content=page)
        toolbar.add_top_bar(header)
        subpage = Adw.NavigationPage(title=title, child=toolbar)
        no_field_undo(page)
        self.sidebar_nav.push(subpage)
        self._subpage = (element_id(element) if element is not None else 0, title)
        return subpage

    def _on_templates_menu(self, button, _pspec) -> None:
        if button.get_active():
            self.files.fill_templates()

    def rebuild_sidebar(self) -> None:
        if self.expand_index >= len(self.label.elements):  # undone
            self.expand_index = -1
        # an open page of options belongs to the rows rebuilt here: closed,
        # and opened again from the new rows (the user stays on it)
        reopen = None
        if self.sidebar_nav.get_visible_page() is not self.sidebar_root:
            reopen = self._subpage
            self.sidebar_nav.set_animate_transitions(False)
            self.sidebar_nav.pop_to_page(self.sidebar_root)
        self._build_groups()
        no_field_undo(self.sidebar)
        if reopen:  # the same element, wherever it is now (moved, undone)
            ident, title = reopen
            ids = [element_id(e) for e in self.label.elements]
            if ident and ident in ids:
                self.elements_group.open_page(ids.index(ident), title)
        self.sidebar_nav.set_animate_transitions(True)

    def _build_groups(self) -> None:
        for group in self._groups:
            self.sidebar.remove(group)
        self.label_group = LabelGroup(self)
        self.elements_group = ElementsGroup(self)
        self.counter_group = CounterGroup(self.document)
        self.data_group = DataGroup(self)
        self._groups = [
            self.printer.group(),
            self.label_group,
            self.elements_group,
            self.counter_group,
            self.data_group,
        ]
        for group in self._groups:
            self.sidebar.add(group)

    # --- the label, its printer model and units ---------------------------------------

    @property
    def label(self) -> Label:
        """The document's label: undo and opening a file replace it."""
        return self.document.label

    @property
    def backend(self) -> Backend:
        # Label.load() refuses printers this version does not know
        return get_backend(self.label.printer)

    @property
    def printer_settings(self) -> PrinterSettings:
        """Settings of the current printer model."""
        return self.settings.printer(self.backend)

    @property
    def unit(self) -> Unit:
        return unit_for(self.settings.units)

    def set_backend(self, backend_id: str) -> None:
        if backend_id == self.label.printer:
            return
        self.printer.info = None
        self.renderer.drop_older()  # not drawn for the other model
        self.document.switch_printer(backend_id)
        self.printer.refresh()

    def set_units(self, value: str) -> None:
        self.settings.set_units(value)
        self.rebuild_sidebar()
        self.renderer.schedule()
        self.printer.update_row()

    # --- changes of the document ----------------------------------------------------

    def _on_change(self, change: Change) -> None:
        if self._undo_toast is not None:  # its undo would take back this change
            toast, self._undo_toast = self._undo_toast, None
            toast.dismiss()
        if change.rows:
            self.rebuild_sidebar()
        elif change.elements:
            self._show_edit(list(change.elements), change.sizes)
        self.counter_group.update()

    def _show_state(self) -> None:
        """The title, and what undo and redo can do."""
        document = self.document
        name = document.path.name if document.path else _("Unsaved label")
        self.window_title.set_subtitle(("• " if document.dirty else "") + name)
        history = document.history
        for action, enabled in (("undo", history.can_undo), ("redo", history.can_redo)):
            self.lookup_action(action).set_enabled(enabled)

    def undo(self, *_args) -> None:
        self._step(self.document.undo)

    def redo(self, *_args) -> None:
        self._step(self.document.redo)

    def _step(self, step: Callable[[], bool]) -> None:
        """undo() or redo(): what depends on the label follows, the focus stays."""
        focus = self._focus_key()  # before anything changes
        old = self.label
        if not step():
            return
        label = self.label
        if label.data_file != old.data_file:
            self.data.follow_label()
        elif label.data_sheet != old.data_sheet and label.data_file:
            self.data.load()
        if label.printer != old.printer:
            self.printer.info = None
            self.printer.refresh()
        if focus:
            self._refocus(focus)

    def _focus_key(self):
        """What holds the focus, to find it again in the rebuilt sidebar: a
        named text field, or a row by its element, page, kind, title and
        place, and the button in it that had the focus."""
        widget = self.get_focus()
        field = _focused_field(widget)
        if field:
            return ("field", *field)
        row, button = _row_and_button(widget)
        if row is None:
            return None
        page = self.sidebar_nav.get_visible_page()
        element, scope = self._scope_of(row, page)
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

    def _scope_of(self, row, page) -> tuple[int, Gtk.Widget]:
        """The element whose row holds a row of the sidebar (0: none) and
        the widget to look in."""
        if page is self.sidebar_root:
            for index, element_row in enumerate(self.elements_group.rows):
                if row is element_row or row.is_ancestor(element_row):
                    return element_id(self.label.elements[index]), element_row
        return 0, page

    def _refocus(self, key) -> None:
        if key[0] == "field":
            _refocus(self.sidebar_nav, key[1], key[2])
            return
        _kind, page_title, element, cls, title, place, button, cursor = key
        scope = self._scope_for(page_title, element)
        rows = (
            [r for r in _rows(scope) if type(r) is cls and r.get_title() == title] if scope else []
        )
        if place >= len(rows):
            return
        _focus_in(rows[place], button, cursor)

    def _scope_for(self, page_title: str, element: int):
        """Where to look for a row again: the page shown (if it is the one),
        within the row of the element of that identity."""
        page = self.sidebar_nav.get_visible_page()
        if page.get_title() != page_title:
            return None
        if not element:
            return page
        ids = [element_id(e) for e in self.label.elements]
        return self.elements_group.rows[ids.index(element)] if element in ids else None

    # --- the open element ------------------------------------------------------------

    def _current(self) -> int | None:
        """The element whose row is open, if any."""
        index = self.expand_index
        return index if 0 <= index < len(self.label.elements) else None

    def duplicate_element(self, *_args) -> None:
        index = self._current()
        if index is None:
            return
        self.expand_index = index + 1
        self.document.duplicate(index)
        self.editor.select([index + 1], sync=False)  # the open element

    def remove_current(self, *_args) -> None:
        index = self._current()
        if index is not None:
            self.remove_element(index)

    def move_current(self, delta: int) -> None:
        index = self._current()
        if index is not None and 0 <= index + delta < len(self.label.elements):
            self.move_element(index, index + delta)

    def _unless_dialog(self, callback, *args) -> None:
        """An action acts on the window only while no dialog is open (its
        shortcut reaches the window all the same): no second print dialog
        over the first, no other label behind it."""
        if self.get_visible_dialog() is None:
            callback(*args)

    def show_shortcuts(self, *_args) -> None:
        self.present_dialog(shortcuts.dialog())

    def add_element(self, element) -> None:
        self.expand_index = len(self.label.elements)
        self.document.add(element)
        self.editor.select([self.expand_index], sync=False)  # the open element

    def choose_symbol(self) -> None:
        """Pick a symbol from the library and add it."""
        SymbolChooser(
            self,
            lambda symbol: self.add_element(SymbolElement(name=symbol.name, path=symbol.path)),
        ).present()

    def move_element(self, index: int, target: int) -> None:
        self.expand_index = target
        self.document.swap(index, target)

    def remove_element(self, index: int) -> None:
        self.remove_elements([index])

    def remove_elements(self, indices) -> None:
        """Remove some elements, one step of undo (the preview's selection)."""
        self.expand_index = -1
        self.document.remove(indices)

    def _show_edit(self, indices: list[int], sizes: bool) -> None:
        """The preview's editor changed some elements: the sidebar's rows
        keep them (Document.apply()). sizes: their sizes changed, their rows
        are built again. An open page of one of them opens again; the focus
        stays where it was."""
        focus = self.get_focus()
        if sizes:
            for row in self.elements_group.refresh(indices):
                no_field_undo(row)
        self._reopen_page(indices)
        if focus is not None and self.get_focus() is not focus and focus.get_root() is self:
            focus.grab_focus()

    def _reopen_page(self, indices: list[int]) -> None:
        """The open page of options, if it belongs to one of these elements,
        opened again: it shows their values of now."""
        ident, title = self._subpage
        ids = [element_id(self.label.elements[i]) for i in indices]
        if self.sidebar_nav.get_visible_page() is self.sidebar_root or ident not in ids:
            return
        self.sidebar_nav.set_animate_transitions(False)
        self.sidebar_nav.pop_to_page(self.sidebar_root)
        self.elements_group.open_page(indices[ids.index(ident)], title)
        self.sidebar_nav.set_animate_transitions(True)

    def set_label(
        self, label: Label, path: Path | None, adopts_tape: bool = False, unsaved: bool = False
    ) -> None:
        """Another label in the window, see Document.open()."""
        printer_changed = label.printer != self.label.printer
        self.renderer.forget()
        if printer_changed:  # a file or template for the other printer model
            self.printer.info = None
        self.expand_index = -1
        self.document.open(label, path, adopts_tape, unsaved)
        self.data.follow_label()
        if printer_changed:
            self.printer.refresh()

    def data_changed(self, rebuild: bool = True) -> None:
        """The data file was read, failed or removed, or another row is shown."""
        if rebuild:  # the group shows the file, the elements the columns to insert
            self.rebuild_sidebar()
        self.update_rows()
        self.renderer.schedule()

    def update_rows(self) -> None:
        """The row buttons under the preview: only with rows to step through."""
        data = self.data
        cursor = data.cursor
        if data.active:
            self.preview.show_row(cursor.number, cursor.count)
        else:
            self.preview.hide_row()
        for step in STEPS:
            action = self.lookup_action("row-" + step)
            if action:
                back = step in ("first", "previous")
                action.set_enabled(
                    data.active and not (cursor.at_start if back else cursor.at_end)
                )

    # --- dialogs, toasts, links ----------------------------------------------------

    def present_dialog(self, dialog) -> None:
        self.last_dialog = dialog
        dialog.present(self)

    def alert(
        self,
        heading,
        body,
        answers,
        then=None,
        suggested="",
        destructive="",
        default="",
        child=None,
    ) -> Adw.AlertDialog:
        """Ask, with the `answers` (id: label) as buttons; then(id) gets the
        one chosen, "cancel" (if there is one) also for Escape."""
        dialog = Adw.AlertDialog(heading=heading, body=body, extra_child=child)
        for answer, label in answers.items():
            dialog.add_response(answer, label)
        if suggested:
            dialog.set_response_appearance(suggested, Adw.ResponseAppearance.SUGGESTED)
        if destructive:
            dialog.set_response_appearance(destructive, Adw.ResponseAppearance.DESTRUCTIVE)
        if default:
            dialog.set_default_response(default)
        if "cancel" in answers:
            dialog.set_close_response("cancel")
        if then:
            dialog.connect("response", lambda _dialog, answer: then(answer))
        self.present_dialog(dialog)
        return dialog

    def confirm(self, heading: str, body: str, confirm_id: str, label: str, then) -> None:
        """Ask before something that cannot be undone; then() on confirmation."""
        answers = {"cancel": _("Cancel"), confirm_id: label}
        self.alert(
            heading, body, answers, lambda a: a == confirm_id and then(), destructive=confirm_id
        )

    def _add_toast(self, text: str, timeout: int, button: str = "", on_click=None) -> Adw.Toast:
        toast = Adw.Toast(title=GLib.markup_escape_text(text), timeout=timeout)
        if button:
            toast.set_button_label(button)
            toast.connect("button-clicked", lambda _t: on_click())
        self.toasts.add_toast(toast)
        return toast

    def toast(self, text: str) -> None:
        self._add_toast(text, 4)

    def offer(self, text: str, button: str, then) -> Adw.Toast:
        """A toast with an action the user may take."""
        return self._add_toast(text, 8, button, then)

    def offer_undo(self, text: str) -> None:
        """A toast that undoes the step just made, gone with the next change."""
        self._undo_toast = self.offer(text, _("Undo"), self.undo)

    def error(self, text: str, details: str | None = None) -> None:
        """A toast for problems, with a button to report them; the details
        (original error text) only go into the report."""
        problem = text + ("\n\n" + details if details else "")
        self._add_toast(text, 8, _("Report"), lambda: self.report_problem(problem))

    def report_problem(self, problem: str | None = None) -> None:
        toolkit = "GTK %d.%d, libadwaita %d.%d" % (
            Gtk.get_major_version(),
            Gtk.get_minor_version(),
            Adw.get_major_version(),
            Adw.get_minor_version(),
        )
        self.open_url(report.issue_url(problem, self.printer.description(), toolkit))

    def open_url(self, url: str) -> None:
        """Open a web page; if no browser can be started, offer the link."""

        def launched(launcher, result):
            try:
                ok = launcher.launch_finish(result)
            except GLib.Error:
                ok = False
            if not ok:
                self._offer_link(url)

        Gtk.UriLauncher.new(url).launch(self, None, launched)

    def _offer_link(self, url: str) -> None:
        """No browser could be opened: let the user copy the address."""
        self._add_toast(
            _("The browser cannot be opened"),
            0,
            _("Copy link"),
            lambda: self.get_clipboard().set(url),
        )

    # --- actions, drag and drop, closing --------------------------------------------

    def _install_actions(self) -> None:
        actions = {
            "open": self.files.open,
            "save": self.files.save,
            "save-as": self.files.save_as,
            "save-template": self.files.save_template,
            "export": self.files.export,
            "report": lambda *_a: self.report_problem(),
            "help": lambda *_a: self.open_url(docs_url()),
            "print": self.print_flow.on_print,
            "new": self.files.new,
            "shipping": self.files.open_shipping,
            "add-text": lambda *_a: self.add_element(TextElement(text=_("Text"))),
            "add-image": lambda *_a: self.files.choose_image(self.add_element),
            "add-code": lambda *_a: self.add_element(CodeElement()),
            "add-symbol": lambda *_a: self.choose_symbol(),
            "add-shape": lambda *_a: self.add_element(ShapeElement()),
            "undo": self.undo,
            "redo": self.redo,
            "duplicate-element": self.duplicate_element,
            "remove-element": self.remove_current,
            "element-up": lambda *_a: self.move_current(-1),
            "element-down": lambda *_a: self.move_current(1),
            "shortcuts": self.show_shortcuts,
            "choose-data": self.data.choose,
            "forget-data": self.data.forget_allowed,
        }
        for step in STEPS:
            actions["row-" + step] = lambda *_a, s=step: self.data.step(s)
        for name, callback in actions.items():
            action = Gio.SimpleAction.new(name, None)
            # the help may be opened from a dialog; it leaves the window as it is
            guarded = callback if name == "help" else partial(self._unless_dialog, callback)
            action.connect("activate", guarded)
            self.add_action(action)
        self.data.update_forget_action()
        self.lookup_action("shortcuts").set_enabled(shortcuts.available())
        editor.install_actions(self, self.editor)
        shortcuts.install(self)
        template = Gio.SimpleAction.new("open-template", GLib.VariantType.new("s"))
        template.connect("activate", self.files.open_template)
        self.add_action(template)

        app = self.get_application()
        app.set_accels_for_action("win.open", ["<Control>o"])
        app.set_accels_for_action("win.save", ["<Control>s"])
        app.set_accels_for_action("win.save-as", ["<Control><Shift>s"])
        app.set_accels_for_action("win.print", ["<Control>p"])
        app.set_accels_for_action("win.help", ["F1"])
        if shortcuts.available():
            app.set_accels_for_action("win.shortcuts", ["<Control>question"])
        app.set_accels_for_action("win.new", ["<Control>n"])
        app.set_accels_for_action("win.row-first", ["<Alt>Home"])
        app.set_accels_for_action("win.row-previous", ["<Alt>Page_Up"])
        app.set_accels_for_action("win.row-next", ["<Alt>Page_Down"])
        app.set_accels_for_action("win.row-last", ["<Alt>End"])

    def _install_drop_target(self) -> None:
        target = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        target.connect("drop", self._on_drop)
        self.add_controller(target)

    def _on_drop(self, _target, file, _x, _y) -> bool:
        if not file.get_path():
            self.toast(_("Only local files can be dropped"))
            return False
        path = Path(file.get_path())
        if path.suffix == ".tavletta":
            self.files.confirm_discard(lambda: self.files.open_file(path))
            return True
        if path.suffix.lower() == ".pdf":  # a carrier's label
            self.files.confirm_discard(lambda: self.files.shipping_from(path))
            return True
        if path.suffix.lower() in DATA_SUFFIXES:
            self.data.attach(path)
            return True
        if not self._image_like(path):
            self.toast(unknown_file_text(path.name))  # not taken for an image
            return False
        try:
            self.add_element(image_from_path(path))
        except ValueError as e:
            self.toast(str(e))
            return False
        return True

    @staticmethod
    def _image_like(path: Path) -> bool:
        """An image by its name (also in a format a label cannot embed:
        image_from_path() says which formats it can) or by its content."""
        guessed, _uncertain = Gio.content_type_guess(path.name, None)
        mime = Gio.content_type_get_mime_type(guessed) or ""
        return (
            mime.startswith("image/")
            or imageformats.has_image_suffix(path)
            or imageformats.is_image(path)
        )

    def _shut_down(self) -> None:
        """The window closes: a search or query still running is outdated,
        a render still running is not shown, none starts any more, and the
        preview's thread ends after the render it is in. On close-request
        (GTK does not always emit destroy for a closed window), again on
        destroy."""
        self.printer.close()
        self.renderer.close()

    def _on_close_request(self, _window) -> bool:
        if self.print_flow.busy:
            self.toast(_("Please wait until printing has finished"))
            return True
        if not self.document.dirty:
            self._shut_down()  # it closes
            return False

        def close():
            self.document.dirty = False
            self.close()

        self.files.confirm_discard(close)
        return True


FIELD = "field:"  # widget names of the text fields undo gives the focus back to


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


def _refocus(root, name: str, cursor: int = -1) -> bool:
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
        if _refocus(child, name, cursor):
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
