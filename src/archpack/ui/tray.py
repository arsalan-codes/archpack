"""Tray icon and background service for ArchPack (GTK3 + AppIndicator).

Runs as a normal user process.  It owns the systray icon, keeps the AUR index
and the package library fresh, checks for updates periodically and exposes a
small D-Bus interface so other components can query or trigger a check.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402

from gi.repository import Gio, GLib, Gtk  # noqa: E402

from .. import __version__, i18n  # noqa: E402
from ..i18n import tr  # noqa: E402
from ..config import Config  # noqa: E402
from ..core import service as service_manager, system  # noqa: E402
from ..core.aur import AurIndex  # noqa: E402
from ..core.registry import Library  # noqa: E402
from ..core.updates import UpdateReport, check_updates  # noqa: E402
from .icons import ensure_user_icons  # noqa: E402

DBUS_NAME = "io.github.archpack.ArchPack.Service"
DBUS_PATH = "/io/github/archpack/ArchPack/Service"
DBUS_IFACE = "io.github.archpack.ArchPack.Service"

INTROSPECTION = f"""
<node>
  <interface name="{DBUS_IFACE}">
    <method name="CheckUpdates"><arg type="s" direction="out"/></method>
    <method name="RefreshAur"><arg type="s" direction="out"/></method>
    <method name="GetStatus"><arg type="s" direction="out"/></method>
    <method name="ShowWindow"><arg type="s" direction="out"/></method>
    <signal name="UpdatesChanged"><arg type="s"/></signal>
  </interface>
