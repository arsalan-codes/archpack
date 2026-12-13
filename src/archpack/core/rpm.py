"""Read RPM packages (header metadata and cpio payload).

The parser implements the on-disk rpm format directly: 96 byte lead,
signature header, main header (index + store) and a compressed cpio payload.
No ``rpm`` binary is required.

Scriptlets are *never* executed; they are exposed for static analysis only.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import os
import re
import struct
import subprocess
from dataclasses import dataclass, field

from .control import ControlFile
from .cpio import extract_cpio
from .extract import ExtractLimits, ExtractResult
from .job import CancellationToken, Reporter

RPM_LEAD_MAGIC = b"\xed\xab\xee\xdb"
RPM_HEADER_MAGIC = b"\x8e\xad\xe8"

# Header tag numbers (rpm 4.x).
TAG_NAME = 1000
TAG_VERSION = 1001
TAG_RELEASE = 1002
TAG_EPOCH = 1003
TAG_SUMMARY = 1004
TAG_DESCRIPTION = 1005
TAG_BUILDTIME = 1006
TAG_SIZE = 1009
TAG_VENDOR = 1011
TAG_LICENSE = 1014
TAG_PACKAGER = 1015
TAG_GROUP = 1016
TAG_URL = 1020
TAG_OS = 1021
TAG_ARCH = 1022
TAG_PREIN = 1023
TAG_POSTIN = 1024
TAG_PREUN = 1025
TAG_POSTUN = 1026
TAG_OLDFILENAMES = 1027
TAG_FILESIZES = 1028
TAG_FILEMODES = 1030
TAG_FILERDEVS = 1033
TAG_FILEMTIMES = 1034
TAG_FILEDIGESTS = 1035
TAG_FILELINKTOS = 1036
TAG_FILEFLAGS = 1037
TAG_FILEUSERNAME = 1039
TAG_FILEGROUPNAME = 1040
TAG_SOURCEPACKAGE = 1044
TAG_FILEVERIFYFLAGS = 1045
TAG_PROVIDENAME = 1047
TAG_REQUIREFLAGS = 1048
TAG_REQUIRENAME = 1049
TAG_REQUIREVERSION = 1050
TAG_CONFLICTFLAGS = 1053
TAG_CONFLICTNAME = 1054
TAG_CONFLICTVERSION = 1055
TAG_RPMVERSION = 1064
TAG_PRETRANS = 1085
TAG_POSTTRANS = 1086
TAG_OBSOLETENAME = 1090
TAG_OBSOLETEVERSION = 1091
TAG_PROVIDEFLAGS = 1112
TAG_PROVIDEVERSION = 1113
TAG_OBSOLETEFLAGS = 1114
TAG_DIRINDEXES = 1116
TAG_BASENAMES = 1117
TAG_DIRNAMES = 1118
TAG_PAYLOADFORMAT = 1124
TAG_PAYLOADCOMPRESSOR = 1125
TAG_PAYLOADFLAGS = 1126
TAG_RECOMMENDNAME = 5046
TAG_RECOMMENDVERSION = 5047
TAG_RECOMMENDFLAGS = 5048
TAG_SUGGESTNAME = 5049
TAG_SUGGESTVERSION = 5050
TAG_SUGGESTFLAGS = 5051

# File flags
RPMFILE_CONFIG = 1 << 0
RPMFILE_DOC = 1 << 1
RPMFILE_GHOST = 1 << 6
RPMFILE_LICENSE = 1 << 7
RPMFILE_README = 1 << 8

RPM_ARCH_TO_ARCH = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "i686": "i686",
    "i586": "i686",
    "i486": "i686",
    "i386": "i686",
    "athlon": "i686",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "armv7hl": "armv7h",
    "armv7l": "armv7h",
    "armv6hl": "armv6h",
    "armv5tel": "armv5h",
    "ppc64le": "powerpc64le",
    "ppc64": "powerpc64",
    "s390x": "s390x",
    "riscv64": "riscv64",
    "noarch": "any",
    "src": "any",
}

_SCRIPT_TAGS = {
    "prein": TAG_PREIN,
    "postin": TAG_POSTIN,
    "preun": TAG_PREUN,
    "postun": TAG_POSTUN,
    "pretrans": TAG_PRETRANS,
    "posttrans": TAG_POSTTRANS,
}

_LICENSE_MAP = {
    "gplv2+": "GPL-2.0-or-later",
    "gplv2": "GPL-2.0-only",
    "gplv3+": "GPL-3.0-or-later",
    "gplv3": "GPL-3.0-only",
    "gpl+": "GPL-1.0-or-later",
    "lgplv2+": "LGPL-2.1-or-later",
    "lgplv2": "LGPL-2.1-only",
    "lgplv3+": "LGPL-3.0-or-later",
    "lgplv3": "LGPL-3.0-only",
    "asl 2.0": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0",
    "mit": "MIT",
    "bsd": "BSD",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "mplv2.0": "MPL-2.0",
    "mpl-2.0": "MPL-2.0",
    "isc": "ISC",
    "zlib": "Zlib",
    "unlicense": "Unlicense",
    "public domain": "Public Domain",
    "wtfpl": "WTFPL",
    "cc0": "CC0-1.0",
    "boost": "BSL-1.0",
}


class RpmError(Exception):
    pass


@dataclass
class RpmDependency:
    name: str
    version: str = ""
    flags: int = 0
    kind: str = "require"


@dataclass
class RpmFile:
    path: str
    mode: int = 0
    size: int = 0
    mtime: int = 0
    linkto: str = ""
    flags: int = 0
    user: str = "root"
    group: str = "root"
    digest: str = ""

    @property
    def is_config(self) -> bool:
        return bool(self.flags & RPMFILE_CONFIG)

    @property
    def is_ghost(self) -> bool:
        return bool(self.flags & RPMFILE_GHOST)


@dataclass
class RpmHeader:
    tags: dict[int, object] = field(default_factory=dict)

    def string(self, tag: int, default: str = "") -> str:
        value = self.tags.get(tag)
        if isinstance(value, str):
            return value
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0]
        return default

    def strings(self, tag: int) -> list[str]:
        value = self.tags.get(tag)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, str)]
        if isinstance(value, str):
            return [value]
        return []

    def ints(self, tag: int) -> list[int]:
        value = self.tags.get(tag)
        if isinstance(value, list):
            return [int(item) for item in value if isinstance(item, (int,))
                    or (isinstance(item, str) and item.isdigit())]
        if isinstance(value, int):
            return [value]
        return []

    def int(self, tag: int, default: int = 0) -> int:
        values = self.ints(tag)
        return values[0] if values else default


def _string_at(store: bytes, offset: int) -> str:
    end = store.find(b"\x00", offset)
    if end < 0:
        end = len(store)
    return store[offset:end].decode("utf-8", "replace")


def _decode_value(kind: int, store: bytes, offset: int, count: int):
    if kind == 1:  # CHAR
        return list(store[offset:offset + count])
    if kind == 2:  # INT8
        return list(struct.unpack(f">{count}b", store[offset:offset + count]))
    if kind == 3:  # INT16
        return list(struct.unpack(f">{count}h", store[offset:offset + 2 * count]))
    if kind == 4:  # INT32
        return list(struct.unpack(f">{count}i", store[offset:offset + 4 * count]))
    if kind == 5:  # INT64
        return list(struct.unpack(f">{count}q", store[offset:offset + 8 * count]))
    if kind == 6:  # STRING
        return _string_at(store, offset)
    if kind == 7:  # BIN
        return store[offset:offset + count]
    if kind in (8, 9):  # STRING_ARRAY / I18NSTRING
        values: list[str] = []
        position = offset
        for _ in range(count):
            end = store.find(b"\x00", position)
            if end < 0:
                end = len(store)
            values.append(store[position:end].decode("utf-8", "replace"))
            position = end + 1
        return values
    raise RpmError(f"unsupported header value type {kind}")


def _read_header(handle) -> RpmHeader:  # noqa: ANN001
    intro = handle.read(16)
    if len(intro) < 16:
        raise RpmError("truncated rpm header")
    if intro[:3] != RPM_HEADER_MAGIC:
        raise RpmError("invalid rpm header magic")
    count, store_size = struct.unpack(">II", intro[8:16])
    index = handle.read(16 * count)
    store = handle.read(store_size)
    if len(index) < 16 * count or len(store) < store_size:
        raise RpmError("truncated rpm header data")
    tags: dict[int, object] = {}
    for position in range(count):
        entry = index[position * 16:(position + 1) * 16]
        tag, kind, offset, amount = struct.unpack(">IIII", entry)
        try:
            tags[tag] = _decode_value(kind, store, offset, amount)
        except (struct.error, ValueError, RpmError):
            continue
    return RpmHeader(tags=tags)


class _ProcessReader:
    """Read decompressed bytes from a helper process (zstd fallback)."""

    def __init__(self, argv: list[str], source) -> None:  # noqa: ANN001
        self.process = subprocess.Popen(
            argv, stdin=source, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.stream = self.process.stdout

    def read(self, size: int = -1) -> bytes:
        return self.stream.read(size)

    def close(self) -> None:
        try:
            if self.stream is not None:
                self.stream.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


class RpmPackage:
    """Parsed RPM package."""

    def __init__(self, path: str) -> None:
        self.path = os.fspath(path)
        self.lead = b""
        self.signature = RpmHeader()
        self.header = RpmHeader()
        self.payload_offset = 0
        self._parse()

    # ------------------------------------------------------------- parsing
    def _parse(self) -> None:
        with open(self.path, "rb") as handle:
            lead = handle.read(96)
            if len(lead) < 96:
                raise RpmError(f"{self.path}: file is too short to be an RPM")
            if lead[:4] != RPM_LEAD_MAGIC:
                raise RpmError(f"{self.path}: not an RPM package")
            self.lead = lead
            self.signature = _read_header(handle)
            padding = (8 - (handle.tell() % 8)) % 8
            if padding:
                handle.seek(padding, os.SEEK_CUR)
            self.header = _read_header(handle)
            self.payload_offset = handle.tell()

    # ----------------------------------------------------------- metadata
    @property
    def name(self) -> str:
        return self.header.string(TAG_NAME)

    @property
    def version(self) -> str:
        return self.header.string(TAG_VERSION)

    @property
    def release(self) -> str:
        return self.header.string(TAG_RELEASE)

    @property
    def epoch(self) -> str | None:
        value = self.header.string(TAG_EPOCH)
        if not value:
            values = self.header.ints(TAG_EPOCH)
            value = str(values[0]) if values else ""
        value = value.strip()
        if not value or value == "0":
            return None
        return value

    @property
    def version_string(self) -> str:
        base = f"{self.version}-{self.release}" if self.release else self.version
        return f"{self.epoch}:{base}" if self.epoch else base

    @property
    def arch(self) -> str:
        return self.header.string(TAG_ARCH, "noarch")

    @property
    def summary(self) -> str:
        return self.header.string(TAG_SUMMARY)

    @property
    def description(self) -> str:
        return self.header.string(TAG_DESCRIPTION)

    @property
    def license(self) -> str:
        return self.header.string(TAG_LICENSE)

    @property
    def url(self) -> str:
        return self.header.string(TAG_URL)

    @property
    def packager(self) -> str:
        return self.header.string(TAG_PACKAGER)

    @property
    def vendor(self) -> str:
        return self.header.string(TAG_VENDOR)

    @property
    def group(self) -> str:
        return self.header.string(TAG_GROUP)

    @property
    def buildtime(self) -> int:
        return self.header.int(TAG_BUILDTIME)

    @property
    def size(self) -> int:
        return self.header.int(TAG_SIZE)

    @property
    def rpm_version(self) -> str:
        return self.header.string(TAG_RPMVERSION)

    @property
    def payload_compressor(self) -> str:
        return self.header.string(TAG_PAYLOADCOMPRESSOR, "gzip").lower()

    @property
    def payload_format(self) -> str:
        return self.header.string(TAG_PAYLOADFORMAT, "cpio").lower()

    # ------------------------------------------------------------- files
    @property
    def files(self) -> list[RpmFile]:
        paths = self._file_paths()
        sizes = self.header.ints(TAG_FILESIZES)
        modes = self.header.ints(TAG_FILEMODES)
        mtimes = self.header.ints(TAG_FILEMTIMES)
        links = self.header.strings(TAG_FILELINKTOS)
        flags = self.header.ints(TAG_FILEFLAGS)
        users = self.header.strings(TAG_FILEUSERNAME)
        groups = self.header.strings(TAG_FILEGROUPNAME)
        digests = self.header.strings(TAG_FILEDIGESTS)

        def pick(values: list, index: int, default=0):  # noqa: ANN001, ANN202
            return values[index] if index < len(values) else default

        result: list[RpmFile] = []
        for index, path in enumerate(paths):
            mode = pick(modes, index, 0)
            if isinstance(mode, int):
                mode &= 0xFFFF
            result.append(RpmFile(
                path=path,
                mode=mode,
                size=pick(sizes, index, 0),
                mtime=pick(mtimes, index, 0),
                linkto=pick(links, index, ""),
                flags=pick(flags, index, 0),
                user=pick(users, index, "root"),
                group=pick(groups, index, "root"),
                digest=pick(digests, index, ""),
            ))
        return result

    def _file_paths(self) -> list[str]:
        old = self.header.strings(TAG_OLDFILENAMES)
        if old:
            return [_normalize_path(path) for path in old]
        directories = self.header.strings(TAG_DIRNAMES)
        basenames = self.header.strings(TAG_BASENAMES)
        indexes = self.header.ints(TAG_DIRINDEXES)
        paths: list[str] = []
        for index, basename in enumerate(basenames):
            directory = ""
            if index < len(indexes) and indexes[index] < len(directories):
                directory = directories[indexes[index]]
            paths.append(_normalize_path(directory + basename))
        return paths

    # ---------------------------------------------------------- relations
    @property
    def requires(self) -> list[RpmDependency]:
        return self._dependencies(TAG_REQUIRENAME, TAG_REQUIREVERSION,
                                  TAG_REQUIREFLAGS, "require")

    @property
    def provides(self) -> list[RpmDependency]:
        return self._dependencies(TAG_PROVIDENAME, TAG_PROVIDEVERSION,
                                  TAG_PROVIDEFLAGS, "provide")

    @property
    def recommends(self) -> list[RpmDependency]:
        return self._dependencies(TAG_RECOMMENDNAME, TAG_RECOMMENDVERSION,
                                  TAG_RECOMMENDFLAGS, "recommend")

    @property
    def suggests(self) -> list[RpmDependency]:
        return self._dependencies(TAG_SUGGESTNAME, TAG_SUGGESTVERSION,
                                  TAG_SUGGESTFLAGS, "suggest")

    @property
    def conflicts(self) -> list[RpmDependency]:
        return self._dependencies(TAG_CONFLICTNAME, TAG_CONFLICTVERSION,
                                  TAG_CONFLICTFLAGS, "conflict")

    @property
    def obsoletes(self) -> list[RpmDependency]:
        return self._dependencies(TAG_OBSOLETENAME, TAG_OBSOLETEVERSION,
                                  TAG_OBSOLETEFLAGS, "obsolete")

    def _dependencies(self, name_tag: int, version_tag: int, flags_tag: int,
                      kind: str) -> list[RpmDependency]:
        names = self.header.strings(name_tag)
        versions = self.header.strings(version_tag)
        flags = self.header.ints(flags_tag)
        result: list[RpmDependency] = []
        for index, name in enumerate(names):
            result.append(RpmDependency(
                name=name,
                version=versions[index] if index < len(versions) else "",
                flags=flags[index] if index < len(flags) else 0,
                kind=kind,
            ))
        return result

    @property
    def scriptlets(self) -> dict[str, str]:
        scripts: dict[str, str] = {}
        for name, tag in _SCRIPT_TAGS.items():
            body = self.header.string(tag)
            if body.strip():
                scripts[name] = body
        return scripts

    # -------------------------------------------------------------- misc
    def control(self) -> ControlFile:
        description = self.summary or self.name
        long_description = self.description.strip()
        if long_description and long_description != self.summary:
            description = f"{self.summary}\n\n{long_description}" if self.summary else long_description
        fields = {
            "package": self.name,
            "version": self.version_string,
            "architecture": self.arch,
            "description": description,
            "homepage": self.url,
            "maintainer": self.packager or self.vendor or "unknown",
            "license": self.license,
            "source-format": "rpm",
        }
        return ControlFile(fields=fields, raw="")

    def conffiles(self, root: str) -> list[str]:
        backups: list[str] = []
        for item in self.files:
            if not item.is_config or item.is_ghost:
                continue
            relative = item.path.lstrip("/")
            if relative and os.path.lexists(os.path.join(root, relative)):
                backups.append(relative)
        return sorted(set(backups))

    # ----------------------------------------------------------- payload
    def _decompress(self, handle):  # noqa: ANN001, ANN202
        compressor = self.payload_compressor
        if compressor in ("gzip", "gz", "zlib"):
            return gzip.GzipFile(fileobj=handle, mode="rb")
        if compressor in ("bzip2", "bz2"):
            return bz2.BZ2File(handle, mode="rb")
        if compressor in ("xz", "lzma"):
            return lzma.LZMAFile(handle, mode="rb")
        if compressor in ("zstd", "zst"):
            try:
                from compression import zstd  # Python 3.14+

                return zstd.ZstdFile(handle, mode="rb")
            except Exception:  # noqa: BLE001
                return _ProcessReader(["zstd", "-dc"], handle)
        if compressor in ("", "none", "uncompressed"):
            return handle
        raise RpmError(f"unsupported payload compressor: {compressor}")

    def extract(self, destination: str, limits: ExtractLimits | None = None,
                reporter: Reporter | None = None,
                token: CancellationToken | None = None) -> ExtractResult:
        handle = open(self.path, "rb")
        handle.seek(self.payload_offset)
        try:
            stream = self._decompress(handle)
        except Exception:
            handle.close()
            raise
        try:
            return extract_cpio(stream, destination, limits, reporter, token)
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass
            if stream is not handle:
                try:
                    handle.close()
                except OSError:
                    pass


def _normalize_path(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def normalize_licenses(text: str) -> list[str]:
    """Turn Fedora/SPDX license expressions into a list of Arch identifiers."""
    if not text.strip():
        return []
    cleaned = text.replace("(", " ").replace(")", " ")
    pieces: list[str] = []
    for part in re.split(r"\s+(?:and|or)\s+|,", cleaned, flags=re.IGNORECASE):
        part = part.strip()
        if not part:
            continue
        mapped = _LICENSE_MAP.get(part.lower(), part)
        if mapped.lower() in ("unspecified", "unknown", "custom"):
            continue
        if mapped not in pieces:
            pieces.append(mapped)
    return pieces


def is_rpm(path: str) -> bool:
    """True when the file looks like an RPM (magic first, extension fallback)."""
    try:
        with open(path, "rb") as handle:
            return handle.read(4) == RPM_LEAD_MAGIC
    except OSError:
        return path.lower().endswith(".rpm")


def open_rpm(path: str) -> RpmPackage:
    return RpmPackage(path)
