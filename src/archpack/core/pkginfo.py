"""Generation of Arch package metadata (.PKGINFO / .BUILDINFO)."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field

from .. import __version__
from .control import ControlFile
from .deps import DependencyPlan
from .elf import ElfInfo

_VALID_NAME = re.compile(r"^[a-z0-9@._+][a-z0-9@._+-]*$")


@dataclass
class PackageMeta:
    pkgname: str
    pkgver: str
    pkgrel: str
    epoch: str | None
    pkgdesc: str
    url: str
    arch: str
    licenses: list[str]
    packager: str
    builddate: int
    debver: str
    debarch: str
    source_format: str = "deb"
    size: int = 0
    groups: list[str] = field(default_factory=list)
    backups: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)

    @property
    def full_version(self) -> str:
        prefix = f"{self.epoch}:" if self.epoch else ""
        return f"{prefix}{self.pkgver}-{self.pkgrel}"

    @property
    def file_version(self) -> str:
        return f"{self.pkgver}-{self.pkgrel}"

    @property
    def filename(self) -> str:
        return f"{self.pkgname}-{self.file_version}-{self.arch}.pkg.tar.zst"


def normalize_pkgname(name: str) -> str:
    name = name.strip().lower().replace("_", "-")
    name = re.sub(r"[^a-z0-9@.+_-]+", "-", name)
    name = re.sub(r"-{2,}", "-", name).strip("-.")
    if not name:
        name = "converted-package"
    if not _VALID_NAME.match(name):
        name = "pkg-" + name
    return name


def split_debian_version(version: str) -> tuple[str | None, str, str | None]:
    """Split ``[epoch:]upstream[-revision]``."""
    epoch: str | None = None
    rest = version.strip()
    if ":" in rest:
        maybe_epoch, rest = rest.split(":", 1)
        if maybe_epoch.isdigit():
            epoch = str(int(maybe_epoch))
        else:
            rest = version
    revision: str | None = None
    if "-" in rest:
        rest, revision = rest.rsplit("-", 1)
    return epoch, rest, revision


def sanitize_pkgver(value: str) -> str:
    value = value.strip()
    value = value.replace("-", ".").replace(":", ".")
    value = re.sub(r"\s+", ".", value)
    value = re.sub(r"\.{2,}", ".", value)
    value = value.strip(".")
    return value or "0"


def sanitize_pkgrel(revision: str | None) -> str:
    if not revision:
        return "1"
    revision = revision.strip()
    match = re.match(r"^(\d+)(?:\.(\d+))?", revision)
    if match:
        value = match.group(1) + (f".{match.group(2)}" if match.group(2) else "")
        return "1" if value in ("0", "0.0") else value
    return "1"


def convert_version(version: str) -> tuple[str | None, str, str]:
    epoch, upstream, revision = split_debian_version(version)
    return epoch, sanitize_pkgver(upstream), sanitize_pkgrel(revision)


def package_size(root: str) -> int:
    total = 0
    seen: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for name in filenames + dirnames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                try:
                    total += len(os.readlink(path))
                except OSError:
                    pass
            elif stat.S_ISREG(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if st.st_nlink > 1:
                    if key in seen:
                        continue
                    seen.add(key)
                total += st.st_size
    return total


def _clean_description(value: str) -> str:
    value = value.replace("\n", " ")
    value = re.sub(r"\s+", " ", value).strip()
    if value in ("", "."):
        return "Converted from a Debian package"
    return value


def _guess_license(control: ControlFile) -> str | None:
    raw = control.get("license").strip()
    if not raw:
        return None
    token = raw.split()[0].strip(",;")
    mapping = {
        "MIT": "MIT", "Apache-2.0": "Apache-2.0", "Apache": "Apache-2.0",
        "GPL-3": "GPL-3.0-or-later", "GPL-2": "GPL-2.0-or-later",
        "GPLv3": "GPL-3.0-or-later", "GPLv2": "GPL-2.0-or-later",
        "LGPL-3": "LGPL-3.0-or-later", "LGPL-2.1": "LGPL-2.1-or-later",
        "BSD-3-Clause": "BSD-3-Clause", "BSD-2-Clause": "BSD-2-Clause",
        "MPL-2.0": "MPL-2.0", "ISC": "ISC", "Unlicense": "Unlicense",
    }
    for key, value in mapping.items():
        if token.lower() == key.lower():
            return value
    if token.lower() in ("custom", "proprietary", "unknown"):
        return "LicenseRef-proprietary"
    return token


def soname_provides(infos: dict[str, ElfInfo], arch: str) -> list[str]:
    provides: list[str] = []
    seen: set[str] = set()
    for info in infos.values():
        if not info.soname:
            continue
        if not info.path.replace(os.sep, "/").startswith(("usr/lib/", "usr/lib32/")):
            # Libraries bundled under /opt are private to the application and
            # must not pretend to satisfy system dependencies.
            continue
        bits = info.bits or (32 if arch == "i686" else 64)
        match = re.match(r"^(.*?\.so)(?:\.(\d+))?(?:\..*)?$", info.soname)
        if not match:
            continue
        base, version = match.group(1), match.group(2)
        if not version:
            # Unversioned plugin libraries are not useful provides and namcap
            # warns about them.
            continue
        value = f"{base}={version}-{bits}"
        if value not in seen:
            seen.add(value)
            provides.append(value)
    return sorted(provides)


def parse_conffiles(text: str, root: str) -> list[str]:
    backups: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        rel = line.lstrip("/")
        if not rel or rel.startswith(".."):
            continue
        if os.path.lexists(os.path.join(root, rel)):
            backups.append(rel)
    return sorted(dict.fromkeys(backups))


def build_pkginfo(meta: PackageMeta, plan: DependencyPlan) -> str:
    lines: list[str] = [
        "# Generated by archpack",
        f"# converted from {meta.debver} ({meta.debarch}, {meta.source_format})",
        f"pkgname = {meta.pkgname}",
        f"pkgbase = {meta.pkgname}",
        "xdata = pkgtype=pkg",
        f"xdata = debver={meta.debver}",
        f"xdata = debarch={meta.debarch}",
        f"xdata = sourceformat={meta.source_format}",
        f"xdata = converter=archpack-{__version__}",
        f"pkgver = {meta.full_version}",
        f"pkgdesc = {meta.pkgdesc}",
        f"url = {meta.url}",
        f"builddate = {meta.builddate}",
        f"packager = {meta.packager}",
        f"size = {meta.size}",
        f"arch = {meta.arch}",
    ]
    if not meta.licenses:
        meta.licenses = ["custom"]
    lines.extend(f"license = {license}" for license in meta.licenses)
    lines.extend(f"group = {group}" for group in meta.groups)
    lines.extend(f"replaces = {item}" for item in plan.replaces)
    lines.extend(f"conflict = {item}" for item in plan.conflicts)
    lines.extend(f"provides = {item}" for item in meta.provides)
    lines.extend(f"backup = {item}" for item in meta.backups)
    lines.extend(f"depend = {item}" for item in plan.depends)
    lines.extend(f"optdepend = {item}" for item in plan.optdepends)
    return "\n".join(lines) + "\n"


def build_buildinfo(meta: PackageMeta) -> str:
    lines = [
        "format = 2",
        f"pkgname = {meta.pkgname}",
        f"pkgbase = {meta.pkgname}",
        f"pkgver = {meta.full_version}",
        f"pkgarch = {meta.arch}",
        f"packager = {meta.packager}",
        f"builddate = {meta.builddate}",
        "buildtool = archpack",
        f"buildtoolver = {__version__}",
    ]
    return "\n".join(lines) + "\n"


def detect_licenses(control: ControlFile, hint: str | None) -> list[str]:
    explicit = _guess_license(control)
    if explicit:
        return [explicit]
    if hint and hint != "custom":
        return [hint]
    return ["LicenseRef-proprietary"]


def write_metadata_files(staging: str, meta: PackageMeta, plan: DependencyPlan,
                         pkginfo: str, buildinfo: str, install_script: str | None) -> list[str]:
    written: list[str] = []
    for name, content in ((".PKGINFO", pkginfo), (".BUILDINFO", buildinfo)):
        path = os.path.join(staging, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(path, 0o644)
        written.append(name)
    if install_script:
        path = os.path.join(staging, ".INSTALL")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(install_script)
        os.chmod(path, 0o644)
        written.append(".INSTALL")
    return written
