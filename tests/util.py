"""Helpers to build tiny .deb packages for tests."""

from __future__ import annotations

import gzip
import io
import lzma
import os
import struct
import subprocess
import tarfile


def _tar_gz(entries: dict[str, tuple[bytes, int]], extra: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, (data, mode) in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 1700000000
            tar.addfile(info, io.BytesIO(data))
        for name, data in (extra or {}).items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 1700000000
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _ar(out_path: str, members: list[tuple[str, bytes]]) -> None:
    with open(out_path, "wb") as handle:
        handle.write(b"!<arch>\n")
        for name, data in members:
            if len(name) % 2:
                name += " "
            header = (
                f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n"
            ).encode("ascii")
            assert len(header) == 60
            handle.write(header)
            handle.write(data)
            if len(data) % 2:
                handle.write(b"\n")


def make_deb(path: str, control: str, files: dict[str, tuple[bytes, int]],
             conffiles: str | None = None, postinst: str | None = None,
             postrm: str | None = None, debian_binary: str = "2.0\n") -> str:
    control_entries: dict[str, bytes] = {"control": control.encode()}
    if conffiles:
        control_entries["conffiles"] = conffiles.encode()
    if postinst:
        control_entries["postinst"] = postinst.encode()
    if postrm:
        control_entries["postrm"] = postrm.encode()

    control_tar = _tar_gz({}, {f"./{name}": data
                               for name, data in control_entries.items()})
    data_tar = _tar_gz(files)

    _ar(path, [
        ("debian-binary", debian_binary.encode()),
        ("control.tar.gz", control_tar),
        ("data.tar.gz", data_tar),
    ])
    return path


def make_large_deb(path: str, size: int = 1024) -> str:
    control = "Package: sample\nVersion: 1.0-1\nArchitecture: all\nDescription: sample\n"
    return make_deb(path, control, {"usr/share/sample/data.bin": (b"x" * size, 0o644)})


# --------------------------------------------------------------------- RPM
def _rpm_header(entries: list[tuple[int, int, object]]) -> bytes:
    index_parts: list[bytes] = []
    store = bytearray()
    for tag, kind, value in entries:
        offset = len(store)
        if kind == 6:
            data = str(value).encode("utf-8") + b"\0"
            count = 1
        elif kind in (8, 9):
            items = list(value)
            data = b"".join(str(item).encode("utf-8") + b"\0" for item in items)
            count = len(items)
        elif kind == 4:
            items = list(value)
            data = struct.pack(f">{len(items)}i", *items)
            count = len(items)
        elif kind == 3:
            items = [int(item) if int(item) < 32768 else int(item) - 65536
                     for item in value]
            data = struct.pack(f">{len(items)}h", *items)
            count = len(items)
        elif kind == 7:
            data = bytes(value)
            count = len(data)
        else:
            raise ValueError(f"unsupported test header type {kind}")
        index_parts.append(struct.pack(">IIII", tag, kind, offset, count))
        store += data
    return (
        b"\x8e\xad\xe8\x01" + b"\0" * 4
        + struct.pack(">II", len(index_parts), len(store))
        + b"".join(index_parts) + bytes(store)
    )


def _cpio_entry(name: str, data: bytes, mode: int, ino: int) -> bytes:
    if mode & 0o170000 == 0:
        mode |= 0o100000
    name_bytes = name.encode("utf-8") + b"\0"
    fields = [
        ino, mode, 0, 0, 1, 1700000000, len(data),
        0, 0, 0, 0, len(name_bytes), 0,
    ]
    header = b"070701" + b"".join(f"{value:08x}".encode() for value in fields)
    body = header + name_bytes
    body += b"\0" * ((4 - len(body) % 4) % 4)
    body += data
    body += b"\0" * ((4 - len(data) % 4) % 4)
    return body


def make_rpm(path: str, name: str = "demo", version: str = "1.2.3",
             release: str = "4", arch: str = "x86_64",
             summary: str = "Demo package",
             description: str = "Demo package converted from RPM",
             license: str = "MIT", url: str = "https://example.com",
             files: dict[str, tuple[bytes, int]] | None = None,
             requires: list[str] | None = None,
             compressor: str = "gzip") -> str:
    """Write a minimal but structurally valid RPM for tests."""
    if files is None:
        files = {
            "usr/bin/demo": (b"#!/bin/sh\necho demo\n", 0o100755),
            "usr/share/doc/demo/copyright": (b"MIT License\n", 0o100644),
            "etc/demo.conf": (b"enabled=1\n", 0o100644),
        }
    if requires is None:
        requires = ["/usr/bin/sh", "libc.so.6()(64bit)"]

    paths = list(files)
    dirnames: list[str] = []
    dirindexes: list[int] = []
    basenames: list[str] = []
    for item in paths:
        directory, _, base = item.rpartition("/")
        directory = f"{directory}/" if directory else ""
        if directory not in dirnames:
            dirnames.append(directory)
        dirindexes.append(dirnames.index(directory))
        basenames.append(base)

    modes = [files[item][1] for item in paths]
    sizes = [len(files[item][0]) for item in paths]
    mtimes = [1700000000 for _ in paths]
    flags = [1 if item.startswith("etc/") else 0 for item in paths]
    links = ["" for _ in paths]
    digests = ["" for _ in paths]
    users = ["root" for _ in paths]
    groups = ["root" for _ in paths]

    entries: list[tuple[int, int, object]] = [
        (1000, 6, name),
        (1001, 6, version),
        (1002, 6, release),
        (1004, 9, [summary]),
        (1005, 9, [description]),
        (1014, 6, license),
        (1015, 6, "Test Packager <test@example.com>"),
        (1020, 6, url),
        (1022, 6, arch),
        (1027, 8, []),  # pretend old file names are absent
        (1028, 4, sizes),
        (1030, 3, modes),
        (1034, 4, mtimes),
        (1035, 8, digests),
        (1036, 8, links),
        (1037, 4, flags),
        (1039, 8, users),
        (1040, 8, groups),
        (1049, 8, requires),
        (1050, 8, ["" for _ in requires]),
        (1048, 4, [0 for _ in requires]),
        (1116, 4, dirindexes),
        (1117, 8, basenames),
        (1118, 8, dirnames),
        (1124, 6, "cpio"),
        (1125, 6, compressor),
    ]

    payload = b"".join(
        _cpio_entry(f"./{item}", files[item][0], files[item][1], index + 1)
        for index, item in enumerate(paths)
    )
    payload += _cpio_entry("TRAILER!!!", b"", 0, 0)
    if compressor == "gzip":
        payload = gzip.compress(payload, mtime=1700000000)
    elif compressor == "xz":
        payload = lzma.compress(payload)
    elif compressor in ("none", "plain"):
        compressor = "none"

    lead = b"\xed\xab\xee\xdb\x03\x00" + b"\0" * 90
    signature = _rpm_header([])
    main = _rpm_header(entries)
    with open(path, "wb") as handle:
        handle.write(lead)
        handle.write(signature)
        handle.write(main)
        handle.write(payload)
    return path
