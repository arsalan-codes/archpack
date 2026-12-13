"""ELF inspection: architecture, NEEDED sonames and versioned symbols."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field

from .job import Reporter

_ELF_MAGIC = b"\x7fELF"
_SONAME_RE = re.compile(r"^(?P<base>.+?\.so)(?:\.(?P<version>\d+))?(?:\..*)?$")

_MACHINE_BITS = {
    "EM_X86_64": 64,
    "EM_386": 32,
    "EM_AARCH64": 64,
    "EM_ARM": 32,
    "EM_RISCV": 64,
    "EM_PPC64": 64,
    "EM_S390": 64,
}

_SYSTEM_VERSION_PREFIXES = ("GLIBC_", "GLIBCXX_", "CXXABI_", "GCC_", "GLIBC_PRIVATE")


@dataclass
class ElfInfo:
    path: str
    bits: int
    machine: str
    e_type: str
    needed: list[str] = field(default_factory=list)
    soname: str | None = None
    rpath: str | None = None
    runpath: str | None = None
    interp: str | None = None
    versions: dict[str, set[str]] = field(default_factory=dict)
    executable: bool = False
    static: bool = False


def soname_parts(soname: str) -> tuple[str, str | None]:
    """``libgtk-3.so.0`` -> ``("libgtk-3.so", "0")``."""
    match = _SONAME_RE.match(soname)
    if not match:
        return soname, None
    return match.group("base"), match.group("version")


def _parse_elf(path: str, rel_path: str) -> ElfInfo | None:
    try:
        from elftools.elf.elffile import ELFFile
    except ImportError:  # pragma: no cover
        return None

    try:
        with open(path, "rb") as handle:
            if handle.read(4) != _ELF_MAGIC:
                return None
            handle.seek(0)
            elf = ELFFile(handle)
            machine = elf.header.get("e_machine", "EM_NONE")
            bits = elf.elfclass or _MACHINE_BITS.get(str(machine), 0)
            info = ElfInfo(
                path=rel_path,
                bits=bits,
                machine=str(machine),
                e_type=str(elf.header.get("e_type", "")),
            )

            interp = elf.get_section_by_name(".interp")
            if interp is not None:
                data = interp.data()
                info.interp = data.split(b"\x00", 1)[0].decode("utf-8", "replace")

            dynamic = elf.get_section_by_name(".dynamic")
            if dynamic is not None:
                for tag in dynamic.iter_tags("DT_NEEDED"):
                    needed = getattr(tag, "needed", None)
                    if needed:
                        info.needed.append(needed)
                for tag in dynamic.iter_tags("DT_SONAME"):
                    soname = getattr(tag, "soname", None)
                    if soname:
                        info.soname = soname
                for tag in dynamic.iter_tags("DT_RPATH"):
                    info.rpath = getattr(tag, "rpath", info.rpath)
                for tag in dynamic.iter_tags("DT_RUNPATH"):
                    info.runpath = getattr(tag, "runpath", info.runpath)

            version_r = elf.get_section_by_name(".gnu.version_r")
            if version_r is not None:
                for verneed, auxiliary in version_r.iter_versions():
                    lib = getattr(verneed, "name", None)
                    if not lib:
                        continue
                    bucket = info.versions.setdefault(lib, set())
                    for aux in auxiliary:
                        name = getattr(aux, "name", None)
                        if name:
                            bucket.add(name)

            mode = os.stat(path).st_mode
            info.executable = bool(mode & 0o111) and bool(info.interp)
            info.static = not info.needed and info.interp is None
            return info
    except Exception:
        return None


def scan_tree(root: str, reporter: Reporter | None = None) -> dict[str, ElfInfo]:
    result: dict[str, ElfInfo] = {}
    count = 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size < 4:
                continue
            if (st.st_mode & 0o111) == 0 and not filename.endswith(".so") and ".so." not in filename:
                continue
            rel = os.path.relpath(path, root)
            info = _parse_elf(path, rel)
            if info is None:
                continue
            result[rel] = info
            count += 1
    if reporter:
        reporter.log(f"analyzed {count} ELF objects")
    return result


def needed_sonames(infos: dict[str, ElfInfo]) -> dict[str, set[str]]:
    """Map soname -> set of package-relative paths that need it."""
    needed: dict[str, set[str]] = {}
    for info in infos.values():
        if info.static:
            continue
        for soname in info.needed:
            needed.setdefault(soname, set()).add(info.path)
    return needed


def own_sonames(infos: dict[str, ElfInfo]) -> dict[str, str]:
    """Map soname -> path of the library shipped by the package itself."""
    owned: dict[str, str] = {}
    for info in infos.values():
        if info.soname:
            owned[info.soname] = info.path
    return owned


def required_symbol_versions(infos: dict[str, ElfInfo]) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {}
    for info in infos.values():
        for lib, versions in info.versions.items():
            merged.setdefault(lib, set()).update(versions)
    return merged


def is_system_version(version: str) -> bool:
    return version.startswith(_SYSTEM_VERSION_PREFIXES)
