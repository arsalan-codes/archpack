"""Background tray service lifecycle.

The service is a normal user process (not root): it owns the tray icon, checks
for updates periodically and reports its state over D-Bus.  Autostart uses the
XDG autostart directory so it works in Plasma, GNOME and every other desktop.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

from ..config import cache_dir

PID_FILE = os.path.join(cache_dir(), "service.pid")
LOG_FILE = os.path.join(cache_dir(), "service.log")
AUTOSTART_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "autostart", "archpack-service.desktop",
)
LEGACY_AUTOSTART_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
    "autostart", "archdeb-service.desktop",
)

GUI_APP_ID = "io.github.archpack.ArchPack"
GUI_OBJECT_PATH = "/io/github/archpack/ArchPack"
SERVICE_NAME = "io.github.archpack.ArchPack.Service"
LEGACY_SERVICE_NAME = "io.github.archdeb.ArchDeb.Service"

_AUTOSTART = """[Desktop Entry]
Type=Application
Name=ArchPack Service
Name[fa]=سرویس ArchPack
Comment=Tray icon and update checker for ArchPack
Comment[fa]=آیکون systray و بررسی به‌روزرسانی برای ArchPack
Exec=archpack-service
Icon=io.github.archpack.ArchPack
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
X-KDE-autostart-after=panel
"""


def _read_pid() -> int | None:
    try:
        with open(PID_FILE, "r", encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            cmdline = handle.read().decode("utf-8", "replace")
        return "archpack" in cmdline
    except OSError:
        return True


def write_pidfile(pid: int | None = None) -> None:
    try:
        os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
        with open(PID_FILE, "w", encoding="utf-8") as handle:
            handle.write(str(pid or os.getpid()))
    except OSError:
        pass


def clear_pidfile() -> None:
    try:
        os.unlink(PID_FILE)
    except OSError:
        pass


def _dbus_pid(name: str) -> int | None:
    """Resolve a session-bus name to its PID (survives a lost pidfile)."""
    from gi.repository import Gio, GLib

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (name,)), None,
            Gio.DBusCallFlags.NONE, 1000, None,
        )
        return int(reply.unpack()[0])
    except Exception:  # noqa: BLE001
        return None


def _cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def stop_legacy() -> None:
    """Stop the pre-rename ArchDeb tray so only one icon remains."""
    try:
        os.unlink(LEGACY_AUTOSTART_FILE)
    except OSError:
        pass
    pid = _dbus_pid(LEGACY_SERVICE_NAME)
    if pid is None:
        legacy_cache = os.path.join(os.path.dirname(cache_dir()), "archdeb")
        try:
            with open(os.path.join(legacy_cache, "service.pid"),
                      "r", encoding="utf-8") as handle:
                pid = int(handle.read().strip())
        except (OSError, ValueError):
            pid = None
    if pid is None or "archdeb" not in _cmdline(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if not _alive_any(pid):
            return
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _alive_any(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def running_pid() -> int | None:
    pid = _read_pid()
    if pid is not None and _alive(pid):
        return pid
    # The pidfile can be lost while the service is still alive (for example
    # after an upgrade or a crash during shutdown). Recover it from D-Bus so
    # the GUI never starts a second tray icon.
    owner = _dbus_pid(SERVICE_NAME)
    if owner is not None and _alive(owner):
        write_pidfile(owner)
        return owner
    if pid is not None:
        clear_pidfile()
    return None


def is_running() -> bool:
    return running_pid() is not None


# ------------------------------------------------------------------- GUI
def gui_pid() -> int | None:
    """PID owning the ArchPack GUI's D-Bus name, if a GUI is running."""
    from gi.repository import Gio, GLib

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (GUI_APP_ID,)), None,
            Gio.DBusCallFlags.NONE, 1000, None,
        )
        return int(reply.unpack()[0])
    except Exception:  # noqa: BLE001
        return None


def request_gui_quit() -> bool:
    """Invoke the GUI's ``app.quit`` action over D-Bus."""
    from gi.repository import Gio, GLib

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            GUI_APP_ID, GUI_OBJECT_PATH, "org.gtk.Actions", "Activate",
            GLib.Variant("(sava{sv})", ("quit", [], {})),
            None, Gio.DBusCallFlags.NONE, 1500, None,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def close_gui(timeout: float = 4.0) -> bool:
    """Close the running GUI, falling back to signals if it misbehaves."""
    pid = gui_pid()
    if pid is None:
        return True
    request_gui_quit()
    deadline = time.time() + max(0.5, timeout)
    while time.time() < deadline:
        if gui_pid() is None:
            return True
        time.sleep(0.1)
    for sig, wait in ((signal.SIGTERM, 1.5), (signal.SIGKILL, 0.5)):
        try:
            os.kill(pid, sig)
        except OSError:
            return gui_pid() is None
        end = time.time() + wait
        while time.time() < end:
            if gui_pid() is None:
                return True
            time.sleep(0.1)
    return gui_pid() is None


def autostart_enabled() -> bool:
    return os.path.isfile(AUTOSTART_FILE)


def enable_autostart() -> bool:
    try:
        os.unlink(LEGACY_AUTOSTART_FILE)
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
        with open(AUTOSTART_FILE, "w", encoding="utf-8") as handle:
            handle.write(_AUTOSTART)
        return True
    except OSError:
        return False


def disable_autostart() -> bool:
    try:
        os.unlink(AUTOSTART_FILE)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _service_argv() -> list[str]:
    return [sys.executable, "-m", "archpack", "service", "run"]


def start() -> tuple[bool, str]:
    stop_legacy()
    pid = running_pid()
    if pid is not None:
        return True, f"سرویس از قبل در حال اجراست (PID {pid})"
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    try:
        with open(LOG_FILE, "ab") as log:
            subprocess.Popen(
                _service_argv(),
                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=os.environ.copy(),
            )
    except OSError as exc:
        return False, f"اجرای سرویس ناموفق بود: {exc}"
    for _ in range(40):
        time.sleep(0.1)
        pid = running_pid()
        if pid is not None:
            return True, f"سرویس اجرا شد (PID {pid})"
    return False, f"سرویس بالا نیامد؛ گزارش: {LOG_FILE}"


def stop(timeout: float = 5.0) -> tuple[bool, str]:
    pid = running_pid()
    if pid is None:
        return True, "سرویس در حال اجرا نیست"
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return False, str(exc)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _alive(pid):
            clear_pidfile()
            return True, "سرویس متوقف شد"
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    clear_pidfile()
    return True, "سرویس به‌اجبار متوقف شد"


def restart() -> tuple[bool, str]:
    stop()
    return start()


def status() -> dict:
    pid = running_pid()
    return {
        "running": pid is not None,
        "pid": pid,
        "autostart": autostart_enabled(),
        "autostart_file": AUTOSTART_FILE,
        "pid_file": PID_FILE,
        "log_file": LOG_FILE,
        "log_tail": log_tail(12) if pid is not None else "",
    }


def log_tail(lines: int = 40) -> str:
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.readlines()
    except OSError:
        return ""
    return "".join(content[-lines:]).strip()
