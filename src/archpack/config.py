"""User configuration, defaults and persistence."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field, fields

APP_DIR = "archpack"
LEGACY_DIR = "archdeb"


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _xdg(env: str, default: str) -> str:
    base = os.environ.get(env, "")
    if base and os.path.isabs(base):
        root = base
        target = os.path.join(root, APP_DIR)
    else:
        expanded = _expand(default)
        root = os.path.dirname(expanded)
        target = expanded
    # One-time migration from the old ArchDeb identity so users keep their
    # settings, library and cached AUR index after the rename.
    legacy = os.path.join(root, LEGACY_DIR)
    if os.path.isdir(legacy) and not os.path.exists(target):
        try:
            shutil.copytree(legacy, target)
        except OSError:
            pass
    return target


def config_dir() -> str:
    return _xdg("XDG_CONFIG_HOME", "~/.config/archpack")


def data_dir() -> str:
    return _xdg("XDG_DATA_HOME", "~/.local/share/archpack")


def cache_dir() -> str:
    return _xdg("XDG_CACHE_HOME", "~/.cache/archpack")


def detect_packager() -> str:
    try:
        text = open("/etc/makepkg.conf", "r", encoding="utf-8", errors="replace").read()
        match = re.search(r"^\s*PACKAGER=\"?([^\"\n]+)\"?", text, re.MULTILINE)
        if match and match.group(1).strip():
            return match.group(1).strip()
    except OSError:
        pass
    user = os.environ.get("USER") or "user"
    return f"ArchPack <{user}@localhost>"


@dataclass
class Config:
    language: str = "fa"
    output_dir: str = field(default_factory=lambda: _expand(
        os.environ.get("ARCHPACK_OUTPUT_DIR", "~/archpack-out")))
    packager: str = field(default_factory=detect_packager)
    compression_level: int = 3
    run_namcap: bool = True
    keep_workdir: bool = False
    cache_dir: str = field(default_factory=cache_dir)
    work_root: str = field(default_factory=lambda: os.path.join(cache_dir(), "work"))
    exclude_docs: bool = False
    strict: bool = False
    name_override: str | None = None

    # Dependency resolution
    aur_enabled: bool = True
    aur_max_age: int = 6 * 3600
    check_alternatives: bool = True
    vendor_debs: list[str] = field(default_factory=list)

    # Updates and monitoring
    quiet_install: bool = True
    update_check_on_start: bool = True
    update_interval: int = 3600
    notify_updates: bool = True
    watch_dirs: list[str] = field(default_factory=lambda: [_expand("~/Downloads")])

    # Mirror selection (aprepo)
    mirror_country: str = ""
    mirror_protocol: str = "https"
    mirror_sort: str = "rate"
    mirror_number: int = 10
    mirror_latest: int = 24
    mirror_rate: bool = True

    # Tray service
    service_autostart: bool = True
    aur_helper: str = "auto"

    # --------------------------------------------------------------- paths
    @property
    def config_file(self) -> str:
        return os.path.join(config_dir(), "config.json")

    @property
    def data_dir(self) -> str:
        return data_dir()

    @property
    def library_path(self) -> str:
        return os.path.join(data_dir(), "library.json")

    @property
    def actions_dir(self) -> str:
        return os.path.join(self.cache_dir, "actions")

    @property
    def icons_dir(self) -> str:
        return os.path.join(data_dir(), "icons")

    # ------------------------------------------------------------- helpers
    def helper(self) -> str | None:
        """Return the absolute path of the preferred AUR helper."""
        if self.aur_helper and self.aur_helper not in ("auto", "none"):
            return shutil.which(self.aur_helper)
        return shutil.which("yay") or shutil.which("paru")

    def helper_name(self) -> str | None:
        helper = self.helper()
        return os.path.basename(helper) if helper else None

    def ensure_dirs(self) -> None:
        for path in (
            self.output_dir, self.cache_dir, self.work_root,
            self.data_dir, self.icons_dir, self.actions_dir,
        ):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError:
                pass
        # Remove stale work directories from crashed or cancelled runs.
        try:
            now = time.time()
            for entry in os.scandir(self.work_root):
                if entry.is_dir() and now - entry.stat().st_mtime > 86400:
                    shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass

    # -------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {item.name: getattr(self, item.name) for item in fields(self)}

    def save(self) -> None:
        path = self.config_file
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.to_dict(), handle, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            pass

    @classmethod
    def load(cls) -> "Config":
        config = cls()
        try:
            with open(config.config_file, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            config.ensure_dirs()
            return config
        known = {item.name: item for item in fields(cls)}
        for key, value in payload.items():
            item = known.get(key)
            if item is None or value is None:
                continue
            try:
                if item.type in ("bool", bool) and not isinstance(value, bool):
                    continue
                if item.type in ("int", int) and not isinstance(value, int):
                    raise ValueError
                if item.name in ("watch_dirs", "vendor_debs"):
                    if not isinstance(value, list):
                        continue
                    value = [str(entry) for entry in value]
                if item.name in ("output_dir", "cache_dir", "work_root"):
                    value = _expand(str(value))
                setattr(config, key, value)
            except (TypeError, ValueError):
                continue
        config.ensure_dirs()
        return config

    def update(self, **values) -> None:
        for key, value in values.items():
            if hasattr(self, key):
                setattr(self, key, value)
        self.save()
