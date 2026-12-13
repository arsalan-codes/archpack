"""Streaming extraction of newc/crc cpio archives (used by RPM payloads).

RPM payloads are cpio archives that may contain hardlinks, symlinks and
device nodes.  The extractor is deliberately conservative: paths are
sanitized, device/special files are skipped, size and count limits are
enforced and nothing is ever written outside the staging directory.
"""

from __future__ import annotations

import os
import stat
from typing import BinaryIO

from .extract import (
    ExtractLimits, ExtractResult, ExtractionError, _safe_parent,
    sanitize_member_name,
)
from .job import CancellationToken, Reporter

MAGIC_NEWC = b"070701"
MAGIC_CRC = b"070702"
HEADER_SIZE = 110

# (ino, devmajor, devminor) -> first extracted path
HardlinkKey = tuple[int, int, int]


def sanitize_cpio_name(name: str) -> str | None:
    """Normalize a cpio member name.

    RPM v3 payloads commonly store absolute paths (``/usr/bin/app``).  They
    are safe once anchored at the extraction root, while any ``..`` component
    is still rejected by :func:`sanitize_member_name`.
    """
    if name.startswith("/"):
        name = name.lstrip("/")
    return sanitize_member_name(name)


class CpioError(ExtractionError):
    pass


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(min(1 << 20, remaining))
        if not chunk:
            raise CpioError("unexpected end of cpio payload")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _alignment(offset: int) -> int:
    return (4 - (offset % 4)) % 4


def _create_hardlink(destination: str, link_name: str, source_name: str) -> bool:
    source = os.path.join(destination, source_name)
    target = os.path.join(destination, link_name)
    if not os.path.isfile(source):
        return False
    try:
        _safe_parent(destination, link_name)
    except ExtractionError:
        return False
    if os.path.lexists(target):
        if os.path.isdir(target) and not os.path.islink(target):
            return False
        os.unlink(target)
    try:
        os.link(source, target)
        return True
    except OSError:
        return False


