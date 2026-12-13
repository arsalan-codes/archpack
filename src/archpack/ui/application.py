"""Adw.Application entry point."""

from __future__ import annotations

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .. import APP_ID, APP_NAME  # noqa: E402
from .. import i18n  # noqa: E402
from .window import MainWindow  # noqa: E402


class ArchPackApplication(Adw.Application):
    def __init__(self) -> None:
        flags = Gio.ApplicationFlags.HANDLES_OPEN
        if os.environ.get("ARCHPACK_NON_UNIQUE") == "1":
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(
            application_id=APP_ID,
            flags=flags,
        )
        self._window: MainWindow | None = None
        self._pending: str | None = None
        self._quitting = False
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.connect("activate", self._on_activate)
        self.connect("open", self._on_open)
        self.connect("startup", self._on_startup)
        self.connect("shutdown", self._on_shutdown)

    def _on_startup(self, _app) -> None:  # noqa: ANN001
        GLib.set_application_name(APP_NAME)
        from ..config import Config

        i18n.configure(os.environ.get("ARCHPACK_LANG") or Config.load().language)
        Gtk.Widget.set_default_direction(i18n.direction())
        from .icons import ensure_user_icons

        ensure_user_icons()
        display = Gdk.Display.get_default()
        if display is not None:
            theme = Gtk.IconTheme.get_for_display(display)
            rescan = getattr(theme, "rescan_if_needed", None)
            if callable(rescan):
                rescan()
        provider = Gtk.CssProvider()
        css_path = os.path.join(os.path.dirname(__file__), "style.css")
        try:
            provider.load_from_path(css_path)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
        except Exception:
            pass
        self._ensure_service()

    def _ensure_service(self) -> None:
        """Make sure the tray service is running; retry it while the GUI runs."""
        from ..config import Config
        from ..core import service

        config = Config.load()
        if config.service_autostart:
            service.enable_autostart()
        if not service.is_running():
            service.start()
        GLib.timeout_add_seconds(15, self._service_watchdog)

    def _service_watchdog(self) -> bool:
        if self._quitting:
            return False
        from ..core import service

        if not service.is_running():
            service.start()
        return True

    def _on_shutdown(self, _app) -> None:  # noqa: ANN001
        self._quitting = True
        if self._window is not None:
            self._window.shutdown()

    def _on_activate(self, _app) -> None:  # noqa: ANN001
        self._present()

    def reload_window(self) -> None:
        """Destroy and recreate the window after a language switch."""
        Gtk.Widget.set_default_direction(i18n.direction())
        self.hold()
        try:
            old = self._window
            self._window = None
            if old is not None:
                old.destroy()
            self._present()
        finally:
            self.release()

    def _on_open(self, _app, files, _n, _hint) -> None:  # noqa: ANN001
        path = files[0].get_path() if files else None
        if path:
            self._pending = path
        self._present()

    def _present(self) -> None:
        if self._window is None:
            self._window = MainWindow(self)
        self._window.present()
        if self._pending:
            path, self._pending = self._pending, None
            self._window.open_path(path)


def main(argv: list[str] | None = None) -> int:
    app = ArchPackApplication()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
