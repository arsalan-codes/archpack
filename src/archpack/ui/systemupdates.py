"""Official Arch repository updates page.

Kept separate from the Mirrors page: mirrors are about choosing where to
download from, while this page is about what the official repositories
(core / extra / multilib) offer that is newer than what is installed.
"""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk  # noqa: E402

from ..core import pkgmgr, system  # noqa: E402
from ..i18n import tr  # noqa: E402
from .widgets import (  # noqa: E402
    Debouncer, badge, clear, confirm_dialog, empty_state, icon_tile,
    localize_tree, package_icon, page_heading, prose_direction, row,
    run_async, technical_alignment,
)


class SystemUpdatesView(Gtk.Box):
    """List of official packages with a newer version in the repositories."""

    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.config = window.config
        self._updates: list[system.SystemUpdate] = []
        self._request = 0
        self._loading = False
        self._checked = False
        self._failed = False
        self._debouncer = Debouncer(160)
        self._build()
        localize_tree(self)
        self.refresh_updates()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.set_margin_top(22)
        header.set_margin_bottom(10)
        header.set_margin_start(24)
        header.set_margin_end(24)
        header.append(page_heading(
            "به‌روزرسانی سیستم",
            "بسته‌های رسمی Arch که در مخازن نسخهٔ جدیدتری دارند",
        ))
        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        header.append(self.spinner)
        self.append(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_margin_start(18)
        scroll.set_margin_end(18)
        scroll.set_margin_bottom(16)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.append(self._build_hero())
        content.append(self._build_toolbar())
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("boxed-list")
        self.listbox.add_css_class("arch-list")
        self.listbox.set_valign(Gtk.Align.START)
        content.append(self.listbox)
        clamp.set_child(content)
        scroll.set_child(clamp)
        self.append(scroll)
    def _button(self, label: str, icon: str, *classes: str) -> Gtk.Button:
        button = Gtk.Button()
        for name in classes:
            button.add_css_class(name)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.append(Gtk.Image.new_from_icon_name(icon))
        box.append(Gtk.Label(label=label))
        button.set_child(box)
        return button

    def _build_hero(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        card.add_css_class("update-hero-card")

        tile = icon_tile("software-update-available-symbolic", 68)
        tile.set_valign(Gtk.Align.CENTER)
        card.append(tile)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        count_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.count_label = Gtk.Label(label="…", xalign=0)
        self.count_label.add_css_class("update-count")
        technical_alignment(self.count_label, end=False)
        count_row.append(self.count_label)
        self.status_label = prose_direction(Gtk.Label(
            label=tr("در حال بررسی فهرست مخازن…"), xalign=0, wrap=True))
        self.status_label.add_css_class("update-status")
        count_row.append(self.status_label)
        info.append(count_row)

        desc = prose_direction(Gtk.Label(
            label=tr("این فهرست از پایگاه‌دادهٔ همگام‌شدهٔ pacman خوانده می‌شود؛ "
                     "برای دیدن تازه‌ترین نسخه‌ها ابتدا «همگام‌سازی فهرست» را بزنید."),
            xalign=0, wrap=True))
        desc.add_css_class("update-desc")
        info.append(desc)
        card.append(info)

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        actions.set_valign(Gtk.Align.CENTER)
        self.update_all_button = self._button(
            tr("به‌روزرسانی همه"), "software-update-available-symbolic",
            "suggested-action", "pill", "large")
        self.update_all_button.set_sensitive(False)
        self.update_all_button.set_tooltip_text(
            tr("نصب نسخه‌های جدید همهٔ بسته‌های رسمی با pacman -Syu"))
        self.update_all_button.connect("clicked", lambda *_: self._update_official())
        actions.append(self.update_all_button)

        self.sync_button = self._button(
            tr("همگام‌سازی فهرست"), "view-refresh-symbolic", "pill")
        self.sync_button.set_tooltip_text(
            tr("به‌روزرسانی پایگاه‌داده‌های مخازن با pacman -Sy"))
        self.sync_button.connect("clicked", lambda *_: self._sync_repositories())
        actions.append(self.sync_button)
        card.append(actions)
        return card

    def _build_toolbar(self) -> Gtk.Widget:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search = Gtk.SearchEntry()
        self.search.set_hexpand(True)
        self.search.set_placeholder_text(
            tr("جست‌وجو در نام یا نسخهٔ بسته‌ها…"))
        self.search.connect("search-changed",
                            lambda *_: self._debouncer.run(self._render_updates))
        bar.append(self.search)

        self.visible_label = Gtk.Label(label="")
        self.visible_label.add_css_class("app-subtitle")
        bar.append(self.visible_label)

        self.copy_button = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        self.copy_button.add_css_class("pill")
        self.copy_button.set_tooltip_text(tr("کپی فهرست"))
        self.copy_button.connect("clicked", lambda *_: self._copy_updates())
        bar.append(self.copy_button)

        self.check_button = self._button(
            tr("بررسی دوباره"), "view-refresh-symbolic", "pill")
        self.check_button.connect("clicked", lambda *_: self.refresh_updates())
        bar.append(self.check_button)
        return bar

    def on_shown(self) -> None:
        self.refresh_updates()
    # --------------------------------------------------------------- state
    def _set_busy(self, busy: bool) -> None:
        self._loading = busy
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()
        self.sync_button.set_sensitive(not busy)
        self.check_button.set_sensitive(not busy)
        self.search.set_sensitive(not busy)
        self.update_all_button.set_sensitive(not busy and bool(self._updates))

    def refresh_updates(self) -> None:
        """Reload the official packages reported by ``pacman -Qu``."""
        self._request += 1
        request = self._request
        self._failed = False
        self._set_busy(True)
        if not self._updates:
            self._render_updates()

        def work() -> list[system.SystemUpdate]:
            return system.upgradable_packages()

        def done(updates: list[system.SystemUpdate]) -> None:
            if request != self._request:
                return
            self._checked = True
            self._updates = updates
            if hasattr(self.window, "set_system_updates"):
                self.window.set_system_updates(len(updates))
            self._set_busy(False)
            self._render_updates()

        def failed(_exc) -> None:  # noqa: ANN001
            if request != self._request:
                return
            self._failed = True
            self._set_busy(False)
            self._render_updates()

        run_async(work, done, failed)

    def _filtered(self) -> list[system.SystemUpdate]:
        query = self.search.get_text().strip().lower()
        if not query:
            return list(self._updates)
        return [update for update in self._updates
                if query in update.name.lower()
                or query in update.installed_version.lower()
                or query in update.latest_version.lower()]

    def _render_updates(self) -> None:
        filtered = self._filtered()
        total = len(self._updates)

        if self._loading:
            self.count_label.set_text("…")
            self.status_label.set_text(tr("در حال بررسی فهرست مخازن…"))
        elif self._failed:
            self.count_label.set_text(str(total) if total else "—")
            self.status_label.set_text(
                tr("خواندن فهرست به‌روزرسانی‌ها ناموفق بود"))
        elif total:
            self.count_label.set_text(str(total))
            self.status_label.set_text(
                tr("بستهٔ رسمی آمادهٔ به‌روزرسانی است"))
        else:
            self.count_label.set_text("0")
            self.status_label.set_text(tr("همهٔ بسته‌های رسمی به‌روز هستند"))
        self.update_all_button.set_sensitive(
            bool(total) and not self._loading)
        self.copy_button.set_sensitive(bool(filtered) and not self._loading)

        if self.search.get_text().strip():
            self.visible_label.set_text(tr(
                f"{len(filtered)} از {total} بسته نمایش داده شد"))
        elif total:
            self.visible_label.set_text(tr(f"{total} بسته قابل به‌روزرسانی"))
        else:
            self.visible_label.set_text("")

        clear(self.listbox)
        if self._loading and not total:
            self.listbox.append(empty_state(
                "view-refresh-symbolic",
                tr("در حال بررسی فهرست مخازن…"),
                tr("بسته‌های رسمی نصب‌شده با پایگاه‌دادهٔ pacman مقایسه می‌شوند."),
            ))
        elif self._failed and not total:
            self.listbox.append(empty_state(
                "dialog-error-symbolic",
                tr("خواندن فهرست به‌روزرسانی‌ها ناموفق بود"),
                tr("اتصال به پایگاه‌دادهٔ pacman ممکن نشد؛ دوباره تلاش کنید."),
                tr("بررسی دوباره"),
                self.refresh_updates,
            ))
        elif not total:
            self.listbox.append(empty_state(
                "emblem-ok-symbolic",
                tr("همهٔ بسته‌های رسمی به‌روز هستند"),
                tr("اگر مدت زیادی از آخرین همگام‌سازی گذشته، فهرست را تازه کنید."),
                tr("همگام‌سازی فهرست"),
                self._sync_repositories,
            ))
        elif not filtered:
            self.listbox.append(empty_state(
                "system-search-symbolic",
                tr("بسته‌ای با این جست‌وجو پیدا نشد"),
                self.search.get_text().strip(),
                tr("پاک کردن جست‌وجو"),
                lambda: self.search.set_text(""),
            ))
        else:
            for update in filtered:
                item = row(
                    update.name,
                    f"{update.installed_version} → {update.latest_version}",
                )
                item.set_title_selectable(True)
                item.add_prefix(package_icon(update.name, 32))
                item.add_suffix(badge(update.latest_version, "update"))
                self.listbox.append(item)
        localize_tree(self.listbox)
    # -------------------------------------------------------------- actions
    def _sync_repositories(self) -> None:
        quiet = self.window._quiet_capable()
        argv = pkgmgr.sync_repos_argv(quiet=quiet)

        def done(code: int) -> None:
            if code == 0:
                self.refresh_updates()
            else:
                self._set_busy(False)

        self._set_busy(True)
        started = self.window.run_terminal(
            "به‌روزرسانی فهرست مخازن", argv, done, show=not quiet,
            success_message=tr("پایگاه‌داده‌های مخازن با موفقیت به‌روز شد"),
        )
        if not started:
            self._set_busy(False)

    def _update_official(self) -> None:
        count = len(self._updates)
        if not count:
            return

        def confirm() -> None:
            quiet = self.window._quiet_capable()
            argv = pkgmgr.upgrade_system_argv(quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.refresh_updates()
                else:
                    self._set_busy(False)

            self._set_busy(True)
            started = self.window.run_terminal(
                "به‌روزرسانی بسته‌های رسمی", argv, done, show=not quiet,
                success_message=tr("بسته‌های رسمی به‌روز شدند"),
            )
            if not started:
                self._set_busy(False)

        confirm_dialog(
            self.window, tr("به‌روزرسانی بسته‌های رسمی"),
            tr(f"{count} بستهٔ رسمی با pacman -Syu به‌روزرسانی شوند؟"),
            tr("به‌روزرسانی"), confirm,
        )

    def _copy_updates(self) -> None:
        updates = self._filtered()
        if not updates:
            return
        text = "\n".join(
            f"{update.name}  {update.installed_version} → {update.latest_version}"
            for update in updates)
        self.window.copy_text(text)
        self.window.toast("خروجی کپی شد")



