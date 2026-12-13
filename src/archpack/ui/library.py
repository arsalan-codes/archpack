"""Library page: converted .deb packages, install state and updates."""

from __future__ import annotations

import os
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ..core import pkgmgr, system  # noqa: E402
from ..core.registry import Library, LibraryEntry  # noqa: E402
from ..core.updates import UpdateEntry, UpdateReport, check_updates  # noqa: E402
from ..i18n import tr  # noqa: E402
from .widgets import (  # noqa: E402
    Debouncer, badge, chip, clear, confirm_dialog, empty_state, error_dialog,
    fmt_size, localize_tree, metric_card, package_icon, page_heading, row,
    run_async,
)

_SOURCE_LABEL = {"repo": "مخزن", "aur": "AUR", "deb": "فایل"}


class LibraryView(Gtk.Box):
    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.config = window.config
        self.library = Library(self.config.library_path)
        self.report: UpdateReport | None = UpdateReport.load(self.config.cache_dir)
        self._updates: dict[str, UpdateEntry] = {}
        self._checking = False
        self._query = ""
        self._build()
        self._apply_report()
        self._populate()
        localize_tree(self)

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.set_margin_top(22)
        header.set_margin_bottom(8)
        header.set_margin_start(24)
        header.set_margin_end(24)
        header.append(page_heading(
            "کتابخانه",
            "بسته‌های تبدیل‌شده، وضعیت نصب و به‌روزرسانی آن‌ها",
        ))

        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        header.append(self.spinner)

        self.check_button = Gtk.Button()
        self.check_button.add_css_class("suggested-action")
        self.check_button.add_css_class("pill")
        check_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        check_box.append(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        self.check_label = Gtk.Label(label=tr("بررسی به‌روزرسانی"))
        check_box.append(self.check_label)
        self.check_button.set_child(check_box)
        self.check_button.connect("clicked", lambda *_: self.start_update_check(force=True))
        header.append(self.check_button)

        add_menu = Gtk.MenuButton(icon_name="view-more-symbolic")
        add_menu.add_css_class("flat")
        add_menu.set_tooltip_text("افزودن بسته به کتابخانه")
        popover = Gtk.Popover()
        popover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        popover_box.set_margin_top(6)
        popover_box.set_margin_bottom(6)
        popover_box.set_margin_start(6)
        popover_box.set_margin_end(6)

        def menu_item(label: str, callback) -> None:  # noqa: ANN001
            button = Gtk.Button(label=label)
            button.add_css_class("flat")
            button.set_halign(Gtk.Align.FILL)
            button.connect("clicked", lambda *_: (popover.popdown(), callback()))
            popover_box.append(button)

        menu_item("افزودن از پوشهٔ خروجی", lambda: self._adopt(self.config.output_dir))
        menu_item("افزودن از پوشهٔ دیگر…", self._adopt_dialog)
        menu_item("باز کردن پوشهٔ خروجی", self._open_output_dir)
        popover.set_child(popover_box)
        add_menu.set_popover(popover)
        header.append(add_menu)
        self.append(header)

        metrics = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        metrics.set_margin_start(24)
        metrics.set_margin_end(24)
        metrics.set_margin_bottom(6)
        total_card, self.summary_total = metric_card(
            "کل بسته‌ها", "0", "package-x-generic-symbolic")
        installed_card, self.summary_installed = metric_card(
            "نصب‌شده", "0", "object-select-symbolic")
        updates_card, self.summary_updates = metric_card(
            "به‌روزرسانی", "0", "software-update-available-symbolic")
        for card in (total_card, installed_card, updates_card):
            metrics.append(card)
        self.append(metrics)

        self.summary_checked = Gtk.Label(xalign=0)
        self.summary_checked.add_css_class("app-subtitle")
        self.summary_checked.set_margin_start(26)
        self.summary_checked.set_margin_end(26)
        self.summary_checked.set_margin_bottom(10)
        self.append(self.summary_checked)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.set_margin_start(24)
        toolbar.set_margin_end(24)
        toolbar.set_margin_bottom(8)
        self._debouncer = Debouncer(160)
        self.search = Gtk.SearchEntry()
        self.search.set_hexpand(True)
        self.search.set_placeholder_text("جست‌وجو بر اساس نام، نسخه یا توضیحات…")
        self.search.connect(
            "search-changed", lambda *_: self._debouncer.run(self._on_search))
        toolbar.append(self.search)

        self.filter_dropdown = Gtk.DropDown.new_from_strings(
            [tr("همه"), tr("نصب‌شده"), tr("به‌روزرسانی"), tr("نصب‌نشده")])
        self.filter_dropdown.set_selected(0)
        self.filter_dropdown.set_tooltip_text("فیلتر کتابخانه")
        self.filter_dropdown.connect("notify::selected", lambda *_: self._populate())
        toolbar.append(self.filter_dropdown)
        self.append(toolbar)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_margin_bottom(18)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.add_css_class("arch-list")
        self.listbox.set_valign(Gtk.Align.START)
        clamp.set_child(self.listbox)
        scroll.set_child(clamp)
        self.append(scroll)

    # ------------------------------------------------------------- state
    def _apply_report(self) -> None:
        if self.report is None:
            self.report = UpdateReport.load(self.config.cache_dir)
        self._updates = self.report.by_name() if self.report else {}
        self._update_summary()

    def _update_summary(self) -> None:
        total = len(self.library)
        installed = sum(1 for entry in self.library.all() if entry.installed)
        updates = sum(1 for entry in self._updates.values() if entry.has_update)
        self.summary_total.set_text(str(total))
        self.summary_installed.set_text(str(installed))
        self.summary_updates.set_text(str(updates))
        self.summary_updates.remove_css_class("status-warn")
        self.summary_updates.remove_css_class("status-ok")
        self.summary_updates.add_css_class("status-warn" if updates else "status-ok")
        if self.report and self.report.checked_at:
            age = system.format_age(time.time() - self.report.checked_at)
            self.summary_checked.set_text(tr(f"آخرین بررسی: {age}"))
        else:
            self.summary_checked.set_text(tr("هنوز بررسی نشده"))
        localize_tree(self)

    # ------------------------------------------------------------ populate
    def on_shown(self) -> None:
        self.library.load()
        self.refresh()
        stale = (self.report is None or not self.report.checked_at
                 or time.time() - self.report.checked_at > max(300, self.config.update_interval))
        if stale and not self._checking:
            self.start_update_check()

    def refresh(self, reload_library: bool = False) -> None:
        if reload_library:
            self.library.load()
        else:
            try:
                self.library.refresh_installed()
            except Exception:  # noqa: BLE001
                pass
        self._populate()
        self._update_summary()

    def _on_search(self) -> None:
        self._query = self.search.get_text().strip().lower()
        self._populate()

    def _populate(self) -> None:
        clear(self.listbox)
        entries = self.library.all()
        mode = self.filter_dropdown.get_selected() if hasattr(self, "filter_dropdown") else 0
        if mode == 1:
            entries = [entry for entry in entries if entry.installed]
        elif mode == 2:
            entries = [
                entry for entry in entries
                if (self._updates.get(entry.name) is not None
                    and self._updates[entry.name].has_update)
            ]
        elif mode == 3:
            entries = [entry for entry in entries if not entry.installed]
        if self._query:
            entries = [
                entry for entry in entries
                if self._query in entry.name.lower()
                or self._query in entry.description.lower()
                or self._query in entry.deb_version.lower()
            ]
        if not entries:
            if len(self.library) == 0:
                self.listbox.append(empty_state(
                    "package-x-generic-symbolic",
                    "کتابخانه خالی است",
                    "یک .deb یا .rpm تبدیل کنید، یا بسته‌های ساخته‌شده را از پوشهٔ خروجی وارد کنید.",
                    "افزودن از پوشهٔ خروجی",
                    lambda: self._adopt(self.config.output_dir),
                ))
            else:
                self.listbox.append(empty_state(
                    "system-search-symbolic",
                    "نتیجه‌ای پیدا نشد",
                    "عبارت جست‌وجو یا فیلتر را تغییر دهید.",
                ))
            return
        for entry in entries:
            self.listbox.append(self._make_row(entry))

    def _make_row(self, entry: LibraryEntry) -> Adw.ActionRow:
        update = self._updates.get(entry.name)
        parts: list[str] = []
        if entry.installed:
            parts.append(tr(f"نصب‌شده {entry.installed_version}"))
        elif entry.package_path:
            parts.append(tr("ساخته شده — نصب نشده"))
        else:
            parts.append(tr("واردشده به کتابخانه"))
        if entry.deb_version:
            parts.append(entry.deb_version)
        if entry.vendored:
            parts.append(tr(f"{len(entry.vendored)} کتابخانه‌ٔ vendored"))
        if entry.score:
            parts.append(tr(f"سازگاری {entry.score}"))

        action_row = row(entry.name, " · ".join(parts))
        action_row.set_title_selectable(True)
        action_row.add_prefix(package_icon(entry.icon, 36))
        action_row.set_activatable(True)
        action_row.connect("activated", lambda *_: self._details(entry))

        suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        suffix.set_valign(Gtk.Align.CENTER)

        if update is not None and update.has_update:
            source = tr(_SOURCE_LABEL.get(update.source, update.source))
            suffix.append(badge(f"{update.latest_version} · {source}", "update"))
            update_button = Gtk.Button(label="به‌روزرسانی")
            update_button.add_css_class("suggested-action")
            update_button.add_css_class("compact")
            update_button.connect("clicked", lambda *_: self._update(entry, update))
            suffix.append(update_button)
        elif entry.installed:
            suffix.append(badge("به‌روز", "ok"))
        else:
            suffix.append(badge("نصب‌نشده", "muted"))

        suffix.append(chip(entry.format.upper(), f"chip-{entry.format}"))

        actions = Gtk.MenuButton(icon_name="view-more-symbolic")
        actions.add_css_class("flat")
        actions.set_tooltip_text("عملیات")
        actions.set_popover(self._row_popover(entry))
        suffix.append(actions)
        action_row.add_suffix(suffix)
        return action_row

    def _row_popover(self, entry: LibraryEntry) -> Gtk.Popover:
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        def add(label: str, callback, sensitive: bool = True) -> None:  # noqa: ANN001
            button = Gtk.Button(label=label)
            button.add_css_class("flat")
            button.set_sensitive(sensitive)
            button.set_halign(Gtk.Align.FILL)
            button.connect("clicked", lambda *_: (popover.popdown(), callback()))
            box.append(button)

        add("جزئیات بسته", lambda: self._details(entry))
        add("نصب با pacman", lambda: self._install_entry(entry),
            bool(entry.package_path and os.path.isfile(entry.package_path)))
        add("نمایش فایل بسته", lambda: self._reveal(entry),
            bool(entry.package_path and os.path.isfile(entry.package_path)))
        add("حذف از سیستم", lambda: self._remove_entry(entry), entry.installed)
        add("حذف از کتابخانه", lambda: self._forget(entry))
        popover.set_child(box)
        return popover

    # ------------------------------------------------------------ actions
    def _details(self, entry: LibraryEntry) -> None:
        update = self._updates.get(entry.name)
        lines = [
            f"{tr('نام بسته')}: {entry.name}",
            f"{tr('فرمت اصلی')}: {'RPM' if entry.format == 'rpm' else 'Debian (.deb)'}",
            f"{tr('نسخهٔ Arch')}: {entry.installed_version or entry.package_version or '—'}",
            f"{tr('نسخهٔ Debian')}: {entry.deb_version or '—'}",
            f"{tr('منبع اصلی')}: {entry.deb_path or '—'}",
            f"{tr('فایل ساخته‌شده')}: {entry.package_path or '—'}",
            f"{tr('حجم بسته')}: {fmt_size(entry.package_size)}",
            f"{tr('تعداد فایل')}: {entry.file_count}",
            f"{tr('سازگاری')}: {entry.score or '—'}",
            f"{tr('تاریخ ساخت')}: {_fmt_time(entry.built_at)}",
            f"{tr('تاریخ نصب')}: {_fmt_time(entry.installed_at)}",
        ]
        if entry.vendored:
            lines.append(tr("کتابخانه‌های داخل بسته") + ": " + ", ".join(entry.vendored))
        if entry.repo_name:
            lines.append(f"{tr('معادل مخزن')}: {entry.repo_name} {entry.repo_version or ''}")
        if entry.aur_name:
            lines.append(f"{tr('معادل AUR')}: {entry.aur_name}")
        if update is not None:
            lines.append(f"{tr('وضعیت')}: {tr(update.detail)}")
        if entry.deb_sha256:
            lines.append(f"sha256 (deb): {entry.deb_sha256[:32]}…")
        dialog = Adw.AlertDialog(heading=entry.name, body="\n".join(lines))
        dialog.add_response("close", tr("بستن"))
        if entry.package_path and os.path.isfile(entry.package_path):
            dialog.add_response("copy", tr("کپی مسیر"))
            dialog.connect("response", self._copy_response, entry.package_path)
        dialog.present(self.window)

    def _copy_response(self, _dialog, response: str, path: str) -> None:
        if response == "copy":
            self.window.copy_text(path)
            self.window.toast("مسیر کپی شد")

    def _reveal(self, entry: LibraryEntry) -> None:
        if not entry.package_path:
            return
        folder = os.path.dirname(entry.package_path)
        self.window.open_uri(GLib.filename_to_uri(folder, None))

    def _install_entry(self, entry: LibraryEntry) -> None:
        if not entry.package_path or not os.path.isfile(entry.package_path):
            self.window.toast("فایل بسته پیدا نشد")
            return
        quiet = self.window._quiet_capable()
        argv = pkgmgr.install_file_argv(entry.package_path, quiet=quiet)

        def done(code: int) -> None:
            if code == 0:
                self.library.mark_installed(entry.name)
                self.refresh()
                self.window.toast(f"{entry.name} نصب شد")

        self.window.run_terminal(
            "نصب بستهٔ تبدیل‌شده", argv, done, show=not quiet)

    def _remove_entry(self, entry: LibraryEntry) -> None:
        def confirm() -> None:
            quiet = self.window._quiet_capable()
            argv = pkgmgr.remove_argv([entry.name], quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.library.mark_removed(entry.name)
                    self.refresh()
                    self.window.toast(f"{entry.name} حذف شد")

            self.window.run_terminal(
                "حذف بسته از سیستم", argv, done, show=not quiet)

        confirm_dialog(
            self.window, tr("حذف بسته از سیستم"),
            tr(f"بستهٔ {entry.name} و فایل‌های آن با pacman -Rns حذف شود؟"),
            tr("حذف کن"), confirm,
        )

    def _forget(self, entry: LibraryEntry) -> None:
        self.library.remove(entry.name)
        self._populate()
        self._update_summary()
        self.window.toast(f"{entry.name} از کتابخانه حذف شد")

    def _update(self, entry: LibraryEntry, update: UpdateEntry) -> None:
        if update.source == "deb" and update.deb_path:
            self.window.open_source(update.deb_path)
            return
        if update.source not in ("repo", "aur"):
            return
        name = update.aur_name if update.source == "aur" else (update.repo_name or entry.name)
        if not name:
            return
        kind = "AUR" if update.source == "aur" else tr("مخزن رسمی")
        body = (
            tr(f"{name} نسخهٔ {update.latest_version} از {kind} نصب شود؟\n\n")
            + tr(f"بستهٔ تبدیل‌شدهٔ فعلی ({entry.name} {entry.installed_version}) ")
            + tr("ممکن است جایگزین یا حذف شود.")
        )

        def confirm() -> None:
            quiet = self.window._quiet_capable()
            argv = pkgmgr.install_argv(
                [name], update.source, self.config.helper_name(), quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self._schedule_reconcile(30)

            self.window.run_terminal(
                f"به‌روزرسانی {name}", argv, done,
                show=(update.source == "aur" or not quiet),
            )

        confirm_dialog(self.window, tr("به‌روزرسانی بسته"), body, tr("نصب"), confirm)

    def _adopt_dialog(self) -> None:
        dialog = Gtk.FileDialog(title=tr("پوشهٔ بسته‌های .pkg.tar.zst"))
        dialog.select_folder(self.window, None, self._on_adopt_folder)

    def _on_adopt_folder(self, dialog: Gtk.FileDialog, result) -> None:  # noqa: ANN001
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None and folder.get_path():
            self._adopt(folder.get_path())

    def _adopt(self, directory: str) -> None:
        if not directory:
            return
        self.window.toast(f"در حال خواندن {directory}…")

        def work():
            return self.library.adopt_directory(directory)

        def done(added) -> None:  # noqa: ANN001
            self.refresh()
            self.window.toast(
                tr(f"{len(added)} بسته به کتابخانه اضافه شد") if added
                else tr("بستهٔ جدیدی پیدا نشد")
            )

        run_async(work, done, lambda exc: error_dialog(
            self.window, tr("خواندن پوشه ناموفق بود"), tr(str(exc))))

    # ------------------------------------------------------------ updates
    def start_update_check(self, force: bool = False) -> None:
        if self._checking:
            return
        self._checking = True
        self.spinner.start()
        self.check_button.set_sensitive(False)
        self.check_label.set_text(tr("در حال بررسی…"))

        def work():
            return check_updates(self.library, self.config, deep=force)

        def done(report) -> None:  # noqa: ANN001
            self._checking = False
            self.spinner.stop()
            self.check_button.set_sensitive(True)
            self.check_label.set_text(tr("بررسی به‌روزرسانی"))
            self.report = report
            self._apply_report()
            self.refresh()
            self.window.set_update_badge(report.update_count)
            if report.update_count:
                self.window.toast(f"{report.update_count} به‌روزرسانی موجود است")
            else:
                self.window.toast("همهٔ بسته‌ها به‌روز هستند")

        def failed(exc) -> None:  # noqa: ANN001
            self._checking = False
            self.spinner.stop()
            self.check_button.set_sensitive(True)
            self.check_label.set_text(tr("بررسی به‌روزرسانی"))
            error_dialog(self.window, tr("بررسی به‌روزرسانی ناموفق بود"), tr(str(exc)))

        run_async(work, done, failed)

    def _schedule_reconcile(self, seconds: int = 60) -> None:
        GLib.timeout_add_seconds(seconds, self._reconcile_once)

    def _reconcile_once(self) -> bool:
        self.refresh()
        return False

    def adopt_output_dir(self) -> None:
        self._adopt(self.config.output_dir)

    def _open_output_dir(self) -> None:
        if os.path.isdir(self.config.output_dir):
            self.window.open_uri(GLib.filename_to_uri(self.config.output_dir, None))
        else:
            self.window.toast("پوشهٔ خروجی وجود ندارد")


def _fmt_time(timestamp: float) -> str:
    if not timestamp:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))
