"""AUR and repository browser with install/update management."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ..core import pkgmgr, system  # noqa: E402
from ..core.aur import AurIndex  # noqa: E402
from ..core.updates import UpdateEntry, installed_updates  # noqa: E402
from ..i18n import tr  # noqa: E402
from .widgets import (  # noqa: E402
    badge, chip, clear, confirm_dialog, empty_state, error_dialog,
    localize_tree, ltr_block, package_icon, page_heading, row, run_async,
)


class AurView(Gtk.Box):
    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self.config = window.config
        self.index: AurIndex | None = None
        self._loading_index = False
        self._searching = False
        self._installed_loading = False
        self._pending_then = None
        self._results: list[pkgmgr.SearchResult] = []
        self._build()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.set_margin_top(22)
        header.set_margin_bottom(6)
        header.set_margin_start(24)
        header.set_margin_end(24)
        header.append(page_heading(
            "AUR و مخازن",
            "جست‌وجو، نصب و مدیریت بسته‌های رسمی و AUR",
        ))

        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        header.append(self.spinner)

        self.refresh_button = Gtk.Button()
        self.refresh_button.add_css_class("pill")
        refresh_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        refresh_box.append(Gtk.Image.new_from_icon_name("view-refresh-symbolic"))
        refresh_box.append(Gtk.Label(label="به‌روزرسانی فهرست"))
        self.refresh_button.set_child(refresh_box)
        self.refresh_button.set_tooltip_text(
            "دانلود آرشیو رسمی متادیتای AUR (~15MB) و بازسازی ایندکس محلی"
        )
        self.refresh_button.connect("clicked", lambda *_: self._load_index(refresh=True))
        header.append(self.refresh_button)
        self.append(header)

        self.index_status = Gtk.Label(xalign=0)
        self.index_status.add_css_class("app-subtitle")
        self.index_status.set_margin_start(26)
        self.index_status.set_margin_end(26)
        self.index_status.set_margin_bottom(8)
        self.append(self.index_status)

        switcher_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        switcher_box.set_halign(Gtk.Align.CENTER)
        switcher_box.set_margin_bottom(8)
        self.stack = Adw.ViewStack()
        self.stack.set_transition_duration(180)
        view_switcher = Adw.ViewSwitcher()
        view_switcher.set_stack(self.stack)
        view_switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        switcher_box.append(view_switcher)
        self.append(switcher_box)

        self.stack.add_titled(self._build_search_page(), "search", tr("جست‌وجو"))
        self.stack.add_titled(self._build_installed_page(), "installed", tr("نصب‌شده‌ها"))
        self.stack.set_visible_child_name("search")
        self.stack.connect("notify::visible-child", self._on_view_changed)
        self.append(self.stack)

    def _on_view_changed(self, stack, _param) -> None:  # noqa: ANN001
        if stack.get_visible_child_name() == "installed":
            self.load_installed()

    def _build_search_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        search_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        search_card.add_css_class("search-card")
        search_card.set_margin_start(24)
        search_card.set_margin_end(24)

        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_hexpand(True)
        self.search_entry.set_placeholder_text("نام بسته یا توضیحات… (مثلاً htop یا hiddify)")
        self.search_entry.connect("activate", lambda *_: self._search())
        search_row.append(self.search_entry)

        self.mode = Gtk.DropDown.new_from_strings(
            [tr("همه"), tr("مخازن رسمی"), "AUR"])
        self.mode.set_selected(0)
        search_row.append(self.mode)

        search_button = Gtk.Button()
        search_button.add_css_class("suggested-action")
        search_button.add_css_class("pill")
        search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        search_box.append(Gtk.Image.new_from_icon_name("system-search-symbolic"))
        search_box.append(Gtk.Label(label="جست‌وجو"))
        search_button.set_child(search_box)
        search_button.connect("clicked", lambda *_: self._search())
        search_row.append(search_button)
        search_card.append(search_row)

        suggestions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        suggestion_label = Gtk.Label(label=tr("پیشنهاد:"), xalign=0)
        suggestion_label.add_css_class("app-subtitle")
        suggestions.append(suggestion_label)
        for text in ("htop", "zstd", "hiddify", "vscode"):
            button = Gtk.Button(label=text)
            button.add_css_class("suggestion-chip")
            button.set_valign(Gtk.Align.CENTER)
            button.connect("clicked", lambda *_, q=text: self._quick_search(q))
            suggestions.append(button)
        search_card.append(suggestions)
        page.append(search_card)

        self.search_status = Gtk.Label(xalign=0)
        self.search_status.add_css_class("app-subtitle")
        self.search_status.set_margin_start(26)
        self.search_status.set_margin_end(26)
        page.append(self.search_status)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_margin_start(18)
        scroll.set_margin_end(18)
        scroll.set_margin_bottom(16)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        self.results_list = Gtk.ListBox()
        self.results_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.results_list.add_css_class("boxed-list")
        self.results_list.add_css_class("arch-list")
        self.results_list.set_valign(Gtk.Align.START)
        self.results_list.append(empty_state(
            "system-search-symbolic",
            "دنبال یک بسته بگردید",
            "همزمان در مخازن رسمی Arch و بیش از ۱۲۹هزار بستهٔ AUR جست‌وجو می‌شود.",
        ))
        clamp.set_child(self.results_list)
        scroll.set_child(clamp)
        page.append(scroll)
        return page

    def _quick_search(self, query: str) -> None:
        self.search_entry.set_text(query)
        self._search()

    def _build_installed_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_margin_start(24)
        bar.set_margin_end(24)
        self.installed_status = Gtk.Label(xalign=0)
        self.installed_status.add_css_class("app-subtitle")
        self.installed_status.set_hexpand(True)
        self.installed_status.set_halign(Gtk.Align.START)
        bar.append(self.installed_status)

        reload_button = Gtk.Button(label="بررسی به‌روزرسانی")
        reload_button.add_css_class("pill")
        reload_button.connect("clicked", lambda *_: self.load_installed())
        bar.append(reload_button)

        update_all = Gtk.Button()
        update_all.add_css_class("suggested-action")
        update_all.add_css_class("pill")
        update_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        update_box.append(Gtk.Image.new_from_icon_name("software-update-available-symbolic"))
        update_box.append(Gtk.Label(label="به‌روزرسانی همه"))
        update_all.set_child(update_box)
        update_all.connect("clicked", lambda *_: self._update_all())
        bar.append(update_all)
        page.append(bar)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_margin_start(18)
        scroll.set_margin_end(18)
        scroll.set_margin_bottom(16)
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1120)
        clamp.set_tightening_threshold(760)
        self.system_list = Gtk.ListBox()
        self.system_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.system_list.add_css_class("boxed-list")
        self.system_list.add_css_class("arch-list")
        self.system_list.set_valign(Gtk.Align.START)

        self.installed_list = Gtk.ListBox()
        self.installed_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.installed_list.add_css_class("boxed-list")
        self.installed_list.add_css_class("arch-list")
        self.installed_list.set_valign(Gtk.Align.START)

        installed_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        installed_box.append(self.system_list)
        installed_box.append(self.installed_list)
        clamp.set_child(installed_box)
        scroll.set_child(clamp)
        page.append(scroll)
        return page

    # ----------------------------------------------------------------- flow
    def on_shown(self) -> None:
        if self.index is None and not self._loading_index:
            self._load_index()
        if self.stack.get_visible_child_name() == "installed":
            self.load_installed()

    def refresh_index(self) -> None:
        """Public entry point used by the settings page."""
        self._load_index(refresh=True)

    def _load_index(self, refresh: bool = False, then=None) -> None:  # noqa: ANN001
        if self._loading_index:
            if then is not None:
                self._pending_then = then
            return
        self._loading_index = True
        self.spinner.start()
        self.refresh_button.set_sensitive(False)
        self.index_status.set_text(tr(
            "در حال دانلود فهرست AUR…" if refresh else "در حال بارگذاری فهرست AUR…"
        ))
        config = self.config

        def work():
            index = AurIndex(config.cache_dir)
            if refresh:
                ok = index.refresh()
            else:
                ok = index.load(max_age=config.aur_max_age)
            return index, ok

        def done(result) -> None:  # noqa: ANN001
            index, ok = result
            self._loading_index = False
            self.spinner.stop()
            self.refresh_button.set_sensitive(True)
            self.index = index if ok else None
            self._update_index_status()
            callback = then if then is not None else self._pending_then
            self._pending_then = None
            if refresh:
                self.window.toast(tr(
                    f"فهرست AUR به‌روز شد ({len(index.packages)} بسته)"
                    if ok else (index.error or "به‌روزرسانی فهرست AUR ناموفق بود")
                ))
            if callback is not None:
                callback()

        def failed(exc) -> None:  # noqa: ANN001
            self._loading_index = False
            self.spinner.stop()
            self.refresh_button.set_sensitive(True)
            self.index_status.set_text(tr(f"خطا در بارگذاری فهرست AUR: {exc}"))
            callback = then if then is not None else self._pending_then
            self._pending_then = None
            if callback is not None:
                callback()

        run_async(work, done, failed)

    def _update_index_status(self) -> None:
        if self.index is None or not self.index.loaded:
            self.index_status.set_text(tr(
                "فهرست AUR بارگذاری نشده است. برای جست‌وجو در AUR آن را دانلود کنید."
            ))
            return
        age = self.index.age()
        age_text = system.format_age(age)
        self.index_status.set_text(tr(
            f"فهرست AUR: {len(self.index.packages):,} بسته · آخرین به‌روزرسانی {age_text}"
        ))

    # --------------------------------------------------------------- search
    def _search(self, after_load: bool = False) -> None:
        query = self.search_entry.get_text().strip()
        if not query:
            return
        want_aur = self.mode.get_selected() in (0, 2)
        if want_aur and (self.index is None or not self.index.loaded):
            if not after_load:
                self._load_index(then=lambda: self._search(after_load=True))
                return
            self.search_status.set_text(
                "فهرست AUR در دسترس نیست؛ فقط مخازن رسمی جست‌وجو می‌شود."
            )
            want_aur = False
        if self._searching:
            return
        self._searching = True
        self.spinner.start()
        self.search_status.set_text(tr(f"در حال جست‌وجوی «{query}»…"))
        selected = 1 if not want_aur else self.mode.get_selected()
        index = self.index

        def work():
            results: list[pkgmgr.SearchResult] = []
            if selected in (0, 1):
                results += pkgmgr.search_repo(query, limit=30)
            if selected in (0, 2) and index is not None:
                results += pkgmgr.search_aur(index, query, limit=30)
            return results

        def done(results) -> None:  # noqa: ANN001
            self._searching = False
            self.spinner.stop()
            self._results = results
            self._render_results(results, query)

        def failed(exc) -> None:  # noqa: ANN001
            self._searching = False
            self.spinner.stop()
            error_dialog(self.window, tr("جست‌وجو ناموفق بود"), tr(str(exc)))

        run_async(work, done, failed)

    def _render_results(self, results: list[pkgmgr.SearchResult], query: str) -> None:
        clear(self.results_list)
        self.search_status.set_text(tr(
            f"{len(results)} نتیجه برای «{query}»" if results
            else f"نتیجه‌ای برای «{query}» پیدا نشد"
        ))
        if not results:
            self.results_list.append(self._placeholder(
                "نام دیگری را امتحان کنید یا فهرست AUR را به‌روزرسانی کنید."
            ))
            localize_tree(self.results_list)
            return
        for result in results:
            self.results_list.append(self._result_row(result))
        localize_tree(self.results_list)

    def _result_row(self, result: pkgmgr.SearchResult) -> Adw.ActionRow:
        description = result.description or ""
        if len(description) > 150:
            description = description[:147] + "…"
        subtitle = f"{result.version} · {description}" if description else result.version
        action_row = row(result.name, subtitle)
        ltr_block(action_row)
        action_row.set_title_selectable(True)

        source_kind = "aur" if result.is_aur else "repo"
        action_row.add_prefix(package_icon(result.name, 28))
        action_row.set_activatable(True)
        action_row.connect("activated", lambda *_: self._open_page(result))

        suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        suffix.set_valign(Gtk.Align.CENTER)
        suffix.append(chip(result.source if not result.is_aur else "AUR", f"chip-{source_kind}"))
        if result.out_of_date:
            suffix.append(badge("قدیمی", "warn"))
        if result.installed:
            suffix.append(badge(f"نصب‌شده {result.installed_version}", "ok"))
        button = Gtk.Button(label="نصب مجدد" if result.installed else "نصب")
        if not result.installed:
            button.add_css_class("suggested-action")
        button.add_css_class("compact")
        button.connect("clicked", lambda *_: self._install(result))
        suffix.append(button)
        action_row.add_suffix(suffix)
        return action_row

    def _open_page(self, result: pkgmgr.SearchResult) -> None:
        if result.is_aur:
            self.window.open_uri(f"https://aur.archlinux.org/packages/{result.name}")
        else:
            self.window.open_uri(
                f"https://archlinux.org/packages/?q={result.name}"
            )

    def _install(self, result: pkgmgr.SearchResult) -> None:
        source = "aur" if result.is_aur else "repo"
        if not result.is_aur:
            self._run_install(result, source)
            return
        kind = "AUR"
        body = (
            tr(f"{result.name} نسخهٔ {result.version} از {kind} نصب شود؟\n\n")
            + tr("عملیات در ترمینال داخلی ArchPack انجام می‌شود.")
            + tr("\nمحتوای AUR توسط کاربران ساخته می‌شود؛ PKGBUILD را بررسی کنید.")
        )

        def confirm() -> None:
            self._run_install(result, source)

        confirm_dialog(self.window, tr("نصب بسته"), body, tr("نصب"), confirm)

    def _run_install(self, result: pkgmgr.SearchResult, source: str) -> None:
        helper = self.config.helper_name()
        if source == "aur" and not self.config.helper():
            error_dialog(
                self.window, tr("AUR helper پیدا نشد"),
                tr("برای نصب از AUR یکی از yay یا paru را نصب کنید:\n")
                + "sudo pacman -S --needed base-devel git\n"
                  "git clone https://aur.archlinux.org/yay.git && cd yay && makepkg -si",
            )
            return
        quiet = self.window._quiet_capable()
        argv = pkgmgr.install_argv([result.name], source, helper, quiet=quiet)

        def done(code: int) -> None:
            if code == 0:
                GLib.timeout_add_seconds(30, self._reload_installed_later)

        self.window.run_terminal(
            f"نصب {result.name}", argv, done,
            show=(source == "aur" or not quiet),
        )

    def _reload_installed_later(self) -> bool:
        self.load_installed()
        return False

    # ------------------------------------------------------------ installed
    def load_installed(self, allow_load: bool = True) -> None:
        if (self.index is None or not self.index.loaded) and allow_load:
            if not self._loading_index:
                self._load_index(then=lambda: self.load_installed(allow_load=False))
                return
        if self._installed_loading:
            return
        self._installed_loading = True
        self.spinner.start()
        self.installed_status.set_text(tr("در حال خواندن بسته‌های نصب‌شده…"))
        index = self.index

        def work():
            foreign = system.foreign_packages(force=True)
            entries = installed_updates(index) if index is not None else []
            system_updates = system.upgradable_packages()
            return foreign, entries, system_updates

        def done(result) -> None:  # noqa: ANN001
            self._installed_loading = False
            self.spinner.stop()
            foreign, entries, system_updates = result
            self._render_installed(foreign, entries, system_updates)

        def failed(exc) -> None:  # noqa: ANN001
            self._installed_loading = False
            self.spinner.stop()
            error_dialog(self.window, tr("خواندن بسته‌ها ناموفق بود"), tr(str(exc)))

        run_async(work, done, failed)

    def _render_system_updates(self, updates: list[system.SystemUpdate]) -> None:
        clear(self.system_list)
        if not updates:
            empty_row = row(tr("همهٔ بسته‌های رسمی به‌روز هستند"))
            image = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
            image.set_pixel_size(16)
            image.set_opacity(0.7)
            empty_row.add_prefix(image)
            self.system_list.append(empty_row)
            localize_tree(self.system_list)
            return

        header_row = row(
            tr("بسته‌های رسمی قابل به‌روزرسانی"),
            tr(f"{len(updates)} بسته قابل به‌روزرسانی"),
        )
        image = Gtk.Image.new_from_icon_name("software-update-available-symbolic")
        image.set_pixel_size(16)
        image.set_opacity(0.7)
        header_row.add_prefix(image)
        self.system_list.append(header_row)

        for update in updates:
            update_row = row(
                update.name,
                f"{update.installed_version} → {update.latest_version}",
            )
            update_row.set_title_selectable(True)
            update_row.add_prefix(package_icon(update.name, 28))
            update_row.add_suffix(badge(update.latest_version, "update"))
            self.system_list.append(update_row)
        localize_tree(self.system_list)

    def _render_installed(self, foreign: dict[str, str],  # noqa: ANN001
                          entries: list[UpdateEntry],
                          system_updates: list[system.SystemUpdate] | None = None) -> None:
        system_updates = system_updates or []
        clear(self.installed_list)
        self._render_system_updates(system_updates)
        if hasattr(self.window, "set_system_updates"):
            self.window.set_system_updates(len(system_updates))
        update_map = {entry.name: entry for entry in entries}
        updates = sum(1 for entry in entries if entry.has_update)
        if system_updates and updates:
            self.installed_status.set_text(tr(
                f"{len(system_updates)} بستهٔ رسمی · {updates} بستهٔ AUR قابل به‌روزرسانی · {len(foreign)} بستهٔ خارجی"
            ))
        elif system_updates:
            self.installed_status.set_text(tr(
                f"{len(system_updates)} بستهٔ رسمی قابل به‌روزرسانی · {len(foreign)} بستهٔ خارجی"
            ))
        elif updates:
            self.installed_status.set_text(tr(
                f"{len(foreign)} بستهٔ خارج از مخازن · {updates} به‌روزرسانی در AUR"
            ))
        else:
            self.installed_status.set_text(tr(
                f"{len(foreign)} بستهٔ خارج از مخازن (AUR) · همه به‌روز"
            ))
        if not foreign:
            self.installed_list.append(empty_state(
                "system-software-install-symbolic",
                "بستهٔ خارج از مخازن نصب نیست",
                "بسته‌های نصب‌شده از AUR اینجا نمایش داده می‌شوند.",
                "جست‌وجو در AUR",
                lambda: self.stack.set_visible_child_name("search"),
            ))
            localize_tree(self.installed_list)
            return
        for name, version in sorted(foreign.items()):
            update = update_map.get(name)
            subtitle = tr(f"نسخهٔ نصب‌شده {version}")
            if update is not None and update.aur_version:
                subtitle += f" · AUR {update.aur_version}"
            action_row = row(name, subtitle)
            action_row.set_title_selectable(True)
            action_row.add_prefix(package_icon(name, 28))
            action_row.set_activatable(True)
            action_row.connect(
                "activated",
                lambda *_, pkg=name: self.window.open_uri(
                    f"https://aur.archlinux.org/packages/{pkg}"),
            )

            suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            suffix.set_valign(Gtk.Align.CENTER)
            if update is not None and update.has_update:
                suffix.append(badge(f"{update.aur_version}", "update"))
                update_button = Gtk.Button(label="به‌روزرسانی")
                update_button.add_css_class("suggested-action")
                update_button.add_css_class("compact")
                update_button.connect(
                    "clicked", lambda *_, pkg=name: self._update_foreign(pkg))
                suffix.append(update_button)
            remove_button = Gtk.Button(label="حذف")
            remove_button.add_css_class("compact")
            remove_button.add_css_class("destructive-action")
            remove_button.connect(
                "clicked", lambda *_, pkg=name: self._remove_foreign(pkg))
            suffix.append(remove_button)
            action_row.add_suffix(suffix)
            self.installed_list.append(action_row)
        localize_tree(self.installed_list)

    def _update_foreign(self, name: str) -> None:
        def confirm() -> None:
            argv = pkgmgr.install_argv(
                [name], "aur", self.config.helper_name(), quiet=False)

            def done(code: int) -> None:
                if code == 0:
                    GLib.timeout_add_seconds(30, self._reload_installed_later)

            self.window.run_terminal(
                f"به‌روزرسانی {name}", argv, done, show=True)

        confirm_dialog(
            self.window, tr("به‌روزرسانی از AUR"),
            tr(f"{name} با yay/paru دوباره ساخته و نصب شود؟"),
            tr("به‌روزرسانی"), confirm,
        )

    def _remove_foreign(self, name: str) -> None:
        def confirm() -> None:
            quiet = self.window._quiet_capable()
            argv = pkgmgr.remove_argv([name], quiet=quiet)

            def done(code: int) -> None:
                if code == 0:
                    self.load_installed()
                    self.window.toast(f"{name} حذف شد")

            self.window.run_terminal(
                f"حذف {name}", argv, done, show=not quiet)

        confirm_dialog(
            self.window, tr("حذف بسته"),
            tr(f"{name} و وابستگی‌های بی‌استفادهٔ آن با pacman -Rns حذف شود؟"),
            tr("حذف کن"), confirm,
        )

    def _update_all(self) -> None:
        def confirm() -> None:
            argv = pkgmgr.update_all_argv(self.config.helper_name())
            self.window.run_terminal(
                "به‌روزرسانی سیستم", argv,
                lambda code: self.load_installed() if code == 0 else None,
                show=True,
            )

        confirm_dialog(
            self.window, tr("به‌روزرسانی سیستم"),
            tr("کل سیستم با pacman/yay به‌روزرسانی شود؟ این کار ممکن است طول بکشد."),
            tr("به‌روزرسانی"), confirm,
        )

    def _placeholder(self, text: str) -> Gtk.Widget:
        return empty_state("system-search-symbolic", "نتیجه‌ای پیدا نشد", text)
