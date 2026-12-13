"""Main window: drop zone, analysis, progress and result pages."""

from __future__ import annotations

import os
import shutil
import threading
import time
import urllib.parse

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from .. import __version__, i18n  # noqa: E402
from ..i18n import tr  # noqa: E402
from ..config import Config  # noqa: E402
from ..core.convert import (  # noqa: E402
    Analysis, analyze, build, cleanup, rename_package, vendor_into_analysis,
)
from ..core.install import make_install_argv, make_install_plan  # noqa: E402
from ..core.job import CancellationToken, Reporter  # noqa: E402
from ..core import pkgmgr  # noqa: E402
from .aurview import AurView  # noqa: E402
from .library import LibraryView  # noqa: E402
from .mirrors import MirrorsView  # noqa: E402
from .systemupdates import SystemUpdatesView  # noqa: E402
from .settings import SettingsPage  # noqa: E402
from .terminal import TerminalView  # noqa: E402
from .widgets import (  # noqa: E402
    Debouncer, center_text, icon_tile, localize_tree, ltr_block, package_icon,
    prose_direction, technical_alignment,
)

_PERSIAN = {
    "analyze": "تحلیل بسته",
    "build": "ساخت بسته",
}


def _count_children(container) -> int:  # noqa: ANN001
    count = 0
    child = container.get_first_child()
    while child is not None:
        count += 1
        child = child.get_next_sibling()
    return count


def _fmt_size(size: float) -> str:
    if size >= 1 << 30:
        return f"{size / (1 << 30):.2f} GiB"
    if size >= 1 << 20:
        return f"{size / (1 << 20):.1f} MiB"
    if size >= 1 << 10:
        return f"{size / (1 << 10):.1f} KiB"
    return f"{size:.0f} B"


def _clear(container) -> None:  # noqa: ANN001
    child = container.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        if hasattr(container, "remove"):
            container.remove(child)
        if nxt is None:
            break
        child = nxt


def _css(widget: Gtk.Widget, *classes: str) -> Gtk.Widget:
    for name in classes:
        widget.add_css_class(name)
    return widget


def _row(title: str, subtitle: str | None = None) -> Adw.ActionRow:
    """Create an ActionRow with escaped (non-markup) text."""
    row = Adw.ActionRow(title=GLib.markup_escape_text(title, -1))
    if subtitle is not None:
        row.set_subtitle(GLib.markup_escape_text(subtitle, -1))
    return row


def chip_label(text: str, *classes: str) -> Gtk.Label:
    label = Gtk.Label(label=text)
    _css(label, "chip", *classes)
    label.set_valign(Gtk.Align.CENTER)
    return center_text(label)


class ScoreCard(Gtk.Box):
    """Compact widget-only compatibility card (no cairo/pycairo dependency)."""

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.add_css_class("score-card")
        self.value = center_text(Gtk.Label(label="—"))
        self.value.add_css_class("score-number")
        self.grade = center_text(Gtk.Label(label=""))
        self.grade.add_css_class("score-caption")
        self.bar = Gtk.ProgressBar()
        self.bar.set_size_request(96, 5)
        self.bar.add_css_class("score-bar")
        self.append(self.value)
        self.append(self.grade)
        self.append(self.bar)

    def set_score(self, score: int) -> None:
        score = max(0, min(100, score))
        if score >= 90:
            grade, label, css = "A", "سازگاری عالی", "score-good"
        elif score >= 75:
            grade, label, css = "B", "سازگاری خوب", "score-good"
        elif score >= 55:
            grade, label, css = "C", "نیازمند بررسی", "score-warn"
        else:
            grade, label, css = "D", "سازگاری پایین", "score-bad"
        for name in ("score-good", "score-warn", "score-bad"):
            self.remove_css_class(name)
        self.add_css_class(css)
        self.value.set_text(str(score))
        self.grade.set_text(f"{grade} · {tr(label)}")
        self.bar.set_fraction(score / 100)