</node>
"""

_ICON_NAME = "io.github.archpack.ArchPack-tray"
_FALLBACK_ICONS = ("io.github.archpack.ArchPack-tray",
                   "io.github.archpack.ArchPack", "package-x-generic")


def _icon_name() -> str:
    theme = Gtk.IconTheme.get_default()
    for name in _FALLBACK_ICONS:
        if theme.has_icon(name):
            return name
    return "package-x-generic"


class TrayService:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.library = Library(config.library_path)
        self.report: UpdateReport | None = UpdateReport.load(config.cache_dir)
        self.system_updates: list[system.SystemUpdate] = []
        self._system_checked = False
        self._checking = False
        self._refreshing = False
        self._quitting = False
        self._quit_done = False
        self._gui_processes: list[subprocess.Popen] = []
        self._refreshed_config = self._config_signature()
        self._next_check = time.time() + 5

        self.indicator = AppIndicator.Indicator.new(
            "archpack", _icon_name(), AppIndicator.IndicatorCategory.SYSTEM_SERVICES,
        )
        self.indicator.set_title("ArchPack")
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        try:
            self.indicator.set_icon_full(_icon_name(), "ArchPack")
        except Exception:  # noqa: BLE001
            pass

        self.menu = Gtk.Menu()
        self._rebuild_menu()
        self.indicator.set_menu(self.menu)

        self._dbus_owner = None
        self._register_dbus()

        GLib.timeout_add_seconds(1, self._first_check)
        GLib.timeout_add_seconds(30, self._tick)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._on_signal)

    # --------------------------------------------------------------- menu
    def _rebuild_menu(self) -> None:
        menu = self.menu
        menu.set_direction(i18n.direction())
        for child in list(menu.get_children()):
            menu.remove(child)

        report = self.report
        updates = report.update_count if report is not None else 0
        system_updates = getattr(self, "system_updates", [])
        total_updates = updates + len(system_updates)
        installed = sum(1 for entry in self.library.all() if entry.installed)

        header = Gtk.MenuItem(label=f"ArchPack {__version__}")
        header.set_sensitive(False)
        menu.append(header)

        if total_updates:
            status = Gtk.MenuItem(label=tr(f"⬆ {total_updates} به‌روزرسانی موجود"))
        elif ((report is not None and report.checked_at)
              or getattr(self, "_system_checked", False)):
            status = Gtk.MenuItem(label=tr("✓ همهٔ بسته‌ها به‌روز هستند"))
        else:
            status = Gtk.MenuItem(label=tr("بررسی به‌روزرسانی انجام نشده"))
        status.set_sensitive(False)
        menu.append(status)

        menu.append(Gtk.SeparatorMenuItem())

        open_item = Gtk.MenuItem(label=tr("باز کردن ArchPack"))
        open_item.connect("activate", lambda *_: self._open_gui("library"))
        menu.append(open_item)

        if report is not None and report.updates:
            submenu_item = Gtk.MenuItem(label=tr("بسته‌های دارای به‌روزرسانی"))
            submenu = Gtk.Menu()
            for entry in report.updates[:10]:
                label = f"{entry.name}  {entry.installed_version} → {entry.latest_version}"
                item = Gtk.MenuItem(label=label)
                item.connect("activate", lambda *_: self._open_gui("library"))
                submenu.append(item)
            submenu.show_all()
            submenu_item.set_submenu(submenu)
            menu.append(submenu_item)

        if system_updates:
            system_item = Gtk.MenuItem(
                label=tr("بسته‌های رسمی قابل به‌روزرسانی"))
            system_submenu = Gtk.Menu()
            for entry in system_updates[:10]:
                label = (f"{entry.name}  {entry.installed_version} "
                         f"→ {entry.latest_version}")
                item = Gtk.MenuItem(label=label)
                item.connect("activate", lambda *_: self._open_gui("mirrors"))
                system_submenu.append(item)
            system_submenu.show_all()
            system_item.set_submenu(system_submenu)
            menu.append(system_item)

        check_item = Gtk.MenuItem(label=tr("بررسی به‌روزرسانی‌ها"))
        check_item.connect("activate", lambda *_: self.check_now(notify=True))
        menu.append(check_item)

        aur_item = Gtk.MenuItem(label=tr("جست‌وجو و مدیریت AUR"))
        aur_item.connect("activate", lambda *_: self._open_gui("aur"))
        menu.append(aur_item)

        refresh_item = Gtk.MenuItem(label=tr("به‌روزرسانی فهرست AUR"))
        refresh_item.connect("activate", lambda *_: self.refresh_aur())
        menu.append(refresh_item)

        menu.append(Gtk.SeparatorMenuItem())

        library_item = Gtk.MenuItem(
            label=tr(f"کتابخانه ({len(self.library)} بسته، {installed} نصب‌شده)"))
        library_item.connect("activate", lambda *_: self._open_gui("library"))
        menu.append(library_item)

        settings_item = Gtk.MenuItem(label=tr("تنظیمات"))
        settings_item.connect("activate", lambda *_: self._open_gui("settings"))
        menu.append(settings_item)

        notify_item = Gtk.CheckMenuItem(label=tr("اعلان به‌روزرسانی"))
        notify_item.set_active(self.config.notify_updates)
        notify_item.connect("toggled", self._on_notify_toggled)
        menu.append(notify_item)

        autostart_item = Gtk.CheckMenuItem(label=tr("اجرای خودکار سرویس"))
        autostart_item.set_active(service_manager.autostart_enabled())
        autostart_item.connect("toggled", self._on_autostart_toggled)
        menu.append(autostart_item)

        menu.append(Gtk.SeparatorMenuItem())
        quit_item = Gtk.MenuItem(label=tr("خروج از ArchPack"))
        quit_item.connect("activate", lambda *_: self.quit(close_gui=True))
        menu.append(quit_item)

        menu.show_all()

    def _on_notify_toggled(self, item: Gtk.CheckMenuItem) -> None:
        self.config.notify_updates = item.get_active()
        self.config.save()

    def _on_autostart_toggled(self, item: Gtk.CheckMenuItem) -> None:
        if item.get_active():
            service_manager.enable_autostart()
        else:
            service_manager.disable_autostart()
        self.config.service_autostart = item.get_active()
        self.config.save()

    # --------------------------------------------------------------- check
    def _first_check(self) -> bool:
        if self.config.update_check_on_start:
            self.check_now(notify=True)
        return False

    def check_now(self, notify: bool = False) -> bool:
        if self._checking:
            return False
        self._checking = True
        config = self.config
        library = self.library

        def work():
            try:
                library.load()
                library.refresh_installed()
            except Exception:  # noqa: BLE001
                pass
            report = check_updates(library, config)
            try:
                system_updates = system.upgradable_packages()
            except Exception:  # noqa: BLE001
                system_updates = []
            return report, system_updates

        def done(result) -> None:  # noqa: ANN001
            self._checking = False
            report, system_updates = result
            previous = ((self.report.update_count if self.report else 0)
                        + len(getattr(self, "system_updates", [])))
            self.report = report
            self.system_updates = system_updates
            self._system_checked = True
            total = report.update_count + len(system_updates)
            self._rebuild_menu()
            self._emit_updates()
            if notify and total and total > previous:
                self._notify(report, system_updates)

        def failed(exc) -> None:  # noqa: ANN001
            self._checking = False
            self._log(f"update check failed: {exc}")

        _run_async(work, done, failed)
        return False

    def _notify(self, report: UpdateReport,
                system_updates: list[system.SystemUpdate] | None = None) -> None:
        system_updates = system_updates or []
        total = report.update_count + len(system_updates)
        self._log(f"{total} updates available")
        if not self.config.notify_updates:
            return
        try:
            gi.require_version("Notify", "0.7")
            from gi.repository import Notify

            if system_updates and report.update_count:
                body = tr("برای بسته‌های رسمی و کتابخانه نسخهٔ جدیدتری وجود دارد.")
            elif system_updates:
                body = tr("برای بسته‌های رسمی نسخهٔ جدیدتری وجود دارد.")
            else:
                body = tr("برای بسته‌های کتابخانه نسخهٔ جدیدتری وجود دارد.")
            Notify.init("ArchPack")
            notification = Notify.Notification.new(
                tr(f"ArchPack — {total} به‌روزرسانی"),
                body,
                _icon_name(),
            )
            notification.set_app_name("ArchPack")
            notification.add_action(
                "default", tr("باز کردن ArchPack"),
                lambda *_: self._open_gui("mirrors" if system_updates else "library"))
            notification.show()
        except Exception as exc:  # noqa: BLE001
            self._log(f"notification failed: {exc}")

    def refresh_aur(self) -> bool:
        if self._refreshing:
            return False
        self._refreshing = True
        config = self.config

        def work():
            index = AurIndex(config.cache_dir)
            return index.refresh()

        def done(ok) -> None:  # noqa: ANN001
            self._refreshing = False
            self._log("AUR index refreshed" if ok else "AUR index refresh failed")
            if ok:
                self.check_now(notify=False)

        def failed(exc) -> None:  # noqa: ANN001
            self._refreshing = False
            self._log(f"AUR refresh failed: {exc}")

        _run_async(work, done, failed)
        return False

    # ------------------------------------------------------------ periodic
    def _tick(self) -> bool:
        if not self._reload_config_if_changed():
            return False
        if time.time() >= self._next_check:
            interval = max(300, int(self.config.update_interval))
            self._next_check = time.time() + interval
            self.check_now(notify=True)
        return True

    def _config_signature(self) -> tuple:
        try:
            stat = os.stat(self.config.config_file)
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return (0, 0)

    def _reload_config_if_changed(self) -> bool:
        signature = self._config_signature()
        if signature == self._refreshed_config:
            return True
        self._refreshed_config = signature
        previous_language = i18n.LANGUAGE
        self.config = Config.load()
        if self.config.language != previous_language:
            i18n.configure(self.config.language)
            Gtk.Widget.set_default_direction(i18n.direction())
        self._next_check = min(self._next_check,
                               time.time() + max(300, self.config.update_interval))
        self._rebuild_menu()
        return True

    def _on_signal(self) -> bool:
        self.quit()
        return False

    # --------------------------------------------------------------- dbus
    def _register_dbus(self) -> None:
        try:
            node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)

            def on_bus(connection, _name) -> None:  # noqa: ANN001
                try:
                    connection.register_object(
                        DBUS_PATH, node.interfaces[0],
                        self._on_method_call, None, None,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._log(f"cannot register D-Bus object: {exc}")

            self._dbus_owner = Gio.bus_own_name(
                Gio.BusType.SESSION, DBUS_NAME,
                Gio.BusNameOwnerFlags.NONE, on_bus, None, None,
            )
        except Exception as exc:  # noqa: BLE001
            self._log(f"D-Bus unavailable: {exc}")

    def _on_method_call(self, _connection, _sender, _path, _iface, method,  # noqa: ANN001
                        _params, invocation) -> None:
        if method == "CheckUpdates":
            self.check_now(notify=False)
            payload = self._status_payload()
        elif method == "RefreshAur":
            self.refresh_aur()
            payload = json.dumps({"started": True}, ensure_ascii=False)
        elif method == "ShowWindow":
            self._open_gui("library")
            payload = json.dumps({"ok": True}, ensure_ascii=False)
        else:
            payload = self._status_payload()
        invocation.return_value(GLib.Variant("(s)", (payload,)))

    def _status_payload(self) -> str:
        report = self.report
        system_updates = getattr(self, "system_updates", [])
        library_updates = report.update_count if report else 0
        payload = {
            "version": __version__,
            "pid": os.getpid(),
            "packages": len(self.library),
            "updates": library_updates,
            "system_updates": len(system_updates),
            "total_updates": library_updates + len(system_updates),
            "checked_at": report.checked_at if report else 0,
            "aur_packages": report.aur_packages if report else 0,
            "entries": [
                {
                    "name": entry.name,
                    "installed": entry.installed_version,
                    "latest": entry.latest_version,
                    "source": entry.source,
                }
                for entry in (report.updates if report else [])
            ],
            "system_entries": [
                {
                    "name": entry.name,
                    "installed": entry.installed_version,
                    "latest": entry.latest_version,
                    "source": "repo",
                }
                for entry in system_updates
            ],
        }
        return json.dumps(payload, ensure_ascii=False)

    def _emit_updates(self) -> None:
        try:
            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            connection.emit_signal(
                None, DBUS_PATH, DBUS_IFACE, "UpdatesChanged",
                GLib.Variant("(s)", (self._status_payload(),)),
            )
        except Exception:  # noqa: BLE001
            pass

    # --------------------------------------------------------------- misc
    def _open_gui(self, view: str = "library") -> None:
        env = os.environ.copy()
        env["ARCHPACK_VIEW"] = view
        argv = [sys.executable, "-m", "archpack", "gui", "--view", view]
        self._gui_processes = [
            process for process in self._gui_processes
            if process.poll() is None
        ]
        try:
            process = subprocess.Popen(
                argv, env=env, start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._gui_processes.append(process)
        except OSError as exc:
            self._log(f"cannot open GUI: {exc}")

    def _log(self, message: str) -> None:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)

    def quit(self, close_gui: bool = False) -> None:
        """Stop the tray service; optionally close the running GUI first."""
        if self._quitting:
            return
        self._quitting = True
        self._log(
            "tray service stopping"
            + ("; closing the ArchPack GUI" if close_gui else ""))
        if close_gui and (
                service_manager.gui_pid() is not None
                or any(process.poll() is None
                       for process in self._gui_processes)):
            # Closing the GUI can block briefly; keep the GTK loop alive but
            # make sure the process cannot exit before this thread finishes.
            threading.Thread(
                target=self._close_gui_then_quit, daemon=False).start()
            return
        self._really_quit()

    def _close_gui_then_quit(self) -> None:
        try:
            service_manager.close_gui()
        except Exception as exc:  # noqa: BLE001
            self._log(f"closing the GUI failed: {exc}")
        for process in self._gui_processes:
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
        GLib.idle_add(self._really_quit)

    def _really_quit(self) -> None:
        if self._quit_done:
            return
        self._quit_done = True
        if self._dbus_owner is not None:
            try:
                Gio.bus_unown_name(self._dbus_owner)
            except Exception:  # noqa: BLE001
                pass
        service_manager.clear_pidfile()
        Gtk.main_quit()


def _run_async(function, on_done=None, on_error=None) -> None:  # noqa: ANN001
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


def main(argv: list[str] | None = None) -> int:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("XDG_SESSION_TYPE")):
        print("ArchPack service: no graphical session found", file=sys.stderr)
        return 1
    existing = service_manager.running_pid()
    if existing is not None and existing != os.getpid():
        print(f"ArchPack service already running (PID {existing})", flush=True)
        return 0
    config = Config.load()
    i18n.configure(os.environ.get("ARCHPACK_LANG") or config.language)
    Gtk.Widget.set_default_direction(i18n.direction())
    ensure_user_icons()
    Gtk.IconTheme.get_default().rescan_if_needed()
    service_manager.write_pidfile()
    try:
        TrayService(config)
    except Exception as exc:  # noqa: BLE001
        print(f"ArchPack service: cannot start tray: {exc}", file=sys.stderr)
        service_manager.clear_pidfile()
        return 2
    print(f"ArchPack service {__version__} started (PID {os.getpid()})", flush=True)
    try:
        Gtk.main()
    finally:
        service_manager.clear_pidfile()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
