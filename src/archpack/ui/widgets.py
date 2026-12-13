"""Small shared widgets and helpers for the ArchPack interface."""

from __future__ import annotations

import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from .. import i18n  # noqa: E402


def fmt_size(size: float) -> str:
    if size >= 1 << 30:
        return f"{size / (1 << 30):.2f} GiB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.1f} MiB"
    if size >= 1 << 10:
        return f"{size / (1 << 10):.1f} KiB"
    return f"{size:.0f} B"


def clear(container) -> None:  # noqa: ANN001
    child = container.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        if hasattr(container, "remove"):
            container.remove(child)
        if nxt is None:
            break
        child = nxt


def css(widget: Gtk.Widget, *classes: str) -> Gtk.Widget:
    for name in classes:
        widget.add_css_class(name)
    return widget


def row(title: str, subtitle: str | None = None) -> Adw.ActionRow:
    action_row = Adw.ActionRow(title=GLib.markup_escape_text(title, -1))
    if subtitle:
        action_row.set_subtitle(GLib.markup_escape_text(subtitle, -1))
    return action_row


def chip(text: str, *classes: str) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.add_css_class("chip")
    for name in classes:
        label.add_css_class(name)
    label.set_valign(Gtk.Align.CENTER)
    return label


def badge(text: str, kind: str) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.add_css_class("badge")
    label.add_css_class(f"badge-{kind}")
    label.set_valign(Gtk.Align.CENTER)
    return label


def package_icon(name: str | None, size: int = 32) -> Gtk.Widget:
    import os

    if name and os.path.isfile(name):
        picture = Gtk.Picture()
        picture.set_filename(name)
        picture.set_size_request(size, size)
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        return picture
    if name:
        display = Gdk.Display.get_default()
        theme = Gtk.IconTheme.get_for_display(display) if display else None
        if theme is not None and theme.has_icon(name):
            image = Gtk.Image.new_from_icon_name(name)
            image.set_pixel_size(size)
            return image
    image = Gtk.Image.new_from_icon_name("package-x-generic-symbolic")
    image.set_pixel_size(size)
    return image


def run_async(function, on_done=None, on_error=None) -> None:  # noqa: ANN001
    """Run ``function`` in a worker thread and deliver the result on the UI thread."""

    def worker() -> None:
        try:
            result = function()
        except Exception as exc:  # noqa: BLE001
            if on_error is not None:
                GLib.idle_add(on_error, exc)
            return
        if on_done is not None:
            GLib.idle_add(on_done, result)

    threading.Thread(target=worker, daemon=True).start()


def error_dialog(parent, heading: str, body: str) -> None:  # noqa: ANN001
    dialog = Adw.AlertDialog(
        heading=i18n.tr(heading),
        body=i18n.tr(body[-4000:]) or i18n.tr("خطای نامشخص"),
    )
    dialog.add_response("close", i18n.tr("بستن"))
    dialog.present(parent)


def confirm_dialog(parent, heading: str, body: str, label: str, on_confirm) -> None:  # noqa: ANN001
    dialog = Adw.AlertDialog(heading=i18n.tr(heading), body=i18n.tr(body))
    dialog.add_response("cancel", i18n.tr("لغو"))
    dialog.add_response("confirm", i18n.tr(label))
    dialog.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("confirm")

    def response(_dialog, response_id: str) -> None:
        if response_id == "confirm":
            on_confirm()

    dialog.connect("response", response)
    dialog.present(parent)


# --------------------------------------------------------------- modern bits
def page_heading(title: str, subtitle: str | None = None) -> Gtk.Box:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
    box.set_hexpand(True)
    label = prose_direction(Gtk.Label(label=title, xalign=0))
    label.add_css_class("page-title")
    box.append(label)
    if subtitle:
        sub = prose_direction(Gtk.Label(label=subtitle, xalign=0))
        sub.add_css_class("page-subtitle")
        sub.set_wrap(True)
        box.append(sub)
    return box


def icon_tile(icon_name: str, size: int = 56, css_class: str = "app-icon-tile") -> Gtk.Box:
    tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    tile.set_halign(Gtk.Align.CENTER)
    tile.set_valign(Gtk.Align.CENTER)
    tile.add_css_class(css_class)
    tile.set_size_request(size, size)
    image = Gtk.Image.new_from_icon_name(icon_name)
    image.set_pixel_size(int(size * 0.52))
    image.set_halign(Gtk.Align.CENTER)
    image.set_valign(Gtk.Align.CENTER)
    tile.append(image)
    return tile


def metric_card(caption: str, value: str = "—",
                icon: str = "package-x-generic-symbolic") -> tuple[Gtk.Widget, Gtk.Label]:
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    card.add_css_class("metric-card")
    card.set_hexpand(True)

    top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    image = Gtk.Image.new_from_icon_name(icon)
    image.set_pixel_size(14)
    image.add_css_class("metric-icon")
    caption_label = Gtk.Label(label=caption, xalign=0)
    caption_label.add_css_class("metric-caption")
    top.append(image)
    top.append(caption_label)
    card.append(top)

    value_label = Gtk.Label(label=value)
    value_label.set_direction(Gtk.TextDirection.LTR)
    value_label.set_xalign(1.0 if i18n.is_rtl() else 0.0)
    value_label.add_css_class("metric-value")
    card.append(value_label)
    return card, value_label


