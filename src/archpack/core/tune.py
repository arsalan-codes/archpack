"""Small binary/metadata tweaks that make converted packages more Arch-native."""

from __future__ import annotations

import os
import shutil
import subprocess

from .elf import ElfInfo
from .job import Reporter
from .normalize import Fix

_BUILD_PATH_PREFIXES = (
    "/home/", "/build", "/tmp/", "/usr/src/", "/workspace/", "/root/",
    "/var/tmp/", "/github/", "/runner/",
)


def _is_build_path(entry: str) -> bool:
    return entry.startswith(_BUILD_PATH_PREFIXES)


def _entry_exists(staging: str, entry: str) -> bool:
    if not entry.startswith("/"):
        return False
    candidate = os.path.join(staging, entry.lstrip("/"))
    return os.path.lexists(candidate)


def clean_rpaths(staging: str, infos: dict[str, ElfInfo],
                 reporter: Reporter | None = None) -> list[Fix]:
    """Remove build-directory RUNPATH entries; keep $ORIGIN and package paths."""
    if not shutil.which("patchelf"):
        return []
    fixes: list[Fix] = []
    for rel_path, info in infos.items():
        original = info.runpath or info.rpath
        if not original:
            continue
        entries = [entry for entry in original.split(":") if entry]
        kept: list[str] = []
        changed = False
        for entry in entries:
            if "$ORIGIN" in entry or "${ORIGIN}" in entry:
                kept.append(entry)
            elif _is_build_path(entry):
                changed = True
            elif entry.startswith("/") and not _entry_exists(staging, entry):
                # Absolute path that does not exist inside the package.
                changed = True
            else:
                kept.append(entry)
        if not changed:
            continue
        path = os.path.join(staging, rel_path)
        command = ["patchelf"]
        if kept:
            command += ["--set-rpath", ":".join(kept)]
        else:
            command += ["--remove-rpath"]
        command.append(path)
        try:
            process = subprocess.run(command, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, timeout=30)
        except Exception:
            continue
        if process.returncode == 0:
            info.runpath = ":".join(kept) if kept else None
            info.rpath = None
            fixes.append(Fix("rpath", f"cleaned RUNPATH in {rel_path}"))
            if reporter:
                reporter.log(f"cleaned RUNPATH: {rel_path}")
    return fixes
