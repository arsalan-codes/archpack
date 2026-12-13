"""Embedded terminal (VTE) used for package operations and manual commands."""

from __future__ import annotations

import os
import signal
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Vte", "3.91")

from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte  # noqa: E402

from ..core.progress import InstallProgress  # noqa: E402
from ..i18n import tr  # noqa: E402
from .widgets import localize_tree, page_heading  # noqa: E402

_SHELL = os.environ.get("SHELL") or "/bin/bash"

_PALETTE = [
    "#1c1f2b", "#f07178", "#7fd88f", "#ffcb6b",
    "#82aaff", "#c792ea", "#89ddff", "#d0d0d0",
    "#4b5263", "#ff8b92", "#9ce4a8", "#ffd28a",
    "#9cc4ff", "#d9b3ff", "#a3e8ff", "#ffffff",
]


def _rgba(value: str) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.parse(value)
    return color


class TerminalView(Gtk.Box):
    """A VTE terminal embedded in the ArchPack window."""

    def __init__(self, window) -> None:  # noqa: ANN001
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.window = window
        self.config = window.config
        self._pid: int | None = None
        self._running = False
        self._mode: str | None = None
        self._pending: tuple[list[str], str, object | None] | None = None
        self._on_done = None
        self._cancellable = Gio.Cancellable()
        self._operation = ""
        self._had_operation = False
        self._kill_on_spawn = False
        self.progress = InstallProgress()
        self._last_progress_read = 0.0
        self._progress_timer = 0
        self._hide_timer = 0
        self._content_dirty = False
        self.last_exit_code: int | None = None
        self._build()

    # ------------------------------------------------------------------ ui
    def _build(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header.set_margin_top(22)
        header.set_margin_bottom(8)
        header.set_margin_start(24)
        header.set_margin_end(24)
        header.append(page_heading(
            tr("ترمینال"),
            tr("اجرای pacman، yay و دستورات دلخواه داخل ArchPack"),
        ))
        self.append(header)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        toolbar.set_margin_start(24)
        toolbar.set_margin_end(24)
        toolbar.set_margin_bottom(6)

        self.status_dot = Gtk.Box()
        self.status_dot.set_size_request(8, 8)
        self.status_dot.set_valign(Gtk.Align.CENTER)
        self.status_dot.add_css_class("status-dot")
        toolbar.append(self.status_dot)

        self.operation_label = Gtk.Label(label=tr("پوسته"), xalign=0)
        self.operation_label.add_css_class("section-heading")
        self.operation_label.set_hexpand(True)
        self.operation_label.set_ellipsize(Pango.EllipsizeMode.END)
        toolbar.append(self.operation_label)

        self.status_label = Gtk.Label(label=tr("آماده"), xalign=0)
        self.status_label.add_css_class("app-subtitle")
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        toolbar.append(self.status_label)

        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        toolbar.append(self.spinner)

        self.shell_button = Gtk.Button(icon_name="utilities-terminal-symbolic")
        self.shell_button.add_css_class("flat")
        self.shell_button.set_tooltip_text(tr("پوستهٔ جدید"))
        self.shell_button.connect("clicked", lambda *_: self._start_shell())
        toolbar.append(self.shell_button)

        self.copy_button = Gtk.Button(icon_name="edit-copy-symbolic")
        self.copy_button.add_css_class("flat")
        self.copy_button.set_tooltip_text(tr("کپی خروجی"))
        self.copy_button.connect("clicked", lambda *_: self._copy_output())
        toolbar.append(self.copy_button)

        self.clear_button = Gtk.Button(icon_name="edit-clear-symbolic")
        self.clear_button.add_css_class("flat")
        self.clear_button.set_tooltip_text(tr("پاک کردن"))
        self.clear_button.connect("clicked", lambda *_: self._clear())
        toolbar.append(self.clear_button)

        self.stop_button = Gtk.Button(icon_name="process-stop-symbolic")
        self.stop_button.add_css_class("flat")
        self.stop_button.set_tooltip_text(tr("توقف"))
        self.stop_button.set_sensitive(False)
        self.stop_button.connect("clicked", lambda *_: self.stop())
        toolbar.append(self.stop_button)
        self.append(toolbar)

        self.progress_revealer = Gtk.Revealer(
            transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
            transition_duration=180,
        )
        self.progress_revealer.set_reveal_child(False)
        progress_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        progress_box.set_margin_start(24)
        progress_box.set_margin_end(24)
        progress_box.set_margin_bottom(6)
        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_hexpand(True)
        self.progress_bar.set_valign(Gtk.Align.CENTER)
        self.progress_bar.add_css_class("install-progress")
        progress_box.append(self.progress_bar)
        self.progress_detail = Gtk.Label(xalign=0)
        self.progress_detail.add_css_class("app-subtitle")
        self.progress_detail.set_ellipsize(Pango.EllipsizeMode.END)
        self.progress_detail.set_max_width_chars(42)
        progress_box.append(self.progress_detail)
        self.progress_percent = Gtk.Label(label="0%")
        self.progress_percent.add_css_class("mono")
        self.progress_percent.set_width_chars(4)
        self.progress_percent.set_xalign(1.0)
        progress_box.append(self.progress_percent)
        self.progress_revealer.set_child(progress_box)
        self.append(self.progress_revealer)

        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        frame.add_css_class("terminal-frame")
        frame.set_margin_start(22)
        frame.set_margin_end(22)
        frame.set_margin_bottom(10)
        frame.set_vexpand(True)

        self.terminal = Vte.Terminal()
        self.terminal.set_scrollback_lines(20000)
        self.terminal.set_font(Pango.FontDescription("Monospace 11"))
        self.terminal.set_cursor_blink_mode(Vte.CursorBlinkMode.ON)
        self.terminal.set_input_enabled(True)
        self.terminal.set_hexpand(True)
        self.terminal.set_vexpand(True)
        self.terminal.set_colors(
            _rgba("#e6e6f0"), _rgba("#11131a"), [_rgba(c) for c in _PALETTE])
        self.terminal.connect("child-exited", self._on_child_exited)
        self.terminal.connect("contents-changed", self._on_contents_changed)
        frame.append(self.terminal)
        self.append(frame)

        hint = Gtk.Label(
            label=tr("برای اجرای دستور، داخل ترمینال تایپ کنید؛ خروجی نصب‌ها هم اینجا نمایش داده می‌شود."),
            xalign=0,
        )
        hint.add_css_class("app-subtitle")
        hint.set_margin_start(26)
        hint.set_margin_end(26)
        hint.set_margin_bottom(16)
        self.append(hint)
        localize_tree(self)

    # --------------------------------------------------------------- state
    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_operation(self) -> bool:
        return self._mode == "operation"

    def on_shown(self) -> None:
        self.terminal.grab_focus()
        if (not self._running and self._pid is None
                and not self._had_operation):
            self._start_shell()

    # ------------------------------------------------------------- spawning
    def _start_shell(self) -> None:
        if self._running:
            self.window.toast("عملیات در حال اجراست؛ ابتدا آن را متوقف کنید")
            return
        self._spawn([_SHELL, "-l"], "پوسته", None, "shell")

    def run(self, argv: list[str], title: str,
            on_done=None) -> bool:  # noqa: ANN001
        """Run an operation; returns False if another operation is active."""
        if self._running and self._mode == "operation":
            self.window.toast("عملیات دیگری در حال اجراست")
            return False
        if self._running and self._mode == "shell":
            self._pending = (list(argv), title, on_done)
            self._terminate()
            return True
        self._spawn(list(argv), title, on_done, "operation")
        return True

    def _spawn(self, argv: list[str], title: str, on_done, mode: str) -> None:  # noqa: ANN001
        self._mode = mode
        self._kill_on_spawn = False
        if mode == "operation":
            self._had_operation = True
        self._running = True
        self._on_done = on_done
        self._operation = title
        self.last_exit_code = None
        self.operation_label.set_text(tr(title))
        self._set_status(tr("در حال اجرا…"), "warn")
        self.spinner.start()
        self.stop_button.set_sensitive(True)
        self.shell_button.set_sensitive(False)
        self.terminal.reset(True, True)
        if mode == "operation":
            self.progress.start(tr("در حال آماده‌سازی…"))
            self._last_progress_read = time.monotonic()
            self.progress_revealer.set_reveal_child(True)
            self._update_progress()
            self._start_progress_sampling()
        env = os.environ.copy()
        env.setdefault("TERM", "xterm-256color")
        env["COLORTERM"] = "truecolor"
        envv = [f"{key}={value}" for key, value in env.items() if "=" not in key]
        try:
            self.terminal.spawn_async(
                Vte.PtyFlags.DEFAULT,
                os.path.expanduser("~"),
                argv,
                envv,
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                -1,
                self._cancellable,
                self._on_spawned,
                None,
            )
        except (GLib.Error, TypeError) as exc:
            self._running = False
            self._pid = None
            self._pending = None
            self._mode = None
            self._kill_on_spawn = False
            self._set_status(tr(f"اجرای دستور ناموفق بود: {exc}"), "error")
            self.spinner.stop()
            self.stop_button.set_sensitive(False)
            self.shell_button.set_sensitive(True)
            GLib.idle_add(self._finish, 127)
        GLib.timeout_add(120, self._focus_terminal)

    def _focus_terminal(self) -> bool:
        self.terminal.grab_focus()
        return False

    def _on_spawned(self, _terminal, pid: int, error, _data=None) -> None:  # noqa: ANN001
        if error is not None:
            self._running = False
            self._pid = None
            self._pending = None
            self._mode = None
            self.spinner.stop()
            self.stop_button.set_sensitive(False)
            self.shell_button.set_sensitive(True)
            self._set_status(tr("اجرای دستور ناموفق بود"), "error")
            self._finish(127)
            return
        self._pid = pid
        if self._kill_on_spawn:
            self._kill_on_spawn = False
            self._signal_child(pid, signal.SIGKILL)
            return
        self.terminal.grab_focus()

    def _on_child_exited(self, _terminal, status: int) -> None:
        try:
            code = os.waitstatus_to_exitcode(status)
        except (ValueError, OverflowError):
            code = status
        if code < 0:
            code = 128 - code
        self._pid = None
        self._running = False
        self.last_exit_code = code
        pending, self._pending = self._pending, None
        if pending is not None:
            argv, title, callback = pending
            self._spawn(argv, title, callback, "operation")
            return
        if self._mode == "shell":
            self._set_status(tr("پوسته بسته شد"), "ok" if code == 0 else "error")
            self.shell_button.set_sensitive(True)
            self.spinner.stop()
            self.stop_button.set_sensitive(False)
            self._mode = None
            self._hide_progress()
            return
        self._set_status(
            tr(f"پایان یافت (کد {code})") if code == 0
            else tr(f"خطا (کد {code})"),
            "ok" if code == 0 else "error",
        )
        self._stop_progress_sampling()
        self._read_progress()
        if code == 0:
            self.progress.finish()
        else:
            self.progress.fail(tr("عملیات با خطا پایان یافت"))
        self._update_progress()
        self.shell_button.set_sensitive(True)
        self.spinner.stop()
        self.stop_button.set_sensitive(False)
        self._mode = None
        self._finish(code)
        if not self._hide_timer:
            self._hide_timer = GLib.timeout_add(
                1400, self._hide_progress_if_idle)

    def _start_progress_sampling(self) -> None:
        self._stop_progress_sampling()
        self._progress_timer = GLib.timeout_add(150, self._sample_progress)

    def _stop_progress_sampling(self) -> None:
        if self._progress_timer:
            GLib.source_remove(self._progress_timer)
            self._progress_timer = 0

    def _sample_progress(self) -> bool:
        if not self._running or self._mode != "operation":
            self._progress_timer = 0
            return False
        if self._content_dirty:
            self._content_dirty = False
            self._read_progress()
        return True

    def _read_progress(self) -> bool:
        try:
            text = self.terminal.get_text_format(Vte.Format.TEXT) or ""
        except Exception:  # noqa: BLE001
            return False
        if not text:
            return False
        if self.progress.feed(text[-16000:]):
            self._update_progress()
            return True
        return False

    def _on_contents_changed(self, *_args) -> None:  # noqa: ANN002
        self._content_dirty = True
        if not self._running or self._mode != "operation":
            return
        now = time.monotonic()
        if now - self._last_progress_read < 0.12:
            return
        self._last_progress_read = now
        self._read_progress()

    def _update_progress(self) -> None:
        percent = self.progress.percent
        self.progress_bar.set_fraction(percent / 100.0)
        self.progress_percent.set_text(f"{percent}%")
        detail = self.progress.message.strip()
        self.progress_detail.set_text(detail[-120:])
        if detail:
            self.progress_bar.set_tooltip_text(detail)
        self.window.set_operation_progress(percent, detail)

    def _hide_progress(self) -> None:
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        self.progress_revealer.set_reveal_child(False)
        self.window.set_operation_progress(None)

    def _hide_progress_if_idle(self) -> bool:
        self._hide_timer = 0
        if not self._running:
            self.progress_revealer.set_reveal_child(False)
            self.window.set_operation_progress(None)
        return False

    def _finish(self, code: int) -> None:
        callback, self._on_done = self._on_done, None
        if callback is not None:
            callback(code)

    # -------------------------------------------------------------- control
    @staticmethod
    def _signal_child(pid: int, sig: int) -> None:
        """Signal the child's whole process group so sudo/pacman die too."""
        try:
            os.killpg(pid, sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                pass

    def _terminate(self) -> None:
        pid = self._pid
        if pid is None:
            # The spawn is still in flight: kill the child as soon as it exists.
            self._kill_on_spawn = True
            return
        if self._mode == "shell":
            # Interactive bash ignores SIGTERM, so a shell must be force-killed
            # before the queued package operation starts.
            self._signal_child(pid, signal.SIGKILL)
        else:
            self.terminal.feed_child(b"\x03")
            GLib.timeout_add(600, self._force_kill, pid)

    @classmethod
    def _force_kill(cls, pid: int) -> bool:
        cls._signal_child(pid, signal.SIGKILL)
        return False

    def stop(self) -> None:
        if not self._running:
            return
        self._set_status(tr("در حال توقف…"), "warn")
        self._terminate()

    def shutdown(self) -> None:
        pid = self._pid
        self._pending = None
        self._kill_on_spawn = False
        self._stop_progress_sampling()
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        if pid is not None:
            self._signal_child(pid, signal.SIGKILL)
        self._pid = None
        self._running = False

    def _clear(self) -> None:
        self.terminal.reset(True, True)

    def _copy_output(self) -> None:
        try:
            text = self.terminal.get_text_format(Vte.Format.TEXT)
        except Exception:  # noqa: BLE001
            text = None
        if text:
            self.window.copy_text(text)
            self.window.toast("خروجی کپی شد")
        else:
            self.window.toast("خروجی‌ای برای کپی وجود ندارد")

    def _set_status(self, text: str, kind: str) -> None:
        self.status_label.set_text(text)
        for name in ("ok", "warn", "error"):
            self.status_dot.remove_css_class(name)
            self.status_label.remove_css_class(f"status-{name}")
        self.status_dot.add_css_class(kind)
        if kind == "ok":
            self.status_label.add_css_class("status-ok")
        elif kind == "warn":
            self.status_label.add_css_class("status-warn")
        else:
            self.status_label.add_css_class("status-error")
