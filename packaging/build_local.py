#!/usr/bin/env python3
"""Build an installable .pkg.tar.zst for ArchPack itself, without setuptools.

Usage:
    PYTHONPATH=src python3 packaging/build_local.py [-o dist]

This uses ArchPack's own packager so the produced package has exactly the same
metadata layout as packages built from a PKGBUILD.
"""

from __future__ import annotations

import argparse
import shutil
import sysconfig
import tempfile
import time
from pathlib import Path

from archpack import __version__
from archpack.core.package import build_package
from archpack.core.pkginfo import (
    PackageMeta, build_buildinfo, build_pkginfo, package_size, write_metadata_files,
)
from archpack.core.deps import DependencyPlan

ROOT = Path(__file__).resolve().parent.parent
SITE_PACKAGES = Path(sysconfig.get_paths()["purelib"])

ARCHPACK_CLI = "#!/usr/bin/python3\nfrom archpack.cli import main\nraise SystemExit(main())\n"
ARCHPACK_GUI = "#!/usr/bin/python3\nfrom archpack.ui.application import main\nraise SystemExit(main())\n"
ARCHPACK_SERVICE = "#!/usr/bin/python3\nfrom archpack.ui.tray import main\nraise SystemExit(main())\n"


def _copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.pyo", "*.egg-info", ".pytest_cache"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--output", default=str(ROOT / "dist"))
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="archpack-build-"))
    staging = workdir / "root"
    site = staging / str(SITE_PACKAGES).lstrip("/")
    site.mkdir(parents=True)

    _copy_tree(ROOT / "src" / "archpack", site / "archpack")

    # Console launchers
    bin_dir = staging / "usr/bin"
    bin_dir.mkdir(parents=True)
    for name, script in (
        ("archpack", ARCHPACK_CLI),
        ("archpack-gui", ARCHPACK_GUI),
        ("archpack-service", ARCHPACK_SERVICE),
    ):
        path = bin_dir / name
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)

    # Desktop integration
    for relative in (
        "usr/share/applications",
        "usr/share/icons/hicolor/scalable/apps",
        "usr/share/metainfo",
        "usr/share/doc/archpack",
        "usr/share/licenses/archpack",
    ):
        (staging / relative).mkdir(parents=True, exist_ok=True)

    shutil.copy2(ROOT / "data/io.github.archpack.ArchPack.desktop",
                 staging / "usr/share/applications/io.github.archpack.ArchPack.desktop")
    shutil.copy2(ROOT / "data/io.github.archpack.ArchPack.svg",
                 staging / "usr/share/icons/hicolor/scalable/apps/io.github.archpack.ArchPack.svg")
    shutil.copy2(ROOT / "data/io.github.archpack.ArchPack-tray.svg",
                 staging / "usr/share/icons/hicolor/scalable/apps/io.github.archpack.ArchPack-tray.svg")
    shutil.copy2(ROOT / "data/io.github.archpack.ArchPack.metainfo.xml",
                 staging / "usr/share/metainfo/io.github.archpack.ArchPack.metainfo.xml")
    shutil.copy2(ROOT / "README.md", staging / "usr/share/doc/archpack/README.md")
    shutil.copy2(ROOT / "LICENSE", staging / "usr/share/licenses/archpack/LICENSE")

    packager = "ArchPack contributors <archpack@localhost>"
    meta = PackageMeta(
        pkgname="archpack",
        pkgver=__version__,
        pkgrel="1",
        epoch=None,
        pkgdesc="Convert Debian .deb and RPM packages into native Arch Linux packages (CLI + GTK4 GUI + tray service)",
        url="https://github.com/arsalan-codes/archpack",
        arch="any",
        licenses=["GPL-3.0-or-later"],
        packager=packager,
        builddate=int(time.time()),
        debver=__version__,
        debarch="any",
        size=package_size(str(staging)),
    )

    plan = DependencyPlan(
        depends=sorted([
            "python", "python-gobject", "gtk4", "libadwaita",
            "python-pyelftools", "pyalpm", "pacman", "libarchive", "zstd",
            "gtk3", "libayatana-appindicator", "libnotify", "vte4",
        ]),
        optdepends=[
            "namcap: validate converted packages",
            "patchelf: clean build-directory RUNPATH entries",
            "yay: install and update AUR packages",
            "paru: install and update AUR packages",
        ],
        conflicts=["archdeb"],
        replaces=["archdeb"],
        provides=["archdeb"],
    )

    write_metadata_files(str(staging), meta, plan,
                         build_pkginfo(meta, plan), build_buildinfo(meta), None)

    out = Path(args.output).resolve()
    result = build_package(str(staging), meta, str(out), compression_level=3)
    print(result.path)
    print(f"size: {result.size / 1024:.1f} KiB")
    print("install with: sudo pacman -U " + result.path)

    shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
