"""Full settings page (conversion, AUR, updates and tray service)."""

from __future__ import annotations

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from ..core import service as service_manager  # noqa: E402
from ..i18n import tr  # noqa: E402
from ..core import system  # noqa: E402
from .widgets import localize_tree, row


def _add_icon(action_row: Adw.ActionRow, icon_name: str) -> None:
    image = Gtk.Image.new_from_icon_name(icon_name)
    image.set_pixel_size(16)
    image.set_opacity(0.7)
    action_row.add_prefix(image)  # noqa: E402


class SettingsPage(Adw.PreferencesPage):
    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__()
        self.window = window
        self.config = window.config
        self._watch_rows: list[Adw.ActionRow] = []
        self._build()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        self._build_general()
        self._build_install()
        self._build_mirrors()
        self._build_aur()
        self._build_updates()
        self._build_service()
        self._build_about()
        localize_tree(self)

    def _build_general(self) -> None:
        group = Adw.PreferencesGroup(
            title="عمومی",
            description="تنظیمات تبدیل بسته‌های Debian",
        )

        language = Adw.ComboRow(title=tr("زبان برنامه"))
        language.set_subtitle(tr("برای اعمال، پنجره دوباره بارگذاری می‌شود"))
        language.set_model(Gtk.StringList.new(["فارسی", "English"]))
        language.set_selected(0 if self.config.language == "fa" else 1)
        language.connect("notify::selected", self._on_language_changed)
        group.add(language)
        self.language_row = language

        out = row("پوشهٔ خروجی")
        _add_icon(out, "folder-download-symbolic")
        self.output_path_label = Gtk.Label(label=self.config.output_dir)
        self.output_path_label.set_direction(Gtk.TextDirection.LTR)
        self.output_path_label.set_xalign(0.0)
        self.output_path_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.output_path_label.set_max_width_chars(34)
        self.output_path_label.add_css_class("mono")
        self.output_path_label.set_tooltip_text(self.config.output_dir)
        out.add_suffix(self.output_path_label)
        button = Gtk.Button(label="تغییر…")
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._choose_output(out))
        out.add_suffix(button)
        out.set_activatable_widget(button)
        group.add(out)

        level = Adw.SpinRow.new_with_range(0, 19, 1)
        _add_icon(level, "drive-harddisk-symbolic")
        level.set_title("سطح فشرده‌سازی zstd")
        level.set_subtitle("۳ مانند makepkg؛ ۱۹ فشرده‌تر اما کندتر")
        level.set_value(self.config.compression_level)
        level.connect("notify::value", lambda widget, _p: self._set(
            "compression_level", int(widget.get_value())))
        group.add(level)

        namcap = Adw.SwitchRow(title="اجرای namcap بعد از ساخت")
        _add_icon(namcap, "emblem-ok-symbolic")
        namcap.set_active(self.config.run_namcap)
        namcap.connect("notify::active", lambda widget, _p: self._set(
            "run_namcap", widget.get_active()))
        group.add(namcap)

        docs = Adw.SwitchRow(title="حذف مستندات و man page")
        _add_icon(docs, "text-x-generic-symbolic")
        docs.set_subtitle("کاهش حجم بسته با حذف usr/share/doc و usr/share/man")
        docs.set_active(self.config.exclude_docs)
        docs.connect("notify::active", lambda widget, _p: self._set(
            "exclude_docs", widget.get_active()))
        group.add(docs)
        self.add(group)

    def _build_install(self) -> None:
        group = Adw.PreferencesGroup(
            title="نصب بسته‌ها",
            description="نصب و حذف بسته‌ها از ترمینال داخلی ArchPack انجام می‌شود",
        )

        quiet = Adw.SwitchRow(title="نصب بی‌صدا")
        _add_icon(quiet, "utilities-terminal-symbolic")
        quiet.set_subtitle(
            "اجرای pacman/yay با --noconfirm و نمایش خروجی فقط در صورت خطا")
        quiet.set_active(self.config.quiet_install)
        quiet.connect("notify::active", lambda widget, _p: self._set(
            "quiet_install", widget.get_active()))
        group.add(quiet)

        terminal_row = row("ترمینال داخلی", "اجرای دستورات pacman/yay و پوستهٔ دلخواه")
        _add_icon(terminal_row, "utilities-terminal-symbolic")
        open_button = Gtk.Button(label="باز کردن")
        open_button.set_valign(Gtk.Align.CENTER)
        open_button.connect("clicked", lambda *_: self.window._show_view("terminal"))
        terminal_row.add_suffix(open_button)
        terminal_row.set_activatable_widget(open_button)
        group.add(terminal_row)
        self.add(group)

    def _build_mirrors(self) -> None:
        group = Adw.PreferencesGroup(
            title="مخازن",
            description="انتخاب خودکار یا دستی آینه‌های Arch با Aprepo",
        )
        mirrors_row = row(
            "مدیریت مخازن",
            "بهترین آینه‌ها، تنظیمات Aprepo و ویرایش mirrorlist",
        )
        _add_icon(mirrors_row, "network-server-symbolic")
        button = Gtk.Button(label="مدیریت")
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self.window._show_view("mirrors"))
        mirrors_row.add_suffix(button)
        mirrors_row.set_activatable_widget(button)
        group.add(mirrors_row)
        self.add(group)

    def _build_aur(self) -> None:
        group = Adw.PreferencesGroup(
            title="AUR",
            description="متادیتای رسمی AUR با کش محلی؛ بدون فشار روی RPC",
        )

        enabled = Adw.SwitchRow(title="جست‌وجوی AUR برای وابستگی‌ها و نسخه‌های جایگزین")
        _add_icon(enabled, "system-software-install-symbolic")
        enabled.set_active(self.config.aur_enabled)
        enabled.connect("notify::active", lambda widget, _p: self._set(
            "aur_enabled", widget.get_active()))
        group.add(enabled)

        max_age = Adw.SpinRow.new_with_range(1, 168, 1)
        _add_icon(max_age, "preferences-system-time-symbolic")
        max_age.set_title("حداکثر عمر فهرست AUR (ساعت)")
        max_age.set_subtitle("پس از این مدت، فهرست دوباره دانلود می‌شود")
        max_age.set_value(max(1, self.config.aur_max_age // 3600))
        max_age.connect("notify::value", lambda widget, _p: self._set(
            "aur_max_age", int(widget.get_value()) * 3600))
        group.add(max_age)

        helpers = [tr("خودکار (yay یا paru)"), "yay", "paru", tr("هیچ‌کدام")]
        values = ["auto", "yay", "paru", "none"]
        helper = Adw.ComboRow(title="AUR helper")
        _add_icon(helper, "utilities-terminal-symbolic")
        helper.set_subtitle("برای ساخت بسته‌های AUR در ترمینال")
        helper.set_model(Gtk.StringList.new(helpers))
        try:
            helper.set_selected(values.index(self.config.aur_helper))
        except ValueError:
            helper.set_selected(0)
        helper.connect("notify::selected", lambda widget, _p: self._set(
            "aur_helper", values[widget.get_selected()]))
        group.add(helper)

        index_row = row("فهرست AUR", "برای مشاهدهٔ وضعیت، این صفحه را باز کنید")
        _add_icon(index_row, "network-server-symbolic")
        self.aur_button = Gtk.Button(label="به‌روزرسانی")
        self.aur_button.set_valign(Gtk.Align.CENTER)
        self.aur_button.connect("clicked", lambda *_: self.window.aur_view.refresh_index())
        index_row.add_suffix(self.aur_button)
        index_row.set_activatable_widget(self.aur_button)
        self.aur_status_row = index_row
        group.add(index_row)
        self.add(group)

    def _build_updates(self) -> None:
        group = Adw.PreferencesGroup(
            title="به‌روزرسانی‌ها",
            description="بررسی نسخه‌های جدید در مخازن، AUR و فایل‌های .deb",
        )

        on_start = Adw.SwitchRow(title="بررسی به‌روزرسانی هنگام باز شدن برنامه")
        _add_icon(on_start, "view-refresh-symbolic")
        on_start.set_active(self.config.update_check_on_start)
        on_start.connect("notify::active", lambda widget, _p: self._set(
            "update_check_on_start", widget.get_active()))
        group.add(on_start)

        interval = Adw.SpinRow.new_with_range(10, 1440, 5)
        _add_icon(interval, "preferences-system-time-symbolic")
        interval.set_title("فاصلهٔ بررسی خودکار (دقیقه)")
        interval.set_subtitle("در سرویس پس‌زمینه/Tray اعمال می‌شود")
        interval.set_value(max(10, self.config.update_interval // 60))
        interval.connect("notify::value", lambda widget, _p: self._set(
            "update_interval", int(widget.get_value()) * 60))
        group.add(interval)

        check_now = row("بررسی فوری", "همین حالا مخازن، AUR و پوشه‌های .deb/.rpm بررسی شوند")
        _add_icon(check_now, "system-search-symbolic")
        button = Gtk.Button(label="بررسی")
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self.window.library_view.start_update_check(True))
        check_now.add_suffix(button)
        check_now.set_activatable_widget(button)
        group.add(check_now)

        self.watch_group = Adw.PreferencesGroup(
            title="پوشه‌های پایش .deb",
            description="فایل‌های .deb یا .rpm جدید در این پوشه‌ها شناسایی می‌شوند",
        )
        add_row = row("افزودن پوشه")
        _add_icon(add_row, "folder-new-symbolic")
        add_button = Gtk.Button(icon_name="list-add-symbolic")
        add_button.set_valign(Gtk.Align.CENTER)
        add_button.connect("clicked", lambda *_: self._choose_watch_dir())
        add_row.add_suffix(add_button)
        add_row.set_activatable_widget(add_button)
        self.watch_group.add(add_row)
        self._watch_add_row = add_row
        for directory in self.config.watch_dirs:
            self._append_watch_row(directory)
        self.add(self.watch_group)

    def _build_service(self) -> None:
        group = Adw.PreferencesGroup(
            title="Tray و اعلان‌ها",
            description="آیکون Tray هنگام اجرای ArchPack همیشه فعال است",
        )

        autostart = Adw.SwitchRow(title="اجرای خودکار Tray هنگام ورود به سیستم")
        _add_icon(autostart, "system-log-out-symbolic")
        autostart.set_subtitle("فایل autostart در ~/.config/autostart ساخته می‌شود")
        autostart.set_active(service_manager.autostart_enabled()
                             or self.config.service_autostart)
        autostart.connect("notify::active", self._on_autostart_toggled)
        group.add(autostart)
        self.autostart_switch = autostart

        notify = Adw.SwitchRow(title="اعلان هنگام وجود به‌روزرسانی")
        _add_icon(notify, "dialog-information-symbolic")
        notify.set_active(self.config.notify_updates)
        notify.connect("notify::active", lambda widget, _p: self._set(
            "notify_updates", widget.get_active()))
        group.add(notify)

        log_row = row("گزارش Tray")
        _add_icon(log_row, "text-x-generic-symbolic")
        log_path = Gtk.Label(label=service_manager.LOG_FILE)
        log_path.set_direction(Gtk.TextDirection.LTR)
        log_path.set_xalign(0.0)
        log_path.set_ellipsize(Pango.EllipsizeMode.END)
        log_path.set_max_width_chars(34)
        log_path.add_css_class("mono")
        log_path.set_tooltip_text(service_manager.LOG_FILE)
        log_row.add_suffix(log_path)
        log_button = Gtk.Button(label="نمایش")
        log_button.set_valign(Gtk.Align.CENTER)
        log_button.connect("clicked", lambda *_: self.window.open_uri(
            GLib.filename_to_uri(service_manager.LOG_FILE, None)))
        log_row.add_suffix(log_button)
        log_row.set_activatable_widget(log_button)
        group.add(log_row)
        self.add(group)

    def _build_about(self) -> None:
        from .. import __version__

        group = Adw.PreferencesGroup(title="درباره")
        version_row = row("نسخه")
        _add_icon(version_row, "info-symbolic")
        version_value = Gtk.Label(label=__version__)
        version_value.set_direction(Gtk.TextDirection.LTR)
        version_value.set_xalign(0.0)
        version_value.add_css_class("mono")
        version_row.add_suffix(version_value)
        group.add(version_row)
        python_row = row("پایتون")
        _add_icon(python_row, "utilities-terminal-symbolic")
        python_value = Gtk.Label(label=f"{sys.version_info.major}.{sys.version_info.minor}")
        python_value.set_direction(Gtk.TextDirection.LTR)
        python_value.set_xalign(0.0)
        python_value.add_css_class("mono")
        python_row.add_suffix(python_value)
        group.add(python_row)
        repo = row("مخزن پروژه", "github.com/arsalan-codes/archpack")
        repo.set_activatable(True)
        repo.connect("activated", lambda *_: self.window.open_uri(
            "https://github.com/arsalan-codes/archpack"))
        group.add(repo)
        self.add(group)

    # -------------------------------------------------------------- helpers
    def _set(self, key: str, value) -> None:  # noqa: ANN001
        setattr(self.config, key, value)
        self.config.save()

    def _on_language_changed(self, widget: Adw.ComboRow, _param) -> None:  # noqa: ANN001
        code = "fa" if widget.get_selected() == 0 else "en"
        if code == self.config.language:
            return
        self.window._set_language(code)

    def _index_status_text(self) -> str:
        try:
            from ..core.aur import AurIndex

            stats = AurIndex.quick_stats(self.config.cache_dir)
            if stats:
                age = system.format_age(stats.get("age"))
                return tr(f"{stats['packages']:,} بسته · آخرین به‌روزرسانی {age}")
        except Exception:  # noqa: BLE001
            pass
        return tr("بارگذاری نشده")

    def refresh(self) -> None:
        self.aur_status_row.set_subtitle(tr(self._index_status_text()))
        localize_tree(self)

    def _on_autostart_toggled(self, widget: Gtk.SwitchRow, _param) -> None:  # noqa: ANN001
        enabled = widget.get_active()
        self.config.service_autostart = enabled
        self.config.save()
        if enabled:
            service_manager.enable_autostart()
        else:
            service_manager.disable_autostart()

    def _choose_output(self, action_row: Adw.ActionRow) -> None:
        dialog = Gtk.FileDialog(title=tr("پوشهٔ خروجی"))
        dialog.select_folder(self.window, None, self._on_output_chosen, action_row)

    def _on_output_chosen(self, dialog: Gtk.FileDialog, result, action_row) -> None:  # noqa: ANN001
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None and folder.get_path():
            self.config.output_dir = folder.get_path()
            self.config.save()
            if hasattr(self, "output_path_label"):
                self.output_path_label.set_text(self.config.output_dir)
                self.output_path_label.set_tooltip_text(self.config.output_dir)

    def _choose_watch_dir(self) -> None:
        dialog = Gtk.FileDialog(title=tr("پوشهٔ پایش .deb/.rpm"))
        dialog.select_folder(self.window, None, self._on_watch_dir_chosen)

    def _on_watch_dir_chosen(self, dialog: Gtk.FileDialog, result) -> None:  # noqa: ANN001
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is None or not folder.get_path():
            return
        path = folder.get_path()
        if path in self.config.watch_dirs:
            return
        self.config.watch_dirs.append(path)
        self.config.save()
        self._append_watch_row(path)
        self.window.toast(tr("پوشه به فهرست پایش اضافه شد"))

    def _append_watch_row(self, path: str) -> None:
        action_row = row(os.path.basename(path) or path, path)
        remove = Gtk.Button(icon_name="user-trash-symbolic")
        remove.set_valign(Gtk.Align.CENTER)
        remove.add_css_class("flat")
        remove.connect("clicked", lambda *_: self._remove_watch_dir(path, action_row))
        action_row.add_suffix(remove)
        self.watch_group.add(action_row)
        self._watch_rows.append(action_row)

    def _remove_watch_dir(self, path: str, action_row: Adw.ActionRow) -> None:
        if path in self.config.watch_dirs:
            self.config.watch_dirs.remove(path)
            self.config.save()
        self.watch_group.remove(action_row)
        if action_row in self._watch_rows:
            self._watch_rows.remove(action_row)
