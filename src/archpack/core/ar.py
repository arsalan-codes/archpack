"""Minimal, dependency-free ``ar`` archive reader tailored for .deb files.

Debian binary packages are ``ar`` archives containing:

    debian-binary
    control.tar.{gz,xz,zst,...}
    data.tar.{gz,xz,zst,...}

Only the three members are needed, but the parser also understands GNU long
names (``//`` + ``/N``), BSD long names (``#1/N``) and alignment padding.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import subprocess  # noqa: F401  (fallback for zstd)
from dataclasses import dataclass

ARMAG = b"!<arch>\n"
HDR_SIZE = 60

COMPRESSION_GZIP = "gzip"
COMPRESSION_XZ = "xz"
COMPRESSION_ZSTD = "zstd"
COMPRESSION_BZIP2 = "bzip2"
COMPRESSION_LZMA = "lzma"
COMPRESSION_TAR = "tar"
COMPRESSION_UNKNOWN = "unknown"


class DebError(Exception):
    """Raised when a file is not a valid Debian package."""


@dataclass(frozen=True)
class ArMember:
    name: str
    offset: int
    size: int


class _ClosingReader(io.RawIOBase):
    """Proxy that closes both the decompressor and the underlying member."""

    def __init__(self, stream, source) -> None:  # noqa: ANN001
        self._stream = stream
        self._source = source

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        return self._stream.read(size)

    def readinto(self, buffer) -> int:  # noqa: ANN001
        return self._stream.readinto(buffer)

    def close(self) -> None:
        try:
            self._stream.close()
        finally:
            try:
                self._source.close()
            finally:
                super().close()


class _BoundedReader(io.RawIOBase):
    """Read-only view over a slice of a file."""

    def __init__(self, handle: io.BufferedReader, offset: int, size: int) -> None:
        self._handle = handle
        self._size = size
        self._remaining = size
        handle.seek(offset)

    def readable(self) -> bool:  # noqa: D102
        return True

    def readinto(self, buffer) -> int:  # noqa: ANN001, D102
        if self._remaining <= 0:
            return 0
        want = min(len(buffer), self._remaining)
        chunk = self._handle.read(want)
        if not chunk:
            self._remaining = 0
            return 0
        buffer[: len(chunk)] = chunk
        self._remaining -= len(chunk)
        return len(chunk)

    @property
    def remaining(self) -> int:
        return self._remaining


class DebArchive:
    """Read-only access to a Debian package."""

    def __init__(self, path: os.PathLike[str] | str) -> None:
        self.path = os.fspath(path)
        self.members: list[ArMember] = []
        self._by_name: dict[str, ArMember] = {}
        self._parse()

    # ------------------------------------------------------------------ parse
    def _parse(self) -> None:
        with open(self.path, "rb") as handle:
            if handle.read(8) != ARMAG:
                raise DebError(f"{self.path}: not a Debian/ar archive")
            longnames = b""
            while True:
                header = handle.read(HDR_SIZE)
                if not header:
                    break
                if len(header) < HDR_SIZE:
                    raise DebError("truncated ar member header")
                if header[58:60] != b"`\n":
                    raise DebError("invalid ar member header magic")
                raw_name = header[:16].decode("utf-8", "replace").rstrip()
                size_text = header[48:58].decode("ascii", "replace").strip()
                try:
                    size = int(size_text or "0")
                except ValueError as exc:
                    raise DebError(f"invalid ar size field: {size_text!r}") from exc
                data_offset = handle.tell()

                if raw_name == "//":  # GNU long name table
                    longnames = handle.read(size)
                    if size % 2:
                        handle.read(1)
                    continue

                name = raw_name
                if raw_name.startswith("/") and raw_name[1:].isdigit():
                    index = int(raw_name[1:])
                    end = longnames.find(b"/\n", index)
                    if end < 0:
                        end = longnames.find(b"\n", index)
                    if end < 0:
                        end = len(longnames)
                    name = longnames[index:end].decode("utf-8", "replace")
                elif raw_name.startswith("#1/"):  # BSD long name
                    name_len = int(raw_name[3:])
                    name = handle.read(name_len).decode("utf-8", "replace").rstrip("\x00")
                    data_offset += name_len
                    size -= name_len
                elif raw_name.endswith("/"):  # GNU ar name terminator
                    name = raw_name[:-1]

                if size < 0:
                    raise DebError(f"invalid member size for {name!r}")
                member = ArMember(name=name, offset=data_offset, size=size)
                self.members.append(member)
                self._by_name[name] = member

                # Members are padded to an even offset.
                handle.seek(data_offset + size + (size % 2))

        names = set(self._by_name)
        if "debian-binary" not in names:
            raise DebError("missing debian-binary member (not a .deb package)")
        if not names & {"control.tar", "control.tar.gz", "control.tar.xz",
                        "control.tar.zst", "control.tar.bz2", "control.tar.lzma"}:
            raise DebError("missing control.tar member")
        if not names & {"data.tar", "data.tar.gz", "data.tar.xz",
                        "data.tar.zst", "data.tar.bz2", "data.tar.lzma"}:
            raise DebError("missing data.tar member")

    # ------------------------------------------------------------------ access
    def member(self, name: str) -> ArMember:
        try:
            return self._by_name[name]
        except KeyError as exc:
            raise DebError(f"member {name!r} not found") from exc

    def has(self, name: str) -> bool:
        return name in self._by_name

    def find_prefix(self, prefix: str) -> ArMember | None:
        for member in self.members:
            if member.name.startswith(prefix):
                return member
        return None

    def open_member(self, member: ArMember | str) -> io.BufferedReader:
        """Return an independent, bounded reader for a member."""
        if isinstance(member, str):
            member = self.member(member)
        handle = open(self.path, "rb")
        return io.BufferedReader(_BoundedReader(handle, member.offset, member.size), 1 << 20)

    def read_member(self, member: ArMember | str, limit: int = 16 << 20) -> bytes:
        if isinstance(member, str):
            member = self.member(member)
        if member.size > limit:
            raise DebError(f"member {member.name!r} is too large ({member.size} bytes)")
        with self.open_member(member) as stream:
            return stream.read()

    def read_debian_binary(self) -> str:
        raw = self.read_member("debian-binary", limit=64)
        return raw.decode("ascii", "replace").strip()

    # ------------------------------------------------------------- compression
    @staticmethod
    def detect_compression(head: bytes) -> str:
        if head.startswith(b"\x1f\x8b"):
            return COMPRESSION_GZIP
        if head.startswith(b"\xfd7zXZ\x00"):
            return COMPRESSION_XZ
        if head.startswith(b"\x28\xb5\x2f\xfd"):
            return COMPRESSION_ZSTD
        if head.startswith(b"BZh"):
            return COMPRESSION_BZIP2
        if head.startswith(b"\x5d\x00\x00"):
            return COMPRESSION_LZMA
        if len(head) >= 262 and head[257:262] == b"ustar":
            return COMPRESSION_TAR
        return COMPRESSION_UNKNOWN

    def tar_stream(self, prefix: str) -> tuple[io.BufferedReader, str]:
        """Return (uncompressed tar stream, compression name) for control/data."""
        member = self.find_prefix(prefix)
        if member is None:
            raise DebError(f"no {prefix} member found")
        raw = self.open_member(member)
        head = raw.peek(512)[:512]
        kind = self.detect_compression(head)
        if kind == COMPRESSION_UNKNOWN:
            raw.close()
            raise DebError(f"unsupported compression for {member.name}")
        return self._decompress(raw, kind), kind

    def _decompress(self, raw: io.BufferedReader, kind: str) -> io.BufferedReader:
        if kind == COMPRESSION_TAR:
            return raw
        if kind == COMPRESSION_GZIP:
            return _ClosingReader(gzip.GzipFile(fileobj=raw, mode="rb"), raw)
        if kind == COMPRESSION_XZ:
            return _ClosingReader(lzma.LZMAFile(raw, mode="rb"), raw)  # type: ignore[arg-type]
        if kind == COMPRESSION_BZIP2:
            return _ClosingReader(bz2.BZ2File(raw, mode="rb"), raw)  # type: ignore[arg-type]
        if kind == COMPRESSION_LZMA:
            return _ClosingReader(lzma.LZMAFile(raw, mode="rb", format=lzma.FORMAT_ALONE), raw)  # type: ignore[arg-type]
        if kind == COMPRESSION_ZSTD:
            try:
                from compression import zstd  # Python 3.14+

                return _ClosingReader(zstd.ZstdFile(raw, "rb"), raw)  # type: ignore[return-value]
            except Exception:  # pragma: no cover - fallback for older Pythons
                return self._zstd_subprocess(raw)
        raise DebError(f"unsupported compression: {kind}")

    @staticmethod
    def _zstd_subprocess(raw: io.BufferedReader) -> io.BufferedReader:
        import shutil
        import tempfile

        src = tempfile.TemporaryFile()
        shutil.copyfileobj(raw, src, 1 << 20)
        src.seek(0)
        tmp = tempfile.TemporaryFile()
        proc = subprocess.run(
            ["zstd", "-dc"], stdin=src, stdout=tmp, check=False,
            stderr=subprocess.PIPE,
        )
        src.close()
        if proc.returncode != 0:
            tmp.close()
            raise DebError(
                "failed to decompress zstd data: "
                + proc.stderr.decode("utf-8", "replace").strip()
            )
        tmp.seek(0)
        return io.BufferedReader(tmp, 1 << 20)  # type: ignore[arg-type]

    def close(self) -> None:
        # Handles are opened per member; nothing is kept open.
        return

    def __enter__(self) -> "DebArchive":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
