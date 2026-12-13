"""Vendor shared libraries from additional Debian or RPM packages.

Some libraries simply do not exist in the Arch repositories or in the AUR
(for example ``libayatana-ido3-0.4.so.0``).  Instead of producing an
uninstallable package, the user can supply the corresponding library packages.
Only the required libraries are copied into a private directory
(``/opt/<pkg>/lib``) and the ELF RUNPATH of the application is extended with
``patchelf`` so the system libraries are never shadowed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field

from .ar import DebArchive
from .elf import ElfInfo
from .extract import sanitize_member_name
from .job import Reporter
from .normalize import Fix

USER_AGENT = "ArchPack/0.4.0 (dependency resolution)"


@dataclass
class VendorResult:
    found: dict[str, list[str]] = field(default_factory=dict)
    remaining: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    vendor_dir: str | None = None

    @property
    def count(self) -> int:
        return len(self.found)


def _wanted_prefix(soname: str) -> str:
    soname = soname.rsplit("/", 1)[-1]
    return soname.split(".so", 1)[0] + ".so"


def _extract_candidates(package_path: str, prefixes: set[str], destination: str,
                        reporter: Reporter | None = None) -> list[str]:
    from .rpm import is_rpm

    if is_rpm(package_path):
        return _extract_rpm_candidates(package_path, prefixes, destination, reporter)

    archive = DebArchive(package_path)
    stream, _kind = archive.tar_stream("data.tar")
    extracted: list[str] = []
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for info in tar:
                if not (info.isreg() or info.issym()):
                    continue
                name = sanitize_member_name(info.name)
                if name is None:
                    continue
                basename = name.rsplit("/", 1)[-1]
                if not any(basename.startswith(prefix) for prefix in prefixes):
                    continue
                target = os.path.join(destination, basename)
                if info.issym():
                    if os.path.lexists(target):
                        os.unlink(target)
                    os.symlink(info.linkname, target)
                    extracted.append(target)
                    continue
                fileobj = tar.extractfile(info)
                if fileobj is None:
                    continue
                with open(target, "wb") as out:
                    shutil.copyfileobj(fileobj, out, 1 << 20)
                os.chmod(target, info.mode & 0o7777)
                extracted.append(target)
        return extracted
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _extract_rpm_candidates(package_path: str, prefixes: set[str],
                            destination: str,
                            reporter: Reporter | None = None) -> list[str]:
    from .rpm import RpmPackage

    package = RpmPackage(package_path)
    extracted: list[str] = []
    with tempfile.TemporaryDirectory(prefix="archpack-vendor-rpm-") as tmp:
        package.extract(tmp)
        for dirpath, _dirnames, filenames in os.walk(tmp):
            for filename in filenames:
                if not any(filename.startswith(prefix) for prefix in prefixes):
                    continue
                source = os.path.join(dirpath, filename)
                target = os.path.join(destination, filename)
                if os.path.islink(source):
                    os.symlink(os.readlink(source), target)
                else:
                    shutil.copy2(source, target)
                extracted.append(target)
    return extracted


def _set_runpath(path: str, runpath: str) -> bool:
    try:
        process = subprocess.run(
            ["patchelf", "--set-rpath", runpath, path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        return process.returncode == 0
    except Exception:
        return False


def vendor_libraries(analysis, deb_paths: list[str],  # noqa: ANN001
                     reporter: Reporter | None = None) -> VendorResult:
    """Extract needed libraries from ``deb_paths`` into the staging tree."""
    missing = [item.raw for item in analysis.deps.unresolved]
    result = VendorResult(remaining=list(missing))
    if not missing or not deb_paths:
        return result

    prefixes = {_wanted_prefix(soname) for soname in missing}
    vendor_abs = f"/opt/{analysis.meta.pkgname}/lib"
    vendor_dir = os.path.join(analysis.staging, "opt", analysis.meta.pkgname, "lib")
    os.makedirs(vendor_dir, exist_ok=True)

    for deb_path in deb_paths:
        if not os.path.isfile(deb_path):
            if reporter:
                reporter.warning(f"vendor package not found: {deb_path}")
            continue
        with tempfile.TemporaryDirectory(prefix="archpack-vendor-") as tmp:
            candidates = _extract_candidates(deb_path, prefixes, tmp, reporter)
            for candidate in candidates:
                basename = os.path.basename(candidate)
                target = os.path.join(vendor_dir, basename)
                if os.path.lexists(target):
                    continue
                if os.path.islink(candidate):
                    os.symlink(os.readlink(candidate), target)
                else:
                    shutil.copy2(candidate, target)
                result.files.append(target)
                if reporter:
                    reporter.log(f"vendored {basename} from {os.path.basename(deb_path)}")

    if not result.files:
        return result
    result.vendor_dir = vendor_dir

    for soname in missing:
        prefix = _wanted_prefix(soname)
        matches = [os.path.basename(path) for path in result.files
                   if os.path.basename(path).startswith(prefix)]
        if matches:
            result.found[soname] = matches
            if soname in result.remaining:
                result.remaining.remove(soname)
            result.fixes.append(Fix("vendor", f"vendored {soname} into {vendor_abs}"))

    if not result.found:
        return result

    # Extend the RUNPATH of the objects that need the vendored libraries.
    patched = 0
    for info in analysis.infos.values():
        needed = {name.rsplit("/", 1)[-1] for name in info.needed}
        if not any(soname.rsplit("/", 1)[-1] in needed for soname in result.found):
            continue
        path = os.path.join(analysis.staging, info.path)
        current = info.runpath or info.rpath or ""
        entries = [entry for entry in current.split(":") if entry]
        if "$ORIGIN" not in entries and "${ORIGIN}" not in entries:
            entries.insert(0, "$ORIGIN")
        if vendor_abs not in entries:
            entries.append(vendor_abs)
        if _set_runpath(path, ":".join(entries)):
            info.runpath = ":".join(entries)
            info.rpath = None
            patched += 1

    result.fixes.append(Fix("vendor", f"added {vendor_abs} to RUNPATH of {patched} objects"))

    # Update the dependency plan: these libraries are now bundled.
    for item in list(analysis.deps.unresolved):
        if item.raw in result.found:
            item.source = "vendored"
            item.note = f"bundled in {vendor_abs}"
            analysis.deps.resolved.append(item)
            analysis.deps.unresolved.remove(item)
            analysis.deps.bundled.append(item.raw)
    return result


def download_file(url: str, destination_dir: str,
                  reporter: Reporter | None = None) -> str:
    """Download a library package (.deb/.rpm) into ``destination_dir``."""
    os.makedirs(destination_dir, exist_ok=True)
    name = url.rstrip("/").rsplit("/", 1)[-1] or "library-package"
    target = os.path.join(destination_dir, name)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        with open(target, "wb") as out:
            shutil.copyfileobj(response, out, 1 << 20)
    if reporter:
        reporter.log(f"downloaded {name}")
    return target
