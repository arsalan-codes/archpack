"""Update detection for packages recorded in the ArchPack library.

Every check compares the installed version against three candidate sources:

* the official Arch repositories (via the local pacman sync databases),
* the AUR metadata archive (same name, ``-bin`` / ``-desktop`` variants or a
  package that provides the same soname),
* newer ``.deb`` files sitting in the configured watch directories.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field

from . import system
from .version import loose_is_newer

STATUS_UPDATE = "update"
STATUS_CURRENT = "current"
STATUS_BUILT = "built"
STATUS_MISSING = "missing"
STATUS_UNKNOWN = "unknown"

_deb_cache: dict[tuple[str, float, int], tuple[str, str]] = {}


@dataclass
class UpdateEntry:
    name: str
    installed_version: str | None = None
    latest_version: str | None = None
    source: str = "unknown"          # repo | aur | deb | unknown
    status: str = STATUS_UNKNOWN
    detail: str = ""
    repo_name: str | None = None
    repo_version: str | None = None
    repo: str = ""
    aur_name: str | None = None
    aur_version: str | None = None
    deb_path: str | None = None
    deb_version: str | None = None
    built_version: str | None = None

    @property
    def has_update(self) -> bool:
        return self.status == STATUS_UPDATE

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict) -> "UpdateEntry | None":
        if not isinstance(payload, dict) or not payload.get("name"):
            return None
        known = set(cls.__dataclass_fields__)
        return cls(**{key: value for key, value in payload.items() if key in known})


@dataclass
class UpdateReport:
    entries: list[UpdateEntry] = field(default_factory=list)
    checked_at: float = 0.0
    aur_age: float | None = None
    aur_packages: int = 0
    error: str | None = None

    @property
    def updates(self) -> list[UpdateEntry]:
        return [entry for entry in self.entries if entry.has_update]

    @property
    def update_count(self) -> int:
        return len(self.updates)

    def by_name(self) -> dict[str, UpdateEntry]:
        return {entry.name: entry for entry in self.entries}

    def to_dict(self) -> dict:
        return {
            "checked_at": self.checked_at,
            "aur_age": self.aur_age,
            "aur_packages": self.aur_packages,
            "error": self.error,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "UpdateReport":
        report = cls()
        if not isinstance(payload, dict):
            return report
        report.checked_at = float(payload.get("checked_at") or 0)
        report.aur_age = payload.get("aur_age")
        report.aur_packages = int(payload.get("aur_packages") or 0)
        report.error = payload.get("error")
        for raw in payload.get("entries", []) or []:
            entry = UpdateEntry.from_dict(raw)
            if entry is not None:
                report.entries.append(entry)
        return report

    # ------------------------------------------------------------- storage
    @staticmethod
    def cache_path(cache_dir: str) -> str:
        return os.path.join(cache_dir, "updates.json")

    def save(self, cache_dir: str) -> None:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = self.cache_path(cache_dir) + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.to_dict(), handle, ensure_ascii=False)
            os.replace(tmp, self.cache_path(cache_dir))
        except OSError:
            pass

    @classmethod
    def load(cls, cache_dir: str) -> "UpdateReport | None":
        try:
            with open(cls.cache_path(cache_dir), "r", encoding="utf-8") as handle:
                return cls.from_dict(json.load(handle))
        except (OSError, ValueError):
            return None


def _read_package_version(path: str) -> tuple[str, str] | None:
    """Return (package, version) from a .deb or .rpm file (cached by stat)."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime, stat.st_size)
    if key in _deb_cache:
        return _deb_cache[key]

    from .rpm import RpmPackage, is_rpm

    if is_rpm(path):
        try:
            package = RpmPackage(path)
            result = (package.name, package.version_string)
        except Exception:  # noqa: BLE001
            return None
    else:
        from .ar import DebArchive
        from .control import parse_control
        from .extract import extract_control
        import shutil
        import tempfile

        try:
            archive = DebArchive(path)
            workdir = tempfile.mkdtemp(prefix="deb-peek-")
            try:
                texts = extract_control(archive, workdir)
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            control = parse_control(texts.get("control", ""))
            result = (control.package, control.version)
        except Exception:  # noqa: BLE001
            return None

    if result[0]:
        _deb_cache[key] = result
    return result


# Backwards compatible alias (used by the alternatives preview).
_read_deb_version = _read_package_version


_watch_cache: dict[str, dict[str, str]] = {}


