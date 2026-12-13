from __future__ import annotations

import gzip
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from archpack.core.ar import DebArchive
from archpack.core.aur import AurIndex, resolve_with_aur
from archpack.core.control import parse_control, parse_relations
from archpack.core.cpio import extract_cpio, sanitize_cpio_name
from archpack.core.convert import analyze, cleanup, rename_package
from archpack.core import aprepo, pkgmgr, system
from archpack.core import service as service_manager
from archpack.core.alternatives import find_alternatives
from archpack.core.registry import Library, LibraryEntry
from archpack.core.updates import check_updates, scan_watch_dirs
from archpack.core.version import compare, compare_loose, loose_is_newer
from archpack import cli, i18n
from archpack.ui import icons as ui_icons
from archpack.core.deps import normalize_rpm_capability
from archpack.core.rpm import RPM_ARCH_TO_ARCH, RpmPackage, is_rpm, normalize_licenses
from archpack.core.deps import DependencyPlan, ResolvedRelation, aur_hint_for_soname, resolve_dependencies, DepIndex
from archpack.core.elf import scan_tree, soname_parts
from archpack.core.extract import extract_control, extract_member, sanitize_member_name
from archpack.core.install import InstallPlan, make_install_argv, make_install_plan, write_install_script
from archpack.core.normalize import normalize_tree
from archpack.core.package import build_package
from archpack.core.progress import InstallProgress
from archpack.core.pkginfo import (
    PackageMeta, build_buildinfo, build_pkginfo, convert_version, normalize_pkgname,
    parse_conffiles, write_metadata_files,
)
from archpack.core.scripts import analyze_scripts
from archpack.core.vendor import vendor_libraries
from archpack.config import Config
from tests.util import make_deb, make_rpm


class ArAndControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.deb = os.path.join(self.tmp, "sample.deb")
        control = (
            "Package: Sample_App\n"
            "Version: 1:2.3.4-5ubuntu1\n"
            "Architecture: amd64\n"
            "Maintainer: Jane <jane@example.org>\n"
            "Homepage: https://example.org/\n"
            "Depends: libc6 (>= 2.34), libgtk-3-0 | libgtk2.0-0\n"
            "Recommends: libnotify4\n"
            "Description: short summary\n"
            " long line one\n"
            " .\n"
            " long line two\n"
        )
        make_deb(
            self.deb, control,
            {"usr/bin/sample": (b"#!/bin/sh\necho hi\n", 0o755),
             "usr/share/doc/sample/copyright": (b"MIT License\n", 0o644)},
            conffiles="/etc/sample.conf\n",
            postinst="#!/bin/sh\nldconfig\nln -s /usr/bin/sample /usr/bin/sample-alias\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ar_members(self) -> None:
        archive = DebArchive(self.deb)
        self.assertEqual(archive.read_debian_binary(), "2.0")
        self.assertTrue(archive.has("control.tar.gz"))
        self.assertTrue(archive.has("data.tar.gz"))

    def test_control_parsing(self) -> None:
        archive = DebArchive(self.deb)
        texts = extract_control(archive, os.path.join(self.tmp, "control"))
        control = parse_control(texts["control"])
        self.assertEqual(control.package, "Sample_App")
        self.assertEqual(control.version, "1:2.3.4-5ubuntu1")
        self.assertEqual(control.synopsis, "short summary")
        self.assertIn("long line two", control.long_description())
        groups = control.relations("depends")
        self.assertEqual([[r.name for r in group] for group in groups],
                         [["libc6"], ["libgtk-3-0", "libgtk2.0-0"]])
        self.assertEqual(groups[0][0].op, ">=")
        self.assertEqual(groups[0][0].version, "2.34")

    def test_extract_and_normalize(self) -> None:
        archive = DebArchive(self.deb)
        root = os.path.join(self.tmp, "root")
        extract_member(archive, "data.tar", root)
        result = normalize_tree(root, "sample-app")
        self.assertTrue(os.path.isfile(os.path.join(root, "usr/bin/sample")))
        self.assertFalse(os.path.exists(os.path.join(root, "bin")))
        self.assertTrue(os.path.isfile(os.path.join(root, "usr/share/licenses/sample-app/LICENSE")))

    def test_script_translation(self) -> None:
        archive = DebArchive(self.deb)
        root = os.path.join(self.tmp, "scripts-root")
        extract_member(archive, "data.tar", root)
        texts = extract_control(archive, os.path.join(self.tmp, "control2"))
        report = analyze_scripts(texts, root)
        categories = {action.line: action.category for action in report.actions}
        self.assertEqual(categories.get("ldconfig"), "noop")
        self.assertTrue(os.path.islink(os.path.join(root, "usr/bin/sample-alias")))

    def test_sanitize(self) -> None:
        self.assertIsNone(sanitize_member_name("../etc/passwd"))
        self.assertIsNone(sanitize_member_name("/etc/passwd"))
        self.assertEqual(sanitize_member_name("./usr/./bin/tool"), "usr/bin/tool")

    def test_version_and_name(self) -> None:
        self.assertEqual(convert_version("1:2.3.4-5ubuntu1"), ("1", "2.3.4", "5"))
        self.assertEqual(convert_version("5.5.5+50505"), (None, "5.5.5+50505", "1"))
        self.assertEqual(convert_version("1.0~rc1-2"), (None, "1.0~rc1", "2"))
        self.assertEqual(normalize_pkgname("Sample_App"), "sample-app")
        self.assertEqual(normalize_pkgname("--weird__name--"), "weird-name")

    def test_conffiles(self) -> None:
        root = os.path.join(self.tmp, "conf-root")
        os.makedirs(os.path.join(root, "etc"))
        open(os.path.join(root, "etc/sample.conf"), "w").close()
        self.assertEqual(parse_conffiles("/etc/sample.conf\n/etc/missing.conf\n", root),
                         ["etc/sample.conf"])

    def test_relations(self) -> None:
        groups = parse_relations("a (>= 1), b:any | c (= 2)")
        self.assertEqual(groups[0][0].name, "a")
        self.assertEqual(groups[1][0].arch, "any")
        self.assertEqual(groups[1][1].op, "=")


class CpioTests(unittest.TestCase):
    @staticmethod
    def _entry(name: str, data: bytes, mode: int = 0o100644,
               ino: int = 1) -> bytes:
        fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0,
                  len(name) + 1, 0]
        header = b"070701" + b"".join(
            f"{value:08x}".encode() for value in fields)
        namebytes = name.encode() + b"\0"
        return (header + namebytes
                + b"\0" * ((-(110 + len(namebytes))) % 4)
                + data + b"\0" * ((-len(data)) % 4))

    def test_absolute_paths_are_anchored(self) -> None:
        self.assertEqual(sanitize_cpio_name("/usr/bin/tool"), "usr/bin/tool")
        self.assertEqual(sanitize_cpio_name("./usr/bin/tool"), "usr/bin/tool")
        self.assertIsNone(sanitize_cpio_name("/../etc/passwd"))
        self.assertIsNone(sanitize_cpio_name("../../etc/passwd"))

    def test_extract_rpm_style_absolute_payload(self) -> None:
        payload = (
            self._entry("/usr/bin/tool", b"#!/bin/sh\n")
            + self._entry("TRAILER!!!", b"", mode=0, ino=0)
        )
        tmp = tempfile.mkdtemp()
        try:
            result = extract_cpio(io.BytesIO(payload), tmp)
            self.assertEqual(result.files, ["usr/bin/tool"])
            self.assertEqual(result.skipped, [])
            with open(os.path.join(tmp, "usr/bin/tool"), "rb") as handle:
                self.assertEqual(handle.read(), b"#!/bin/sh\n")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class NormalizeTests(unittest.TestCase):
    def test_multiarch_and_desktop(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            root = os.path.join(tmp, "root")
            os.makedirs(os.path.join(root, "lib/x86_64-linux-gnu"))
            os.makedirs(os.path.join(root, "usr/share/applications"))
            os.makedirs(os.path.join(root, "etc/ld.so.conf.d"))
            with open(os.path.join(root, "lib/x86_64-linux-gnu/libx.so.1"), "wb") as handle:
                handle.write(b"lib")
            with open(os.path.join(root, "etc/ld.so.conf.d/multiarch.conf"), "w") as handle:
                handle.write("/usr/lib/x86_64-linux-gnu\n")
            with open(os.path.join(root, "usr/share/applications/app.desktop"), "w") as handle:
                handle.write("[Desktop Entry]\nExec=/usr/games/app %U\n")
            result = normalize_tree(root, "sample")
            self.assertTrue(os.path.isfile(os.path.join(root, "usr/lib/libx.so.1")))
            self.assertFalse(os.path.exists(os.path.join(root, "etc/ld.so.conf.d/multiarch.conf")))
            self.assertIn("Exec=/usr/bin/app", open(
                os.path.join(root, "usr/share/applications/app.desktop")).read())
            self.assertTrue(result.fixes)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class PackageTests(unittest.TestCase):
    def test_build_package(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            staging = os.path.join(tmp, "staging")
            os.makedirs(os.path.join(staging, "usr/bin"))
            with open(os.path.join(staging, "usr/bin/sample"), "w") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(os.path.join(staging, "usr/bin/sample"), 0o755)

            meta = PackageMeta(
                pkgname="sample", pkgver="1.0", pkgrel="1", epoch=None,
                pkgdesc="Sample package", url="https://example.org",
                arch="x86_64", licenses=["MIT"], packager="Test <t@example.org>",
                builddate=1700000000, debver="1.0-1", debarch="all", size=0,
            )
            plan = DependencyPlan()
            write_metadata_files(staging, meta, plan,
                                 build_pkginfo(meta, plan), build_buildinfo(meta), None)
            result = build_package(staging, meta, os.path.join(tmp, "out"), compression_level=1)
            self.assertTrue(os.path.isfile(result.path))
            self.assertIn(".PKGINFO", result.files)
            self.assertIn(".MTREE", result.files)

            listing = subprocess.run(["bsdtar", "-xOf", result.path, ".PKGINFO"],
                                     stdout=subprocess.PIPE, check=True).stdout.decode()
            self.assertIn("pkgver = 1.0-1", listing)
            self.assertIn("xdata = pkgtype=pkg", listing)
            self.assertIn("license = MIT", listing)

            mtree = subprocess.run(["bsdtar", "-xOf", result.path, ".MTREE"],
                                   stdout=subprocess.PIPE, check=True).stdout
            text = gzip.decompress(mtree).decode()
            self.assertIn("uid=0 gid=0", text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ElfAndDepTests(unittest.TestCase):
    def test_soname_parts(self) -> None:
        self.assertEqual(soname_parts("libgtk-3.so.0"), ("libgtk-3.so", "0"))
        self.assertEqual(soname_parts("libz.so.1.2.13"), ("libz.so", "1"))
        self.assertEqual(soname_parts("libfoo.so"), ("libfoo.so", None))

    def test_aur_hint(self) -> None:
        self.assertEqual(aur_hint_for_soname("libayatana-ido3-0.4.so.0"), "libayatana-ido")

    def test_scan_system_binary(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            shutil.copy("/usr/bin/ls", os.path.join(tmp, "ls"))
            infos = scan_tree(tmp)
            self.assertIn("ls", infos)
            self.assertIn("libc.so.6", infos["ls"].needed)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class AnalysisTests(unittest.TestCase):
    def test_analyze_tiny_deb(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            deb = os.path.join(tmp, "tiny.deb")
            make_deb(
                deb,
                "Package: tiny\nVersion: 0.1-1\nArchitecture: all\n"
                "Description: tiny package\n",
                {"usr/share/tiny/readme": (b"hello\n", 0o644)},
            )
            config = Config(output_dir=os.path.join(tmp, "out"),
                            cache_dir=os.path.join(tmp, "cache"),
                            work_root=os.path.join(tmp, "work"),
                            run_namcap=False)
            config.ensure_dirs()
            analysis = analyze(deb, config)
            self.assertEqual(analysis.meta.pkgname, "tiny")
            self.assertEqual(analysis.meta.pkgver, "0.1")
            self.assertTrue(os.path.isfile(os.path.join(analysis.staging, "usr/share/tiny/readme")))
            self.assertGreaterEqual(analysis.score.total, 0)

            rename_package(analysis, "tiny-renamed")
            self.assertEqual(analysis.meta.pkgname, "tiny-renamed")
            self.assertTrue(os.path.isdir(os.path.join(
                analysis.staging, "usr/share/licenses/tiny-renamed")))
            self.assertFalse(os.path.exists(os.path.join(
                analysis.staging, "usr/share/licenses/tiny")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class AurTests(unittest.TestCase):
    def test_index_and_resolution(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            cache = os.path.join(tmp, "cache")
            os.makedirs(cache)
            records = [{
                "Name": "libfoo", "Version": "1.2-1",
                "Provides": ["libfoo.so=1-64"], "Depends": ["glibc"],
                "Description": "Foo library", "Maintainer": "someone",
            }]
            with gzip.open(os.path.join(cache, "aur-meta-ext-v1.json.gz"), "wt") as handle:
                json.dump(records, handle)
            index = AurIndex(cache)
            self.assertTrue(index.load(offline=True))
            self.assertEqual(index.resolve_soname("libfoo.so.1").name, "libfoo")

            plan = DependencyPlan(unresolved=[ResolvedRelation(
                raw="libfoo.so.1", kind="depend", aur_hint="libfoo")])
            self.assertEqual(resolve_with_aur(plan, index, set()), 1)
            self.assertIn("libfoo", plan.depends)
            self.assertEqual(plan.aur_depends, ["libfoo"])
            self.assertEqual(plan.unresolved, [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class VendorTests(unittest.TestCase):
    def test_vendor_library(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            staging = os.path.join(tmp, "staging")
            os.makedirs(staging)
            analysis = SimpleNamespace(
                staging=staging,
                meta=SimpleNamespace(pkgname="demo"),
                infos={},
                deps=DependencyPlan(unresolved=[ResolvedRelation(
                    raw="libfoo.so.1", kind="depend", source="unresolved")]),
            )
            vendor_deb = os.path.join(tmp, "libfoo.deb")
            make_deb(
                vendor_deb,
                "Package: libfoo\nVersion: 1.0-1\nArchitecture: amd64\n"
                "Description: library\n",
                {"usr/lib/x86_64-linux-gnu/libfoo.so.1": (b"ELF-fake", 0o644)},
            )
            result = vendor_libraries(analysis, [vendor_deb])
            self.assertEqual(result.count, 1)
            self.assertTrue(os.path.isfile(
                os.path.join(staging, "opt/demo/lib/libfoo.so.1")))
            self.assertFalse(analysis.deps.unresolved)
            self.assertEqual(analysis.deps.resolved[-1].source, "vendored")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class InstallPlanTests(unittest.TestCase):
    def test_generated_script(self) -> None:
        plan = InstallPlan(
            package_path="/tmp/demo-1.0-1-x86_64.pkg.tar.zst",
            repo_deps=["gtk3", "nss"],
            aur_deps=["libfoo"],
            helper="yay",
        )
        text = plan.script()
        self.assertIn("pacman -S --needed gtk3 nss", text)
        self.assertIn("-S --needed libfoo", text)
        self.assertIn("pacman -U", text)

        tmp = tempfile.mkdtemp()
        try:
            path = write_install_script(plan, tmp)
            self.assertTrue(os.path.isfile(path))
            self.assertTrue(os.access(path, os.X_OK))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class VersionTests(unittest.TestCase):
    def test_compare(self) -> None:
        self.assertEqual(compare("1.0-1", "1.0-1"), 0)
        self.assertEqual(compare("1.0-2", "1.0-1"), 1)
        self.assertLess(compare("0.9", "1.0"), 0)
        self.assertGreater(compare_loose("2.0.0", "1.9.9"), 0)
        self.assertTrue(loose_is_newer("5.9.15", "5.5.5+50505"))


def _fake_aur(records):
    class FakeAur:
        loaded = True

        def __init__(self) -> None:
            self.packages = {record.name: record for record in records}
            self._archive_path = os.path.join(tempfile.gettempdir(), "no-aur-archive")

        def get(self, name):  # noqa: ANN001
            return self.packages.get(name)

        def resolve_soname(self, soname):  # noqa: ANN001
            return None

        def load(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return True

    return FakeAur()


def _record(name, version, **extra):
    data = {
        "name": name, "version": version, "description": "", "maintainer": "m",
        "out_of_date": None, "provides": [], "depends": [], "popularity": 1.0,
    }
    data.update(extra)
    return SimpleNamespace(url=f"https://aur.archlinux.org/packages/{name}", **data)


class FakeRepo:
    def __init__(self, packages, installed=()) -> None:
        self.packages = packages
        self.installed = set(installed)

    def package_info(self, name):
        return self.packages.get(name)

    def is_installed(self, name):
        return name in self.installed

    def resolve_name(self, name):
        return None, "unresolved"


class RegistryTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "library.json")
            library = Library(path)
            library.upsert(LibraryEntry(
                name="demo", version="1.0-1", package_version="1.0-1",
                deb_version="1.0", description="demo package",
                vendored=["libx.so.1"],
            ))
            again = Library(path)
            self.assertEqual(len(again), 1)
            entry = again.get("demo")
            self.assertIsNotNone(entry)
            self.assertEqual(entry.deb_version, "1.0")
            self.assertEqual(entry.vendored, ["libx.so.1"])
            icon = os.path.join(tmp, "icon.png")
            with open(icon, "wb") as handle:
                handle.write(b"\x89PNG")
            stored = again.store_icon("demo", icon)
            self.assertTrue(stored and os.path.isfile(stored))
            again.mark_installed("demo", "1.0-1")
            self.assertTrue(again.get("demo").installed)
            again.mark_removed("demo")
            self.assertFalse(again.get("demo").installed)
            self.assertTrue(again.remove("demo"))
            self.assertFalse(os.path.exists(stored))
            self.assertEqual(len(Library(path)), 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class UpdateTests(unittest.TestCase):
    def _library(self, tmp, installed=True):  # noqa: ANN001
        library = Library(os.path.join(tmp, "library.json"))
        library.upsert(LibraryEntry(
            name="demo", package_version="1.0-1",
            installed_version="1.0-1" if installed else None,
            package_path="/tmp/demo-1.0-1-x86_64.pkg.tar.zst",
        ))
        return library

    def test_aur_update(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            library = self._library(tmp)
            config = SimpleNamespace(
                cache_dir=tmp, watch_dirs=[], aur_enabled=True, aur_max_age=3600,
            )
            with mock.patch("archpack.core.updates.system.installed_versions",
                            return_value={"demo": "1.0-1"}):
                report = check_updates(
                    library, config, index=FakeRepo({}, installed=("demo",)),
                    aur_index=_fake_aur([_record("demo", "2.0-1")]),
                )
            entry = report.by_name()["demo"]
            self.assertEqual(entry.status, "update")
            self.assertEqual(entry.source, "aur")
            self.assertEqual(entry.latest_version, "2.0-1")
            self.assertEqual(report.update_count, 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_built_not_installed_with_newer_version(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            library = self._library(tmp, installed=False)
            config = SimpleNamespace(
                cache_dir=tmp, watch_dirs=[], aur_enabled=True, aur_max_age=3600,
            )
            with mock.patch("archpack.core.updates.system.installed_versions",
                            return_value={}):
                report = check_updates(
                    library, config, index=FakeRepo({}),
                    aur_index=_fake_aur([_record("demo", "2.0-1")]),
                )
            entry = report.by_name()["demo"]
            self.assertEqual(entry.status, "update")
            self.assertIn("2.0-1", entry.detail)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_current_version(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            library = self._library(tmp)
            config = SimpleNamespace(
                cache_dir=tmp, watch_dirs=[], aur_enabled=True, aur_max_age=3600,
            )
            with mock.patch("archpack.core.updates.system.installed_versions",
                            return_value={"demo": "1.0-1"}):
                report = check_updates(
                    library, config, index=FakeRepo({}),
                    aur_index=_fake_aur([_record("demo", "1.0-1")]),
                )
            entry = report.by_name()["demo"]
            self.assertEqual(entry.status, "current")
            self.assertEqual(report.update_count, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class AlternativesTests(unittest.TestCase):
    def test_repo_recommended(self) -> None:
        repo = FakeRepo({"demo": {"name": "demo", "version": "2.0-1",
                                  "repo": "extra", "desc": "d"}})
        report = find_alternatives("demo", "1.5", repo, _fake_aur([_record("demo", "2.1-1")]))
        self.assertEqual(report.recommended_source, "repo")
        self.assertTrue(report.recommended.recommended)
        self.assertIn("رسمی", report.summary)

    def test_aur_when_repo_is_older(self) -> None:
        repo = FakeRepo({"demo": {"name": "demo", "version": "1.0-1",
                                  "repo": "extra", "desc": "d"}})
        report = find_alternatives("demo", "2.0", repo, _fake_aur([_record("demo", "3.0-1")]))
        self.assertEqual(report.recommended_source, "aur")
        self.assertIn("AUR", report.summary)

    def test_deb_when_nothing_else_exists(self) -> None:
        report = find_alternatives("zzz", "1.0", FakeRepo({}), None)
        self.assertEqual(report.recommended_source, "deb")
        self.assertTrue(report.recommended.recommended)


class AurSearchTests(unittest.TestCase):
    def test_search_and_quick_stats(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            records = [
                {"Name": "hiddify-desktop-bin", "Version": "5.9.15-1",
                 "Provides": ["hiddify"], "Description": "proxy client",
                 "Popularity": 2.5},
                {"Name": "unrelated", "Version": "1.0-1",
                 "Description": "something else"},
            ]
            with gzip.open(os.path.join(tmp, "aur-meta-ext-v1.json.gz"), "wt") as handle:
                json.dump(records, handle)
            index = AurIndex(tmp)
            self.assertTrue(index.load(offline=True))
            found = index.search("hiddify")
            self.assertEqual(found[0].name, "hiddify-desktop-bin")
            self.assertEqual(index.resolve_soname("hiddify").name, "hiddify-desktop-bin")
            stats = AurIndex.quick_stats(tmp)
            self.assertEqual(stats["packages"], 2)
            self.assertIsNotNone(stats["age"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ScriptTests(unittest.TestCase):
    def test_install_scripts(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            repo = pkgmgr.install_script(["gtk3", "nss"], "repo", directory=tmp)
            with open(repo, encoding="utf-8") as handle:
                text = handle.read()
            self.assertIn("pacman -S --needed gtk3 nss", text)
            self.assertTrue(os.access(repo, os.X_OK))

            aur = pkgmgr.install_script(["libfoo"], "aur", "yay", directory=tmp)
            with open(aur, encoding="utf-8") as handle:
                self.assertIn("yay -S --needed libfoo", handle.read())

            remove = pkgmgr.remove_script(["demo"], directory=tmp)
            with open(remove, encoding="utf-8") as handle:
                self.assertIn("pacman -Rns demo", handle.read())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class PkgmgrArgvTests(unittest.TestCase):
    def test_quiet_install_defaults_on_and_persists(self) -> None:
        config = Config()
        self.assertTrue(config.quiet_install)
        self.assertIn("quiet_install", config.to_dict())
        self.assertEqual(config.mirror_protocol, "https")
        self.assertEqual(config.mirror_sort, "rate")
        self.assertEqual(config.mirror_number, 10)
        self.assertEqual(config.mirror_latest, 24)

    def test_repo_install_quiet_uses_pkexec(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which",
                        return_value="/usr/bin/pkexec"):
            argv = pkgmgr.install_argv(["htop"], "repo", quiet=True)
        self.assertEqual(
            argv, ["pkexec", "pacman", "-S", "--needed", "--noconfirm", "htop"])

    def test_repo_install_visible_uses_sudo(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which",
                        return_value="/usr/bin/pkexec"):
            argv = pkgmgr.install_argv(["htop"], "repo", quiet=False)
        self.assertEqual(
            argv, ["sudo", "pacman", "-S", "--needed", "--noconfirm", "htop"])

    def test_repo_install_without_pkexec_falls_back_to_sudo(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which", return_value=None):
            argv = pkgmgr.install_argv(["htop"], "repo", quiet=True)
        self.assertEqual(argv[0], "sudo")

    def test_aur_install_runs_as_user(self) -> None:
        argv = pkgmgr.install_argv(["libfoo"], "aur", "paru", quiet=True)
        self.assertEqual(
            argv, ["paru", "-S", "--needed", "--noconfirm", "libfoo"])

    def test_remove_and_file_install(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which",
                        return_value="/usr/bin/pkexec"):
            remove = pkgmgr.remove_argv(["demo"], quiet=True)
            install = pkgmgr.install_file_argv("/tmp/demo.pkg.tar.zst")
        self.assertEqual(remove, ["pkexec", "pacman", "-Rns", "--noconfirm", "demo"])
        self.assertEqual(
            install, ["pkexec", "pacman", "-U", "--noconfirm", "/tmp/demo.pkg.tar.zst"])

    def test_update_all_prefers_helper(self) -> None:
        self.assertEqual(
            pkgmgr.update_all_argv("yay"), ["yay", "-Syu", "--noconfirm"])
        with mock.patch("archpack.core.pkgmgr.system.helper", return_value=None):
            self.assertEqual(
                pkgmgr.update_all_argv(),
                ["sudo", "pacman", "-Syu", "--noconfirm"])

    def test_sync_repositories_only_refreshes_databases(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which",
                        return_value="/usr/bin/pkexec"):
            quiet = pkgmgr.sync_repos_argv(quiet=True)
            visible = pkgmgr.sync_repos_argv(quiet=False)
        self.assertEqual(
            quiet, ["pkexec", "pacman", "-Sy", "--noconfirm"])
        self.assertEqual(
            visible, ["sudo", "pacman", "-Sy", "--noconfirm"])
        self.assertNotIn("-Syu", quiet)
        self.assertNotIn("-Syu", visible)

    def test_system_upgrade_argv(self) -> None:
        with mock.patch("archpack.core.pkgmgr.shutil.which",
                        return_value="/usr/bin/pkexec"):
            quiet = pkgmgr.upgrade_system_argv(quiet=True)
            visible = pkgmgr.upgrade_system_argv(quiet=False)
        self.assertEqual(
            quiet, ["pkexec", "pacman", "-Syu", "--noconfirm"])
        self.assertEqual(
            visible, ["sudo", "pacman", "-Syu", "--noconfirm"])


class SystemUpdateTests(unittest.TestCase):
    def test_parse_pacman_qu(self) -> None:
        output = (
            "linux 7.3.6.arch1-2 -> 7.3.8.arch1-1\n"
            "foo 1.0-1 -> 1.1-1 [ignored]\n"
            "warning: something else\n"
        )
        with mock.patch("archpack.core.system.pacman_available",
                        return_value=True), \
                mock.patch("archpack.core.system.run",
                           return_value=SimpleNamespace(stdout=output)):
            updates = system.upgradable_packages()
        self.assertEqual(
            [(item.name, item.installed_version, item.latest_version)
             for item in updates],
            [("foo", "1.0-1", "1.1-1"),
             ("linux", "7.3.6.arch1-2", "7.3.8.arch1-1")],
        )

    def test_without_pacman(self) -> None:
        with mock.patch("archpack.core.system.pacman_available",
                        return_value=False):
            self.assertEqual(system.upgradable_packages(), [])


class AprepoTests(unittest.TestCase):
    @staticmethod
    def _mirrors() -> list[aprepo.Mirror]:
        now = 1_800_000_000
        return [
            aprepo.Mirror("https://a.example/", "https", "Iran", "IR",
                          completion=100, delay=0.2, score=90,
                          last_sync=now - 3600),
            aprepo.Mirror("https://b.example/", "https", "Germany", "DE",
                          completion=100, delay=0.5, score=70,
                          last_sync=now - 7200),
            aprepo.Mirror("http://c.example/", "http", "Germany", "DE",
                          completion=80, delay=2.0, score=30,
                          last_sync=now - 90_000),
        ]

    def test_filter_and_sort(self) -> None:
        now = 1_800_000_000
        options = aprepo.AprepoOptions(
            country="IR", protocol="https", latest=6,
            completion=100, rate=False)
        selected = aprepo.filter_mirrors(self._mirrors(), options, now=now)
        self.assertEqual([m.country_code for m in selected], ["IR"])

        options = aprepo.AprepoOptions(
            protocol="https,http", latest=24, completion=80, rate=False)
        selected = aprepo.filter_mirrors(self._mirrors(), options, now=now)
        self.assertEqual(len(selected), 2)
        self.assertEqual(
            [m.url for m in aprepo.sort_mirrors(selected, options)],
            ["https://a.example/", "https://b.example/"],
        )

        options.sort = "delay"
        self.assertEqual(
            [m.url for m in aprepo.sort_mirrors(selected, options)],
            ["https://a.example/", "https://b.example/"],
        )
        options.sort = "score"
        self.assertEqual(
            [m.url for m in aprepo.sort_mirrors(selected, options)],
            ["https://a.example/", "https://b.example/"],
        )
        options.sort = "age"
        options.latest = 0
        selected = aprepo.filter_mirrors(self._mirrors(), options, now=now)
        self.assertEqual(
            [m.url for m in aprepo.sort_mirrors(selected, options)],
            ["https://a.example/", "https://b.example/", "http://c.example/"],
        )

    def test_completion_ratio(self) -> None:
        full = aprepo.Mirror.from_json(
            {"url": "https://a/", "completion_pct": 1.0})
        partial = aprepo.Mirror.from_json(
            {"url": "https://b/", "completion_pct": 0.98})
        self.assertEqual(full.completion, 100.0)
        self.assertAlmostEqual(partial.completion, 98.0)

    def test_render_mirrorlist(self) -> None:
        options = aprepo.AprepoOptions(country="IR", rate=False)
        text = aprepo.render_mirrorlist(self._mirrors()[:1], options)
        self.assertIn("Aprepo", text)
        self.assertIn("## Iran", text)
        self.assertIn("Server = https://a.example/$repo/os/$arch", text)
        self.assertEqual(aprepo.mirror_count(text), 1)

    def test_automatic_options(self) -> None:
        options = aprepo.automatic_options()
        self.assertEqual(options.protocol, "https")
        self.assertEqual(options.sort, "rate")
        self.assertEqual(options.number, 10)
        self.assertEqual(options.latest, 24)
        self.assertTrue(options.rate)

    def test_select_mirrors_without_network_rating(self) -> None:
        payload = {"urls": [
            {"url": "https://a.example/", "protocol": "https",
             "country": "Iran", "country_code": "IR",
             "completion_pct": 100, "delay": 0.1, "score": 99,
             "last_sync": "2027-01-15T10:00:00Z", "active": True},
            {"url": "https://b.example/", "protocol": "https",
             "country": "Germany", "country_code": "DE",
             "completion_pct": 100, "delay": 0.3, "score": 50,
             "last_sync": "2027-01-15T10:00:00Z", "active": True},
        ]}
        options = aprepo.AprepoOptions(number=1, latest=0, rate=False)
        selected = aprepo.select_mirrors(options, payload)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].country_code, "IR")

    def test_apply_argv(self) -> None:
        argv = aprepo.apply_argv(aprepo.automatic_options(), quiet=True)
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1:3], ["-m", "archpack.core.aprepo"])
        self.assertIn("--progress", argv)
        self.assertIn("--number", argv)

    def test_restore_and_manual_write(self) -> None:
        with mock.patch("archpack.core.aprepo.shutil.which",
                        return_value="/usr/bin/pkexec"):
            restore = aprepo.restore_argv(quiet=True)
        self.assertEqual(restore[:2], ["pkexec", "bash"])
        self.assertIn("mirrorlist.archpack.bak", restore[3])

        tmp = tempfile.mkdtemp()
        try:
            text = "Server = https://example.org/$repo/os/$arch\n"
            with mock.patch("archpack.core.aprepo.shutil.which",
                            return_value="/usr/bin/pkexec"):
                argv, path = aprepo.write_argv(text, quiet=True, directory=tmp)
            try:
                self.assertEqual(argv[:2], ["pkexec", "bash"])
                self.assertIn("install -m 644", argv[3])
                with open(path, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), text)
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)
            finally:
                os.unlink(path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_mirror_count(self) -> None:
        text = (
            "# comment\n"
            "Server = https://a/$repo/os/$arch\n"
            "  Server = https://b/$repo/os/$arch\n"
            "# Server = https://disabled/$repo/os/$arch\n"
        )
        self.assertEqual(aprepo.mirror_count(text), 2)
        self.assertEqual(aprepo.mirror_count(""), 0)


class IconTests(unittest.TestCase):
    def test_user_icon_cache_is_refreshed_once(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            source = os.path.join(tmp, "source")
            os.makedirs(source)
            for name in (ui_icons.APP_ICON, ui_icons.TRAY_ICON):
                with open(os.path.join(source, f"{name}.svg"), "w",
                          encoding="utf-8") as handle:
                    handle.write("<svg/>")
            data_home = os.path.join(tmp, "data")
            with mock.patch.object(ui_icons, "_SYSTEM_ICON_DIRS",
                                   (pathlib.Path(source),)), \
                    mock.patch.dict(os.environ, {"XDG_DATA_HOME": data_home}):
                first = ui_icons.ensure_user_icons(refresh_cache=False)
                target = pathlib.Path(data_home) / (
                    "icons/hicolor/scalable/apps")
                self.assertTrue((target / f"{ui_icons.APP_ICON}.svg").is_file())
                self.assertTrue((target / f"{ui_icons.TRAY_ICON}.svg").is_file())
                self.assertIn(ui_icons.APP_ICON, first)
                self.assertIn(ui_icons.TRAY_ICON, first)
                self.assertEqual(
                    ui_icons.ensure_user_icons(refresh_cache=False), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class InstallProgressTests(unittest.TestCase):
    def test_start_message(self) -> None:
        progress = InstallProgress()
        progress.start("preparing")
        self.assertEqual(progress.percent, 2)
        self.assertEqual(progress.message, "preparing")
        progress.feed("Processing package changes...")
        self.assertGreater(progress.percent, 2)

    def test_pacman_transaction(self) -> None:
        progress = InstallProgress()
        steps = [
            "Proceed with installation? [Y/n]",
            "(1/1) checking keys in keyring",
            "(1/1) checking package integrity",
            "(1/1) loading package files",
            "(1/1) checking for file conflicts",
            "(1/1) checking available disk space",
            "Processing package changes...",
            "(1/1) upgrading lantern",
            "Running post-transaction hooks...",
            "(1/4) Arming ConditionNeedsUpdate...",
            "(4/4) Updating the desktop file MIME type cache...",
        ]
        values = []
        for step in steps:
            progress.feed(step)
            values.append(progress.percent)
        self.assertEqual(values, sorted(values))
        self.assertGreaterEqual(progress.percent, 90)
        progress.finish()
        self.assertEqual(progress.percent, 100)

    def test_real_pacman_output_with_progress_bars(self) -> None:
        progress = InstallProgress()
        output = "\n".join([
            "loading packages...",
            "warning: demo-1.0-1 is up to date -- reinstalling",
            "resolving dependencies...",
            "looking for conflicting packages...",
            ":: Proceed with installation? [Y/n] ",
            "(1/1) checking keys in keyring" + " " * 20
            + "[-----------------------------------------] 100%",
            "(1/1) checking package integrity" + " " * 20
            + "[-----------------------------------------] 100%",
            "(1/1) loading package files" + " " * 20
            + "[-----------------------------------------] 100%",
            ":: Processing package changes...",
            "(1/1) reinstalling demo" + " " * 20
            + "[-----------------------------------------] 100%",
            ":: Running post-transaction hooks...",
            "(1/2) Arming ConditionNeedsUpdate...",
            "(2/2) Clean old package cache",
        ])
        self.assertTrue(progress.feed(output))
        self.assertEqual(progress.section, "hooks")
        self.assertGreaterEqual(progress.percent, 90)
        self.assertIn("Clean old package cache", progress.message)

    def test_failure_does_not_claim_success(self) -> None:
        progress = InstallProgress()
        progress.feed("Processing package changes...")
        progress.feed("(1/2) installing demo")
        before = progress.percent
        progress.fail("install failed")
        self.assertEqual(progress.percent, before)
        self.assertEqual(progress.message, "install failed")
        self.assertLess(progress.percent, 100)

    def test_aprepo_and_aur_percentages(self) -> None:
        progress = InstallProgress()
        progress.feed("APREPO 42 rating 4/10")
        self.assertEqual(progress.percent, 42)
        self.assertIn("rating", progress.message)
        progress.feed("APREPO 96 writing mirrorlist")
        self.assertEqual(progress.percent, 96)

        progress = InstallProgress()
        progress.feed("==> Making package: demo 1.0-1")
        progress.feed("[################] 25%")
        self.assertEqual(progress.percent, 25)
        progress.feed("[################] 80%")
        self.assertEqual(progress.percent, 80)
        progress.feed("[################] 100%")
        self.assertEqual(progress.percent, 100)

    def test_repository_database_sync(self) -> None:
        progress = InstallProgress()
        progress.start("synchronizing repositories")
        progress.feed(":: Synchronizing package databases...")
        self.assertEqual(progress.section, "sync")
        self.assertTrue(progress.pacman)
        values = [progress.percent]
        for database in ("core", "extra", "multilib"):
            progress.feed(f" {database} downloading...")
            values.append(progress.percent)
        self.assertEqual(values, sorted(values))
        self.assertGreaterEqual(progress.percent, 45)
        progress.finish()
        self.assertEqual(progress.percent, 100)

    def test_sync_then_full_upgrade_continues_progress(self) -> None:
        progress = InstallProgress()
        progress.start("updating")
        progress.feed(":: Synchronizing package databases...")
        progress.feed(" core downloading...")
        progress.feed(" extra downloading...")
        progress.feed(" multilib downloading...")
        synced = progress.percent
        progress.feed(":: Starting full system upgrade...")
        progress.feed(":: Proceed with installation? [Y/n]")
        progress.feed("(1/1) checking keys in keyring")
        self.assertEqual(progress.section, "pre")
        progress.feed(":: Processing package changes...")
        progress.feed("(1/1) upgrading demo")
        self.assertEqual(progress.section, "packages")
        self.assertGreater(progress.percent, synced)
        progress.feed(":: Running post-transaction hooks...")
        progress.feed("(1/1) Arming ConditionNeedsUpdate...")
        self.assertGreaterEqual(progress.percent, 95)

    def test_progress_never_goes_backwards(self) -> None:
        progress = InstallProgress()
        progress.feed("Processing package changes...\n(1/1) installing app")
        high = progress.percent
        progress.feed("(1/1) checking keys in keyring")
        self.assertGreaterEqual(progress.percent, high)


class ReposCliTests(unittest.TestCase):
    def test_repos_cli_refreshes_databases(self) -> None:
        args = SimpleNamespace(action="sync")
        with mock.patch("archpack.cli.subprocess.run",
                        return_value=SimpleNamespace(returncode=0)) as run, \
                mock.patch("archpack.core.system.upgradable_packages",
                           return_value=[]), \
                mock.patch("builtins.print"):
            self.assertEqual(cli.cmd_repos(args), 0)
        self.assertEqual(
            run.call_args.args[0],
            ["sudo", "pacman", "-Sy", "--noconfirm"],
        )

    def test_repos_cli_lists_updates(self) -> None:
        args = SimpleNamespace(action="list")
        updates = [system.SystemUpdate("demo", "1.0-1", "2.0-1")]
        with mock.patch("archpack.core.system.upgradable_packages",
                        return_value=updates), \
                mock.patch("builtins.print") as output:
            self.assertEqual(cli.cmd_repos(args), 0)
        rendered = "\n".join(
            str(call.args[0]) for call in output.call_args_list if call.args)
        self.assertIn("demo", rendered)
        self.assertIn("1.0-1", rendered)
        self.assertIn("2.0-1", rendered)

    def test_repos_cli_propagates_failure(self) -> None:
        args = SimpleNamespace(action="sync")
        with mock.patch("archpack.cli.subprocess.run",
                        return_value=SimpleNamespace(returncode=7)), \
                mock.patch("builtins.print"):
            self.assertEqual(cli.cmd_repos(args), 7)

    def test_updates_cli_lists_system_packages_without_library(self) -> None:
        report = SimpleNamespace(entries=[], updates=[], update_count=0,
                                 to_dict=lambda: {"entries": []})
        args = SimpleNamespace(json=False, refresh=False)
        updates = [system.SystemUpdate("demo", "1.0-1", "2.0-1")]
        with mock.patch("archpack.cli.Config.load",
                        return_value=SimpleNamespace(
                            library_path="/tmp/nonexistent",
                            cache_dir="/tmp")), \
                mock.patch("archpack.core.registry.Library",
                           return_value=object()), \
                mock.patch("archpack.core.updates.check_updates",
                           return_value=report), \
                mock.patch("archpack.core.system.upgradable_packages",
                           return_value=updates), \
                mock.patch("builtins.print") as output:
            self.assertEqual(cli.cmd_updates(args), 0)
        rendered = "\n".join(
            str(call.args[0]) for call in output.call_args_list if call.args)
        self.assertIn("demo", rendered)
        self.assertIn("1.0-1", rendered)
        self.assertIn("2.0-1", rendered)

    def test_updates_cli_json_includes_system_packages(self) -> None:
        report = SimpleNamespace(entries=[], updates=[], update_count=0,
                                 to_dict=lambda: {"entries": []})
        args = SimpleNamespace(json=True, refresh=False)
        updates = [system.SystemUpdate("demo", "1.0-1", "2.0-1")]
        with mock.patch("archpack.cli.Config.load",
                        return_value=SimpleNamespace(
                            library_path="/tmp/nonexistent",
                            cache_dir="/tmp")), \
                mock.patch("archpack.core.registry.Library",
                           return_value=object()), \
                mock.patch("archpack.core.updates.check_updates",
                           return_value=report), \
                mock.patch("archpack.core.system.upgradable_packages",
                           return_value=updates), \
                mock.patch("builtins.print") as output:
            self.assertEqual(cli.cmd_updates(args), 0)
        payload = json.loads(output.call_args.args[0])
        self.assertEqual(payload["system_update_count"], 1)
        self.assertEqual(payload["system_updates"][0]["name"], "demo")
        self.assertEqual(payload["system_updates"][0]["latest"], "2.0-1")


class InstallArgvTests(unittest.TestCase):
    def test_repo_only_quiet(self) -> None:
        plan = InstallPlan(package_path="/tmp/demo.pkg.tar.zst",
                           repo_deps=["gtk3"])
        with mock.patch("archpack.core.install.shutil.which",
                        return_value="/usr/bin/pkexec"):
            argv = make_install_argv(plan, quiet=True)
        self.assertEqual(
            argv, ["pkexec", "bash", "-c",
                   "pacman -S --needed --noconfirm gtk3 && "
                   "pacman -U --noconfirm /tmp/demo.pkg.tar.zst"])

    def test_repo_only_visible(self) -> None:
        plan = InstallPlan(package_path="/tmp/demo.pkg.tar.zst",
                           repo_deps=["gtk3"])
        with mock.patch("archpack.core.install.shutil.which",
                        return_value="/usr/bin/pkexec"):
            argv = make_install_argv(plan, quiet=False)
        self.assertEqual(
            argv, ["bash", "-lc",
                   "sudo pacman -S --needed --noconfirm gtk3 && "
                   "sudo pacman -U --noconfirm /tmp/demo.pkg.tar.zst"])

    def test_aur_flow_is_visible_and_user_owned(self) -> None:
        plan = InstallPlan(package_path="/tmp/demo.pkg.tar.zst",
                           repo_deps=["gtk3"], aur_deps=["libfoo"],
                           helper="yay")
        argv = make_install_argv(plan, quiet=True)
        self.assertEqual(
            argv, ["bash", "-lc",
                   "sudo pacman -S --needed --noconfirm gtk3 && "
                   "yay -S --needed --noconfirm libfoo && "
                   "sudo pacman -U --noconfirm /tmp/demo.pkg.tar.zst"])
        self.assertEqual(argv[0], "bash")


class ServiceTests(unittest.TestCase):
    def test_close_gui_when_running(self) -> None:
        with mock.patch("archpack.core.service.gui_pid", return_value=None):
            self.assertTrue(service_manager.close_gui(timeout=0.1))
        with mock.patch("archpack.core.service.gui_pid",
                        side_effect=[4321, None]), \
                mock.patch("archpack.core.service.request_gui_quit",
                           return_value=True) as request:
            self.assertTrue(service_manager.close_gui(timeout=0.5))
            request.assert_called_once_with()

    def test_autostart_and_pidfile(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.object(service_manager, "AUTOSTART_FILE",
                                   os.path.join(tmp, "archpack-service.desktop")),                  mock.patch.object(service_manager, "PID_FILE",
                                   os.path.join(tmp, "service.pid")),                  mock.patch.object(service_manager, "_alive", return_value=True),                  mock.patch.object(service_manager, "_dbus_pid", return_value=None):
                self.assertFalse(service_manager.autostart_enabled())
                self.assertTrue(service_manager.enable_autostart())
                self.assertTrue(service_manager.autostart_enabled())
                self.assertTrue(service_manager.disable_autostart())
                self.assertFalse(service_manager.autostart_enabled())

                service_manager.write_pidfile()
                self.assertEqual(service_manager.running_pid(), os.getpid())
                self.assertTrue(service_manager.is_running())
                service_manager.clear_pidfile()
                self.assertIsNone(service_manager.running_pid())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RpmTests(unittest.TestCase):
    def test_parse_and_extract(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "demo-1.2.3-4.x86_64.rpm")
            make_rpm(path)
            self.assertTrue(is_rpm(path))
            package = RpmPackage(path)
            self.assertEqual(package.name, "demo")
            self.assertEqual(package.version_string, "1.2.3-4")
            self.assertEqual(package.arch, "x86_64")
            self.assertEqual(package.license, "MIT")
            self.assertEqual(len(package.files), 3)
            self.assertTrue(any(item.is_config for item in package.files))
            self.assertEqual([item.name for item in package.requires],
                             ["/usr/bin/sh", "libc.so.6()(64bit)"])
            self.assertEqual(package.control().get("source-format"), "rpm")

            destination = os.path.join(tmp, "root")
            result = package.extract(destination)
            self.assertTrue(os.path.isfile(os.path.join(destination, "usr/bin/demo")))
            with open(os.path.join(destination, "usr/bin/demo"), encoding="utf-8") as handle:
                self.assertIn("echo demo", handle.read())
            self.assertTrue(os.access(os.path.join(destination, "usr/bin/demo"), os.X_OK))
            self.assertEqual(package.conffiles(destination), ["etc/demo.conf"])
            self.assertIn("usr/bin/demo", result.files)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_payload_compressors(self) -> None:
        for compressor in ("gzip", "xz", "none"):
            tmp = tempfile.mkdtemp()
            try:
                path = os.path.join(tmp, f"demo-{compressor}.rpm")
                make_rpm(path, compressor=compressor)
                package = RpmPackage(path)
                destination = os.path.join(tmp, "root")
                package.extract(destination)
                self.assertTrue(
                    os.path.isfile(os.path.join(destination, "usr/bin/demo")),
                    compressor,
                )
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def test_vendor_from_rpm(self) -> None:
        from archpack.core.vendor import _extract_rpm_candidates

        tmp = tempfile.mkdtemp()
        try:
            package = os.path.join(tmp, "libfoo-1.0-1.x86_64.rpm")
            make_rpm(
                package, name="libfoo", version="1.0", release="1",
                files={
                    "usr/lib64/libfoo.so.1": (b"ELF-fake", 0o100755),
                    "usr/lib64/libfoo.so": (b"", 0o100755),
                    "usr/share/doc/libfoo/README": (b"docs", 0o644),
                },
            )
            destination = os.path.join(tmp, "out")
            os.makedirs(destination)
            extracted = _extract_rpm_candidates(package, {"libfoo.so"}, destination)
            names = sorted(os.path.basename(path) for path in extracted)
            self.assertEqual(names, ["libfoo.so", "libfoo.so.1"])
            self.assertTrue(os.path.isfile(os.path.join(destination, "libfoo.so.1")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_dependency_capabilities(self) -> None:
        self.assertEqual(
            normalize_rpm_capability("libgtk-3.so.0()(64bit)"), "libgtk-3.so.0")
        self.assertEqual(
            normalize_rpm_capability("libc.so.6(GLIBC_2.34)(64bit)"), "libc.so.6")
        self.assertEqual(normalize_rpm_capability("pkgconfig(zlib)"), "zlib")
        self.assertEqual(normalize_rpm_capability("/usr/bin/sh"), "bash")
        self.assertIsNone(normalize_rpm_capability("rpmlib(CompressedFileNames)"))
        self.assertIsNone(normalize_rpm_capability("rtld(GNU_HASH)"))
        self.assertIsNone(normalize_rpm_capability("config(demo)"))
        self.assertEqual(normalize_rpm_capability("/usr/bin/python3.13"), "python")
        self.assertEqual(RPM_ARCH_TO_ARCH["noarch"], "any")

    def test_license_normalization(self) -> None:
        self.assertEqual(
            normalize_licenses("BSD-3-Clause AND GPL-2.0-only"),
            ["BSD-3-Clause", "GPL-2.0-only"])
        self.assertEqual(normalize_licenses("GPLv2+"), ["GPL-2.0-or-later"])
        self.assertEqual(normalize_licenses("ASL 2.0 or MIT"), ["Apache-2.0", "MIT"])
        self.assertEqual(normalize_licenses("Unspecified"), [])

    def test_analyze_rpm(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "demo-1.2.3-4.x86_64.rpm")
            make_rpm(path)
            config = Config(
                output_dir=os.path.join(tmp, "out"),
                cache_dir=os.path.join(tmp, "cache"),
                work_root=os.path.join(tmp, "work"),
                run_namcap=False,
                check_alternatives=False,
            )
            config.ensure_dirs()
            analysis = analyze(path, config)
            try:
                self.assertEqual(analysis.format, "rpm")
                self.assertEqual(analysis.meta.pkgname, "demo")
                self.assertEqual(analysis.meta.full_version, "1.2.3-4")
                self.assertEqual(analysis.meta.arch, "x86_64")
                self.assertEqual(analysis.meta.licenses, ["MIT"])
                self.assertEqual(analysis.meta.backups, ["etc/demo.conf"])
                self.assertIn("bash", analysis.deps.depends)
                self.assertEqual(analysis.control.get("source-format"), "rpm")
                self.assertTrue(any("usr/bin/demo" in item for item in analysis.files))
            finally:
                cleanup(analysis)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class LibraryVersionTests(unittest.TestCase):
    def test_repository_package_is_not_mistaken_for_build(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            library = Library(os.path.join(tmp, "library.json"))
            library.upsert(LibraryEntry(
                name="demo", version="1.0-1", package_version="1.0-1",
            ))
            with mock.patch("archpack.core.registry.system.installed_versions",
                            return_value={"demo": "2.0-1"}):
                library.refresh_installed()
            self.assertFalse(library.get("demo").installed)

            with mock.patch("archpack.core.registry.system.installed_versions",
                            return_value={"demo": "1.0-1"}):
                library.refresh_installed()
            self.assertTrue(library.get("demo").installed)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class WatchCacheTests(unittest.TestCase):
    def test_watch_directories_are_cached(self) -> None:
        tmp = tempfile.mkdtemp()
        try:
            deb = os.path.join(tmp, "demo-1.2-3_amd64.deb")
            make_deb(
                deb,
                "Package: demo\nVersion: 1.2-3\nArchitecture: amd64\n"
                "Description: demo\n",
                {"usr/bin/demo": (b"#!/bin/sh\n", 0o755)},
            )
            first = scan_watch_dirs([tmp], cache_dir=tmp)
            self.assertEqual(first.get("demo"), deb)
            self.assertTrue(os.path.isfile(os.path.join(tmp, "watch-cache.json")))

            second = scan_watch_dirs([tmp], cache_dir=tmp)
            self.assertEqual(second, first)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class I18nTests(unittest.TestCase):
    def tearDown(self) -> None:
        i18n.configure("fa")

    def test_exact_translation(self) -> None:
        i18n.configure("en")
        self.assertEqual(i18n.tr("کتابخانه"), "Library")
        self.assertEqual(i18n.tr("نصب"), "Install")
        self.assertEqual(i18n.tr("hello"), "hello")

    def test_runtime_templates(self) -> None:
        i18n.configure("en")
        self.assertEqual(i18n.tr("5 وابستگی"), "5 dependencies")
        self.assertEqual(
            i18n.tr("3 نتیجه برای «htop»"), "3 results for “htop”")
        self.assertEqual(
            i18n.tr("نصب htop در ترمینال اجرا شد"),
            "Installing htop in a terminal",
        )
        self.assertEqual(i18n.tr("4 آینه فعال"), "4 active mirrors")
        self.assertEqual(i18n.tr("بازگردانی"), "Restore")
        self.assertEqual(
            i18n.tr("به‌روزرسانی فهرست"),
            "Update list",
        )
        self.assertEqual(
            i18n.tr("دریافت فهرست تازه با pacman -Sy — بسته‌های نصب‌شده ارتقا نمی‌یابند"),
            "Fetch a fresh list with pacman -Sy — installed packages are not upgraded",
        )
        self.assertEqual(
            i18n.tr("190 بسته قابل به‌روزرسانی — برای مشاهده باز کنید"),
            "190 packages can be updated — expand to view",
        )
        self.assertEqual(
            i18n.tr("Aprepo موتور داخلی ArchPack برای انتخاب آینه‌ها است"),
            "Aprepo is ArchPack's built-in mirror selection engine",
        )

    def test_persian_is_unchanged(self) -> None:
        i18n.configure("fa")
        self.assertEqual(i18n.tr("کتابخانه"), "کتابخانه")
        self.assertTrue(i18n.is_rtl())
        i18n.configure("en")
        self.assertFalse(i18n.is_rtl())


if __name__ == "__main__":
    unittest.main()
