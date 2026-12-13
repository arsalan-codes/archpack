"""High level conversion pipeline used by both the CLI and the GUI."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field

from ..config import Config
from .ar import DebArchive
from .alternatives import AlternativeReport, find_alternatives
from .aur import AurIndex, resolve_with_aur
from .control import ControlFile, parse_control
from .deps import (
    DEB_ARCH_TO_ARCH, DepIndex, DependencyPlan, detect_existing,
    resolve_dependencies, resolve_rpm_dependencies,
)
from .elf import ElfInfo, scan_tree
from .extract import ExtractResult, extract_control, extract_member
from .job import CancellationToken, Reporter
from .normalize import Fix, NormalizeResult, license_hint, normalize_tree
from .rpm import RPM_ARCH_TO_ARCH, RpmPackage, is_rpm, normalize_licenses
from .package import BuildResult, build_package
from .pkginfo import (
    PackageMeta, build_buildinfo, build_pkginfo, convert_version, detect_licenses,
    normalize_pkgname, package_size, parse_conffiles, sanitize_pkgver, soname_provides,
    write_metadata_files,
)
from .score import Score, compute_score
from .scripts import ScriptReport, analyze_rpm_scriptlets, analyze_scripts
from .tune import clean_rpaths
from .validate import ValidationReport, validate_package
from .vendor import vendor_libraries


@dataclass
class Analysis:
    deb_path: str
    control: ControlFile
    meta: PackageMeta
    staging: str
    files: list[str]
    infos: dict[str, ElfInfo]
    deps: DependencyPlan
    scripts: ScriptReport
    normalize: NormalizeResult
    score: Score
    warnings: list[str] = field(default_factory=list)
    existing: dict = field(default_factory=dict)
    icon_path: str | None = None
    desktop_files: list[str] = field(default_factory=list)
    deb_size: int = 0
    workdir: str = ""
    extract: ExtractResult | None = None
    alternatives: AlternativeReport | None = None
    format: str = "deb"

    @property
    def format_label(self) -> str:
        return "RPM" if self.format == "rpm" else "Debian"


    @property
    def pkgname(self) -> str:
        return self.meta.pkgname

    @property
    def version(self) -> str:
        return self.meta.full_version


@dataclass
class ConversionResult:
    analysis: Analysis
    package: BuildResult
    validation: ValidationReport
    score: Score


def _pick_version(control: ControlFile) -> str:
    version = control.version.strip()
    return version or "0"


def _description(control: ControlFile, pkgname: str) -> str:
    synopsis = control.synopsis.strip()
    if synopsis and synopsis != ".":
        return synopsis
    long_description = control.long_description()
    if long_description:
        return long_description.splitlines()[0].strip()
    return f"{pkgname} (converted from a Debian package)"


def _arch(control: ControlFile, warnings: list[str], source_format: str = "deb") -> str:
    raw_arch = control.architecture.strip().lower() or "all"
    table = RPM_ARCH_TO_ARCH if source_format == "rpm" else DEB_ARCH_TO_ARCH
    arch = table.get(raw_arch)
    if arch is None:
        warnings.append(
            f"unknown {source_format} architecture {raw_arch!r}; package marked as any"
        )
        arch = "any"
    return arch


def analyze(path: str, config: Config | None = None,
            reporter: Reporter | None = None,
            token: CancellationToken | None = None) -> Analysis:
    """Analyze a Debian .deb or an RPM .rpm package."""
    config = config or Config()
    if is_rpm(path):
        return analyze_rpm(path, config, reporter, token)
    return analyze_deb(path, config, reporter, token)


def analyze_deb(deb_path: str, config: Config | None = None,
                reporter: Reporter | None = None,
                token: CancellationToken | None = None) -> Analysis:
    config = config or Config()
    config.ensure_dirs()
    warnings: list[str] = []

    if reporter:
        reporter.stage("open", "خواندن بستهٔ Debian", 0.02)
    archive = DebArchive(deb_path)
    debian_binary = archive.read_debian_binary()
    if debian_binary != "2.0":
        warnings.append(f"unexpected debian-binary version {debian_binary!r}")

    if reporter:
        reporter.stage("control", "خواندن متادیتا", 0.05)
    workdir = tempfile.mkdtemp(prefix="deb-", dir=config.work_root)
    control_texts = extract_control(archive, os.path.join(workdir, "control"))
    control = parse_control(control_texts.get("control", ""))
    if not control.package:
        control = parse_control(
            f"Package: {os.path.basename(deb_path)[:-4]}\nVersion: 0\nArchitecture: all\n"
        )

    staging = os.path.join(workdir, "root")
    os.makedirs(staging, exist_ok=True)

    if reporter:
        reporter.stage("extract", "استخراج فایل‌های بسته", 0.1)
    extract_result = extract_member(archive, "data.tar", staging,
                                    reporter=reporter, token=token)
    warnings.extend(extract_result.warnings)
    if token:
        token.check()

    scripts = analyze_scripts(control_texts, staging, reporter)
    return _finish_analysis(
        source_format="deb", source_path=deb_path, control=control,
        staging=staging, workdir=workdir, extract_result=extract_result,
        scripts=scripts, conffile_text=control_texts.get("conffiles", ""),
        debver=control.version, debarch=control.architecture,
        deb_size=os.path.getsize(deb_path), warnings=warnings,
        config=config, reporter=reporter, token=token, rpm=None,
    )


def analyze_rpm(rpm_path: str, config: Config | None = None,
                reporter: Reporter | None = None,
                token: CancellationToken | None = None) -> Analysis:
    config = config or Config()
    config.ensure_dirs()
    warnings: list[str] = []

    if reporter:
        reporter.stage("open", "خواندن بستهٔ RPM", 0.02)
    rpm = RpmPackage(rpm_path)
    control = rpm.control()

    workdir = tempfile.mkdtemp(prefix="rpm-", dir=config.work_root)
    staging = os.path.join(workdir, "root")
    os.makedirs(staging, exist_ok=True)

    if reporter:
        reporter.stage("extract", "استخراج فایل‌های بسته", 0.1)
    extract_result = rpm.extract(staging, reporter=reporter, token=token)
    warnings.extend(extract_result.warnings)
    if token:
        token.check()

    if reporter:
        reporter.stage("scripts", "بررسی اسکریپت‌های نگهداری", 0.45)
    scripts = analyze_rpm_scriptlets(rpm.scriptlets, reporter)

    return _finish_analysis(
        source_format="rpm", source_path=rpm_path, control=control,
        staging=staging, workdir=workdir, extract_result=extract_result,
        scripts=scripts, conffile_text="",
        debver=rpm.version_string, debarch=rpm.arch,
        deb_size=os.path.getsize(rpm_path), warnings=warnings,
        config=config, reporter=reporter, token=token, rpm=rpm,
    )


def _finish_analysis(*, source_format: str, source_path: str, control: ControlFile,
                     staging: str, workdir: str, extract_result: ExtractResult,
                     scripts: ScriptReport, conffile_text: str, debver: str,
                     debarch: str, deb_size: int, warnings: list[str],
                     config: Config, reporter: Reporter | None,
                     token: CancellationToken | None,
                     rpm: RpmPackage | None) -> Analysis:
    pkgname = normalize_pkgname(config.name_override or control.package)
    epoch, pkgver, pkgrel = convert_version(_pick_version(control))
    arch = _arch(control, warnings, source_format)

    if reporter:
        reporter.stage("normalize", "تبدیل ساختار مسیرها به Arch", 0.35)
    normalize_result = normalize_tree(staging, pkgname, reporter)
    warnings.extend(normalize_result.warnings)

    if config.exclude_docs:
        doc_root = os.path.join(staging, "usr/share/doc")
        if os.path.isdir(doc_root):
            shutil.rmtree(doc_root, ignore_errors=True)
            normalize_result.fixes.append(Fix("remove", "removed usr/share/doc"))
        man_root = os.path.join(staging, "usr/share/man")
        if os.path.isdir(man_root):
            shutil.rmtree(man_root, ignore_errors=True)

    if reporter:
        reporter.stage("elf", "تحلیل فایل‌های ELF", 0.4)
    infos = scan_tree(staging, reporter)
    rpath_fixes = clean_rpaths(staging, infos, reporter)
    if rpath_fixes:
        normalize_result.fixes.extend(rpath_fixes)

    if reporter:
        reporter.stage("deps", "حل وابستگی‌ها", 0.5)
    index = DepIndex.load(config.cache_dir)
    if not index.available:
        warnings.append(
            index.error or "pacman database is not available; dependencies were not resolved"
        )
    if rpm is not None:
        plan = resolve_rpm_dependencies(rpm, infos, index)
    else:
        plan = resolve_dependencies(control, infos, index)

    # Packages that ship hicolor icons must depend on the icon theme on Arch.
    if os.path.isdir(os.path.join(staging, "usr/share/icons/hicolor")) \
            and "hicolor-icon-theme" not in plan.depends:
        plan.depends.append("hicolor-icon-theme")
        plan.depends.sort()
        if not index.is_installed("hicolor-icon-theme"):
            plan.missing_from_system.append("hicolor-icon-theme")

    aur_index: AurIndex | None = None
    if config.aur_enabled and (plan.unresolved or config.check_alternatives):
        if reporter:
            reporter.stage("deps", "جستجوی وابستگی‌ها در AUR", 0.52)
        aur_index = AurIndex(config.cache_dir, reporter)
        # Only fetch the 15 MB archive when it is needed to resolve real
        # dependencies; the alternatives preview uses the cached index.
        if aur_index.load(max_age=config.aur_max_age, offline=not plan.unresolved):
            if plan.unresolved:
                resolve_with_aur(plan, aur_index, index.installed, reporter)
        else:
            aur_index = None

    if rpm is not None:
        licenses = normalize_licenses(rpm.license)
        if not licenses:
            licenses = detect_licenses(control, license_hint(staging, pkgname))
    else:
        licenses = detect_licenses(control, license_hint(staging, pkgname))

    if not normalize_result.licenses:
        # Arch packaging expects a license file even when the source package
        # did not ship one; write a transparent note with the identifier.
        license_dir = os.path.join(staging, "usr/share/licenses", pkgname)
        os.makedirs(license_dir, exist_ok=True)
        note_path = os.path.join(license_dir, "LICENSE")
        with open(note_path, "w", encoding="utf-8") as handle:
            handle.write(
                "License: " + ", ".join(licenses) + "\n\n"
                "This file was generated by ArchPack.\n"
                "The original package did not ship a license file;\n"
                "the identifier above comes from the package metadata.\n"
                "Please refer to the upstream project for the full text.\n"
            )
        os.chmod(note_path, 0o644)
        normalize_result.licenses.append(os.path.relpath(note_path, staging))
        normalize_result.fixes.append(Fix("license", f"added license file for {licenses[0]}"))

    backups = rpm.conffiles(staging) if rpm is not None else parse_conffiles(conffile_text, staging)
    meta = PackageMeta(
        pkgname=pkgname,
        pkgver=pkgver,
        pkgrel=pkgrel,
        epoch=epoch,
        pkgdesc=_description(control, pkgname),
        url=control.homepage.strip() if control.homepage.strip().startswith("http") else "",
        arch=arch,
        licenses=licenses,
        packager=config.packager,
        builddate=int(time.time()),
        debver=debver,
        debarch=debarch,
        source_format=source_format,
        size=package_size(staging),
        backups=backups,
        provides=soname_provides(infos, arch),
    )

    score = Score(total=0)
    icon_path = None
    if normalize_result.icon_path:
        icon_path = os.path.join(staging, normalize_result.icon_path)

    alternatives = None
    if config.check_alternatives:
        try:
            alternatives = find_alternatives(pkgname, debver, index, aur_index)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"alternatives check failed: {exc}")

    analysis = Analysis(
        deb_path=source_path,
        control=control,
        meta=meta,
        staging=staging,
        files=extract_result.files,
        infos=infos,
        deps=plan,
        scripts=scripts,
        normalize=normalize_result,
        score=score,
        warnings=warnings,
        existing=detect_existing(pkgname, index),
        icon_path=icon_path,
        desktop_files=normalize_result.desktop_files,
        deb_size=deb_size,
        workdir=workdir,
        extract=extract_result,
        alternatives=alternatives,
        format=source_format,
    )
    if config.vendor_debs:
        vendor_result = vendor_libraries(analysis, config.vendor_debs, reporter)
        analysis.normalize.fixes.extend(vendor_result.fixes)
        if vendor_result.files:
            analysis.files.extend(
                os.path.relpath(path, staging) for path in vendor_result.files
            )
        if vendor_result.found and vendor_result.vendor_dir:
            _add_vendored_dependencies(analysis, vendor_result.vendor_dir, index, reporter)
        analysis.meta.size = package_size(staging)
        if vendor_result.found and reporter:
            reporter.log(f"vendored {vendor_result.count} missing libraries")

    analysis.warnings = [w for w in analysis.warnings
                         if not w.startswith("unresolved dependency:")]
    analysis.warnings.extend(f"unresolved dependency: {item.raw}"
                             for item in plan.unresolved)
    analysis.score = compute_score(meta, plan, scripts, normalize_result)
    if reporter:
        reporter.stage("done", "تحلیل کامل شد", 0.53)
        reporter.log(f"{pkgname} {meta.full_version}: {len(analysis.files)} files, "
                     f"{len(plan.depends)} deps, score {analysis.score.total}")
    return analysis


def build(analysis: Analysis, config: Config | None = None,
          reporter: Reporter | None = None,
          token: CancellationToken | None = None) -> ConversionResult:
    config = config or Config()
    analysis.meta.packager = config.packager
    analysis.meta.size = package_size(analysis.staging)

    plan = analysis.deps
    pkginfo = build_pkginfo(analysis.meta, plan)
    buildinfo = build_buildinfo(analysis.meta)
    write_metadata_files(analysis.staging, analysis.meta, plan, pkginfo, buildinfo, None)

    if reporter:
        reporter.stage("package", "ساخت بستهٔ Arch", 0.6)
    package = build_package(
        analysis.staging, analysis.meta, config.output_dir,
        compression_level=config.compression_level,
        reporter=reporter, token=token,
    )

    if token:
        token.check()
    validation = validate_package(
        package.path, analysis.meta, analysis.staging, analysis.infos,
        plan.depends, config.cache_dir, reporter,
        run_namcap_check=config.run_namcap,
    )
    final_score = compute_score(analysis.meta, plan, analysis.scripts,
                                analysis.normalize, validation)
    analysis.score = final_score

    if reporter:
        reporter.stage("done", "بسته با موفقیت ساخته شد", 1.0)
        reporter.log(f"output: {package.path} ({package.size / 1e6:.1f} MB)")
    return ConversionResult(analysis=analysis, package=package,
                            validation=validation, score=final_score)


def convert(deb_path: str, config: Config | None = None,
            reporter: Reporter | None = None,
            token: CancellationToken | None = None) -> ConversionResult:
    config = config or Config()
    analysis = analyze(deb_path, config, reporter, token)
    try:
        result = build(analysis, config, reporter, token)
    finally:
        if not config.keep_workdir:
            cleanup(analysis)
    return result


def vendor_into_analysis(analysis: Analysis, deb_paths: list[str],
                         reporter: Reporter | None = None):
    """Vendor missing libraries after an analysis and refresh derived state."""
    result = vendor_libraries(analysis, deb_paths, reporter)
    analysis.normalize.fixes.extend(result.fixes)
    analysis.meta.size = package_size(analysis.staging)
    analysis.score = compute_score(analysis.meta, analysis.deps,
                                   analysis.scripts, analysis.normalize)
    return result


def _add_vendored_dependencies(analysis: Analysis, vendor_dir: str,
                               index: DepIndex, reporter: Reporter | None) -> None:
    """Resolve the transitive NEEDED sonames of vendored libraries."""
    from .deps import ResolvedRelation
    from .elf import needed_sonames, own_sonames

    infos = scan_tree(vendor_dir)
    owned = own_sonames(infos)
    plan = analysis.deps
    for soname in sorted(needed_sonames(infos)):
        if soname in owned:
            continue
        provider = index.resolve_soname(soname)
        if provider is not None:
            if provider.name not in plan.depends:
                plan.depends.append(provider.name)
                plan.resolved.append(ResolvedRelation(
                    raw=soname, kind="depend", arch_name=provider.name,
                    repo=provider.repo, installed=provider.installed,
                    source="soname", note=f"needed by vendored library",
                ))
                if not provider.installed:
                    plan.missing_from_system.append(provider.name)
            continue
        if any(item.raw == soname for item in plan.unresolved):
            continue
        plan.unresolved.append(ResolvedRelation(
            raw=soname, kind="depend", source="unresolved",
            note="needed by a vendored library",
        ))
        if reporter:
            reporter.warning(f"vendored library needs missing soname: {soname}")
    plan.depends.sort()


def cleanup(analysis: Analysis) -> None:
    if analysis.workdir and os.path.isdir(analysis.workdir):
        shutil.rmtree(analysis.workdir, ignore_errors=True)


def rename_package(analysis: Analysis, new_name: str) -> str:
    """Rename a package after analysis, keeping the staging tree consistent."""
    new = normalize_pkgname(new_name)
    old = analysis.meta.pkgname
    if new == old:
        return old
    analysis.meta.pkgname = new

    old_license = os.path.join(analysis.staging, "usr/share/licenses", old)
    new_license = os.path.join(analysis.staging, "usr/share/licenses", new)
    if os.path.isdir(old_license):
        if os.path.exists(new_license):
            shutil.rmtree(old_license, ignore_errors=True)
        else:
            try:
                os.rename(old_license, new_license)
                analysis.normalize.licenses = [
                    path.replace(f"/licenses/{old}/", f"/licenses/{new}/")
                    for path in analysis.normalize.licenses
                ]
            except OSError:
                pass
    analysis.score = compute_score(analysis.meta, analysis.deps,
                                   analysis.scripts, analysis.normalize)
    return new