def _watch_signature(directories: list[str], limit: int = 80) -> tuple:
    signature: list = []
    for directory in directories:
        directory = os.path.expanduser(directory)
        if not directory or not os.path.isdir(directory):
            continue
        entries: list[tuple[str, int, int]] = []
        try:
            candidates = [
                entry for entry in os.scandir(directory)
                if entry.is_file() and entry.name.lower().endswith((".deb", ".rpm"))
            ]
            candidates.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for entry in candidates[:limit]:
            try:
                stat = entry.stat()
            except OSError:
                continue
            entries.append((entry.name, stat.st_mtime_ns, stat.st_size))
        signature.append([directory, entries])
    return tuple((item[0], tuple(item[1])) for item in signature)


def scan_watch_dirs(directories: list[str], limit: int = 80,
                    cache_dir: str | None = None) -> dict[str, str]:
    """Find .deb/.rpm files in watch directories; returns package name -> path.

    Directory listings are signatures; parsed control data is cached on disk so
    a large ``~/Downloads`` is not re-parsed on every startup or update check.
    """
    signature = _watch_signature(directories, limit)
    digest = hashlib.sha256(
        json.dumps(signature, ensure_ascii=False).encode("utf-8")).hexdigest()
    if digest in _watch_cache:
        return _watch_cache[digest]

    cache_path = os.path.join(cache_dir, "watch-cache.json") if cache_dir else ""
    if cache_path:
        try:
            with open(cache_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if payload.get("signature") == digest and isinstance(payload.get("found"), dict):
                _watch_cache[digest] = payload["found"]
                return payload["found"]
        except (OSError, ValueError):
            pass

    found: dict[str, tuple[float, str, str]] = {}
    for directory in directories:
        directory = os.path.expanduser(directory)
        if not directory or not os.path.isdir(directory):
            continue
        try:
            names = [
                entry.name for entry in os.scandir(directory)
                if entry.is_file()
                and entry.name.lower().endswith((".deb", ".rpm"))
            ]
            names.sort(key=lambda name: os.path.getmtime(os.path.join(directory, name)),
                       reverse=True)
        except OSError:
            continue
        for name in names[:limit]:
            path = os.path.join(directory, name)
            parsed = _read_package_version(path)
            if parsed is None:
                continue
            package, version = parsed
            if not package or not version:
                continue
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0
            previous = found.get(package)
            if previous is None or previous[0] < mtime:
                found[package] = (mtime, path, version)
    result = {name: value[1] for name, value in found.items()}
    _watch_cache[digest] = result
    if cache_path:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as handle:
                json.dump({"signature": digest, "found": result}, handle)
        except OSError:
            pass
    return result


def check_updates(library, config, index=None, aur_index=None,  # noqa: ANN001
                  reporter=None, deep: bool = False) -> UpdateReport:
    """Compare every library entry with repos, the AUR and local .deb files.

    ``deep=False`` only uses the cached AUR metadata; ``deep=True`` may
    download a fresh copy (used by the explicit "check now" actions).
    """
    from .aur import AurIndex
    from .deps import DepIndex

    report = UpdateReport(checked_at=time.time())
    try:
        library.load()
    except Exception:  # noqa: BLE001
        pass
    entries = library.all()
    if not entries:
        report.save(config.cache_dir)
        return report

    try:
        index = index or DepIndex.load(config.cache_dir)
    except Exception as exc:  # noqa: BLE001
        report.error = f"pacman index: {exc}"
        index = None

    aur = aur_index
    if aur is None and config.aur_enabled:
        try:
            aur = AurIndex(config.cache_dir, reporter)
            if not aur.load(max_age=config.aur_max_age, offline=not deep):
                aur = None
        except Exception as exc:  # noqa: BLE001
            report.error = f"AUR: {exc}"
            aur = None
    if aur is not None and aur.loaded:
        report.aur_packages = len(aur.packages)
        try:
            report.aur_age = time.time() - os.path.getmtime(aur._archive_path)  # noqa: SLF001
        except OSError:
            report.aur_age = None

    installed = system.installed_versions(force=True)
    debs = (scan_watch_dirs(config.watch_dirs, cache_dir=config.cache_dir)
            if config.watch_dirs else {})

    for item in entries:
        installed_version = installed.get(item.name)
        entry = UpdateEntry(
            name=item.name,
            installed_version=installed_version,
            built_version=item.package_version or item.version,
        )

        # --- official repositories
        info = None
        if index is not None:
            info = index.package_info(item.repo_name or "") or index.package_info(item.name)
        if info is not None:
            entry.repo_name = info["name"]
            entry.repo_version = info["version"]
            entry.repo = info.get("repo", "")

        # --- AUR
        if aur is not None and aur.loaded:
            record = None
            for candidate in (
                item.aur_name,
                item.name,
                f"{item.name}-bin",
                f"{item.name}-desktop",
            ):
                if not candidate:
                    continue
                record = aur.get(candidate)
                if record is not None:
                    break
            if record is None:
                record = aur.resolve_soname(item.name)
            if record is not None:
                entry.aur_name = record.name
                entry.aur_version = record.version

        # --- local .deb (watch directories or the original file)
        deb_path = debs.get(item.name)
        deb_version = None
        if deb_path:
            parsed = _read_package_version(deb_path)
            if parsed:
                deb_version = parsed[1]
        elif item.deb_path and os.path.isfile(item.deb_path):
            parsed = _read_package_version(item.deb_path)
            if parsed:
                deb_path, deb_version = item.deb_path, parsed[1]
        if deb_path and deb_version:
            entry.deb_path = deb_path
            entry.deb_version = deb_version

        current = installed_version or None
        candidates: list[tuple[str, str]] = []
        if entry.repo_version:
            candidates.append(("repo", entry.repo_version))
        if entry.aur_version:
            candidates.append(("aur", entry.aur_version))
        if deb_version:
            candidates.append(("deb", deb_version))

        if current is None:
            entry.status = STATUS_BUILT if item.package_path else STATUS_UNKNOWN
            entry.detail = "ساخته شده اما نصب نیست" if item.package_path else "نصب نشده"
            if candidates:
                source, version = max(candidates, key=lambda pair: _version_key(pair[1]))
                entry.latest_version = version
                entry.source = source
                built = item.package_version or item.version
                if built and loose_is_newer(version, built):
                    entry.status = STATUS_UPDATE
                    entry.detail = (
                        f"نسخهٔ جدیدتر {version} ({_source_label(source)}) "
                        f"از نسخهٔ ساخته‌شدهٔ {built} موجود است"
                    )
            report.entries.append(entry)
            continue

        newer = [
            (source, version) for source, version in candidates
            if loose_is_newer(version, current)
        ]
        if newer:
            source, version = max(newer, key=lambda pair: _version_key(pair[1]))
            entry.source = source
            entry.latest_version = version
            entry.status = STATUS_UPDATE
            entry.detail = _detail_for(source, entry, version)
        else:
            entry.status = STATUS_CURRENT
            entry.source = "repo" if entry.repo_version else (
                "aur" if entry.aur_version else "unknown")
            entry.latest_version = entry.installed_version
            entry.detail = "به‌روز است"
        report.entries.append(entry)

    report.entries.sort(key=lambda entry: (entry.status != STATUS_UPDATE,
                                           entry.name.lower()))
    report.save(config.cache_dir)
    if reporter:
        reporter.log(f"update check: {report.update_count} updates "
                     f"across {len(report.entries)} packages")
    return report


def _version_key(version: str) -> tuple:
    from .version import _tokens  # noqa: PLC0415

    return tuple(_tokens(version))


def _source_label(source: str) -> str:
    return {"repo": "مخزن", "aur": "AUR", "deb": "deb"}.get(source, source)


def _detail_for(source: str, entry: UpdateEntry, version: str) -> str:
    if source == "repo":
        repo = f"{entry.repo}/" if entry.repo else ""
        return f"نسخهٔ رسمی {repo}{entry.repo_name or entry.name} {version}"
    if source == "aur":
        return f"نسخهٔ AUR {entry.aur_name} {version}"
    return f"فایل بستهٔ جدیدتر {os.path.basename(entry.deb_path or '')} ({version})"


def installed_updates(aur_index) -> list[UpdateEntry]:
    """Updates for installed AUR (foreign) packages, without the library."""
    versions = system.installed_versions(force=True)
    results: list[UpdateEntry] = []
    for name, version in sorted(system.foreign_packages(force=True).items()):
        record = aur_index.get(name) if aur_index is not None else None
        entry = UpdateEntry(
            name=name,
            installed_version=versions.get(name, version),
            aur_name=name,
            aur_version=record.version if record else None,
            source="aur" if record else "unknown",
            status=STATUS_UNKNOWN,
        )
        if record and loose_is_newer(record.version, entry.installed_version):
            entry.status = STATUS_UPDATE
            entry.latest_version = record.version
            entry.detail = f"نسخهٔ AUR {record.version}"
        elif record:
            entry.status = STATUS_CURRENT
            entry.latest_version = entry.installed_version
            entry.detail = "به‌روز است"
        results.append(entry)
    results.sort(key=lambda item: (item.status != STATUS_UPDATE, item.name.lower()))
    return results
