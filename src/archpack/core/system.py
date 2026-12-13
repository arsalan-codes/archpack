"""Thin wrappers around pacman queries used across the application."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass

from ..i18n import tr

LOCAL_DB = "/var/lib/pacman/local"
_installed_cache: tuple[float, dict[str, str]] | None = None
_foreign_cache: tuple[float, dict[str, str]] | None = None


def _db_signature() -> float:
    try:
        return os.stat(LOCAL_DB).st_mtime
    except OSError:
        return 0.0


def run(argv: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout,
    )


def pacman_available() -> bool:
    return shutil.which("pacman") is not None


def installed_versions(force: bool = False) -> dict[str, str]:
    """Map of installed package name -> version, cached on the local db mtime."""
    global _installed_cache
    signature = _db_signature()
    if not force and _installed_cache and _installed_cache[0] == signature:
        return _installed_cache[1]
    versions: dict[str, str] = {}
    if pacman_available():
        try:
            result = run(["pacman", "-Q"], timeout=40)
            for line in result.stdout.splitlines():
                name, _, version = line.partition(" ")
                if name:
                    versions[name] = version.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    _installed_cache = (signature, versions)
    return versions


def installed(name: str) -> str | None:
    return installed_versions().get(name)


@dataclass(frozen=True)
class SystemUpdate:
    """An installed package with a newer version in the official repositories."""

    name: str
    installed_version: str
    latest_version: str


def upgradable_packages() -> list[SystemUpdate]:
    """Official repository updates reported by ``pacman -Qu``."""
    if not pacman_available():
        return []
    try:
        result = run(["pacman", "-Qu"], timeout=40)
    except (OSError, subprocess.SubprocessError):
        return []
    updates: list[SystemUpdate] = []
    for line in result.stdout.splitlines():
        if " -> " not in line:
            continue
        left, _, right = line.partition(" -> ")
        name, _, installed = left.rpartition(" ")
        latest = right.split(" ", 1)[0].strip()
        if name and installed and latest:
            updates.append(SystemUpdate(name, installed, latest))
    updates.sort(key=lambda item: item.name.lower())
    return updates


def foreign_packages(force: bool = False) -> dict[str, str]:
    """Packages that are not in any sync database (typically AUR builds)."""
    global _foreign_cache
    signature = _db_signature()
    if not force and _foreign_cache and _foreign_cache[0] == signature:
        return _foreign_cache[1]
    result_versions: dict[str, str] = {}
    if pacman_available():
        try:
            result = run(["pacman", "-Qm"], timeout=40)
            for line in result.stdout.splitlines():
                name, _, version = line.partition(" ")
                if name:
                    result_versions[name] = version.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    _foreign_cache = (signature, result_versions)
    return result_versions


def helper() -> str | None:
    return shutil.which("yay") or shutil.which("paru")


def terminal_available() -> bool:
    for name in ("konsole", "kgx", "gnome-terminal", "alacritty", "kitty", "foot", "xterm"):
        if shutil.which(name):
            return True
    return False


def now() -> float:
    return time.time()


def format_age(seconds: float | None) -> str:
    """Human readable duration in Persian."""
    if seconds is None:
        return tr("نامشخص")
    seconds = max(0, int(seconds))
    if seconds < 90:
        return tr("همین حالا")
    minutes = seconds // 60
    if minutes < 60:
        return tr(f"{minutes} دقیقه پیش")
    hours = minutes // 60
    if hours < 24:
        return tr(f"{hours} ساعت پیش")
    days = hours // 24
    if days < 30:
        return tr(f"{days} روز پیش")
    return tr(f"{days // 30} ماه پیش")
