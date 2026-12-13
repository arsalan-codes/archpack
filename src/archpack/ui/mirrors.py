"""Mirror management page powered by Aprepo (built into ArchPack)."""

from __future__ import annotations

import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk, Pango  # noqa: E402

from .. import i18n  # noqa: E402
from ..core import aprepo, pkgmgr, system  # noqa: E402
from ..i18n import tr  # noqa: E402
from .widgets import (  # noqa: E402
    confirm_dialog, error_dialog, localize_tree, row, run_async,
)

_SORT_LABELS = {
    "rate": "سرعت دانلود",
    "delay": "کمترین تأخیر",
    "score": "بهترین امتیاز",
    "age": "تازه‌ترین",
    "country": "کشور",
}


def _country_labels() -> tuple[list[str], list[str]]:
    labels = [tr("همه کشورها")]
    for code, fa, en in aprepo.COUNTRIES:
        label = fa if i18n.LANGUAGE == "fa" else en
        labels.append(f"{label} ({code})")
    codes = [""] + [code for code, _fa, _en in aprepo.COUNTRIES]
    return labels, codes


class MirrorsView(Adw.PreferencesPage):
    """Automatic and manual Arch mirror selection using Aprepo."""

    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__()
        self.window = window
        self.config = window.config
        self._updates: list[system.SystemUpdate] = []
        self._update_rows: list[Adw.ActionRow] = []
        self._updates_request = 0
        self._build()
        self.refresh()
        self.refresh_updates()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        self._build_status()
        self._build_official()
        self._build_auto()
        self._build_manual()
        self._build_edit()
        localize_tree(self)

    def _build_status(self) -> None:
        group = Adw.PreferencesGroup(
            title="وضعیت مخازن",
            description="Aprepo موتور داخلی ArchPack برای انتخاب آینه‌ها است",
        )

        engine_row = row(
            "Aprepo", "موتور داخلی و آماده — بدون نیاز به ابزار بیرونی")
        image = Gtk.Image.new_from_icon_name("system-run-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.75)
        engine_row.add_prefix(image)
        chip = Gtk.Label(label=tr("داخلی"))
        chip.add_css_class("chip")
        chip.add_css_class("chip-accent")
        chip.set_valign(Gtk.Align.CENTER)
        engine_row.add_suffix(chip)
        group.add(engine_row)

        self.mirrors_row = row("آینه‌های فعال")
        image = Gtk.Image.new_from_icon_name("network-server-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        self.mirrors_row.add_prefix(image)
        group.add(self.mirrors_row)

        self.path_row = row("مسیر mirrorlist")
        image = Gtk.Image.new_from_icon_name("text-x-generic-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        self.path_row.add_prefix(image)
        self.path_label = Gtk.Label(label=aprepo.MIRRORLIST)
        self.path_label.set_direction(Gtk.TextDirection.LTR)
        self.path_label.set_xalign(0.0)
        self.path_label.add_css_class("mono")
        self.path_label.add_css_class("app-subtitle")
        self.path_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.path_label.set_max_width_chars(42)
        self.path_row.add_suffix(self.path_label)
        group.add(self.path_row)

        self.backup_row = row("نسخهٔ پشتیبان")
        image = Gtk.Image.new_from_icon_name("document-save-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        self.backup_row.add_prefix(image)
        self.restore_button = Gtk.Button(label=tr("بازگردانی"))
        self.restore_button.set_valign(Gtk.Align.CENTER)
        self.restore_button.connect("clicked", lambda *_: self._restore())
        self.backup_row.add_suffix(self.restore_button)
        self.backup_row.set_activatable_widget(self.restore_button)
        group.add(self.backup_row)
        self.add(group)

    def _build_official(self) -> None:
        group = Adw.PreferencesGroup(
            title="مخازن رسمی",
            description="فهرست بسته‌های core، extra و multilib را از آینه‌های فعال تازه کنید",
        )
        sync_row = row(
            "فهرست بسته‌های مخازن",
            "دریافت فهرست تازه با pacman -Sy — بسته‌های نصب‌شده ارتقا نمی‌یابند",
        )
        image = Gtk.Image.new_from_icon_name("software-update-available-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        sync_row.add_prefix(image)
        self.sync_button = Gtk.Button(label=tr("به‌روزرسانی فهرست"))
        self.sync_button.add_css_class("suggested-action")
        self.sync_button.add_css_class("pill")
        self.sync_button.set_valign(Gtk.Align.CENTER)
        self.sync_button.set_tooltip_text(
            tr("به‌روزرسانی فهرست بسته‌های مخازن رسمی با pacman -Sy"))
        self.sync_button.connect("clicked", lambda *_: self._sync_repositories())
        sync_row.add_suffix(self.sync_button)
        sync_row.set_activatable_widget(self.sync_button)
        group.add(sync_row)

        self.updates_expander = Adw.ExpanderRow(
            title="به‌روزرسانی‌های موجود",
            subtitle=tr("در حال بررسی…"),
        )
        self.updates_expander.set_enable_expansion(False)
        image = Gtk.Image.new_from_icon_name("software-update-available-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        self.updates_expander.add_prefix(image)
        self.updates_reload = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.updates_reload.add_css_class("flat")
        self.updates_reload.set_valign(Gtk.Align.CENTER)
        self.updates_reload.set_tooltip_text(tr("بررسی دوباره"))
        self.updates_reload.connect("clicked", lambda *_: self.refresh_updates())
        self.updates_expander.add_suffix(self.updates_reload)
        group.add(self.updates_expander)
        self.add(group)

    def _build_auto(self) -> None:
        group = Adw.PreferencesGroup(
            title="انتخاب خودکار",
            description="Aprepo آینه‌های تازه را دانلود و بر اساس سرعت واقعی رتبه‌بندی می‌کند",
        )
        auto_row = row(
            "بهترین مخازن",
            "۱۰ آینهٔ تازه با HTTPS، تست سرعت زنده و مرتب‌سازی نزولی",
        )
        image = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        auto_row.add_prefix(image)
        self.auto_button = Gtk.Button(label=tr("اعمال"))
        self.auto_button.add_css_class("suggested-action")
        self.auto_button.add_css_class("pill")
        self.auto_button.set_valign(Gtk.Align.CENTER)
        self.auto_button.connect("clicked", lambda *_: self._apply_auto())
        auto_row.add_suffix(self.auto_button)
        auto_row.set_activatable_widget(self.auto_button)
        group.add(auto_row)
        self.add(group)

    def _build_manual(self) -> None:
        group = Adw.PreferencesGroup(
            title="انتخاب دستی",
            description="کشور، پروتکل، معیار رتبه‌بندی و تعداد آینه‌ها را خودتان تعیین کنید",
        )

        labels, self.country_codes = _country_labels()
        country = Adw.ComboRow(title=tr("کشور"))
        image = Gtk.Image.new_from_icon_name("mark-location-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        country.add_prefix(image)
        country.set_model(Gtk.StringList.new(labels))
        try:
            country.set_selected(self.country_codes.index(self.config.mirror_country))
        except ValueError:
            country.set_selected(0)
        if hasattr(country, "set_enable_search"):
            country.set_enable_search(True)
        country.connect("notify::selected", self._on_country)
        group.add(country)

        self.protocol_values = list(aprepo.PROTOCOLS)
        protocol = Adw.ComboRow(title=tr("پروتکل"))
        image = Gtk.Image.new_from_icon_name("network-transmit-receive-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        protocol.add_prefix(image)
        protocol.set_model(Gtk.StringList.new(["HTTPS", "HTTP", "FTP", "RSYNC"]))
        try:
            protocol.set_selected(self.protocol_values.index(self.config.mirror_protocol))
        except ValueError:
            protocol.set_selected(0)
        protocol.connect("notify::selected", lambda widget, _p: self._set(
            "mirror_protocol", self.protocol_values[widget.get_selected()]))
        group.add(protocol)

        self.sort_values = list(aprepo.SORTS)
        sort = Adw.ComboRow(title=tr("مرتب‌سازی"))
        image = Gtk.Image.new_from_icon_name("view-sort-descending-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        sort.add_prefix(image)
        sort.set_model(Gtk.StringList.new(
            [tr(_SORT_LABELS[value]) for value in self.sort_values]))
        try:
            sort.set_selected(self.sort_values.index(self.config.mirror_sort))
        except ValueError:
            sort.set_selected(0)
        sort.connect("notify::selected", lambda widget, _p: self._set(
            "mirror_sort", self.sort_values[widget.get_selected()]))
        group.add(sort)

        number = Adw.SpinRow.new_with_range(1, 100, 1)
        image = Gtk.Image.new_from_icon_name("view-list-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        number.add_prefix(image)
        number.set_title(tr("تعداد آینه‌ها"))
        number.set_subtitle(tr("بیشترین تعداد خطوط Server در فایل نهایی"))
        number.set_value(max(1, min(100, self.config.mirror_number)))
        number.connect("notify::value", lambda widget, _p: self._set(
            "mirror_number", int(widget.get_value())))
        group.add(number)

        latest = Adw.SpinRow.new_with_range(1, 168, 1)
        image = Gtk.Image.new_from_icon_name("preferences-system-time-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        latest.add_prefix(image)
        latest.set_title(tr("حداکثر عمر همگام‌سازی (ساعت)"))
        latest.set_subtitle(tr("فقط آینه‌هایی که در این بازه همگام شده‌اند"))
        latest.set_value(max(1, min(168, self.config.mirror_latest)))
        latest.connect("notify::value", lambda widget, _p: self._set(
            "mirror_latest", int(widget.get_value())))
        group.add(latest)

        rate = Adw.SwitchRow(title="تست سرعت زنده")
        image = Gtk.Image.new_from_icon_name("network-cellular-4g-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        rate.add_prefix(image)
        rate.set_subtitle("دانلود نمونه از هر آینه برای رتبه‌بندی دقیق؛ کمی کندتر است")
        rate.set_active(self.config.mirror_rate)
        rate.connect("notify::active", lambda widget, _p: self._set(
            "mirror_rate", widget.get_active()))
        group.add(rate)

        apply_row = row(
            "اعمال تنظیمات",
            "پشتیبان‌گیری خودکار و بازنویسی /etc/pacman.d/mirrorlist",
        )
        image = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        apply_row.add_prefix(image)
        self.manual_button = Gtk.Button(label=tr("اعمال تنظیمات"))
        self.manual_button.add_css_class("suggested-action")
        self.manual_button.add_css_class("pill")
        self.manual_button.set_valign(Gtk.Align.CENTER)
        self.manual_button.connect("clicked", lambda *_: self._apply_manual())
        apply_row.add_suffix(self.manual_button)
        apply_row.set_activatable_widget(self.manual_button)
        group.add(apply_row)
        self.add(group)

    def _build_edit(self) -> None:
        group = Adw.PreferencesGroup(
            title="ویرایش دستی فایل",
            description="فایل mirrorlist را مستقیم تغییر دهید یا نسخهٔ پشتیبان را برگردانید",
        )
        edit_row = row(
            "ویرایش mirrorlist",
            "متن فایل را ویرایش کنید؛ تغییرات با یک تأیید polkit ذخیره می‌شوند",
        )
        image = Gtk.Image.new_from_icon_name("text-editor-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        edit_row.add_prefix(image)
        edit_button = Gtk.Button(label=tr("ویرایش"))
        edit_button.set_valign(Gtk.Align.CENTER)
        edit_button.connect("clicked", lambda *_: self._edit())
        edit_row.add_suffix(edit_button)
        edit_row.set_activatable_widget(edit_button)
        group.add(edit_row)
        self.add(group)

    # --------------------------------------------------------------- state
    def _set(self, name: str, value) -> None:  # noqa: ANN001
        setattr(self.config, name, value)
        self.config.save()

    def on_shown(self) -> None:
        self.refresh()
        self.refresh_updates()

    def refresh(self) -> None:
        count = aprepo.current_mirror_count()
        self.mirrors_row.set_subtitle(
            tr(f"{count} آینه فعال") if count else tr("هیچ آینه‌ای فعال نیست"))
        backup = aprepo.backup_exists()
        self.restore_button.set_sensitive(backup)
        self.backup_row.set_subtitle(
            tr("موجود — نسخهٔ قبل از تغییرات ArchPack") if backup
            else tr("وجود ندارد"))

    # ------------------------------------------------------------- actions
    def _on_country(self, widget, _param) -> None:  # noqa: ANN001
        index = widget.get_selected()
        if 0 <= index < len(self.country_codes):
            self._set("mirror_country", self.country_codes[index])

    def _apply_auto(self) -> None:
        self._confirm_apply(
            aprepo.automatic_options(), tr("انتخاب خودکار بهترین مخازن"))

    def _apply_manual(self) -> None:
        self._confirm_apply(self._manual_options(), tr("اعمال تنظیمات مخازن"))

    def _manual_options(self) -> aprepo.AprepoOptions:
        return aprepo.AprepoOptions(
            country=self.config.mirror_country,
            protocol=self.config.mirror_protocol,
            sort=self.config.mirror_sort,
            number=self.config.mirror_number,
            latest=self.config.mirror_latest,
            rate=self.config.mirror_rate,
        )

    def _confirm_apply(self, options: aprepo.AprepoOptions,
                       heading: str) -> None:
        body = tr(
            "فایل فعلی mirrorlist یک بار در "
            "/etc/pacman.d/mirrorlist.archpack.bak پشتیبان‌گیری می‌شود. "
            "ادامه می‌دهید؟"
        )

        def apply() -> None:
            quiet = self.window._quiet_capable()
            argv = aprepo.apply_argv(options, quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.refresh()

            self.window.run_terminal(
                "به‌روزرسانی مخازن", argv, done, show=True)

        confirm_dialog(self.window, heading, body, tr("اعمال"), apply)

    def _sync_repositories(self) -> None:
        quiet = self.window._quiet_capable()
        argv = pkgmgr.sync_repos_argv(quiet=quiet)

        def done(code: int) -> None:
            if code == 0:
                self.refresh()
                self.refresh_updates()

        self.window.run_terminal(
            "به‌روزرسانی فهرست مخازن", argv, done, show=not quiet,
            success_message=tr("پایگاه‌داده‌های مخازن با موفقیت به‌روز شد"),
        )

    def refresh_updates(self) -> None:
        """Reload the official packages that have a newer repository version."""
        self._updates_request += 1
        request = self._updates_request
        self.updates_reload.set_sensitive(False)
        self.updates_expander.set_subtitle(tr("در حال بررسی…"))

        def work() -> list[system.SystemUpdate]:
            return system.upgradable_packages()

        def done(updates: list[system.SystemUpdate]) -> None:
            if request != self._updates_request:
                return
            self.updates_reload.set_sensitive(True)
            self._render_updates(updates)

        def failed(_exc) -> None:  # noqa: ANN001
            if request != self._updates_request:
                return
            self.updates_reload.set_sensitive(True)
            self.updates_expander.set_subtitle(
                tr("خواندن فهرست به‌روزرسانی‌ها ناموفق بود"))

        run_async(work, done, failed)

    def _render_updates(self, updates: list[system.SystemUpdate]) -> None:
        for update_row in self._update_rows:
            self.updates_expander.remove(update_row)
        self._update_rows.clear()
        self._updates = updates
        self.window.set_system_updates(len(updates))

        if not updates:
            self.updates_expander.set_enable_expansion(False)
            self.updates_expander.set_expanded(False)
            self.updates_expander.set_subtitle(
                tr("همهٔ بسته‌های رسمی به‌روز هستند"))
            return

        self.updates_expander.set_enable_expansion(True)
        self.updates_expander.set_subtitle(tr(
            f"{len(updates)} بسته قابل به‌روزرسانی — برای مشاهده باز کنید"))

        def add(update_row: Adw.ActionRow) -> None:
            self.updates_expander.add_row(update_row)
            self._update_rows.append(update_row)

        update_all = row("به‌روزرسانی همهٔ بسته‌های رسمی", "pacman -Syu")
        button = Gtk.Button(label=tr("به‌روزرسانی همه"))
        button.add_css_class("suggested-action")
        button.add_css_class("pill")
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_: self._update_official())
        update_all.add_suffix(button)
        update_all.set_activatable_widget(button)
        add(update_all)

        for update in updates:
            item = row(
                update.name,
                f"{update.installed_version} → {update.latest_version}",
            )
            item.set_title_selectable(True)
            image = Gtk.Image.new_from_icon_name(
                "package-x-generic-symbolic")
            image.set_pixel_size(16)
            image.set_opacity(0.7)
            item.add_prefix(image)
            add(item)

    def _update_official(self) -> None:
        count = len(self._updates)
        if not count:
            return

        def confirm() -> None:
            quiet = self.window._quiet_capable()
            argv = pkgmgr.upgrade_system_argv(quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.refresh()
                    self.refresh_updates()

            self.window.run_terminal(
                "به‌روزرسانی بسته‌های رسمی", argv, done, show=not quiet,
                success_message=tr("بسته‌های رسمی به‌روز شدند"),
            )

        confirm_dialog(
            self.window, tr("به‌روزرسانی بسته‌های رسمی"),
            tr(f"{count} بستهٔ رسمی با pacman -Syu به‌روزرسانی شوند؟"),
            tr("به‌روزرسانی"), confirm,
        )

    def _restore(self) -> None:
        if not aprepo.backup_exists():
            error_dialog(
                self.window, tr("نسخهٔ پشتیبان وجود ندارد"),
                tr("هنوز هیچ نسخهٔ پشتیبانی از mirrorlist ساخته نشده است."),
            )
            return

        def restore() -> None:
            quiet = self.window._quiet_capable()
            argv = aprepo.restore_argv(quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.refresh()

            self.window.run_terminal(
                "بازگردانی mirrorlist", argv, done, show=not quiet)

        confirm_dialog(
            self.window, tr("بازگردانی نسخهٔ پشتیبان"),
            tr("فایل mirrorlist با نسخهٔ پشتیبان جایگزین شود؟"),
            tr("بازگردانی"), restore,
        )

    # ---------------------------------------------------------- manual edit
    def _edit(self) -> None:
        try:
            text = aprepo.read_mirrorlist()
        except OSError as exc:
            error_dialog(
                self.window, tr("خواندن mirrorlist ناموفق بود"), str(exc))
            return

        dialog = Adw.Dialog()
        dialog.set_title(tr("ویرایش دستی mirrorlist"))
        dialog.set_content_width(780)
        dialog.set_content_height(560)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        cancel = Gtk.Button(label=tr("لغو"))
        cancel.connect("clicked", lambda *_: dialog.close())
        header.pack_start(cancel)
        header.set_title_widget(Adw.WindowTitle(
            title=tr("ویرایش mirrorlist"),
            subtitle=tr("فقط خطوط «Server =» معتبر هستند"),
        ))
        save_button = Gtk.Button(label=tr("ذخیره"))
        save_button.add_css_class("suggested-action")
        header.pack_end(save_button)
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)
        hint = Gtk.Label(
            label=tr("تغییرات پس از تأیید polkit در "
                     "/etc/pacman.d/mirrorlist ذخیره می‌شود."),
            xalign=0,
        )
        hint.add_css_class("app-subtitle")
        hint.set_wrap(True)
        box.append(hint)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add_css_class("terminal-frame")
        view = Gtk.TextView()
        view.set_monospace(True)
        view.set_left_margin(10)
        view.set_right_margin(10)
        view.set_top_margin(8)
        view.set_bottom_margin(8)
        view.set_direction(Gtk.TextDirection.LTR)
        buffer = view.get_buffer()
        buffer.set_text(text)
        buffer.place_cursor(buffer.get_start_iter())
        scroll.set_child(view)
        box.append(scroll)
        toolbar.set_content(box)
        dialog.set_child(toolbar)

        save_button.connect("clicked", lambda *_: self._save_manual(dialog, view))
        dialog.present(self.window)

    def _save_manual(self, dialog: Adw.Dialog, view: Gtk.TextView) -> None:  # noqa: ANN001
        buffer = view.get_buffer()
        text = buffer.get_text(
            buffer.get_start_iter(), buffer.get_end_iter(), False)
        if aprepo.mirror_count(text) == 0:
            error_dialog(
                self.window, tr("mirrorlist نامعتبر"),
                tr("حداقل یک خط «Server =» لازم است."),
            )
            return

        quiet = self.window._quiet_capable()
        try:
            argv, temp = aprepo.write_argv(text, quiet=quiet)
        except OSError as exc:
            error_dialog(
                self.window, tr("ذخیرهٔ mirrorlist ناموفق بود"), str(exc))
            return

        dialog.close()

        def done(code: int) -> None:
            try:
                os.unlink(temp)
            except OSError:
                pass
            if code == 0:
                self.refresh()

        if not self.window.run_terminal(
                "ذخیرهٔ mirrorlist", argv, done, show=not quiet):
            try:
                os.unlink(temp)
            except OSError:
                pass
