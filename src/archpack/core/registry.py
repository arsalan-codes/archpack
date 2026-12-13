"""Persistent library of packages that ArchPack has built.

The library is the single source of truth for the "کتابخانه" page: every
converted package is recorded with the Debian origin, the built package path,
the install state and the AUR/repository equivalents that were known at build
time.  It is intentionally independent from pacman's own database because the
original .deb metadata cannot be recovered from an installed package.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field

from . import system

SCHEMA_VERSION = 1


@dataclass
class LibraryEntry:
    name: str
    version: str = ""
    deb_version: str = ""
    arch: str = ""
    source: str = "deb"
    format: str = "deb"
    description: str = ""
    deb_path: str = ""
    deb_sha256: str = ""
    package_path: str = ""
    package_sha256: str = ""
    package_size: int = 0
    file_count: int = 0
    score: int = 0
    installed_at: float = 0.0
    built_at: float = 0.0
    installed_version: str | None = None
    package_version: str = ""
    aur_name: str | None = None
    repo_name: str | None = None
    repo_version: str | None = None
    icon: str | None = None
    licenses: list[str] = field(default_factory=list)
    vendored: list[str] = field(default_factory=list)
    notes: str = ""

    @property
    def installed(self) -> bool:
        return bool(self.installed_version)

    @property
    def display_version(self) -> str:
        return self.installed_version or self.package_version or self.version or "?"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict) -> "LibraryEntry | None":
        if not isinstance(payload, dict) or not payload.get("name"):
            return None
        known = {item for item in cls.__dataclass_fields__}
        data = {key: value for key, value in payload.items() if key in known}
        for key in ("licenses", "vendored"):
            value = data.get(key)
            data[key] = list(value) if isinstance(value, list) else []
        return cls(**data)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def read_pkginfo(path: str) -> dict[str, str]:
    """Read ``.PKGINFO`` from a built .pkg.tar.zst without extracting it."""
    text = ""
    if shutil.which("bsdtar"):
        try:
            result = subprocess.run(
                ["bsdtar", "-xOf", path, ".PKGINFO"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=30,
            )
            text = result.stdout
        except (OSError, subprocess.SubprocessError):
            text = ""
    if not text:
        try:
            import tarfile

            with tarfile.open(path, "r:*") as archive:
                member = archive.extractfile(".PKGINFO")
                if member is not None:
                    text = member.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return {}
    info: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        info[key] = value
        if key == "xdata" and "=" in value:
            subkey, _, subvalue = value.partition("=")
            info[f"xdata_{subkey.strip()}"] = subvalue.strip()
    return info


class Library:
    """JSON backed package library with atomic writes."""

    def __init__(self, path: str | None = None) -> None:
        from ..config import data_dir

        self.path = path or os.path.join(data_dir(), "library.json")
        self.entries: dict[str, LibraryEntry] = {}
        self.loaded = False
        self._loaded_entries = 0
        self._allow_empty_save = False
        self.load()

    # ------------------------------------------------------------- storage
    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            self.loaded = True
            return
        records = payload.get("packages", {}) if isinstance(payload, dict) else {}
        for name, record in records.items():
            entry = LibraryEntry.from_dict(record)
            if entry is not None:
                self.entries[name] = entry
        self._loaded_entries = len(self.entries)
        self.loaded = True

    def save(self) -> None:
        # Protect against a stale or failed load overwriting a non-empty
        # library with an empty one. Explicit removals set _allow_empty_save.
        if not self.entries and self._loaded_entries and not self._allow_empty_save:
            return
        payload = {
            "version": SCHEMA_VERSION,
            "updated": time.time(),
            "packages": {name: entry.to_dict() for name, entry in self.entries.items()},
        }
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # -------------------------------------------------------------- access
    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self):
        return iter(self.all())

    def all(self) -> list[LibraryEntry]:
        return sorted(self.entries.values(), key=lambda entry: entry.name.lower())

    def get(self, name: str) -> LibraryEntry | None:
        return self.entries.get(name)

    def upsert(self, entry: LibraryEntry) -> LibraryEntry:
        self.entries[entry.name] = entry
        self.save()
        return entry

    def remove(self, name: str, drop_icon: bool = True) -> bool:
        entry = self.entries.pop(name, None)
        if entry is None:
            return False
        if not self.entries:
            self._allow_empty_save = True
        if drop_icon:
            icons_dir = os.path.abspath(self._icons_dir())
            candidates = {entry.icon} if entry.icon else set()
            try:
                for filename in os.listdir(icons_dir):
                    if os.path.splitext(filename)[0] == name:
                        candidates.add(os.path.join(icons_dir, filename))
            except OSError:
                pass
            for path in candidates:
                if not path or not os.path.abspath(path).startswith(icons_dir + os.sep):
                    continue
                try:
                    os.unlink(path)
                except OSError:
                    pass
        self.save()
        return True

    def _icons_dir(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(self.path)), "icons")

    # -------------------------------------------------------------- icons
    def store_icon(self, name: str, path: str | None) -> str | None:
        if not path or not os.path.isfile(path):
            return None
        ext = os.path.splitext(path)[1].lower() or ".png"
        if ext not in (".png", ".svg", ".jpg", ".jpeg", ".webp", ".xpm"):
            ext = ".png"
        directory = self._icons_dir()
        try:
            os.makedirs(directory, exist_ok=True)
            target = os.path.join(directory, f"{name}{ext}")
            shutil.copy2(path, target)
            return target
        except OSError:
            return None

    # ----------------------------------------------------------- installs
    @staticmethod
    def _matches_installed(entry: "LibraryEntry", current: str | None) -> bool:
        """Only treat the package as installed when the version matches our build.

        A repository package with the same name (for example ``zstd``) must not
        make a converted 1.5.7 build look installed when 1.6.0 comes from the
        repositories.
        """
        if not current:
            return False
        expected = entry.package_version or entry.version
        if not expected:
            return True
        return current == expected

    def refresh_installed(self) -> dict[str, str]:
        versions = system.installed_versions(force=True)
        changed = False
        for entry in self.entries.values():
            current = versions.get(entry.name)
            if current and not self._matches_installed(entry, current):
                current = None
            if current != entry.installed_version:
                entry.installed_version = current
                if current and not entry.installed_at:
                    entry.installed_at = time.time()
                changed = True
        if changed:
            self.save()
        return versions

    def mark_installed(self, name: str, version: str | None = None) -> None:
        entry = self.entries.get(name)
        if entry is None:
            return
        entry.installed_version = version or system.installed(name) or entry.package_version
        entry.installed_at = time.time()
        self.save()

    def mark_removed(self, name: str) -> None:
        entry = self.entries.get(name)
        if entry is None:
            return
        entry.installed_version = None
        self.save()

    # ---------------------------------------------------------- recording
    def track_result(self, result, installed: bool | None = None) -> LibraryEntry:  # noqa: ANN001
        analysis = result.analysis
        meta = analysis.meta
        package = result.package
        entry = self.entries.get(meta.pkgname) or LibraryEntry(name=meta.pkgname)
        entry.version = meta.full_version
        entry.package_version = meta.full_version
        entry.deb_version = meta.debver
        entry.arch = meta.arch
        entry.format = getattr(meta, "source_format", "deb") or "deb"
        entry.description = meta.pkgdesc
        entry.deb_path = analysis.deb_path
        entry.deb_sha256 = _sha256(analysis.deb_path)
        entry.package_path = package.path
        entry.package_sha256 = package.sha256
        entry.package_size = package.size
        entry.file_count = len(analysis.files)
        entry.score = getattr(result.score, "total", 0)
        entry.built_at = time.time()
        entry.licenses = list(meta.licenses)
        entry.notes = ""
        entry.vendored = sorted(
            {item.raw for item in analysis.deps.resolved if item.source == "vendored"}
        )
        existing = analysis.existing or {}
        entry.repo_name = existing.get("repo") or entry.repo_name
        entry.repo_version = existing.get("repo_version") or entry.repo_version
        alternatives = getattr(analysis, "alternatives", None)
        if alternatives is not None:
            aur = next((alt for alt in alternatives.alternatives if alt.source == "aur"), None)
            repo = next((alt for alt in alternatives.alternatives if alt.source == "repo"), None)
            if aur is not None:
                entry.aur_name = aur.name
            if repo is not None:
                entry.repo_name = repo.name
                entry.repo_version = repo.version
            entry.notes = alternatives.recommended_source
        entry.icon = self.store_icon(meta.pkgname, analysis.icon_path) or entry.icon

        if installed is None:
            current = system.installed(meta.pkgname)
            if current and (current == meta.full_version
                            or not entry.package_version):
                entry.installed_version = current
                entry.installed_at = entry.installed_at or time.time()
            else:
                entry.installed_version = None
        elif installed:
            entry.installed_version = system.installed(meta.pkgname) or meta.full_version
            entry.installed_at = time.time()
        else:
            entry.installed_version = None
        self.upsert(entry)
        return entry

    def adopt_package(self, path: str) -> LibraryEntry | None:
        info = read_pkginfo(path)
        name = info.get("pkgname")
        if not name:
            return None
        entry = self.entries.get(name) or LibraryEntry(name=name)
        entry.package_path = path
        entry.package_version = info.get("pkgver", entry.package_version)
        entry.version = entry.package_version
        entry.description = info.get("pkgdesc", entry.description)
        entry.arch = info.get("arch", entry.arch)
        entry.format = info.get("xdata_sourceformat") or entry.format
        try:
            entry.package_size = os.path.getsize(path)
        except OSError:
            pass
        try:
            entry.built_at = float(info.get("builddate", "0")) or time.time()
        except ValueError:
            entry.built_at = time.time()
        if info.get("license"):
            entry.licenses = [part.strip() for part in info["license"].split("\n")]
        entry.installed_version = system.installed(name)
        if entry.installed_version and not entry.installed_at:
            entry.installed_at = entry.built_at
        if not entry.deb_path:
            entry.notes = entry.notes or "واردشده از پوشهٔ خروجی"
        self.upsert(entry)
        return entry

    def adopt_directory(self, directory: str, limit: int = 200) -> list[LibraryEntry]:
        added: list[LibraryEntry] = []
        try:
            names = sorted(
                (name for name in os.listdir(directory) if name.endswith(".pkg.tar.zst")),
                key=lambda name: os.path.getmtime(os.path.join(directory, name)),
                reverse=True,
            )
        except OSError:
            return added
        for name in names[:limit]:
            path = os.path.join(directory, name)
            info = read_pkginfo(path)
            pkgname = info.get("pkgname")
            if not pkgname:
                continue
            existing = self.entries.get(pkgname)
            if existing and existing.package_path == path:
                continue
            entry = self.adopt_package(path)
            if entry is not None:
                added.append(entry)
        return added
