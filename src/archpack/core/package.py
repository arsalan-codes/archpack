"""Assemble a pacman-installable ``.pkg.tar.zst`` package.

The commands mirror what ``makepkg`` does so the result is byte-compatible in
structure with packages built from a PKGBUILD.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import subprocess
from dataclasses import dataclass

from .extract import apply_owner_times
from .job import CancellationToken, Reporter
from .pkginfo import PackageMeta


class PackageError(Exception):
    pass


@dataclass
class BuildResult:
    path: str
    size: int
    sha256: str
    files: list[str]


def list_package_files(root: str) -> list[str]:
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in dirnames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            entries.append(rel)
        for name in filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            entries.append(rel)
    return sorted(entries)


def generate_mtree(root: str, entries: list[str], timestamp: int) -> bytes:
    payload = b"\x00".join(entry.encode("utf-8") for entry in entries) + b"\x00"
    command = [
        "bsdtar", "-cnf", "-",
        "--format=mtree",
        "--options=!all,use-set,type,uid,gid,mode,time,size,sha256,link",
        "--null", "--files-from", "-",
        "--uid", "0", "--gid", "0", "--uname", "root", "--gname", "root",
    ]
    process = subprocess.run(
        command, cwd=root, input=payload,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "LANG": "C"},
    )
    if process.returncode != 0:
        raise PackageError(
            "failed to generate .MTREE: " + process.stderr.decode("utf-8", "replace").strip()
        )
    data = gzip.compress(process.stdout, compresslevel=6, mtime=0)
    path = os.path.join(root, ".MTREE")
    with open(path, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o644)
    os.utime(path, (timestamp, timestamp))
    return data


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_package(staging: str, meta: PackageMeta, output_dir: str,
                  compression_level: int = 3,
                  reporter: Reporter | None = None,
                  token: CancellationToken | None = None) -> BuildResult:
    if not os.path.isdir(staging):
        raise PackageError("staging directory does not exist")
    if not os.path.exists(os.path.join(staging, ".PKGINFO")):
        raise PackageError(".PKGINFO is missing; metadata was not generated")

    os.makedirs(output_dir, exist_ok=True)
    if reporter:
        reporter.stage("package", "آماده‌سازی متادیتا", 0.55)

    apply_owner_times(staging, meta.builddate)

    entries = list_package_files(staging)
    mtree_entries = [entry for entry in entries if entry != ".MTREE"]
    generate_mtree(staging, mtree_entries, meta.builddate)
    entries = list_package_files(staging)

    output_path = os.path.join(output_dir, meta.filename)
    tmp_path = output_path + ".part"
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)

    payload = b"\x00".join(entry.encode("utf-8") for entry in entries) + b"\x00"
    tar_cmd = [
        "bsdtar", "--no-fflags", "--no-read-sparse", "-cnf", "-",
        "--null", "--files-from", "-",
        "--uid", "0", "--gid", "0", "--uname", "root", "--gname", "root",
    ]
    zstd_cmd = ["zstd", "-c", "-z", "-q", f"-{compression_level}", "-T0", "-"]

    if reporter:
        reporter.stage("package", f"فشرده‌سازی بسته با zstd (سطح {compression_level})", 0.65)

    tar_proc = subprocess.Popen(tar_cmd, cwd=staging, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar_proc.stdin is not None and tar_proc.stdout is not None
    out_handle = open(tmp_path, "wb")
    zstd_proc = subprocess.Popen(zstd_cmd, stdin=tar_proc.stdout,
                                 stdout=out_handle, stderr=subprocess.PIPE)
    tar_proc.stdout.close()
    try:
        tar_proc.stdin.write(payload)
        tar_proc.stdin.close()
    except BrokenPipeError:
        pass

    zstd_err = zstd_proc.stderr.read() if zstd_proc.stderr else b""
    tar_err = tar_proc.stderr.read() if tar_proc.stderr else b""
    zstd_code = zstd_proc.wait()
    tar_code = tar_proc.wait()
    if zstd_proc.stderr:
        zstd_proc.stderr.close()
    if tar_proc.stderr:
        tar_proc.stderr.close()
    out_handle.close()

    if tar_code != 0 or zstd_code != 0:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        detail = (tar_err or zstd_err).decode("utf-8", "replace").strip()
        raise PackageError(f"failed to build package: {detail or 'unknown error'}")

    os.replace(tmp_path, output_path)

    if reporter:
        reporter.stage("package", "بررسی صحت آرشیو", 0.9)
    verify = subprocess.run(
        ["bsdtar", "-tf", output_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    if verify.returncode != 0:
        raise PackageError("package verification failed: " + verify.stderr.decode("utf-8", "replace"))
    names = set(verify.stdout.decode("utf-8", "replace").splitlines())
    if ".PKGINFO" not in names:
        raise PackageError("built archive does not contain .PKGINFO")

    result = BuildResult(
        path=output_path,
        size=os.path.getsize(output_path),
        sha256=_sha256(output_path),
        files=sorted(names),
    )
    if reporter:
        reporter.log(f"built {output_path} ({result.size / 1e6:.1f} MB)")
    return result
