"""Make the ArchPack application and tray icons discoverable.

Some icon-theme caches are stale after a package upgrade, which makes the
tray fall back to a generic icon and hides the ArchPack icon in the sidebar.
Copying the packaged SVGs into the user's hicolor theme and refreshing that
theme's cache is cheap and works without root privileges.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

APP_ICON = "io.github.archpack.ArchPack"
TRAY_ICON = f"{APP_ICON}-tray"

_SYSTEM_ICON_DIRS = (
    Path("/usr/share/icons/hicolor/scalable/apps"),
    Path("/usr/local/share/icons/hicolor/scalable/apps"),
    Path("/usr/share/archpack/icons"),
)
# In a source checkout this is <project>/data; in an installed package the
# path does not exist and is skipped.
_SOURCE_DATA = Path(__file__).resolve().parents[3] / "data"


def _user_icon_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(os.path.expanduser(base)) / "icons"


def icon_sources(name: str) -> list[Path]:
    """Return candidate SVG paths for an icon name, including source tree."""
    return [
        directory / f"{name}.svg"
        for directory in (*_SYSTEM_ICON_DIRS, _SOURCE_DATA)
    ]


def icon_file(name: str) -> Path | None:
    for path in icon_sources(name):
        if path.is_file():
            return path
    return None


def _copy_if_changed(source: Path, target: Path) -> bool:
    try:
        content = source.read_bytes()
    except OSError:
        return False
    try:
        if target.is_file() and target.read_bytes() == content:
            return False
    except OSError:
        pass
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    except OSError:
        return False
    return True


def ensure_user_icons(refresh_cache: bool = True) -> list[str]:
    """Ensure the app and tray icons exist in the user's icon theme.

    Returns the names that were refreshed.  A missing icon theme cache is
    updated with ``gtk-update-icon-cache`` when available; callers can force
    GTK to rescan afterwards for the current process.
    """
    root = _user_icon_root()
    target = root / "hicolor/scalable/apps"
    changed: list[str] = []
    for name in (APP_ICON, TRAY_ICON):
        source = icon_file(name)
        if source is None:
            continue
        if _copy_if_changed(source, target / source.name):
            changed.append(name)

    index = root / "hicolor/index.theme"
    system_index = Path("/usr/share/icons/hicolor/index.theme")
    if not index.is_file() and system_index.is_file():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(system_index, index)
            changed.append("index.theme")
        except OSError:
            pass

    if changed and refresh_cache:
        executable = shutil.which("gtk-update-icon-cache")
        if executable:
            try:
                subprocess.run(
                    [executable, "-f", "-t", str(root / "hicolor")],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False, timeout=15,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    return changed