def extract_cpio(stream: BinaryIO, destination: str,
                 limits: ExtractLimits | None = None,
                 reporter: Reporter | None = None,
                 token: CancellationToken | None = None) -> ExtractResult:
    limits = limits or ExtractLimits()
    result = ExtractResult()
    os.makedirs(destination, exist_ok=True)

    links: dict[HardlinkKey, str] = {}
    deferred: dict[HardlinkKey, list[str]] = {}
    count = 0
    entry_index = 0

    while True:
        header = stream.read(HEADER_SIZE)
        if not header:
            break
        if len(header) < HEADER_SIZE:
            raise CpioError("truncated cpio header")
        magic = header[:6]
        if magic not in (MAGIC_NEWC, MAGIC_CRC):
            raise CpioError(f"unsupported cpio magic {magic!r}")
        try:
            fields = [
                int(header[6 + index * 8: 14 + index * 8], 16)
                for index in range(13)
            ]
        except ValueError as exc:
            raise CpioError(f"invalid cpio header: {exc}") from exc

        ino, mode, _uid, _gid, nlink, mtime, filesize = fields[:7]
        devmajor, devminor = fields[7], fields[8]
        namesize = fields[11]
        if namesize <= 0:
            raise CpioError("invalid cpio name size")
        raw_name = _read_exact(stream, namesize - 1)
        _read_exact(stream, 1)  # trailing NUL
        stream.read(_alignment(HEADER_SIZE + namesize))

        name = raw_name.decode("utf-8", "replace")
        if name == "TRAILER!!!":
            break
        entry_index += 1
        if token:
            token.check()
        if reporter and entry_index % 500 == 0:
            reporter.stage("extract", f"استخراج فایل‌ها ({entry_index})", None)

        safe = sanitize_cpio_name(name)
        data_pad = _alignment(filesize)
        if safe is None:
            if name.strip("./") and name.strip():
                result.skipped.append(name)
            # Consume payload so the next header stays aligned.
            if filesize:
                _read_exact(stream, filesize)
            stream.read(data_pad)
            continue

        if len(safe) > limits.max_path_length or safe.count("/") > limits.max_depth:
            result.skipped.append(safe)
            result.warnings.append(f"path too deep/long: {safe}")
            if filesize:
                _read_exact(stream, filesize)
            stream.read(data_pad)
            continue

        count += 1
        if count > limits.max_files:
            raise CpioError("cpio archive contains too many files")

        target = os.path.join(destination, safe)

        if stat.S_ISDIR(mode):
            try:
                _safe_parent(destination, safe)
            except ExtractionError as exc:
                result.warnings.append(str(exc))
                continue
            if os.path.lexists(target) and not os.path.isdir(target):
                if os.path.islink(target) or os.path.isfile(target):
                    os.unlink(target)
            os.makedirs(target, exist_ok=True)
            try:
                os.chmod(target, mode & 0o7777)
                os.utime(target, (mtime, mtime))
            except OSError:
                pass
            result.dirs.append(safe)
            if filesize:
                _read_exact(stream, filesize)
            stream.read(data_pad)
            continue

        if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode) \
                or stat.S_ISSOCK(mode):
            result.skipped.append(safe)
            result.warnings.append(f"device/special file skipped: {safe}")
            if filesize:
                _read_exact(stream, filesize)
            stream.read(data_pad)
            continue

        if stat.S_ISLNK(mode):
            if filesize > 8192:
                result.warnings.append(f"symlink target too long: {safe}")
                _read_exact(stream, filesize)
                stream.read(data_pad)
                continue
            link_target = _read_exact(stream, filesize).decode("utf-8", "replace") if filesize else ""
            stream.read(data_pad)
            if not link_target or "\x00" in link_target:
                result.warnings.append(f"invalid symlink target for {safe}")
                continue
            try:
                _safe_parent(destination, safe)
            except ExtractionError as exc:
                result.warnings.append(str(exc))
                continue
            if os.path.lexists(target):
                if os.path.isdir(target) and not os.path.islink(target):
                    result.warnings.append(f"cannot replace directory with symlink: {safe}")
                    continue
                os.unlink(target)
            os.symlink(link_target, target)
            try:
                os.utime(target, (mtime, mtime), follow_symlinks=False)
            except OSError:
                pass
            result.files.append(safe)
            continue

        if not stat.S_ISREG(mode):
            result.skipped.append(safe)
            if filesize:
                _read_exact(stream, filesize)
            stream.read(data_pad)
            continue

        key = (ino, devmajor, devminor)
        if filesize == 0 and nlink > 1:
            # The data for a hardlink group can be stored in any member.
            if key in links:
                if _create_hardlink(destination, safe, links[key]):
                    result.files.append(safe)
                else:
                    result.warnings.append(f"cannot create hardlink: {safe}")
            else:
                deferred.setdefault(key, []).append(safe)
            stream.read(data_pad)
            continue

        if filesize > limits.max_bytes - result.total_bytes:
            raise CpioError("cpio payload expands beyond the configured limit")
        try:
            _safe_parent(destination, safe)
        except ExtractionError as exc:
            result.warnings.append(str(exc))
            _read_exact(stream, filesize)
            stream.read(data_pad)
            continue
        if os.path.lexists(target):
            if os.path.isdir(target) and not os.path.islink(target):
                result.warnings.append(f"file conflicts with directory: {safe}")
                _read_exact(stream, filesize)
                stream.read(data_pad)
                continue
            os.unlink(target)

        try:
            with open(target, "wb") as out:
                remaining = filesize
                while remaining > 0:
                    chunk = stream.read(min(1 << 20, remaining))
                    if not chunk:
                        raise CpioError(f"truncated data for {safe}")
                    out.write(chunk)
                    result.total_bytes += len(chunk)
                    remaining -= len(chunk)
                    if result.total_bytes > limits.max_bytes:
                        raise CpioError("cpio payload expands beyond the configured limit")
            os.chmod(target, mode & 0o7777)
            os.utime(target, (mtime, mtime))
        except OSError as exc:
            result.warnings.append(f"cannot write {safe}: {exc}")
            stream.read(data_pad)
            continue
        stream.read(data_pad)
        result.files.append(safe)

        if nlink > 1:
            links[key] = safe
            for pending in deferred.pop(key, []):
                if _create_hardlink(destination, pending, safe):
                    result.files.append(pending)
                else:
                    result.warnings.append(f"cannot create hardlink: {pending}")

    # Hardlink groups with no data member at all (unusual but possible).
    for key, paths in deferred.items():
        for path in paths:
            target = os.path.join(destination, path)
            try:
                _safe_parent(destination, path)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb"):
                    pass
                os.chmod(target, 0o644)
                result.files.append(path)
            except OSError:
                result.warnings.append(f"cannot create empty hardlink: {path}")

    return result
