"""Turn a Debian filesystem tree into an Arch Linux filesystem tree."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass, field

from .job import Reporter

_TRIPLET_RE = re.compile(
    r"^(?:x86_64|i[3-6]86|aarch64|arm(?:hf|el|v[0-9]+h?)?|powerpc64le|"
    r"riscv64|mips64el|s390x)-linux-gnu[a-z0-9_]*$"
)

# top-level Debian paths -> Arch paths
_TOP_LEVEL_MOVES = [
    ("bin", "usr/bin"),
    ("sbin", "usr/bin"),
    ("usr/sbin", "usr/bin"),
    ("usr/games", "usr/bin"),
    ("usr/local/bin", "usr/bin"),
    ("usr/local/sbin", "usr/bin"),
    ("usr/local/games", "usr/bin"),
    ("lib", "usr/lib"),
    ("lib64", "usr/lib"),
    ("usr/lib64", "usr/lib"),
    ("usr/local/lib", "usr/lib"),
    ("usr/local/lib64", "usr/lib"),
]

_REMOVED_PATHS = [
    "usr/share/lintian",
    "usr/share/menu",
    "var/lib/dpkg",
    "var/lib/apt",
    "var/cache/apt",
    "usr/lib/debug/.build-id",
    "usr/lib/.build-id",
]

_DESKTOP_PREFIXES = (
    "/usr/local/bin/", "/usr/local/sbin/", "/usr/local/games/",
    "/usr/sbin/", "/usr/games/", "/sbin/", "/bin/",
)


@dataclass
class Fix:
    kind: str
    message: str


@dataclass
class NormalizeResult:
    fixes: list[Fix] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    licenses: list[str] = field(default_factory=list)
    desktop_files: list[str] = field(default_factory=list)
    icon_path: str | None = None
    icon_name: str | None = None


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_entry(a: str, b: str) -> bool:
    if os.path.islink(a) and os.path.islink(b):
        return os.readlink(a) == os.readlink(b)
    if os.path.isdir(a) and os.path.isdir(b):
        return True
    if os.path.islink(a) or os.path.islink(b):
        return False
    if not (os.path.isfile(a) and os.path.isfile(b)):
        return False
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    return _sha256(a) == _sha256(b)


def _merge_tree(src: str, dst: str, result: NormalizeResult, source_label: str) -> None:
    os.makedirs(dst, exist_ok=True)
    for entry in sorted(os.listdir(src)):
        src_path = os.path.join(src, entry)
        dst_path = os.path.join(dst, entry)
        if os.path.isdir(src_path) and not os.path.islink(src_path):
            if os.path.isdir(dst_path) and not os.path.islink(dst_path):
                _merge_tree(src_path, dst_path, result, source_label)
            elif os.path.lexists(dst_path):
                result.warnings.append(
                    f"cannot merge directory {source_label}/{entry}: target exists as a file"
                )
            else:
                shutil.move(src_path, dst_path)
        else:
            if not os.path.lexists(dst_path):
                shutil.move(src_path, dst_path)
            elif _same_entry(src_path, dst_path):
                os.unlink(src_path)
            else:
                result.warnings.append(
                    f"duplicate path kept Arch variant: {os.path.relpath(dst_path, os.path.dirname(dst))}"
                )
                os.unlink(src_path)
    try:
        os.rmdir(src)
    except OSError:
        pass


def _move_top(root: str, src_rel: str, dst_rel: str, result: NormalizeResult) -> None:
    src = os.path.join(root, src_rel)
    dst = os.path.join(root, dst_rel)
    if not os.path.lexists(src):
        return
    if not os.path.lexists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
    elif os.path.isdir(src) and not os.path.islink(src) and os.path.isdir(dst):
        _merge_tree(src, dst, result, src_rel)
    else:
        result.warnings.append(f"cannot move {src_rel}: {dst_rel} already exists")
        return
    result.fixes.append(Fix("move", f"{src_rel} → {dst_rel}"))


def _rewrite_desktop(path: str, result: NormalizeResult) -> None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            original = handle.read()
    except OSError:
        return
    changed_lines = []
    changed = False
    for line in original.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("Exec=", "TryExec=")):
            key, _, value = stripped.partition("=")
            new_value = value
            for prefix in _DESKTOP_PREFIXES:
                if new_value.startswith(prefix):
                    new_value = "/usr/bin/" + new_value[len(prefix):]
                    break
            if new_value != value:
                indent = line[: len(line) - len(stripped)]
                line = f"{indent}{key}={new_value}"
                changed = True
        changed_lines.append(line)
    if changed:
        with open(path, "w", encoding="utf-8") as handle:
            handle.writelines(changed_lines)
        result.fixes.append(Fix("desktop", f"rewrote Exec paths in {os.path.basename(path)}"))


def _find_icon(root: str, pkgname: str, desktop_icon: str | None) -> tuple[str | None, str | None]:
    candidates: list[tuple[int, str]] = []
    icon_names = {pkgname.lower()}
    if desktop_icon:
        icon_names.add(os.path.basename(desktop_icon).rsplit(".", 1)[0].lower())

    icon_root = os.path.join(root, "usr/share/icons")
    for dirpath, _dirnames, filenames in os.walk(icon_root):
        if "/apps/" not in dirpath.replace(os.sep, "/") + "/":
            continue
        for filename in filenames:
            stem, ext = os.path.splitext(filename)
            if ext.lower() not in (".png", ".svg", ".xpm"):
                continue
            if stem.lower() not in icon_names:
                continue
            size = 0
            match = re.search(r"/(\d+)x\d+/", dirpath.replace(os.sep, "/") + "/")
            if match:
                size = int(match.group(1))
            elif ext.lower() == ".svg":
                size = 10000
            candidates.append((size, os.path.join(dirpath, filename)))

    pixmaps = os.path.join(root, "usr/share/pixmaps")
    if os.path.isdir(pixmaps):
        for filename in os.listdir(pixmaps):
            stem, ext = os.path.splitext(filename)
            if ext.lower() in (".png", ".svg", ".xpm") and stem.lower() in icon_names:
                candidates.append((256, os.path.join(pixmaps, filename)))

    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best = candidates[0][1]
    return os.path.relpath(best, root), os.path.relpath(best, root)


def _extract_license(root: str, pkgname: str, result: NormalizeResult) -> None:
    doc_root = os.path.join(root, "usr/share/doc")
    license_root = os.path.join(root, "usr/share/licenses", pkgname)
    source: str | None = None
    if os.path.isdir(os.path.join(doc_root, pkgname)):
        for name in ("copyright", "LICENSE", "LICENCE", "COPYING"):
            candidate = os.path.join(doc_root, pkgname, name)
            if os.path.isfile(candidate):
                source = candidate
                break
    if source is None and os.path.isdir(doc_root):
        for entry in sorted(os.listdir(doc_root)):
            candidate = os.path.join(doc_root, entry, "copyright")
            if os.path.isfile(candidate):
                source = candidate
                break
    if source is None:
        return
    os.makedirs(license_root, exist_ok=True)
    target = os.path.join(license_root, "LICENSE")
    if os.path.lexists(target):
        target = os.path.join(license_root, "COPYRIGHT")
    try:
        shutil.copy2(source, target)
        result.licenses.append(os.path.relpath(target, root))
        result.fixes.append(Fix("license", f"installed license at {os.path.relpath(target, root)}"))
    except OSError as exc:
        result.warnings.append(f"could not install license: {exc}")


def _read_license_hint(root: str, pkgname: str) -> str:
    candidates = [
        os.path.join(root, "usr/share/doc", pkgname, "copyright"),
        os.path.join(root, "usr/share/licenses", pkgname, "LICENSE"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            text = open(path, "r", encoding="utf-8", errors="replace").read(65536).lower()
        except OSError:
            continue
        for token, spdx in (
            ("apache license", "Apache-2.0"),
            ("gnu general public license", "GPL"),
            ("gnu lesser general public license", "LGPL"),
            ("mozilla public license", "MPL-2.0"),
            ("mit license", "MIT"),
            ("bsd 3-clause", "BSD-3-Clause"),
            ("bsd 2-clause", "BSD-2-Clause"),
            ("isc license", "ISC"),
        ):
            if token in text:
                return spdx
    return "custom"


def normalize_tree(root: str, pkgname: str, reporter: Reporter | None = None) -> NormalizeResult:
    result = NormalizeResult()

    for src_rel, dst_rel in _TOP_LEVEL_MOVES:
        _move_top(root, src_rel, dst_rel, result)

    # Debian multiarch library directories: usr/lib/<triplet> -> usr/lib
    for base in ("usr/lib", "usr/local/lib"):
        base_path = os.path.join(root, base)
        if not os.path.isdir(base_path):
            continue
        for entry in list(os.listdir(base_path)):
            if not _TRIPLET_RE.match(entry):
                continue
            src = os.path.join(base_path, entry)
            if not os.path.isdir(src) or os.path.islink(src):
                continue
            dst = os.path.join(root, "usr/lib")
            os.makedirs(dst, exist_ok=True)
            _merge_tree(src, dst, result, f"{base}/{entry}")
            result.fixes.append(Fix("move", f"{base}/{entry} → usr/lib"))

    # Drop Debian packaging leftovers.
    for rel in _REMOVED_PATHS:
        path = os.path.join(root, rel)
        if os.path.lexists(path):
            shutil.rmtree(path, ignore_errors=True)
            result.fixes.append(Fix("remove", f"removed Debian metadata: {rel}"))

    # libtool archives are not part of Arch packages.
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            if filename.endswith(".la"):
                path = os.path.join(dirpath, filename)
                try:
                    os.unlink(path)
                    result.fixes.append(Fix("remove", f"removed libtool archive: {os.path.relpath(path, root)}"))
                except OSError:
                    pass

    # Debian multiarch ld.so snippets would point at non-existent paths.
    ldconf = os.path.join(root, "etc/ld.so.conf.d")
    if os.path.isdir(ldconf):
        for filename in os.listdir(ldconf):
            path = os.path.join(ldconf, filename)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read(4096)
            except OSError:
                continue
            if "-linux-gnu" in text:
                os.unlink(path)
                result.fixes.append(Fix("remove", f"removed multiarch ld.so snippet: {filename}"))

    # Desktop entries.
    apps = os.path.join(root, "usr/share/applications")
    desktop_icon = None
    if os.path.isdir(apps):
        for filename in sorted(os.listdir(apps)):
            if not filename.endswith(".desktop"):
                continue
            path = os.path.join(apps, filename)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        if line.startswith("Icon="):
                            desktop_icon = line.split("=", 1)[1].strip()
                            break
            except OSError:
                pass
            _rewrite_desktop(path, result)
            result.desktop_files.append(os.path.relpath(path, root))

    _extract_license(root, pkgname, result)
    icon, _icon_abs = _find_icon(root, pkgname, desktop_icon)
    result.icon_path = icon
    result.icon_name = desktop_icon

    # Drop directories that became empty after removing packaging metadata
    # (for example usr/lib after usr/lib/.build-id is stripped).
    root_abs = os.path.abspath(root)
    for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == root_abs:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass

    if reporter:
        reporter.log(f"normalized tree for {pkgname}")
    return result


def license_hint(root: str, pkgname: str) -> str:
    return _read_license_hint(root, pkgname)