class GuiReporter(Reporter):
    def __init__(self, window: "MainWindow") -> None:
        self.window = window

    def stage(self, stage: str, message: str, fraction: float | None = None) -> None:
        GLib.idle_add(self.window._on_stage, stage, message, fraction)

    def log(self, message: str) -> None:
        GLib.idle_add(self.window._on_log, message)

    def warning(self, message: str) -> None:
        GLib.idle_add(self.window._on_log, "⚠ " + message)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="ArchPack")
        self.connect("close-request", self._on_close)
        self.set_default_size(1200, 840)
        self.set_size_request(920, 640)
        self.add_css_class("rtl-layout" if i18n.is_rtl() else "ltr-layout")
        size_env = os.environ.get("ARCHPACK_WINDOW_SIZE", "")
        if "x" in size_env:
            try:
                width, height = (int(part) for part in size_env.split("x", 1))
                self.set_default_size(width, height)
            except ValueError:
                pass

        self.config = Config.load()
        if os.environ.get("ARCHPACK_LANG"):
            self.config.language = i18n.LANGUAGE
        self.analysis: Analysis | None = None
        self.result = None
        self.token: CancellationToken | None = None
        self._busy = False
        self._all_files: list[str] = []
        self._file_limit: int | None = 200
        self._file_debouncer = Debouncer(170)
        self.system_update_count: int | None = None

        self._build_actions()
        self._build_ui()
        self._install_drop_target()
        self._apply_initial_view()
        GLib.idle_add(self._sync_split_collapse)
        if self.config.update_check_on_start:
            GLib.timeout_add(1500, self._startup_update_check)
        switch_language = os.environ.pop("ARCHPACK_SMOKE_LANG", "")
        if switch_language:
            GLib.timeout_add_seconds(2, self._smoke_language, switch_language)
        language_row = os.environ.pop("ARCHPACK_SMOKE_LANG_ROW", "")
        if language_row:
            GLib.timeout_add_seconds(2, self._smoke_language_row, language_row)
        terminal_mode = os.environ.pop("ARCHPACK_SMOKE_TERMINAL", "")
        if terminal_mode:
            GLib.timeout_add_seconds(2, self._smoke_terminal, terminal_mode)
        mirror_mode = os.environ.pop("ARCHPACK_SMOKE_MIRRORS", "")
        if mirror_mode:
            GLib.timeout_add_seconds(2, self._smoke_mirrors, mirror_mode)
        if os.environ.pop("ARCHPACK_SMOKE_CLOSE", ""):
            GLib.timeout_add_seconds(2, self._smoke_close)
        if os.environ.get("ARCHPACK_SMOKE") == "1":
            delay = int(os.environ.get("ARCHPACK_SMOKE_DELAY", "8"))
            query = os.environ.get("ARCHPACK_SMOKE_SEARCH", "")
            if query:
                GLib.timeout_add_seconds(2, self._smoke_search, query)
            tab = os.environ.get("ARCHPACK_SMOKE_TAB", "")
            if tab:
                GLib.timeout_add_seconds(3, self._smoke_tab, tab)
            GLib.timeout_add_seconds(delay, self._smoke_report)

    def _smoke_terminal(self, mode: str = "1") -> bool:
        command = "echo TERMINAL_OK; sleep 0.2; exit 3"
        if mode == "ok":
            command = "echo TERMINAL_OK; exit 0"
        quiet = mode in ("ok", "quiet")
        if not quiet:
            self._show_view("terminal")
        self.run_terminal("Test", ["bash", "-lc", command], show=not quiet)
        return False

    def _smoke_close(self) -> bool:
        self.close()
        return False

    def _smoke_mirrors(self, mode: str = "view") -> bool:
        self._show_view("mirrors")
        if mode == "edit":
            self.mirrors_view._edit()
        return False

    def _smoke_language(self, language: str) -> bool:
        self._set_language(language)
        return False

    def _smoke_language_row(self, language: str) -> bool:
        self._show_view("settings")
        self.settings_page.language_row.set_selected(0 if language == "fa" else 1)
        return False

    def _smoke_tab(self, tab: str) -> bool:
        self._show_view("aur")
        self.aur_view.stack.set_visible_child_name(tab)
        self.aur_view.load_installed()
        return False

    def _smoke_search(self, query: str) -> bool:
        self._show_view("aur")
        self.aur_view.search_entry.set_text(query)
        self.aur_view._search()
        return False

    # ------------------------------------------------------------------ setup
    def _build_actions(self) -> None:
        open_action = Gio.SimpleAction.new("open", None)
        open_action.connect("activate", lambda *_: self._choose_file())
        self.add_action(open_action)

        prefs = Gio.SimpleAction.new("preferences", None)
        prefs.connect("activate", lambda *_: self._show_preferences())
        self.add_action(prefs)

        library = Gio.SimpleAction.new("library", None)
        library.connect("activate", lambda *_: self._show_view("library"))
        self.add_action(library)

        aur = Gio.SimpleAction.new("aur", None)
        aur.connect("activate", lambda *_: self._show_view("aur"))
        self.add_action(aur)

        updates_action = Gio.SimpleAction.new("updates", None)
        updates_action.connect("activate", lambda *_: self._show_view("updates"))
        self.add_action(updates_action)

        mirrors_action = Gio.SimpleAction.new("mirrors", None)
        mirrors_action.connect("activate", lambda *_: self._show_view("mirrors"))
        self.add_action(mirrors_action)

        terminal = Gio.SimpleAction.new("terminal", None)
        terminal.connect("activate", lambda *_: self._show_view("terminal"))
        self.add_action(terminal)

        check = Gio.SimpleAction.new("check-updates", None)
        check.connect("activate", lambda *_: self._check_updates())
        self.add_action(check)

        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", lambda *_: self._show_about())
        self.add_action(about)

        for code in ("fa", "en"):
            language = Gio.SimpleAction.new(f"lang-{code}", None)
            language.connect(
                "activate", lambda *_args, lang=code: self._set_language(lang))
            self.add_action(language)

        app = self.get_application()
        if app is not None:
            app.set_accels_for_action("win.open", ["<Ctrl>O"])
            app.set_accels_for_action("win.preferences", ["<Ctrl>comma"])
            app.set_accels_for_action("win.library", ["<Ctrl>L"])
            app.set_accels_for_action("win.aur", ["<Ctrl>U"])
            app.set_accels_for_action("win.updates", ["<Ctrl><Shift>U"])
            app.set_accels_for_action("win.mirrors", ["<Ctrl>M"])
            app.set_accels_for_action("win.terminal", ["<Ctrl>T"])
            app.set_accels_for_action("win.check-updates", ["<Ctrl>R"])
            app.set_accels_for_action("app.quit", ["<Ctrl>Q"])

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()

        self.header = Adw.HeaderBar()
        self.sidebar_toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic")
        self.sidebar_toggle.set_tooltip_text("نمایش یا پنهان کردن نوار کناری")
        self.sidebar_toggle.set_active(True)
        self.header.pack_start(self.sidebar_toggle)

        open_button = Gtk.Button(icon_name="folder-open-symbolic")
        open_button.set_tooltip_text(tr("باز کردن فایل .deb یا .rpm (Ctrl+O)"))
        open_button.connect("clicked", lambda *_: self._choose_file())
        self.header.pack_start(open_button)

        self.window_title = Adw.WindowTitle(
            title=tr("تبدیل بسته"),
            subtitle=tr("Debian .deb و RPM → بستهٔ بومی Arch"),
        )
        self.header.set_title_widget(self.window_title)

        menu = Gio.Menu()
        library_section = Gio.Menu()
        library_section.append(tr("کتابخانه"), "win.library")
        library_section.append(tr("AUR و مخازن"), "win.aur")
        library_section.append(tr("به‌روزرسانی سیستم"), "win.updates")
        library_section.append(tr("مخازن"), "win.mirrors")
        library_section.append(tr("ترمینال"), "win.terminal")
        library_section.append(tr("بررسی به‌روزرسانی"), "win.check-updates")
        menu.append_section(None, library_section)
        language_section = Gio.Menu()
        fa_label = tr("فارسی") + (" ✓" if i18n.LANGUAGE == "fa" else "")
        en_label = "English" + (" ✓" if i18n.LANGUAGE == "en" else "")
        language_section.append(fa_label, "win.lang-fa")
        language_section.append(en_label, "win.lang-en")
        menu.append_section(tr("زبان"), language_section)
        app_section = Gio.Menu()
        app_section.append(tr("تنظیمات"), "win.preferences")
        app_section.append(tr("دربارهٔ ArchPack"), "win.about")
        app_section.append(tr("خروج از ArchPack"), "app.quit")
        menu.append_section(None, app_section)
        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu)
        menu_button.set_tooltip_text(tr("منو"))
        self.header.pack_end(menu_button)

        self.operation_spinner = Gtk.Spinner()
        self.operation_spinner.set_valign(Gtk.Align.CENTER)
        self.operation_spinner.set_visible(False)
        self.header.pack_end(self.operation_spinner)

        self.operation_progress = Gtk.ProgressBar()
        self.operation_progress.set_valign(Gtk.Align.CENTER)
        self.operation_progress.set_size_request(120, 6)
        self.operation_progress.set_visible(False)
        self.operation_progress.add_css_class("header-progress")
        self.header.pack_end(self.operation_progress)
        toolbar.add_top_bar(self.header)

        # ---------------------------------------------------- workflow stack
        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=220,
            hexpand=True,
            vexpand=True,
        )
        self.stack.add_named(self._build_drop_page(), "drop")
        self.stack.add_named(self._build_analysis_page(), "analysis")
        self.stack.add_named(self._build_progress_page(), "progress")
        self.stack.add_named(self._build_result_page(), "result")
        self.stack.set_visible_child_name("drop")

        # ------------------------------------------------------- main pages
        self.nav = Adw.ViewStack()
        self.nav.set_transition_duration(180)
        convert_page = self.nav.add_titled(self.stack, "convert", tr("تبدیل"))
        convert_page.set_icon_name("package-x-generic-symbolic")
        self.library_view = LibraryView(self)
        library_page = self.nav.add_titled(self.library_view, "library", tr("کتابخانه"))
        library_page.set_icon_name("folder-documents-symbolic")
        self.updates_view = SystemUpdatesView(self)
        updates_page = self.nav.add_titled(
            self.updates_view, "updates", tr("به‌روزرسانی سیستم"))
        updates_page.set_icon_name("software-update-available-symbolic")
        self.aur_view = AurView(self)
        aur_page = self.nav.add_titled(self.aur_view, "aur", "AUR")
        aur_page.set_icon_name("system-software-install-symbolic")
        self.mirrors_view = MirrorsView(self)
        mirrors_page = self.nav.add_titled(
            self.mirrors_view, "mirrors", tr("مخازن"))
        mirrors_page.set_icon_name("network-server-symbolic")
        self.terminal_view = TerminalView(self)
        terminal_page = self.nav.add_titled(
            self.terminal_view, "terminal", tr("ترمینال"))
        terminal_page.set_icon_name("utilities-terminal-symbolic")
        self.settings_page = SettingsPage(self)
        settings_page = self.nav.add_titled(self.settings_page, "settings", tr("تنظیمات"))
        settings_page.set_icon_name("emblem-system-symbolic")
        self.nav.set_visible_child_name("convert")
        self.nav.connect("notify::visible-child", self._on_view_changed)
        toolbar.set_content(self.nav)

        # ----------------------------------------------------------- split
        sidebar = self._build_sidebar()
        self.split = Adw.OverlaySplitView()
        self.split.set_sidebar(sidebar)
        self.split.set_content(toolbar)
        self.split.set_pin_sidebar(True)
        self.split.set_show_sidebar(True)
        self.split.set_min_sidebar_width(228)
        self.split.set_max_sidebar_width(280)
        self.split.connect("notify::collapsed", self._on_split_collapsed)
        self.sidebar_toggle.bind_property(
            "active", self.split, "show-sidebar",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )

        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(self.split)
        self.set_content(self.toast_overlay)
        self._populate_recent()
        localize_tree(self)

    def _build_sidebar(self) -> Gtk.Widget:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        panel.add_css_class("sidebar-panel")
        panel.set_size_request(228, -1)

        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=11)
        brand.set_margin_top(18)
        brand.set_margin_bottom(10)
        brand.set_margin_start(18)
        brand.set_margin_end(14)
        display = Gdk.Display.get_default()
        app_icon = "io.github.archpack.ArchPack"
        icon_path = None
        if display is not None:
            icon_theme = Gtk.IconTheme.get_for_display(display)
            if not icon_theme.has_icon(app_icon):
                from .icons import icon_file

                icon_path = icon_file(app_icon)
                if icon_path is None:
                    app_icon = "package-x-generic-symbolic"
        icon = (
            Gtk.Image.new_from_file(str(icon_path))
            if icon_path is not None
            else Gtk.Image.new_from_icon_name(app_icon)
        )
        icon.set_pixel_size(38)
        icon.add_css_class("brand-icon")
        brand.append(icon)
        name_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        name_box.set_valign(Gtk.Align.CENTER)
        name = Gtk.Label(label="ArchPack", xalign=0)
        name.add_css_class("brand-title")
        version = Gtk.Label(label=f"v{__version__}", xalign=0)
        version.add_css_class("brand-version")
        name_box.append(name)
        name_box.append(version)
        brand.append(name_box)
        panel.append(brand)

        self.sidebar_list = Gtk.ListBox()
        self.sidebar_list.add_css_class("nav-list")
        self.sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.sidebar_rows: dict[str, Adw.ActionRow] = {}
        self._sidebar_view_by_row: dict[Adw.ActionRow, str] = {}
        for view_name, title, icon_name in (
            ("convert", tr("تبدیل بسته"), "package-x-generic-symbolic"),
            ("library", tr("کتابخانه"), "folder-documents-symbolic"),
            ("updates", tr("به‌روزرسانی سیستم"), "software-update-available-symbolic"),
            ("aur", tr("AUR و مخازن"), "system-software-install-symbolic"),
            ("mirrors", tr("مخازن"), "network-server-symbolic"),
            ("terminal", tr("ترمینال"), "utilities-terminal-symbolic"),
            ("settings", tr("تنظیمات"), "emblem-system-symbolic"),
        ):
            action_row = Adw.ActionRow(title=title)
            action_row.set_activatable(True)
            action_row.add_css_class(f"nav-{view_name}")
            action_row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
            self.sidebar_list.append(action_row)
            self.sidebar_rows[view_name] = action_row
            self._sidebar_view_by_row[action_row] = view_name

        self.nav_badge = Gtk.Label(label="")
        self.nav_badge.add_css_class("nav-badge")
        self.nav_badge.set_visible(False)
        self.sidebar_rows["library"].add_suffix(self.nav_badge)
        self.nav_system_badge = Gtk.Label(label="")
        self.nav_system_badge.add_css_class("nav-badge")
        self.nav_system_badge.set_visible(False)
        self.sidebar_rows["updates"].add_suffix(self.nav_system_badge)
        self.sidebar_list.set_vexpand(True)
        self.sidebar_list.connect("row-selected", self._on_sidebar_selected)
        panel.append(self.sidebar_list)

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        footer.add_css_class("sidebar-footer")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        card.add_css_class("sidebar-card")
        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.nav_status_dot = Gtk.Box()
        self.nav_status_dot.add_css_class("status-dot")
        self.nav_status_dot.set_valign(Gtk.Align.CENTER)
        self.nav_status_dot.set_size_request(8, 8)
        self.nav_status_label = Gtk.Label(label="وضعیت به‌روزرسانی", xalign=0)
        self.nav_status_label.add_css_class("app-subtitle")
        self.nav_status_label.set_hexpand(True)
        self.nav_status_label.set_ellipsize(Pango.EllipsizeMode.END)
        status_row.append(self.nav_status_dot)
        status_row.append(self.nav_status_label)
        card.append(status_row)
        self.nav_check_button = Gtk.Button(label="بررسی به‌روزرسانی")
        self.nav_check_button.add_css_class("flat")
        self.nav_check_button.add_css_class("compact")
        self.nav_check_button.connect(
            "clicked", lambda *_: self._check_updates())
        card.append(self.nav_check_button)
        footer.append(card)

        panel.append(footer)
        self.sidebar_panel = panel
        self._refresh_sidebar_status()
        return panel

    def _check_updates(self) -> None:
        self.library_view.start_update_check(True)
        if hasattr(self, "updates_view"):
            self.updates_view.refresh_updates()

    def set_system_updates(self, count: int) -> None:
        self.system_update_count = max(0, count)
        badge = getattr(self, "nav_system_badge", None)
        if badge is not None:
            badge.set_text(str(self.system_update_count))
            badge.set_visible(self.system_update_count > 0)
        page = None
        if hasattr(self, "nav") and hasattr(self, "updates_view"):
            page = self.nav.get_page(self.updates_view)
        if page is not None:
            page.set_needs_attention(self.system_update_count > 0)
        self._refresh_sidebar_status()

    def _refresh_sidebar_status(self) -> None:
        if not hasattr(self, "nav_status_dot"):
            return

        report = getattr(self.library_view, "report", None) if hasattr(self, "library_view") else None
        library_count = report.update_count if report is not None else 0
        system_count = self.system_update_count
        checked = report is not None and bool(report.checked_at)
        if system_count is None and not checked:
            for name in ("ok", "warn"):
                self.nav_status_dot.remove_css_class(name)
            self.nav_status_label.set_text(tr("هنوز بررسی نشده"))
            return
        total = library_count + (system_count or 0)
        self._set_dot(self.nav_status_dot, "warn" if total else "ok")
        if not total:
            self.nav_status_label.set_text(tr("همه بسته‌ها به‌روز"))
        elif system_count and library_count:
            self.nav_status_label.set_text(tr(
                f"{system_count} سیستم · {library_count} کتابخانه"))
        elif system_count:
            self.nav_status_label.set_text(tr(
                f"{system_count} به‌روزرسانی سیستم"))
        else:
            self.nav_status_label.set_text(tr(
                f"{library_count} به‌روزرسانی کتابخانه"))

    @staticmethod
    def _set_dot(widget: Gtk.Widget, kind: str) -> None:
        for name in ("ok", "warn"):
            widget.remove_css_class(name)
        widget.add_css_class(kind)

    def _on_sidebar_selected(self, _listbox, action_row) -> None:  # noqa: ANN001
        if action_row is None:
            return
        view_name = self._sidebar_view_by_row.get(action_row)
        if view_name and self.nav.get_visible_child_name() != view_name:
            self.nav.set_visible_child_name(view_name)

    def _on_split_collapsed(self, split, _param) -> None:  # noqa: ANN001
        if split.get_collapsed():
            split.set_show_sidebar(False)
        else:
            split.set_show_sidebar(True)

    def _sync_split_collapse(self) -> bool:
        if not hasattr(self, "split"):
            return False
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
            self.sidebar_toggle.set_active(False)
        else:
            self.split.set_show_sidebar(True)
            self.sidebar_toggle.set_active(True)
        return False

    def _on_view_changed(self, _stack, _param) -> None:  # noqa: ANN001
        name = self.nav.get_visible_child_name()
        titles = {
            "convert": ("تبدیل بسته", "Debian .deb و RPM → بستهٔ بومی Arch"),
            "library": ("کتابخانه", "بسته‌های تبدیل‌شده، وضعیت نصب و به‌روزرسانی"),
            "updates": ("به‌روزرسانی سیستم", "بسته‌های رسمی Arch با نسخهٔ جدیدتر در مخازن"),
            "aur": ("AUR و مخازن", "جست‌وجو، نصب و مدیریت بسته‌های بومی"),
            "mirrors": ("مخازن", "انتخاب خودکار یا دستی بهترین آینه‌های Arch"),
            "terminal": ("ترمینال", "اجرای pacman، yay و دستورات دلخواه داخلی"),
            "settings": ("تنظیمات", "پیکربندی تبدیل، AUR، به‌روزرسانی و سرویس Tray"),
        }
        title, subtitle = titles.get(name, ("ArchPack", ""))
        if hasattr(self, "window_title"):
            self.window_title.set_title(tr(title))
            self.window_title.set_subtitle(tr(subtitle))
        action_row = getattr(self, "sidebar_rows", {}).get(name)
        if action_row is not None and self.sidebar_list.get_selected_row() is not action_row:
            self.sidebar_list.select_row(action_row)
        if name == "library":
            self.library_view.on_shown()
        elif name == "updates":
            self.updates_view.on_shown()
        elif name == "aur":
            self.aur_view.on_shown()
        elif name == "mirrors":
            self.mirrors_view.on_shown()
        elif name == "terminal":
            self.terminal_view.on_shown()
        elif name == "settings":
            self.settings_page.refresh()
        elif name == "convert" and hasattr(self, "library_view"):
            self._populate_recent()
        self._refresh_sidebar_status()

    def _show_view(self, name: str) -> None:
        if self.nav.get_visible_child_name() == name:
            self._on_view_changed(self.nav, None)
        else:
            # Changing the visible child emits notify::visible-child which runs
            # _on_view_changed exactly once.
            self.nav.set_visible_child_name(name)

    def _apply_initial_view(self) -> None:
        view = os.environ.pop("ARCHPACK_VIEW", "").strip()
        view = view or self.nav.get_visible_child_name() or "convert"
        if view in ("library", "updates", "aur", "mirrors", "settings", "terminal", "convert"):
            self._show_view(view)

    def _startup_update_check(self) -> bool:
        self.library_view.start_update_check()
        return False

    def _smoke_report(self) -> bool:
        """Diagnostic hook used by packaging smoke tests (ARCHPACK_SMOKE=1)."""
        if not self.get_visible():
            return False
        rows = 0
        child = self.library_view.listbox.get_first_child()
        while child is not None:
            rows += 1
            child = child.get_next_sibling()
        report = self.library_view.report
        aur_rows = _count_children(self.aur_view.results_list)
        installed_rows = _count_children(self.aur_view.installed_list)
        print(
            "SMOKE "
            f"view={self.nav.get_visible_child_name()} "
            f"rows={rows} "
            f"library={len(self.library_view.library)} "
            f"updates={report.update_count if report else -1} "
            f"aur={self.library_view.summary_updates.get_text()} "
            f"aur_index={bool(self.aur_view.index and self.aur_view.index.loaded)} "
            f"aur_rows={aur_rows} installed_rows={installed_rows} "
            f"aur_status={self.aur_view.index_status.get_text()!r} "
            f"sidebar={self.split.get_show_sidebar()} "
            f"collapsed={self.split.get_collapsed()} "
            f"navrow={(self.sidebar_list.get_selected_row().get_title() if self.sidebar_list.get_selected_row() else '-')!r} "
            f"title={self.window_title.get_title()!r} "
            f"dir={int(Gtk.Widget.get_default_direction())} "
            f"lang={i18n.LANGUAGE} "
            f"term={self.terminal_view.is_running}/{self.terminal_view.last_exit_code} "
            f"drop={self.drop_zone.get_width()}x{self.drop_zone.get_height()} "
            f"content={self.nav.get_width()}x{self.nav.get_height()}",
            flush=True,
        )
        if os.environ.get("ARCHPACK_SMOKE_DUMP") == "1":
            texts: list[str] = []

            def collect(widget) -> None:  # noqa: ANN001
                try:
                    if isinstance(widget, Gtk.Label):
                        value = widget.get_text()
                        if value:
                            texts.append(value)
                    elif isinstance(widget, Adw.ActionRow):
                        for value in (widget.get_title(), widget.get_subtitle()):
                            if value:
                                texts.append(value)
                    elif isinstance(widget, Adw.PreferencesGroup):
                        for value in (widget.get_title(), widget.get_description()):
                            if value:
                                texts.append(value)
                except (AttributeError, TypeError):
                    pass
                child = widget.get_first_child()
                while child is not None:
                    collect(child)
                    child = child.get_next_sibling()

            collect(self)
            for value in texts:
                if i18n.has_persian(value):
                    print(f"DUMP_PERSIAN {value!r}", flush=True)
        app = self.get_application()
        if app is not None:
            app.quit()
        return False

    def set_update_badge(self, count: int) -> None:
        page = self.nav.get_page(self.library_view)
        if page is not None:
            page.set_needs_attention(count > 0)
        badge = getattr(self, "nav_badge", None)
        if badge is not None:
            badge.set_text(str(count))
            badge.set_visible(count > 0)
        self._refresh_sidebar_status()

    def _build_drop_page(self) -> Gtk.Widget:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.set_hexpand(True)
        root.set_vexpand(True)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(800)
        clamp.set_tightening_threshold(640)
        clamp.set_margin_top(22)
        clamp.set_margin_bottom(22)
        clamp.set_margin_start(22)
        clamp.set_margin_end(22)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_valign(Gtk.Align.CENTER)
        content.set_vexpand(True)

        self.drop_zone = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        _css(self.drop_zone, "drop-zone")
        self.drop_zone.set_halign(Gtk.Align.FILL)
        self.drop_zone.set_hexpand(True)

        self.drop_zone.append(icon_tile(
            "package-x-generic-symbolic", 108, "drop-icon-tile"))

        title = center_text(Gtk.Label(label="فایل بسته را اینجا رها کنید"))
        _css(title, "app-title")
        title.set_halign(Gtk.Align.CENTER)
        self.drop_zone.append(title)

        subtitle = Gtk.Label(
            label="Debian .deb یا RPM (Fedora، openSUSE، RHEL و…) — بدون نیاز به root\n"
                  "خروجی: بستهٔ استاندارد .pkg.tar.zst قابل نصب با pacman"
        )
        _css(subtitle, "app-subtitle")
        subtitle.set_max_width_chars(64)
        center_text(subtitle)
        self.drop_zone.append(subtitle)

        formats = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        formats.set_halign(Gtk.Align.CENTER)
        for text, css_class in (
            ("Debian .deb", "chip-deb"),
            ("RPM", "chip-rpm"),
            ("Fedora · openSUSE · RHEL", "chip-muted"),
        ):
            formats.append(chip_label(text, css_class))
        self.drop_zone.append(formats)

        button = Gtk.Button()
        _css(button, "suggested-action", "pill", "large")
        button.set_halign(Gtk.Align.CENTER)
        button.set_margin_top(4)
        button.set_child(self._icon_label("document-open-symbolic", "انتخاب فایل"))
        button.connect("clicked", lambda *_: self._choose_file())
        self.drop_zone.append(button)

        hint = center_text(Gtk.Label(
            label="پس از تحلیل می‌توانید وابستگی‌ها را بررسی و بسته را نصب کنید"))
        _css(hint, "app-subtitle")
        hint.set_halign(Gtk.Align.CENTER)
        self.drop_zone.append(hint)
        content.append(self.drop_zone)

        # Recent conversions (filled after the library view exists).
        self.recent_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        _css(self.recent_card, "recent-card")
        self.recent_card.set_hexpand(True)
        self.recent_card.set_visible(False)
        recent_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        recent_head.set_margin_start(6)
        recent_head.set_margin_top(4)
        recent_title = Gtk.Label(label="آخرین تبدیل‌ها", xalign=0)
        _css(recent_title, "section-heading")
        recent_title.set_hexpand(True)
        recent_head.append(recent_title)
        recent_link = Gtk.Button(label="کتابخانه")
        _css(recent_link, "flat", "compact")
        recent_link.connect("clicked", lambda *_: self._show_view("library"))
        recent_head.append(recent_link)
        self.recent_card.append(recent_head)
        self.recent_list = Gtk.ListBox()
        self.recent_list.set_selection_mode(Gtk.SelectionMode.NONE)
        _css(self.recent_list, "arch-list")
        self.recent_card.append(self.recent_list)
        content.append(self.recent_card)

        features = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        features.set_halign(Gtk.Align.CENTER)
        for icon_name, text in (
            ("system-search-symbolic", "حل وابستگی soname"),
            ("folder-symbolic", "مسیرهای بومی Arch"),
            ("drive-harddisk-symbolic", "فشرده‌سازی zstd"),
        ):
            pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            _css(pill, "chip-muted")
            image = Gtk.Image.new_from_icon_name(icon_name)
            image.set_pixel_size(13)
            image.set_opacity(0.7)
            pill.append(image)
            label = Gtk.Label(label=text)
            _css(label, "app-subtitle")
            pill.append(label)
            features.append(pill)
        content.append(features)

        clamp.set_child(content)
        scroll.set_child(clamp)
        root.append(scroll)
        return root

    def _icon_label(self, icon_name: str, text: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.append(Gtk.Image.new_from_icon_name(icon_name))
        box.append(Gtk.Label(label=text))
        return box

    def _populate_recent(self) -> None:
        if not hasattr(self, "recent_list") or not hasattr(self, "library_view"):
            return
        _clear(self.recent_list)
        entries = self.library_view.library.all()[:3]
        self.recent_card.set_visible(bool(entries))
        for entry in entries:
            action_row = _row(
                entry.name,
                f"{entry.display_version} · {'RPM' if entry.format == 'rpm' else 'deb'}",
            )
            action_row.add_prefix(package_icon(entry.icon, 28))
            format_chip = chip_label(entry.format.upper(), f"chip-{entry.format}")
            action_row.add_suffix(format_chip)
            arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
            arrow.set_opacity(0.45)
            arrow.set_valign(Gtk.Align.CENTER)
            action_row.add_suffix(arrow)
            action_row.set_activatable(True)
            action_row.connect("activated", lambda *_: self._show_view("library"))
            self.recent_list.append(action_row)

    def _build_analysis_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1040)
        clamp.set_tightening_threshold(760)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(20)
        clamp.set_margin_start(22)
        clamp.set_margin_end(22)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.append(self._build_hero())

        switcher_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        switcher_box.set_halign(Gtk.Align.CENTER)
        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.view_stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        switcher_box.append(switcher)
        content.append(switcher_box)

        self.overview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.view_stack.add_titled(self.overview_box, "overview", tr("نمای کلی"))

        self.deps_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.view_stack.add_titled(self.deps_box, "deps", tr("وابستگی‌ها"))

        self.scripts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.view_stack.add_titled(self.scripts_box, "scripts", tr("اسکریپت‌ها"))

        files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        files_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.file_search = Gtk.SearchEntry()
        self.file_search.set_hexpand(True)
        self.file_search.set_placeholder_text("جست‌وجو در فایل‌های بسته…")
        self.file_search.connect(
            "search-changed", lambda *_: self._file_debouncer.run(self._populate_files))
        files_bar.append(self.file_search)
        self.file_more = Gtk.Button(label="نمایش همه")
        _css(self.file_more, "flat", "compact")
        self.file_more.set_visible(False)
        self.file_more.connect("clicked", lambda *_: self._show_all_files())
        files_bar.append(self.file_more)
        files_box.append(files_bar)

        self.file_note = prose_direction(Gtk.Label(xalign=0))
        _css(self.file_note, "app-subtitle")
        files_box.append(self.file_note)

        file_scroll = Gtk.ScrolledWindow()
        file_scroll.set_min_content_height(380)
        file_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.file_list = Gtk.ListBox()
        self.file_list.set_selection_mode(Gtk.SelectionMode.NONE)
        _css(self.file_list, "boxed-list", "arch-list")
        file_scroll.set_child(self.file_list)
        files_box.append(file_scroll)
        self.view_stack.add_titled(files_box, "files", tr("فایل‌ها"))

        content.append(self.view_stack)
        clamp.set_child(content)
        scroll.set_child(clamp)
        page.append(scroll)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        _css(bar, "bottom-bar")
        bar.set_margin_start(18)
        bar.set_margin_end(18)
        bar.set_margin_bottom(16)
        bar.set_margin_top(2)

        folder_icon = Gtk.Image.new_from_icon_name("folder-download-symbolic")
        folder_icon.set_opacity(0.55)
        bar.append(folder_icon)
        self.output_label = prose_direction(Gtk.Label(xalign=0))
        _css(self.output_label, "app-subtitle")
        self.output_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.output_label.set_hexpand(True)
        bar.append(self.output_label)

        reset = Gtk.Button(label="فایل دیگر")
        _css(reset, "flat")
        reset.connect("clicked", lambda *_: self._reset())
        bar.append(reset)

        self.convert_button = Gtk.Button()
        _css(self.convert_button, "suggested-action", "pill", "large")
        self.convert_button.set_child(
            self._icon_label("system-run-symbolic", "تبدیل به بستهٔ Arch"))
        self.convert_button.connect("clicked", lambda *_: self._start_convert())
        bar.append(self.convert_button)
        page.append(bar)
        return page

    def _build_hero(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        _css(card, "hero-card")

        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        _css(tile, "app-icon-tile")
        tile.set_size_request(88, 88)
        tile.set_valign(Gtk.Align.CENTER)
        tile.set_halign(Gtk.Align.CENTER)
        self.hero_icon_image = Gtk.Image.new_from_icon_name("package-x-generic-symbolic")
        self.hero_icon_image.set_pixel_size(52)
        self.hero_icon_picture = Gtk.Picture()
        self.hero_icon_picture.set_size_request(64, 64)
        self.hero_icon_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.hero_icon_picture.set_visible(False)
        tile.append(self.hero_icon_image)
        tile.append(self.hero_icon_picture)
        card.append(tile)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)
        self.hero_name = Gtk.Label(xalign=0)
        _css(self.hero_name, "pkg-name")
        self.hero_name.set_ellipsize(Pango.EllipsizeMode.END)
        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        name_row.append(self.hero_name)
        rename = Gtk.Button(icon_name="document-edit-symbolic")
        _css(rename, "flat")
        rename.set_valign(Gtk.Align.CENTER)
        rename.set_tooltip_text("تغییر نام بسته")
        rename.connect("clicked", lambda *_: self._rename_dialog())
        name_row.append(rename)
        self.hero_version = Gtk.Label()
        technical_alignment(self.hero_version)
        _css(self.hero_version, "pkg-version")
        self.hero_desc = prose_direction(Gtk.Label(xalign=0, wrap=True))
        _css(self.hero_desc, "app-subtitle")
        info.append(name_row)
        info.append(self.hero_version)
        info.append(self.hero_desc)

        self.chips = Gtk.FlowBox()
        self.chips.set_selection_mode(Gtk.SelectionMode.NONE)
        self.chips.set_max_children_per_line(10)
        self.chips.set_row_spacing(6)
        self.chips.set_column_spacing(6)
        self.chips.set_margin_top(7)
        self.chips.set_halign(Gtk.Align.START)
        info.append(self.chips)
        card.append(info)

        gauge_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        gauge_box.set_valign(Gtk.Align.CENTER)
        self.gauge = ScoreCard()
        gauge_box.append(self.gauge)
        gauge_caption = center_text(Gtk.Label(label="امتیاز سازگاری"))
        _css(gauge_caption, "score-caption")
        gauge_caption.set_halign(Gtk.Align.CENTER)
        gauge_box.append(gauge_caption)
        card.append(gauge_box)
        return card

    def _build_progress_page(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.set_hexpand(True)
        outer.set_vexpand(True)
        outer.set_margin_start(20)
        outer.set_margin_end(20)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        _css(card, "progress-card")
        card.set_size_request(540, -1)

        self.spinner = Gtk.Spinner()
        self.spinner.set_size_request(42, 42)
        self.spinner.set_halign(Gtk.Align.CENTER)
        card.append(self.spinner)

        self.progress_title = center_text(Gtk.Label(label="در حال آماده‌سازی…"))
        _css(self.progress_title, "view-title")
        self.progress_title.set_halign(Gtk.Align.CENTER)
        card.append(self.progress_title)

        self.progress_label = center_text(Gtk.Label(label=""))
        _css(self.progress_label, "app-subtitle")
        self.progress_label.set_halign(Gtk.Align.CENTER)
        card.append(self.progress_label)

        steps = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        steps.set_halign(Gtk.Align.CENTER)
        steps.set_margin_top(4)
        self._step_dots: list[Gtk.Widget] = []
        self._step_labels: list[Gtk.Label] = []
        self._step_connectors: list[Gtk.Widget] = []
        for index, label_text in enumerate(("خواندن", "تحلیل", "ساخت")):
            if index:
                connector = Gtk.Box()
                connector.add_css_class("step-connector")
                connector.set_valign(Gtk.Align.CENTER)
                steps.append(connector)
                self._step_connectors.append(connector)
            step_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            step_box.set_margin_start(6)
            step_box.set_margin_end(6)
            dot = Gtk.Box()
            dot.add_css_class("step-dot")
            dot.set_halign(Gtk.Align.CENTER)
            dot.set_size_request(24, 24)
            number = center_text(Gtk.Label(label=str(index + 1)))
            _css(number, "step-number")
            number.set_halign(Gtk.Align.CENTER)
            number.set_valign(Gtk.Align.CENTER)
            dot.append(number)
            label = center_text(Gtk.Label(label=label_text))
            _css(label, "step-label")
            label.set_halign(Gtk.Align.CENTER)
            step_box.append(dot)
            step_box.append(label)
            steps.append(step_box)
            self._step_dots.append(dot)
            self._step_labels.append(label)
        card.append(steps)

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(False)
        card.append(self.progress_bar)

        expander = Gtk.Expander(label="گزارش عملیات")
        expander.set_expanded(False)
        self.log_buffer = Gtk.TextBuffer()
        self.log_view = Gtk.TextView(buffer=self.log_buffer)
        self.log_view.set_editable(False)
        self.log_view.set_monospace(True)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.set_direction(Gtk.TextDirection.LTR)
        _css(self.log_view, "log-view")
        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_min_content_height(180)
        log_scroll.set_child(self.log_view)
        expander.set_child(log_scroll)
        card.append(expander)

        cancel = Gtk.Button(label="لغو")
        _css(cancel, "flat")
        cancel.set_halign(Gtk.Align.CENTER)
        cancel.connect("clicked", lambda *_: self._cancel())
        card.append(cancel)

        outer.append(card)
        return outer

    def _update_steps(self, fraction: float | None) -> None:
        if not getattr(self, "_step_dots", None):
            return
        value = 0.0 if fraction is None else max(0.0, min(1.0, fraction))
        active = 0
        if value >= 0.35:
            active = 1
        if value >= 0.6:
            active = 2
        if value >= 0.99:
            active = 3
        for index, dot in enumerate(self._step_dots):
            for css_class in ("done", "active"):
                dot.remove_css_class(css_class)
            if index < active:
                dot.add_css_class("done")
            elif index == active:
                dot.add_css_class("active")
            label = self._step_labels[index]
            if index < active:
                label.add_css_class("active")
            else:
                label.remove_css_class("active")
        for index, connector in enumerate(self._step_connectors):
            if index < active:
                connector.add_css_class("done")
            else:
                connector.remove_css_class("done")

    def _build_result_page(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        outer.set_hexpand(True)
        outer.set_vexpand(True)
        outer.set_margin_start(20)
        outer.set_margin_end(20)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        _css(card, "result-card")
        card.set_size_request(660, -1)

        icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
        icon.set_pixel_size(64)
        _css(icon, "result-icon")
        icon.set_halign(Gtk.Align.CENTER)
        card.append(icon)

        title = center_text(Gtk.Label(label="بسته آماده است"))
        _css(title, "app-title")
        title.set_halign(Gtk.Align.CENTER)
        card.append(title)

        subtitle = center_text(Gtk.Label(label="بستهٔ Arch ساخته شد و در کتابخانه ثبت شد"))
        _css(subtitle, "app-subtitle")
        subtitle.set_halign(Gtk.Align.CENTER)
        card.append(subtitle)

        path_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        _css(path_box, "path-box")
        self.result_path = Gtk.Label()
        self.result_path.set_direction(Gtk.TextDirection.LTR)
        self.result_path.set_xalign(0.0)
        self.result_path.set_selectable(True)
        self.result_path.set_hexpand(True)
        self.result_path.set_xalign(0)
        self.result_path.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        _css(self.result_path, "mono")
        path_box.append(self.result_path)
        copy_button = Gtk.Button(icon_name="edit-copy-symbolic")
        _css(copy_button, "flat")
        copy_button.set_tooltip_text("کپی مسیر بسته")
        copy_button.set_valign(Gtk.Align.CENTER)
        copy_button.connect("clicked", lambda *_: self.copy_text(self.result_path.get_text()))
        path_box.append(copy_button)
        card.append(path_box)

        self.result_meta = Gtk.Label()
        self.result_meta.set_direction(Gtk.TextDirection.LTR)
        self.result_meta.set_xalign(0.5)
        _css(self.result_meta, "app-subtitle")
        self.result_meta.set_halign(Gtk.Align.CENTER)
        card.append(self.result_meta)

        self.result_issues = center_text(Gtk.Label(wrap=True))
        self.result_issues.set_max_width_chars(76)
        self.result_issues.set_justify(Gtk.Justification.CENTER)
        self.result_issues.set_halign(Gtk.Align.CENTER)
        card.append(self.result_issues)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        buttons.set_halign(Gtk.Align.CENTER)
        buttons.set_margin_top(6)
        result_actions: list[Gtk.Widget] = []

        self.install_button = Gtk.Button()
        _css(self.install_button, "suggested-action", "pill", "large")
        self.install_button.set_child(
            self._icon_label("document-save-symbolic", "نصب با pacman"))
        self.install_button.connect("clicked", lambda *_: self._install())
        result_actions.append(self.install_button)

        folder = Gtk.Button(label=tr("نمایش در پوشه"))
        folder.connect("clicked", lambda *_: self._open_folder())
        result_actions.append(folder)

        library_button = Gtk.Button(label=tr("کتابخانه"))
        library_button.connect("clicked", lambda *_: self._show_view("library"))
        result_actions.append(library_button)

        again = Gtk.Button(label=tr("بستهٔ دیگر"))
        _css(again, "flat")
        again.connect("clicked", lambda *_: self._reset())
        result_actions.append(again)
        if not i18n.is_rtl():
            result_actions.reverse()
        for action in result_actions:
            buttons.append(action)
        card.append(buttons)
        outer.append(card)
        return outer

    def _install_drop_target(self) -> None:
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("enter", lambda *_: self.drop_zone.add_css_class("drag-active") or Gdk.DragAction.COPY)
        target.connect("leave", lambda *_: self.drop_zone.remove_css_class("drag-active"))
        target.connect("drop", self._on_drop)
        self.add_controller(target)

    def _on_drop(self, _target, value, _x: float, _y: float) -> bool:
        self.drop_zone.remove_css_class("drag-active")
        try:
            files = value.get_files()
        except Exception:
            files = []
        for gfile in files:
            path = gfile.get_path()
            if path and path.lower().endswith((".deb", ".rpm")):
                self.open_path(path)
                return True
        self._toast("فقط فایل‌های .deb یا .rpm پذیرفته می‌شوند")
        return False

    # ------------------------------------------------------------------ flow
    def open_path(self, path: str) -> None:
        if not os.path.isfile(path) or not path.lower().endswith((".deb", ".rpm")):
            self._toast("فایل .deb یا .rpm معتبر نیست")
            return
        if self.nav.get_visible_child_name() != "convert":
            self.nav.set_visible_child_name("convert")
        self._release_analysis()
        self.result = None
        self.token = CancellationToken()
        token = self.token
        self._reset_progress("تحلیل بسته…")
        self.stack.set_visible_child_name("progress")
        self.spinner.start()
        reporter = GuiReporter(self)
        config = self.config

        def work() -> None:
            try:
                analysis = analyze(path, config, reporter, token)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._fail, str(exc))
                return
            GLib.idle_add(self._analysis_ready, analysis)

        threading.Thread(target=work, daemon=True).start()

    def _analysis_ready(self, analysis: Analysis) -> None:
        self.spinner.stop()
        self.analysis = analysis
        self._populate_analysis(analysis)
        self.stack.set_visible_child_name("analysis")
        self._toast("تحلیل کامل شد")

        existing = analysis.existing or {}
        if existing.get("repo"):
            self._toast(
                f"هشدار: بستهٔ {existing['repo']}/{analysis.pkgname} از قبل در مخازن Arch وجود دارد"
            )
        if os.environ.get("ARCHPACK_AUTOCONVERT") == "1":
            GLib.timeout_add(400, self._auto_convert)

    def _auto_convert(self) -> bool:
        self._start_convert()
        return False

    def _start_convert(self) -> None:
        if self.analysis is None:
            return
        self.token = CancellationToken()
        token = self.token
        self._reset_progress("ساخت بستهٔ Arch…")
        self.stack.set_visible_child_name("progress")
        self.spinner.start()
        self.convert_button.set_sensitive(False)
        reporter = GuiReporter(self)
        config = self.config
        analysis = self.analysis

        def work() -> None:
            try:
                result = build(analysis, config, reporter, token)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._fail, str(exc))
                return
            GLib.idle_add(self._conversion_ready, result)

        threading.Thread(target=work, daemon=True).start()

    def _conversion_ready(self, result) -> None:  # noqa: ANN001
        self.spinner.stop()
        self.convert_button.set_sensitive(True)
        self.result = result
        self.result_path.set_text(result.package.path)
        self.result_meta.set_text(
            f"{_fmt_size(result.package.size)} · "
            f"سازگاری {result.score.total}/100 ({result.score.grade}) · "
            f"sha256 {result.package.sha256[:16]}…"
        )
        issues = []
        if result.validation.namcap_errors:
            issues.append(tr(f"{len(result.validation.namcap_errors)} خطای namcap"))
        if result.validation.file_conflicts:
            issues.append(tr(f"{len(result.validation.file_conflicts)} تداخل فایل"))
        if result.validation.symbol_issues:
            issues.append(tr(f"{len(result.validation.symbol_issues)} ناسازگاری نماد"))
        if result.validation.missing_deps:
            issues.append(tr(f"{len(result.validation.missing_deps)} وابستگی نصب‌نشده"))
        self.result_issues.set_text(
            " · ".join(issues) if issues else tr("بدون مشکل جدی"))
        self.stack.set_visible_child_name("result")
        self._update_steps(1.0)
        self._toast("بسته با موفقیت ساخته شد")
        try:
            self.library_view.library.track_result(result)
            self.library_view.refresh()
            self._populate_recent()
            self._toast("بسته در کتابخانه ثبت شد")
        except Exception:  # noqa: BLE001
            pass
        localize_tree(self.stack)
        if not self.config.keep_workdir and self.analysis is not None:
            cleanup(self.analysis)

    def _fail(self, message: str) -> None:
        self.spinner.stop()
        self.convert_button.set_sensitive(True)
        self.stack.set_visible_child_name("analysis" if self.analysis else "drop")
        dialog = Adw.AlertDialog(heading=tr("خطا"), body=tr(message))
        dialog.add_response("close", "بستن")
        dialog.present(self)

    def _cancel(self) -> None:
        if self.token:
            self.token.cancel()
        self._toast("در حال لغو…")

    # --------------------------------------------------------------- populate
    def _populate_analysis(self, analysis: Analysis) -> None:
        meta = analysis.meta
        self.hero_name.set_text(meta.pkgname)
        self.hero_version.set_text(f"{meta.full_version}  ·  {meta.arch}")
        self.hero_desc.set_text(meta.pkgdesc)

        if analysis.icon_path and os.path.isfile(analysis.icon_path):
            try:
                self.hero_icon_picture.set_filename(analysis.icon_path)
                self.hero_icon_picture.set_visible(True)
                self.hero_icon_image.set_visible(False)
            except Exception:
                pass

        _clear(self.chips)
        for text in (
            "RPM" if analysis.format == "rpm" else "deb",
            meta.arch,
            _fmt_size(meta.size),
            f"{len(analysis.files)} فایل",
            f"{len(analysis.deps.depends)} وابستگی",
            ", ".join(meta.licenses),
        ):
            chip = center_text(Gtk.Label(label=tr(text)))
            _css(chip, "chip")
            self.chips.append(chip)

        self.gauge.set_score(analysis.score.total)
        self.output_label.set_text(f"خروجی: {self.config.output_dir}")

        self._populate_overview(analysis)
        self._populate_deps(analysis)
        self._populate_scripts(analysis)
        self._all_files = sorted(analysis.files)
        self._file_limit = 200
        self.file_search.set_text("")
        self._populate_files()
        localize_tree(self.stack)

    def _populate_overview(self, analysis: Analysis) -> None:
        _clear(self.overview_box)
        meta = analysis.meta

        group = Adw.PreferencesGroup(
            title="مشخصات بسته",
            description="اطلاعات بستهٔ مبدأ و خروجی Arch",
        )
        fields = (
            ("نام بسته", meta.pkgname, "package-x-generic-symbolic"),
            ("نسخه", meta.full_version, "emblem-documents-symbolic"),
            ("معماری", meta.arch, "computer-symbolic"),
            ("فرمت اصلی", "RPM" if analysis.format == "rpm" else "Debian (.deb)",
             "document-open-symbolic"),
            ("نسخهٔ اصلی", meta.debver, "document-open-symbolic"),
            ("معماری اصلی", meta.debarch, "computer-symbolic"),
            ("حجم نصب‌شده", _fmt_size(meta.size), "drive-harddisk-symbolic"),
            ("لایسنس", ", ".join(meta.licenses), "text-x-generic-symbolic"),
            ("Packager", meta.packager, "avatar-default-symbolic"),
        )
        for title, value, icon_name in fields:
            row = _row(title)
            row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))
            value_label = Gtk.Label(label=value)
            value_label.set_direction(Gtk.TextDirection.LTR)
            value_label.set_xalign(0.0)
            _css(value_label, "mono")
            value_label.set_selectable(True)
            row.add_suffix(value_label)
            group.add(row)
        self.overview_box.append(group)

        existing = analysis.existing or {}
        if existing.get("repo") or existing.get("similar"):
            warn = Adw.PreferencesGroup(
                title="بستهٔ بومی موجود است",
                description="استفاده از بستهٔ رسمی یا AUR معمولاً بهتر از تبدیل است.",
            )
            if existing.get("repo"):
                row = _row(
                    f"{existing['repo']}/{meta.pkgname}",
                    f"نسخهٔ مخزن: {existing.get('repo_version')}",
                )
                row.add_prefix(Gtk.Image.new_from_icon_name("dialog-warning-symbolic"))
                warn.add(row)
            if existing.get("similar"):
                row = _row(
                    "بسته‌های مشابه",
                    ", ".join(existing["similar"]),
                )
                warn.add(row)
            self.overview_box.append(warn)

        alternatives = analysis.alternatives
        if alternatives is not None and len(alternatives.alternatives) > 1:
            alt_group = Adw.PreferencesGroup(
                title="نسخه‌های جایگزین",
                description=alternatives.summary,
            )
            icons = {
                "repo": "package-x-generic-symbolic",
                "aur": "system-software-install-symbolic",
                "deb": "document-open-symbolic",
            }
            for alt in alternatives.alternatives:
                subtitle = alt.version
                if alt.detail:
                    subtitle += f" · {tr(alt.detail)}"
                entry_row = _row(alt.name, subtitle)
                if alt.recommended:
                    entry_row.add_css_class("recommended-row")
                entry_row.add_prefix(Gtk.Image.new_from_icon_name(
                    icons.get(alt.source, "package-x-generic-symbolic")))
                if alt.recommended:
                    recommended = Gtk.Label(label="پیشنهادی")
                    _css(recommended, "chip", "chip-recommended")
                    recommended.set_valign(Gtk.Align.CENTER)
                    entry_row.add_suffix(recommended)
                source_label = Gtk.Label(label=alt.label)
                _css(source_label, "chip")
                source_label.set_valign(Gtk.Align.CENTER)
                entry_row.add_suffix(source_label)
                if alt.recommended and alt.source in ("repo", "aur"):
                    install = Gtk.Button(label="نصب")
                    install.add_css_class("suggested-action")
                    install.set_valign(Gtk.Align.CENTER)
                    install.connect(
                        "clicked",
                        lambda *_, name=alt.name, source=alt.source: self._quick_install(name, source),
                    )
                    entry_row.add_suffix(install)
                alt_group.add(entry_row)
            self.overview_box.append(alt_group)

        if analysis.warnings:
            warn_group = Adw.PreferencesGroup(title="هشدارها")
            for warning in analysis.warnings[:12]:
                row = _row(warning)
                row.add_prefix(Gtk.Image.new_from_icon_name("dialog-warning-symbolic"))
                warn_group.add(row)
            self.overview_box.append(warn_group)

        if analysis.normalize.fixes:
            fix_group = Adw.PreferencesGroup(title="تغییرات اعمال‌شده")
            for fix in analysis.normalize.fixes[:18]:
                row = _row(fix.message, fix.kind)
                row.add_prefix(Gtk.Image.new_from_icon_name("emblem-ok-symbolic"))
                fix_group.add(row)
            self.overview_box.append(fix_group)

        if analysis.scripts.dangers:
            danger = Adw.PreferencesGroup(
                title="اسکریپت‌های خطرناک (اجرا نشدند)",
                description="این دستورات در بستهٔ نهایی وجود ندارند.",
            )
            for line in analysis.scripts.dangers[:6]:
                row = _row(line[:160])
                _css(row, "danger-row")
                row.add_prefix(Gtk.Image.new_from_icon_name("dialog-error-symbolic"))
                danger.add(row)
            self.overview_box.append(danger)
        localize_tree(self.overview_box)

    def _populate_deps(self, analysis: Analysis) -> None:
        _clear(self.deps_box)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label=f"{len(analysis.deps.depends)} وابستگی حل‌شده", xalign=0)
        _css(title, "section-heading")
        title.set_hexpand(True)
        header.append(title)
        if analysis.deps.optdepends:
            header.append(chip_label(f"{len(analysis.deps.optdepends)} اختیاری", "chip-muted"))
        if analysis.deps.unresolved:
            header.append(chip_label(
                f"{len(analysis.deps.unresolved)} حل‌نشده", "chip-update"))
        self.deps_box.append(header)

        if analysis.deps.unresolved:
            vendor_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            vendor_row.set_halign(Gtk.Align.START)
            vendor_button = Gtk.Button(label="افزودن .deb برای کتابخانه‌های حل‌نشده")
            vendor_button.add_css_class("suggested-action")
            vendor_button.connect("clicked", lambda *_: self._vendor_dialog())
            vendor_row.append(vendor_button)
            search = Gtk.Button(
                label="جستجو در rpmfind" if analysis.format == "rpm" else "جستجو در Debian")
            search.set_tooltip_text("پیدا کردن بستهٔ اصلی که این کتابخانه را دارد")
            search.connect("clicked", lambda *_: self._search_upstream(
                analysis.deps.unresolved[0].raw if analysis.deps.unresolved else ""))
            vendor_row.append(search)
            hint = Gtk.Label(label="مثلاً libayatana-ido3-0.4-0_amd64.deb یا libfoo-1.2.x86_64.rpm")
            _css(hint, "app-subtitle")
            hint.set_valign(Gtk.Align.CENTER)
            vendor_row.append(hint)
            self.deps_box.append(vendor_row)

        listbox = Gtk.ListBox()
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        _css(listbox, "boxed-list")

        for item in analysis.deps.resolved:
            if item.kind != "depend":
                continue
            if item.source == "soname":
                title = item.raw
                subtitle = f"← {item.arch_name} ({item.repo})" if item.arch_name else item.note
            elif item.source == "bundled":
                title = item.raw
                subtitle = "کتابخانه داخل بسته است"
            elif item.source == "base":
                title = item.raw
                subtitle = "توسط سیستم پایه تأمین می‌شود"
            elif item.source == "aur":
                title = item.raw
                subtitle = f"← {item.arch_name} (AUR) · {item.note}"
            elif item.source == "vendored":
                title = item.raw
                subtitle = item.note or "کتابخانه داخل بسته شد"
            else:
                title = item.raw
                subtitle = f"← {item.arch_name} ({item.repo})"
            row = _row(title, subtitle)
            ltr_block(row)
            row.set_title_selectable(True)
            icon = "emblem-ok-symbolic" if item.installed or item.arch_name else "dialog-information-symbolic"
            prefix = Gtk.Image.new_from_icon_name(icon)
            _css(prefix, "status-ok" if item.installed else "status-warn")
            row.add_prefix(prefix)
            if item.source == "bundled":
                row.add_suffix(Gtk.Label(label="bundled"))
            listbox.append(row)

        for item in analysis.deps.unresolved:
            subtitle = item.note or "در مخازن Arch پیدا نشد"
            if item.aur_hint:
                subtitle += f" · AUR: {item.aur_hint}"
            row = _row(item.raw, subtitle)
            ltr_block(row)
            row.set_title_selectable(True)
            prefix = Gtk.Image.new_from_icon_name("dialog-error-symbolic")
            _css(prefix, "status-error")
            row.add_prefix(prefix)
            listbox.append(row)

        if analysis.deps.optdepends:
            opt_header = prose_direction(Gtk.Label(label="وابستگی‌های اختیاری", xalign=0))
            _css(opt_header, "section-heading")
            opt_header.set_margin_top(10)
            self.deps_box.append(opt_header)
            for item in analysis.deps.optdepends:
                row = _row(item)
                ltr_block(row)
                row.add_prefix(Gtk.Image.new_from_icon_name("starred-symbolic"))
                listbox.append(row)

        self.deps_box.append(listbox)
        localize_tree(self.deps_box)

    def _populate_scripts(self, analysis: Analysis) -> None:
        _clear(self.scripts_box)
        if not analysis.scripts.actions and not analysis.scripts.applied:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.set_halign(Gtk.Align.CENTER)
            box.set_margin_top(36)
            box.set_margin_bottom(36)
            image = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
            image.set_pixel_size(42)
            image.add_css_class("status-ok")
            image.set_opacity(0.8)
            box.append(image)
            label = center_text(Gtk.Label(
                label="این بسته اسکریپت نگهداری قابل‌توجهی ندارد."))
            _css(label, "app-subtitle")
            box.append(label)
            self.scripts_box.append(box)
            localize_tree(self.scripts_box)
            return

        if analysis.scripts.applied:
            group = Adw.PreferencesGroup(
                title="عملیات ترجمه‌شده",
                description="این عملیات به‌صورت فایل/سیملینک داخل بسته اعمال شدند.",
            )
            for message in analysis.scripts.applied:
                row = _row(message)
                row.add_prefix(Gtk.Image.new_from_icon_name("emblem-ok-symbolic"))
                group.add(row)
            self.scripts_box.append(group)

        grouped: dict[str, list] = {}
        for action in analysis.scripts.actions:
            grouped.setdefault(action.script, []).append(action)

        for script_name, actions in grouped.items():
            listbox = Gtk.ListBox()
            listbox.set_selection_mode(Gtk.SelectionMode.NONE)
            _css(listbox, "boxed-list")
            for action in actions:
                if action.category == "noop":
                    icon_name = "emblem-ok-symbolic"
                    css = "status-ok"
                    note = "no-op (hook پکیج)"
                elif action.category == "dangerous":
                    icon_name = "dialog-error-symbolic"
                    css = "status-error"
                    note = "خطرناک — اجرا نشد"
                elif action.category == "static":
                    icon_name = "emblem-ok-symbolic"
                    css = "status-ok"
                    note = "ترجمه شد" if action.applied else "نیازمند بررسی"
                elif action.category == "manual":
                    icon_name = "dialog-warning-symbolic"
                    css = "status-warn"
                    note = action.description
                else:
                    icon_name = "dialog-information-symbolic"
                    css = "status-warn"
                    note = action.description
                row = _row(action.line[:180], note)
                ltr_block(row)
                icon = Gtk.Image.new_from_icon_name(icon_name)
                _css(icon, css)
                row.add_prefix(icon)
                listbox.append(row)
            expander = Gtk.Expander(label=tr(f"{script_name} — {len(actions)} دستور"))
            expander.set_child(listbox)
            self.scripts_box.append(expander)
        localize_tree(self.scripts_box)

    def _populate_files(self) -> None:
        query = self.file_search.get_text().strip().lower() if hasattr(self, "file_search") else ""
        files = [path for path in self._all_files if not query or query in path.lower()]
        _clear(self.file_list)
        limit = len(files) if self._file_limit is None else self._file_limit
        for path in files[:limit]:
            row = _row(path)
            ltr_block(row)
            row.set_title_selectable(True)
            _css(row, "file-row")
            self.file_list.append(row)
        if len(files) > limit:
            self.file_note.set_text(
                f"{len(files):,} فایل — {limit} مورد اول نمایش داده می‌شود")
            self.file_more.set_visible(True)
        elif not files:
            self.file_note.set_text("فایلی با این عبارت پیدا نشد")
            self.file_more.set_visible(False)
        else:
            self.file_note.set_text(f"{len(files):,} فایل")
            self.file_more.set_visible(False)
        localize_tree(self.file_list)
        localize_tree(self.file_note)

    def _show_all_files(self) -> None:
        self._file_limit = None
        self._populate_files()

    # --------------------------------------------------------------- helpers
    def _reset_progress(self, title: str) -> None:
        self.progress_title.set_text(tr(title))
        self.progress_label.set_text("")
        self.progress_bar.set_fraction(0.0)
        self._update_steps(0.0)
        self.log_buffer.set_text("")
        self._on_log("ArchPack " + __version__)

    def _on_stage(self, stage: str, message: str, fraction: float | None) -> None:
        self.progress_label.set_text(tr(message))
        if fraction is not None:
            value = max(0.0, min(1.0, fraction))
            self.progress_bar.set_fraction(value)
            self._update_steps(value)
        self._on_log(message)

    def _on_log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        end = self.log_buffer.get_end_iter()
        self.log_buffer.insert(end, f"[{stamp}] {message}\n")
        mark = self.log_buffer.create_mark(None, self.log_buffer.get_end_iter(), False)
        self.log_view.scroll_mark_onscreen(mark)

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(tr(message))
        toast.set_timeout(4)
        self.toast_overlay.add_toast(toast)

    def toast(self, message: str) -> None:
        self._toast(message)

    def copy_text(self, text: str) -> None:
        from gi.repository import Gdk

        clipboard = self.get_clipboard()
        clipboard.set(Gdk.ContentProvider.new_for_value(text))

    def open_uri(self, uri: str) -> None:
        Gtk.UriLauncher.new(uri).launch(self, None, None)

    def open_source(self, path: str) -> None:
        self._show_view("convert")
        self.open_path(path)

    # Backwards compatible name used by older UI code.
    open_deb = open_source

    def _quick_install(self, name: str, source: str) -> None:
        helper = self.config.helper_name()
        if source == "aur" and not self.config.helper():
            self._toast("برای نصب از AUR باید yay یا paru نصب باشد")
            return
        quiet = self._quiet_capable()
        argv = pkgmgr.install_argv([name], source, helper, quiet=quiet)
        self.run_terminal(
            f"نصب {name}", argv,
            lambda code: self._reconcile_library() if code == 0 else None,
            show=(source == "aur" or not quiet),
        )

    def _reconcile_library(self) -> bool:
        try:
            self.library_view.refresh()
        except Exception:  # noqa: BLE001
            pass
        return False

    def set_operation_progress(self, percent: int | None,
                               message: str = "") -> None:
        if percent is None:
            self.operation_progress.set_visible(False)
            return
        self.operation_progress.set_visible(True)
        self.operation_progress.set_fraction(
            max(0, min(100, percent)) / 100.0)
        if message:
            self.operation_progress.set_tooltip_text(message)

    def _quiet_capable(self) -> bool:
        return self.config.quiet_install and shutil.which("pkexec") is not None

    def run_terminal(self, title: str, argv: list[str], on_done=None,
                     show: bool | None = None,
                     success_message: str | None = None) -> bool:  # noqa: ANN001
        """Run a package operation in the embedded terminal."""
        if show is None:
            show = not self._quiet_capable()

        def finished(code: int) -> None:
            self.operation_spinner.stop()
            self.operation_spinner.set_visible(False)
            self.operation_progress.set_visible(False)
            if on_done is not None:
                on_done(code)
            if code != 0:
                self._show_view("terminal")
                self._toast("عملیات ناموفق بود؛ خروجی ترمینال را بررسی کنید")
            elif not show:
                self._toast(success_message or "عملیات با موفقیت انجام شد")

        if not self.terminal_view.run(argv, title, finished):
            return False
        self.operation_spinner.set_visible(True)
        self.operation_spinner.start()
        self.operation_progress.set_fraction(0.0)
        self.operation_progress.set_visible(True)
        if show:
            self._show_view("terminal")
        else:
            self._toast("در حال انجام…")
        return True

    def _choose_file(self) -> None:
        dialog = Gtk.FileDialog(title=tr("انتخاب بستهٔ Debian یا RPM"))
        file_filter = Gtk.FileFilter()
        file_filter.set_name(tr("بسته‌های Debian و RPM (*.deb, *.rpm)"))
        file_filter.add_pattern("*.deb")
        file_filter.add_pattern("*.rpm")
        file_filter.add_pattern("*.DEB")
        file_filter.add_pattern("*.RPM")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(file_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(file_filter)
        dialog.open(self, None, self._on_file_chosen)

    def _on_file_chosen(self, dialog: Gtk.FileDialog, result) -> None:  # noqa: ANN001
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        if gfile is not None and gfile.get_path():
            self.open_path(gfile.get_path())

    def _search_upstream(self, soname: str) -> None:
        if not soname:
            return
        query = urllib.parse.quote(soname)
        is_rpm = self.analysis is not None and self.analysis.format == "rpm"
        if is_rpm:
            uri = f"https://rpmfind.net/linux/rpm2html/search.php?query={query}"
        else:
            uri = ("https://packages.debian.org/search?searchon=contents"
                   f"&keywords={query}&mode=filename&suite=stable&arch=amd64")
        Gtk.UriLauncher.new(uri).launch(self, None, None)

    def _vendor_dialog(self) -> None:
        if self.analysis is None:
            return
        dialog = Gtk.FileDialog(title=tr("انتخاب بستهٔ کتابخانه (.deb یا .rpm)"))
        file_filter = Gtk.FileFilter()
        file_filter.set_name(tr("بسته‌های کتابخانه (*.deb, *.rpm)"))
        file_filter.add_pattern("*.deb")
        file_filter.add_pattern("*.rpm")
        file_filter.add_pattern("*.RPM")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(file_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(file_filter)
        dialog.open_multiple(self, None, self._on_vendor_chosen)

    def _on_vendor_chosen(self, dialog: Gtk.FileDialog, result) -> None:  # noqa: ANN001
        try:
            model = dialog.open_multiple_finish(result)
        except GLib.Error:
            return
        if model is None:
            return
        paths = []
        for index in range(model.get_n_items()):
            gfile = model.get_item(index)
            if gfile is not None and gfile.get_path():
                paths.append(gfile.get_path())
        if not paths:
            return

        self._reset_progress("افزودن کتابخانه‌های مورد نیاز…")
        self.stack.set_visible_child_name("progress")
        self.spinner.start()
        reporter = GuiReporter(self)
        analysis = self.analysis

        def work() -> None:
            try:
                vendor_result = vendor_into_analysis(analysis, paths, reporter)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(self._fail, str(exc))
                return
            GLib.idle_add(self._vendor_done, vendor_result)

        threading.Thread(target=work, daemon=True).start()

    def _vendor_done(self, vendor_result) -> None:  # noqa: ANN001
        self.spinner.stop()
        if self.analysis is not None:
            self._populate_analysis(self.analysis)
        self.stack.set_visible_child_name("analysis")
        if vendor_result.count:
            self._toast(f"{vendor_result.count} کتابخانه به بسته اضافه شد")
        else:
            self._toast("هیچ کتابخانهٔ جدیدی پیدا نشد")

    def _install(self) -> None:
        if self.result is None:
            return
        plan = make_install_plan(self.result)
        quiet = self._quiet_capable()
        argv = make_install_argv(plan, quiet=quiet)
        show = bool(plan.aur_deps) or not quiet
        self.install_button.set_sensitive(False)

        def done(code: int) -> None:
            self.install_button.set_sensitive(True)
            if code == 0 and self.result is not None:
                name = self.result.analysis.meta.pkgname
                self.library_view.library.mark_installed(name)
                self.library_view.refresh()
                self._populate_recent()

        if not self.run_terminal("نصب بسته", argv, done, show=show):
            self.install_button.set_sensitive(True)

    def _open_folder(self) -> None:
        if self.result is None:
            return
        folder = os.path.dirname(self.result.package.path)
        uri = GLib.filename_to_uri(folder, None)
        launcher = Gtk.UriLauncher.new(uri)
        launcher.launch(self, None, None)

    def _reset(self) -> None:
        self._release_analysis()
        self.result = None
        self.stack.set_visible_child_name("drop")

    def _release_analysis(self) -> None:
        if self.analysis is not None and not self.config.keep_workdir:
            cleanup(self.analysis)
        self.analysis = None

    def _set_language(self, language: str) -> None:
        if self.stack.get_visible_child_name() == "progress" or self.spinner.get_spinning():
            self._toast("بعد از پایان عملیات فعلی دوباره تلاش کنید")
            return
        self.config.language = language
        self.config.save()
        i18n.configure(language)
        os.environ["ARCHPACK_VIEW"] = "settings"
        # The tray service reloads config.json every 30 s and rebuilds its menu
        # in the new language, so no disruptive restart is needed here.
        app = self.get_application()
        if app is not None and hasattr(app, "reload_window"):
            app.reload_window()

    def _show_preferences(self) -> None:
        self._show_view("settings")

    def _choose_output(self, row: Adw.ActionRow) -> None:
        dialog = Gtk.FileDialog(title="پوشهٔ خروجی")
        dialog.select_folder(self, None, lambda d, res: self._on_output_chosen(d, res, row))

    def _on_output_chosen(self, dialog: Gtk.FileDialog, result, row: Adw.ActionRow) -> None:  # noqa: ANN001
        try:
            gfile = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if gfile is not None and gfile.get_path():
            self.config.output_dir = gfile.get_path()
            row.set_subtitle(self.config.output_dir)
            self.output_label.set_text(f"خروجی: {self.config.output_dir}")

    def _rename_dialog(self) -> None:
        if self.analysis is None:
            return
        dialog = Adw.AlertDialog(
            heading=tr("نام بسته"),
            body=tr("نام باید با قواعد نام‌گذاری بسته‌های Arch سازگار باشد (حروف کوچک، خط تیره)."),
        )
        entry = Gtk.Entry(text=self.analysis.meta.pkgname)
        entry.set_activates_default(True)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", tr("لغو"))
        dialog.add_response("apply", tr("ذخیره"))
        dialog.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("apply")
        dialog.connect("response", self._on_rename_response, entry)
        dialog.present(self)

    def _on_rename_response(self, _dialog, response: str, entry: Gtk.Entry) -> None:
        if response != "apply" or self.analysis is None:
            return
        new_name = rename_package(self.analysis, entry.get_text())
        self.hero_name.set_text(new_name)
        self._populate_overview(self.analysis)
        self._toast(f"نام بسته به «{new_name}» تغییر کرد")

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name="ArchPack",
            application_icon="io.github.archpack.ArchPack",
            version=__version__,
            developer_name="ArchPack contributors",
            developers=["ArchPack contributors"],
            comments=tr("تبدیل بسته‌های Debian به بسته‌های بومی و قابل نصب Arch Linux.\n"
                        "بدون نیاز به root، با تحلیل soname و اعتبارسنجی namcap."),
            license_type=Gtk.License.GPL_3_0,
            website="https://github.com/arsalan-codes/archpack",
        )
        about.present(self)

    def _on_close(self, *_args) -> bool:  # noqa: ANN002
        self.shutdown()
        return False

    def shutdown(self) -> None:
        """Release background work, terminal children and temporary files."""
        if self.token:
            self.token.cancel()
            self.token = None
        if hasattr(self, "terminal_view"):
            self.terminal_view.shutdown()
        self._release_analysis()
