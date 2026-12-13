"""Safe extraction of Debian data/control tarballs."""

from __future__ import annotations

import os
import stat
import tarfile
from dataclasses import dataclass, field

from .ar import DebArchive
from .job import CancellationToken, Reporter


class ExtractionError(Exception):
    pass


@dataclass
class ExtractLimits:
    max_files: int = 250_000
    max_bytes: int = 8 << 30
    max_path_length: int = 4096
    max_depth: int = 64


@dataclass
class ExtractResult:
    files: list[str] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_bytes: int = 0


def sanitize_member_name(name: str) -> str | None:
    """Normalize a tar member name; return ``None`` for unsafe entries."""
    if not name or "\x00" in name:
        return None
    name = name.replace("\\", "/")
    if name.startswith("/"):
        return None
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return None
    if not parts:
        return None
    return "/".join(parts)


def _safe_parent(root: str, relative: str) -> str:
    """Create parent directories, refusing to traverse symlinks."""
    current = root
    parts = relative.split("/")[:-1]
    for part in parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ExtractionError(f"refusing to traverse symlink: {relative}")
        if not os.path.isdir(current):
            os.mkdir(current)
    return root


def extract_member(archive: DebArchive, prefix: str, destination: str,
                   limits: ExtractLimits | None = None,
                   reporter: Reporter | None = None,
                   token: CancellationToken | None = None) -> ExtractResult:
    """Extract ``control.tar`` or ``data.tar`` safely into ``destination``."""
    limits = limits or ExtractLimits()
    result = ExtractResult()
    os.makedirs(destination, exist_ok=True)

    stream, _kind = archive.tar_stream(prefix)
    pending_hardlinks: list[tuple[str, str, int]] = []
    count = 0

    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for info in tar:
                if token:
                    token.check()
                name = sanitize_member_name(info.name)
                if name is None:
                    # The root "./" entry is expected; don't warn about it.
                    if info.name.strip("./"):
                        result.skipped.append(info.name)
                        result.warnings.append(f"unsafe path skipped: {info.name!r}")
                    continue
                if len(name) > limits.max_path_length or name.count("/") > limits.max_depth:
                    result.skipped.append(name)
                    result.warnings.append(f"path too deep/long: {name}")
                    continue
                count += 1
                if count > limits.max_files:
                    raise ExtractionError("archive contains too many files")

                target = os.path.join(destination, name)
                if info.isdir():
                    try:
                        _safe_parent(destination, name)
                    except ExtractionError as exc:
                        result.warnings.append(str(exc))
                        continue
                    if os.path.islink(target):
                        os.unlink(target)
                    if not os.path.isdir(target):
                        if os.path.exists(target):
                            os.unlink(target)
                        os.mkdir(target)
                    result.dirs.append(name)
                    continue

                if info.ischr() or info.isblk() or info.isfifo() or info.isdev():
                    result.skipped.append(name)
                    result.warnings.append(f"device/special file skipped: {name}")
                    continue

                try:
                    _safe_parent(destination, name)
                except ExtractionError as exc:
                    result.warnings.append(str(exc))
                    continue

                if info.issym():
                    if os.path.lexists(target):
                        if os.path.isdir(target) and not os.path.islink(target):
                            result.warnings.append(f"cannot replace directory with symlink: {name}")
                            continue
                        os.unlink(target)
                    link_target = info.linkname
                    if "\x00" in link_target or not link_target:
                        result.warnings.append(f"invalid symlink target for {name}")
                        continue
                    os.symlink(link_target, target)
                    result.files.append(name)
                    continue

                if info.islnk():
                    link_target = sanitize_member_name(info.linkname)
                    if link_target is None:
                        result.warnings.append(f"unsafe hardlink target: {info.linkname!r}")
                        continue
                    src = os.path.join(destination, link_target)
                    if os.path.isfile(src):
                        if os.path.lexists(target):
                            os.unlink(target)
                        os.link(src, target)
                        result.files.append(name)
                    else:
                        pending_hardlinks.append((name, link_target, info.mode))
                    continue

                if not info.isreg():
                    result.skipped.append(name)
                    continue

                if info.size > limits.max_bytes - result.total_bytes:
                    raise ExtractionError("archive expands beyond the configured limit")

                fileobj = tar.extractfile(info)
                if fileobj is None:
                    continue
                if os.path.lexists(target):
                    if os.path.isdir(target) and not os.path.islink(target):
                        result.warnings.append(f"file conflicts with directory: {name}")
                        continue
                    os.unlink(target)
                written = 0
                with open(target, "wb") as out:
                    while True:
                        chunk = fileobj.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                        written += len(chunk)
                        result.total_bytes += len(chunk)
                        if result.total_bytes > limits.max_bytes:
                            raise ExtractionError("archive expands beyond the configured limit")
                os.chmod(target, info.mode & 0o7777)
                os.utime(target, (info.mtime, info.mtime))
                result.files.append(name)
                if reporter and count % 500 == 0:
                    reporter.stage("extract", f"استخراج فایلها ({count})", None)

        for name, link_target, mode in pending_hardlinks:
            src = os.path.join(destination, link_target)
            target = os.path.join(destination, name)
            if os.path.isfile(src):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if os.path.lexists(target):
                    os.unlink(target)
                os.link(src, target)
                result.files.append(name)
            else:
                result.warnings.append(f"hardlink target missing: {link_target}")
    finally:
        try:
            stream.close()
        except Exception:
            pass

    return result


def extract_control(archive: DebArchive, destination: str,
                    reporter: Reporter | None = None) -> dict[str, str]:
    """Extract control files and return a mapping of name -> text content."""
    os.makedirs(destination, exist_ok=True)
    stream, _kind = archive.tar_stream("control.tar")
    texts: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for info in tar:
                name = sanitize_member_name(info.name)
                if name is None or not info.isreg():
                    continue
                fileobj = tar.extractfile(info)
                if fileobj is None:
                    continue
                data = fileobj.read(4 << 20)
                try:
                    texts[name] = data.decode("utf-8")
                except UnicodeDecodeError:
                    texts[name] = data.decode("latin-1")
    finally:
        try:
            stream.close()
        except Exception:
            pass
    return texts


def apply_owner_times(root: str, timestamp: int) -> None:
    """Normalize mtimes; ownership is applied at archive creation time."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames + dirnames:
            path = os.path.join(dirpath, name)
            try:
                if not os.path.islink(path):
                    os.utime(path, (timestamp, timestamp))
            except OSError:
                pass
    try:
        os.utime(root, (timestamp, timestamp))
    except OSError:
        pass


def file_mode(path: str) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


__all__ = [
    "ExtractLimits", "ExtractResult", "ExtractionError",
    "sanitize_member_name", "extract_member", "extract_control",
    "apply_owner_times", "file_mode",
]
