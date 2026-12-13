"""Post-build validation: namcap, file conflicts, symbol versions, deps."""

from __future__ import annotations

import os
import pickle
import platform
import re
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache

from .elf import ElfInfo, required_symbol_versions
from .job import Reporter
from .pkginfo import PackageMeta

_HOST_ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "i686": "i686",
    "i386": "i686",
    "armv7l": "armv7h",
    "armv7h": "armv7h",
}

_SYSTEM_LIBS = {
    "libc.so.6": "/usr/lib/libc.so.6",
    "libm.so.6": "/usr/lib/libm.so.6",
    "libstdc++.so.6": "/usr/lib/libstdc++.so.6",
    "libgcc_s.so.1": "/usr/lib/libgcc_s.so.1",
}


@dataclass
class ValidationReport:
    namcap_errors: list[str] = field(default_factory=list)
    namcap_warnings: list[str] = field(default_factory=list)
    namcap_info: list[str] = field(default_factory=list)
    file_conflicts: list[tuple[str, str]] = field(default_factory=list)
    symbol_issues: list[str] = field(default_factory=list)
    missing_deps: list[str] = field(default_factory=list)
    arch_issue: str | None = None
    notes: list[str] = field(default_factory=list)
    namcap_available: bool = True

    @property
    def ok(self) -> bool:
        return not self.namcap_errors and not self.file_conflicts and not self.arch_issue

    def summary(self) -> str:
        problems = len(self.namcap_errors) + len(self.file_conflicts) + len(self.symbol_issues)
        return f"{problems} issue(s)"


class _LocalFileIndex:
    CACHE_VERSION = 2

    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    @classmethod
    def load(cls, cache_dir: str) -> "_LocalFileIndex":
        index = cls()
        signature = cls._signature()
        path = os.path.join(cache_dir, f"local-files-v{cls.CACHE_VERSION}.pkl")
        try:
            with open(path, "rb") as handle:
                payload = pickle.load(handle)
            if payload.get("version") == cls.CACHE_VERSION and payload.get("signature") == signature:
                index.files = payload["files"]
                return index
        except Exception:
            pass
        index._build()
        try:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = path + f".{os.getpid()}.tmp"
            with open(tmp, "wb") as handle:
                pickle.dump(
                    {"version": cls.CACHE_VERSION, "signature": signature, "files": index.files},
                    handle, protocol=pickle.HIGHEST_PROTOCOL,
                )
            os.replace(tmp, path)
        except Exception:
            pass
        return index

    @staticmethod
    def _signature() -> int:
        try:
            return os.stat("/var/lib/pacman/local").st_mtime_ns
        except OSError:
            return 0

    def _build(self) -> None:
        try:
            import pyalpm

            handle = pyalpm.Handle("/", "/var/lib/pacman")
            for package in handle.get_localdb().pkgcache:
                for entry in package.files or []:
                    path = entry[0] if isinstance(entry, (tuple, list)) else str(entry)
                    self.files.setdefault(path, package.name)
        except Exception:
            pass


@lru_cache(maxsize=8)
def _symbol_versions(path: str) -> frozenset[str]:
    try:
        from elftools.elf.elffile import ELFFile

        with open(path, "rb") as handle:
            elf = ELFFile(handle)
            section = elf.get_section_by_name(".gnu.version_d")
            if section is None:
                return frozenset()
            versions: set[str] = set()
            for version, auxiliary in section.iter_versions():
                name = getattr(version, "name", None)
                if name:
                    versions.add(name)
                for aux in auxiliary:
                    aux_name = getattr(aux, "name", None)
                    if aux_name:
                        versions.add(aux_name)
            return frozenset(versions)
    except Exception:
        return frozenset()


def check_symbols(infos: dict[str, ElfInfo]) -> list[str]:
    required = required_symbol_versions(infos)
    issues: list[str] = []
    for library, versions in sorted(required.items()):
        system_versions = None
        path = _SYSTEM_LIBS.get(library)
        if path and os.path.exists(path):
            system_versions = _symbol_versions(path)
        if system_versions is None:
            continue
        missing = sorted(version for version in versions if version not in system_versions)
        if missing:
            issues.append(
                f"{library}: system library is missing {', '.join(missing)} "
                f"(package was built for a newer toolchain)"
            )
    return issues


def check_file_conflicts(meta: PackageMeta, staging: str,
                         cache_dir: str) -> list[tuple[str, str]]:
    index = _LocalFileIndex.load(cache_dir)
    conflicts: list[tuple[str, str]] = []
    for dirpath, _dirnames, filenames in os.walk(staging):
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, staging).replace(os.sep, "/")
            if rel.startswith("."):
                continue
            owner = index.files.get(rel)
            if owner and owner != meta.pkgname:
                conflicts.append((f"/{rel}", owner))
    return sorted(conflicts)


def check_missing_deps(depends: list[str]) -> list[str]:
    if not depends:
        return []
    try:
        process = subprocess.run(
            ["pacman", "-T", *depends], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, timeout=30,
        )
        if process.returncode == 0:
            return []
        return [line.strip() for line in process.stdout.splitlines() if line.strip()]
    except Exception:
        return []


def run_namcap(package_path: str, timeout: int = 120) -> tuple[list[str], list[str], list[str], bool]:
    try:
        process = subprocess.run(
            ["namcap", package_path], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        return [], [], [], False
    except Exception as exc:
        return [], [], [f"namcap failed: {exc}"], False

    errors: list[str] = []
    warnings: list[str] = []
    info: list[str] = []
    for line in (process.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if re.search(r"\bE:\s", line):
            errors.append(line)
        elif re.search(r"\bW:\s", line):
            warnings.append(line)
        elif re.search(r"\bI:\s", line):
            info.append(line)
        elif process.returncode != 0:
            errors.append(line)
    return errors, warnings, info, True


def validate_package(package_path: str, meta: PackageMeta, staging: str,
                     infos: dict[str, ElfInfo], plan_depends: list[str],
                     cache_dir: str, reporter: Reporter | None = None,
                     run_namcap_check: bool = True) -> ValidationReport:
    report = ValidationReport()

    host = _HOST_ARCH_MAP.get(platform.machine().lower())
    if meta.arch not in ("any", host):
        report.arch_issue = f"package is {meta.arch} but this system is {host}"

    if reporter:
        reporter.stage("validate", "بررسی تداخل فایل‌ها", 0.92)
    report.file_conflicts = check_file_conflicts(meta, staging, cache_dir)

    if reporter:
        reporter.stage("validate", "بررسی نسخهٔ نمادهای کتابخانه‌ها", 0.94)
    report.symbol_issues = check_symbols(infos)

    report.missing_deps = check_missing_deps(plan_depends)

    if run_namcap_check and reporter:
        reporter.stage("validate", "اجرای namcap", 0.96)
    if run_namcap_check:
        errors, warnings, info, available = run_namcap(package_path)
        report.namcap_errors = errors
        report.namcap_warnings = warnings
        report.namcap_info = info
        report.namcap_available = available

    if report.file_conflicts:
        report.notes.append("package would overwrite files owned by other packages")
    if report.missing_deps:
        report.notes.append("some dependencies are not installed (they may be available in the repos)")
    return report