def empty_state(icon_name: str, title: str, subtitle: str | None = None,
                action_label: str | None = None, callback=None) -> Gtk.Widget:  # noqa: ANN001
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.add_css_class("empty-state")
    box.set_halign(Gtk.Align.CENTER)

    image = Gtk.Image.new_from_icon_name(icon_name)
    image.set_pixel_size(52)
    image.set_opacity(0.45)
    box.append(image)

    label = Gtk.Label(label=title, wrap=True)
    label.add_css_class("empty-title")
    label.set_justify(Gtk.Justification.CENTER)
    box.append(label)

    if subtitle:
        sub = Gtk.Label(label=subtitle, wrap=True)
        sub.add_css_class("page-subtitle")
        sub.set_justify(Gtk.Justification.CENTER)
        sub.set_max_width_chars(52)
        box.append(sub)

    if action_label and callback is not None:
        button = Gtk.Button(label=action_label)
        button.add_css_class("pill")
        button.set_halign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: callback())
        box.append(button)

    wrapper = Gtk.ListBoxRow()
    wrapper.set_activatable(False)
    wrapper.set_selectable(False)
    wrapper.set_child(box)
    return wrapper


def add_prefix(action_row: Adw.ActionRow, icon_name: str, *classes: str) -> None:
    image = Gtk.Image.new_from_icon_name(icon_name)
    image.set_pixel_size(18)
    for name in classes:
        image.add_css_class(name)
    action_row.add_prefix(image)


class Debouncer:
    """Coalesce rapid search-changed signals into one rebuild."""

    def __init__(self, delay_ms: int = 160) -> None:
        self.delay_ms = delay_ms
        self._source: int | None = None

    def run(self, callback) -> None:  # noqa: ANN001
        if self._source is not None:
            try:
                GLib.source_remove(self._source)
            except Exception:  # noqa: BLE001
                pass
        self._source = GLib.timeout_add(self.delay_ms, self._fire, callback)

    def _fire(self, callback) -> bool:  # noqa: ANN001
        self._source = None
        callback()
        return False


def prose_direction(widget: Gtk.Widget) -> Gtk.Widget:
    """Right-align Persian prose and left-align English prose."""
    widget.set_direction(i18n.direction())
    if isinstance(widget, Gtk.Label):
        widget.set_xalign(0.0)
        widget.set_justify(
            Gtk.Justification.RIGHT if i18n.is_rtl() else Gtk.Justification.LEFT
        )
    return widget


def technical_alignment(widget: Gtk.Widget, end: bool = True) -> Gtk.Widget:
    """LTR technical text aligned to the reading end of the layout."""
    widget.set_direction(Gtk.TextDirection.LTR)
    if isinstance(widget, Gtk.Label):
        widget.set_xalign(1.0 if (end and i18n.is_rtl()) else 0.0)
    return widget


def localize_tree(root: Gtk.Widget) -> None:
    """Translate every user-facing string in a widget subtree in place."""
    if not hasattr(root, "get_first_child"):
        return
    _localize_widget(root)
    child = root.get_first_child()
    while child is not None:
        localize_tree(child)
        child = child.get_next_sibling()


def _localize_widget(widget: Gtk.Widget) -> None:
    tr = i18n.tr
    try:
        if isinstance(widget, Gtk.Label):
            text = widget.get_text()
            translated = tr(text)
            if translated != text:
                widget.set_text(translated)
        elif isinstance(widget, Gtk.Button):
            label = widget.get_label()
            if label:
                translated = tr(label)
                if translated != label:
                    widget.set_label(translated)
        elif isinstance(widget, Gtk.Entry):
            placeholder = widget.get_placeholder_text()
            if placeholder:
                translated = tr(placeholder)
                if translated != placeholder:
                    widget.set_placeholder_text(translated)
        elif isinstance(widget, Adw.ActionRow):
            title = widget.get_title()
            if title:
                translated = tr(title)
                if translated != title:
                    widget.set_title(translated)
            subtitle = widget.get_subtitle()
            if subtitle:
                translated = tr(subtitle)
                if translated != subtitle:
                    widget.set_subtitle(translated)
        elif isinstance(widget, Adw.PreferencesGroup):
            title = widget.get_title()
            if title:
                translated = tr(title)
                if translated != title:
                    widget.set_title(translated)
            description = widget.get_description()
            if description:
                translated = tr(description)
                if translated != description:
                    widget.set_description(translated)
        elif isinstance(widget, Gtk.Expander):
            label = widget.get_label()
            if label:
                translated = tr(label)
                if translated != label:
                    widget.set_label(translated)
        tooltip = widget.get_tooltip_text()
        if tooltip:
            translated = tr(tooltip)
            if translated != tooltip:
                widget.set_tooltip_text(translated)
    except (AttributeError, TypeError):
        pass


# --------------------------------------------------------- text direction
def force_text_direction(widget: Gtk.Widget, direction: Gtk.TextDirection) -> Gtk.Widget:
    """Apply a text direction to a whole subtree (labels included)."""
    widget.set_direction(direction)
    if isinstance(widget, Gtk.Label):
        # In GTK, xalign follows the widget direction: 0 is the "start" edge,
        # which is the right edge in RTL and the left edge in LTR.
        widget.set_xalign(0.0)
        widget.set_justify(
            Gtk.Justification.LEFT
            if direction == Gtk.TextDirection.LTR
            else Gtk.Justification.RIGHT
        )
    child = widget.get_first_child()
    while child is not None:
        force_text_direction(child, direction)
        child = child.get_next_sibling()
    return widget


def ltr_block(widget: Gtk.Widget) -> Gtk.Widget:
    return force_text_direction(widget, Gtk.TextDirection.LTR)


def rtl_block(widget: Gtk.Widget) -> Gtk.Widget:
    return force_text_direction(widget, Gtk.TextDirection.RTL)


def center_text(widget: Gtk.Widget) -> Gtk.Widget:
    if isinstance(widget, Gtk.Label):
        widget.set_xalign(0.5)
        widget.set_justify(Gtk.Justification.CENTER)
    return widget
