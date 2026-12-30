"""Small native building blocks for the task-first UI. No service side effects."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from types import MethodType
from typing import Literal

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk, Pango

from big_remote_play.utils.i18n import _
from big_remote_play.utils.icons import create_icon_widget, set_icon


def physical_size(monitor) -> tuple[int, int]:
    """The panel's real pixels, not its logical size.

    GDK reports the geometry in logical pixels. ``get_scale_factor()`` is an
    integer (2 at 125 %, 150 % and 175 %), so multiplying by it asked for
    4096x2304 from a 2560x1440 panel at 125 %. The fractional ``get_scale()``
    (GTK 4.14) gives the real size; the integer factor is only a fallback.
    """
    area = monitor.get_geometry()
    scale_getter = getattr(monitor, "get_scale", None)
    raw = scale_getter() if callable(scale_getter) else monitor.get_scale_factor()
    scale = float(raw) if isinstance(raw, (int, float)) else 1.0
    scale = scale if scale > 0 else 1.0
    # Physical sizes are even numbers; rounding removes 1706.67 × 1.5 noise.
    return round(area.width * scale / 2) * 2, round(area.height * scale / 2) * 2


def name_icon_button(button: Gtk.Button, label: str, description: str = "") -> Gtk.Button:
    """Give an icon-only button one concise visible and accessible name."""
    button.set_tooltip_text(label)
    properties = [Gtk.AccessibleProperty.LABEL]
    values: list[str] = [label]
    if description:
        properties.append(Gtk.AccessibleProperty.DESCRIPTION)
        values.append(description)
    button.update_property(properties, values)
    return button


def sidebar_heading(text: str) -> Gtk.Label:
    """A quiet group heading in the sidebar, as in AshyWall (heading + dim)."""
    # Logical margins (start/end) so the heading lines up with the row icons
    # in right-to-left languages too; CSS margins in GTK are physical.
    label = Gtk.Label(label=text, xalign=0, wrap=True, accessible_role=Gtk.AccessibleRole.HEADING, margin_start=22, margin_end=12, margin_top=14, margin_bottom=6)
    label.add_css_class("heading")
    label.add_css_class("dim-label")
    label.add_css_class("brp-sidebar-heading")
    return label


def icon_tile(name: str, *, large: bool = False, tone: str = "accent") -> Gtk.Widget:
    tile = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.CENTER)
    tile.add_css_class("brp-icon-tile")
    tile.add_css_class(tone)
    image = create_icon_widget(name, size=32 if large else 16)
    for edge in ("top", "bottom", "start", "end"):
        getattr(image, f"set_margin_{edge}")(12 if large else 10)
    tile.append(image)
    return tile


def intro(title: str, description: str, icon: str, *, tone: str = "accent") -> Gtk.Box:
    """A compact task heading, never a wall of instructions before the controls."""
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
    box.add_css_class("brp-intro")
    box.append(icon_tile(icon, large=True, tone=tone))
    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
    heading = Gtk.Label(label=title, xalign=0, wrap=True)
    heading.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    heading.add_css_class("title-2")
    text.append(heading)
    subtitle = Gtk.Label(label=description, xalign=0, wrap=True)
    subtitle.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    subtitle.add_css_class("dim-label")
    text.append(subtitle)
    box.append(text)
    return box


def weakly(method: MethodType, *args: object, **options: object) -> Callable[..., object]:
    """Call ``method`` with these arguments, whatever the signal passes, while its object exists.

    For what a widget keeps: a handler that holds the page it is on makes a
    cycle through GTK, which Python cannot collect, and the closed page stays
    in memory.
    """
    owner, function = method.__self__, method.__func__
    # A widget's Python object can end and be made again while the widget lives.
    reference = owner.weak_ref() if isinstance(owner, GObject.Object) else weakref.ref(owner)

    def call(*_signal: object) -> object:
        alive = reference()
        return function(alive, *args, **options) if alive is not None else None

    return call


def close_now(dialog: Adw.Dialog) -> None:
    """Close ``dialog``, also one the person may not close, unless it is closed already.

    Where a library turns dialogs into windows (gtk-nocsd), ``force_close`` does not emit ``closed``
    and closing twice reaches a window that is gone.
    """
    if dialog.get_root() is not None:
        dialog.set_can_close(True)
        dialog.close()


def on_removed(widget: Gtk.Widget, action: Callable[[], object]) -> None:
    """Call ``action`` once ``widget`` has left its window, or the window is gone.

    Crossing a breakpoint also unrealizes a page, which libadwaita moves and
    shows again: what the page started goes on then.
    """
    reference = widget.weak_ref()

    def look() -> bool:
        alive = reference()
        root = alive.get_root() if alive is not None else None
        if root is None or not root.get_realized():
            action()
        return GLib.SOURCE_REMOVE

    widget.connect("unrealize", lambda _widget: GLib.idle_add(look))


def release_widgets(owner: object, *, keep: tuple[str, ...] = ()) -> None:
    """Let the controller of a closed surface go of its widgets, except those named in ``keep``.

    Their handlers hold the controller: the same cycle through GTK that
    ``weakly`` avoids, ended here where one object drives many pages.
    """
    for name, value in list(vars(owner).items()):
        if name in keep:
            continue
        if isinstance(value, dict):
            if any(isinstance(item, Gtk.Widget) for item in value.values()):
                value.clear()
        elif isinstance(value, Gtk.Widget) or (isinstance(value, tuple) and any(isinstance(item, Gtk.Widget) for item in value)):
            setattr(owner, name, None)


def action_row(
    title: str,
    subtitle: str,
    icon: str,
    callback: Callable[[], object],
    *,
    icon_style: Literal["plain", "tile"] = "plain",
    tone: str = "accent",
    suffix: Gtk.Widget | None = None,
) -> Adw.ActionRow:
    """Native action row with an explicit icon hierarchy.

    Routine list actions use a monochrome, theme-coloured prefix. ``tile`` is
    reserved for a small number of high-level choices (for example selecting a
    VPN provider), so blue is meaningful instead of accidental decoration.
    """
    row = Adw.ActionRow(use_markup=False, title=title, activatable=True)
    row.set_subtitle(subtitle)
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    if icon_style == "tile":
        row.add_prefix(icon_tile(icon, tone=tone))
    else:
        image = create_icon_widget(icon, size=18, css_class="brp-row-icon")
        image.set_valign(Gtk.Align.CENTER)
        row.add_prefix(image)
    if suffix is not None:
        # A state word such as "Connected" reads before the navigation arrow.
        row.add_suffix(suffix)
    row.add_suffix(create_icon_widget("go-next-symbolic", size=16))
    row.connect("activated", lambda _row: callback())
    return row


def boxed_rows(*rows: Gtk.Widget) -> Gtk.ListBox:
    box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    box.add_css_class("boxed-list")
    box.add_css_class("brp-boxed")
    for row in rows:
        box.append(row)
    return box


def players_row() -> Gtk.ListBox:
    """The way from a game to the people of the game."""
    row = action_row(_("Talk with the other person"), _("Chat, calls and screens with your friends"), "brp-players-symbolic", lambda: None)
    row.set_action_name("win.navigate")
    row.set_action_target_value(GLib.Variant("s", "players"))
    return boxed_rows(row)


def note(text: str, icon: str = "brp-dialog-information-symbolic") -> Gtk.Box:
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    box.add_css_class("brp-note")
    image = create_icon_widget(icon, size=16)
    image.set_valign(Gtk.Align.START)
    image.set_margin_top(2)
    box.append(image)
    label = Gtk.Label(label=text, xalign=0, wrap=True, hexpand=True)
    box.append(label)
    return box


# A sheet shorter than this reads as a broken strip rather than a window: the
# header, its description and a couple of rows already need this much.
MIN_SHEET_HEIGHT = 360


def preferences_dialog(
    title: str,
    groups: list[Adw.PreferencesGroup],
    *,
    description: str = "",
    height: int = 520,
) -> Adw.PreferencesDialog:
    dialog = Adw.PreferencesDialog(title=title)
    dialog.set_content_width(680)
    # A negative height asks for the natural size, which libadwaita resolves to
    # its own 150px floor for a sparse page. Keep the request above that.
    dialog.set_content_height(max(height, MIN_SHEET_HEIGHT))
    dialog.add_css_class("brp-dialog")
    page = Adw.PreferencesPage(title=title)
    if description:
        heading = Adw.PreferencesGroup(description=description)
        page.add(heading)
    for group in groups:
        page.add(group)
    dialog.add(page)
    return dialog


def preferences_page(title: str, groups: list[Adw.PreferencesGroup], *, description: str = "", tag: str = "") -> Adw.NavigationPage:
    """The content of :func:`preferences_dialog` as a page of a navigation view."""
    content = Adw.PreferencesPage(title=title)
    if description:
        content.add(Adw.PreferencesGroup(description=description))
    for group in groups:
        content.add(group)
    page = Adw.NavigationPage(title=title, child=content)
    if tag:
        page.set_tag(tag)
    return page


def show_split_content(split: Adw.NavigationSplitView) -> None:
    """Go to the content page. libadwaita 1.10 writes to the view once idle, even after it was freed."""

    def written(_split: Adw.NavigationSplitView) -> bool:
        return GLib.SOURCE_REMOVE

    split.set_show_content(True)
    GLib.idle_add(written, split)  # runs after libadwaita's, and keeps the view until then


def sidebar_dialog(title: str, pages: list[tuple[str, str, Gtk.Widget]], *, width: int = 900, height: int = 660) -> Adw.Dialog:
    """Dialog with a category sidebar, for settings too long for one page."""
    dialog = Adw.Dialog(title=title)
    dialog.set_size_request(320, 240)
    dialog.add_css_class("brp-dialog")
    dialog.set_content_width(width)
    dialog.set_content_height(height)

    stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
    categories = Gtk.ListBox()
    categories.add_css_class("navigation-sidebar")

    content_title = Adw.WindowTitle()
    split = Adw.NavigationSplitView(min_sidebar_width=210, max_sidebar_width=280)

    def on_selected(_list: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        stack.set_visible_child_name(row.brp_category)
        content_title.set_title(row.brp_category)
        if split.get_collapsed():
            show_split_content(split)

    # The handler holds the widgets around the list, which would keep a closed dialog alive.
    selected = categories.connect("row-selected", on_selected)
    dialog.connect("closed", lambda _dialog: categories.disconnect(selected))

    for name, icon, child in pages:
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=child)
        stack.add_named(scroll, name)
        row = Gtk.ListBoxRow()
        row.brp_category = name
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin_top=6, margin_bottom=6, margin_start=8, margin_end=8)
        box.append(create_icon_widget(icon, size=16))
        box.append(Gtk.Label(label=name, xalign=0, hexpand=True, wrap=True))
        row.set_child(box)
        row.update_property([Gtk.AccessibleProperty.LABEL], [name])
        categories.append(row)

    sidebar_view = Adw.ToolbarView()
    sidebar_view.add_top_bar(Adw.HeaderBar())
    sidebar_view.set_content(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, child=categories))

    header = Adw.HeaderBar()
    header.set_title_widget(content_title)
    content_view = Adw.ToolbarView()
    content_view.add_top_bar(header)
    content_view.set_content(stack)

    split.set_sidebar(Adw.NavigationPage.new(sidebar_view, _("Preferences")))
    split.set_content(Adw.NavigationPage.new(content_view, title))
    dialog.set_child(split)

    narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 620px"))
    narrow.add_setter(split, "collapsed", True)
    dialog.add_breakpoint(narrow)

    categories.select_row(categories.get_row_at_index(0))
    return dialog


def set_row_icon(row: Adw.ActionRow | Adw.ExpanderRow, name: str) -> None:
    """Monochrome native row prefix, recoloured by the current Adwaita theme."""
    image = getattr(row, "_brp_prefix_icon", None)
    if image is None:
        image = create_icon_widget(name, size=18, css_class="brp-row-icon")
        image.set_valign(Gtk.Align.CENTER)
        row.add_prefix(image)
        row._brp_prefix_icon = image
    else:
        set_icon(image, name)


class WrapRow(Adw.PreferencesRow):
    """A row whose controls go under its text when the window is narrow.

    ``Adw.ActionRow`` keeps its suffixes on the line of the title, which
    leaves the title a letter wide beside a badge and two buttons.
    """

    __gtype_name__ = "BrpWrapRow"

    def __init__(self, title: str, subtitle: str, prefix: Gtk.Widget, controls: list[Gtk.Widget], *, opens: bool = False) -> None:
        super().__init__(use_markup=False, title=title, activatable=opens)
        header = Gtk.Box()
        header.add_css_class("header")
        prefix.set_valign(Gtk.Align.CENTER)
        header.append(prefix)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        texts.add_css_class("title")
        self._lines = Adw.WrapBox(child_spacing=12, line_spacing=6, hexpand=True, margin_top=6, margin_bottom=6)
        self._subtitle = Gtk.Label(label=subtitle, visible=bool(subtitle))
        self._subtitle.add_css_class("subtitle")
        for label in (Gtk.Label(label=title), self._subtitle):
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_xalign(0)
            label.set_max_width_chars(28)  # the room it asks for before the controls move under it
            texts.append(label)
        self._lines.append(texts)
        for control in controls:
            self.add_control(control)
        header.append(self._lines)
        if opens:
            header.append(Gtk.Image(icon_name="go-next-symbolic", accessible_role=Gtk.AccessibleRole.PRESENTATION))
        self.set_child(header)
        self.update_property([Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION], [title, subtitle])

    def add_control(self, control: Gtk.Widget) -> None:
        control.set_valign(Gtk.Align.CENTER)
        self._lines.append(control)

    def get_subtitle(self) -> str:
        return self._subtitle.get_label()

    def set_subtitle(self, subtitle: str) -> None:
        self._subtitle.set_label(subtitle)
        self._subtitle.set_visible(bool(subtitle))
        self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [subtitle])


def wrapping_button(text: str, **properties) -> Gtk.Button:
    """A button whose text takes a second line where a translation has no room for one."""
    button = Gtk.Button(label=text, **properties)
    wrap_button_text(button)
    return button


def wrap_button_text(button: Gtk.Button) -> None:
    label = button.get_child()
    label.set_wrap(True)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_justify(Gtk.Justification.CENTER)


def content_page(title: str, content: Gtk.Widget, *, description: str = "", tag: str = "") -> Adw.NavigationPage:
    """The content of :func:`content_dialog` as a page of a navigation view."""
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
    if description:
        label = Gtk.Label(label=description, xalign=0, wrap=True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.add_css_class("dim-label")
        body.append(label)
    body.append(content)
    clamp = Adw.Clamp(maximum_size=760, tightening_threshold=520)
    for edge in ("top", "bottom", "start", "end"):
        getattr(clamp, f"set_margin_{edge}")(24)
    clamp.set_child(body)
    scroll = Gtk.ScrolledWindow(vexpand=True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_child(clamp)
    page = Adw.NavigationPage(title=title, child=scroll)
    if tag:
        page.set_tag(tag)
    return page


def content_dialog(title: str, content: Gtk.Widget, *, description: str = "", width: int = 680, height: int = 600) -> Adw.Dialog:
    """Scrollable adaptive utility sheet with a native close control."""
    dialog = Adw.Dialog(title=title)
    dialog.set_size_request(320, 240)
    dialog.add_css_class("brp-dialog")
    dialog.set_content_width(width)
    dialog.set_content_height(height)
    toolbar = Adw.ToolbarView()
    toolbar.add_top_bar(Adw.HeaderBar())
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
    for edge in ("top", "bottom", "start", "end"):
        getattr(body, f"set_margin_{edge}")(16)
    if description:
        label = Gtk.Label(label=description, xalign=0, wrap=True)
        label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.add_css_class("dim-label")
        body.append(label)
    body.append(content)
    scroll = Gtk.ScrolledWindow(vexpand=True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_child(body)
    toolbar.set_content(scroll)
    dialog.set_child(toolbar)
    return dialog
