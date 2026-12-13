"""Command line interface for ArchPack."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

from . import __version__, i18n
from .i18n import tr
from .config import Config
from .core.ar import DebError
from .core.convert import Analysis, analyze, build, cleanup
from .core.job import ConsoleReporter, ConversionCancelled, Reporter
from .core.package import PackageError

_RULE = "─" * 68


def _print_analysis(analysis: Analysis, verbose: bool = True) -> None:
    meta = analysis.meta
    print(f"\n{_RULE}")
    print(f"  {meta.pkgname}  {meta.full_version}  [{meta.arch}]  {analysis.format.upper()}")
    print(f"  {meta.pkgdesc}")
    print(f"  {analysis.format_label}: {meta.debver} ({meta.debarch}) · "
          f"{analysis.deb_size / 1e6:.1f} MB · {len(analysis.files)} files")
    print(f"  Compatibility: {analysis.score.total}/100 ({analysis.score.grade})")
    print(_RULE)
    if verbose:
        if meta.provides:
            print("  provides: " + ", ".join(meta.provides[:8]))
            print()
        print("  dependencies (" + str(len(analysis.deps.depends)) + "):")
        for dep in analysis.deps.depends:
            info = analysis.deps.resolved
            marker = "✔" if dep in _installed() else "•"
            print(f"    {marker} {dep}")
        if analysis.deps.aur_depends:
            print("  AUR dependencies:")
            for name in analysis.deps.aur_depends:
                print(f"    ◈ {name}")
        if analysis.deps.unresolved:
            print("  unresolved:")
            for item in analysis.deps.unresolved:
                hint = f"   (AUR: {item.aur_hint})" if item.aur_hint else ""
                print(f"    ✖ {item.raw}{hint}")
        if analysis.deps.optdepends:
            print("  optional:")
            for item in analysis.deps.optdepends:
                print(f"    · {item}")
        if analysis.scripts.dangers:
            print("  dangerous maintainer script lines:")
            for danger in analysis.scripts.dangers:
                print(f"    ! {danger}")
        if analysis.normalize.fixes:
            print("  path fixes:")
            for fix in analysis.normalize.fixes[:12]:
                print(f"    · {fix.message}")
    if analysis.warnings:
        print("\n  warnings:")
        for warning in analysis.warnings[:15]:
            print(f"    ! {tr(warning)}")
    existing = analysis.existing or {}
    if existing.get("repo"):
        print(tr("\n  ⚠ بسته‌ای با همین نام در مخازن Arch موجود است: ")
              + f"{existing['repo']}/{analysis.pkgname} {existing.get('repo_version')}")
        print(tr("    برای جلوگیری از بازنویسی، نام بسته را با --name عوض کنید."))
    if existing.get("similar"):
        print(tr("  بسته‌های مشابه: ") + ", ".join(existing["similar"]))
    if analysis.alternatives is not None:
        alternatives = analysis.alternatives
        print(tr("\n  نسخه‌های موجود:"))
        for item in alternatives.alternatives:
            marker = "★" if item.recommended else "·"
            print(f"    {marker} [{tr(item.label)}] {item.name} {item.version}")
        print(f"    → {tr(alternatives.summary)}")
    print()


def _installed() -> set[str]:
    try:
        out = subprocess.run(["pacman", "-Qq"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=20)
        return set(out.stdout.splitlines())
    except Exception:
        return set()


def _print_result(result) -> None:  # noqa: ANN001
    validation = result.validation
    print("=" * 68)
    print("  " + tr("✓ بسته ساخته شد"))
    print(f"    {result.package.path}")
    print(f"    {result.package.size / 1e6:.1f} MB · sha256 {result.package.sha256[:16]}…")
    print(f"    compatibility: {result.score.total}/100 ({result.score.grade})")
    if validation.namcap_warnings:
        print(f"    namcap warnings: {len(validation.namcap_warnings)}")
    if validation.namcap_errors:
        print("    namcap errors:")
        for error in validation.namcap_errors[:8]:
            print(f"      E: {error}")
    if validation.file_conflicts:
        print("    file conflicts:")
        for path, owner in validation.file_conflicts[:8]:
            print(f"      {path} (owned by {owner})")
    if validation.symbol_issues:
        print("    symbol issues:")
        for issue in validation.symbol_issues:
            print(f"      {issue}")
    if validation.missing_deps:
        print("    not installed (install from repos): " + " ".join(validation.missing_deps))
    print("=" * 68)
    aur = result.analysis.deps.aur_depends
    if aur:
        print("\n  AUR dependencies (install with yay/paru): " + " ".join(aur))
    print("\n  install with:  sudo pacman -U " + result.package.path)
    print()


def cmd_convert(args: argparse.Namespace) -> int:
    config = Config.load()
    config.output_dir = os.path.abspath(os.path.expanduser(args.output))
    config.compression_level = args.level
    config.run_namcap = not args.no_namcap
    config.keep_workdir = args.keep_workdir
    config.exclude_docs = args.exclude_docs
    config.name_override = args.name
    config.aur_enabled = not args.no_aur
    config.vendor_debs = list(args.vendor or [])
    reporter: Reporter = ConsoleReporter(verbose=not args.quiet)
    if args.vendor_url:
        from .core.vendor import download_file

        os.makedirs(config.cache_dir, exist_ok=True)
        for url in args.vendor_url:
            config.vendor_debs.append(download_file(url, config.cache_dir, reporter))

    analysis = analyze(args.deb, config, reporter)
    _print_analysis(analysis, verbose=not args.quiet)
    if args.inspect:
        cleanup(analysis)
        return 0
    if args.yes is False and not sys.stdin.isatty():
        print("refusing to build without confirmation in a non-interactive shell", file=sys.stderr)
        cleanup(analysis)
        return 2
    if not args.yes and sys.stdin.isatty():
        answer = input(tr("ساخت بستهٔ Arch؟ [Y/n] ")).strip().lower()
        if answer and answer not in ("y", "yes"):
            cleanup(analysis)
            return 1

    result = build(analysis, config, reporter)
    _print_result(result)
    if not config.keep_workdir:
        cleanup(analysis)

    if args.install:
        from .core.install import make_install_plan, write_install_script

        plan = make_install_plan(result)
        script = write_install_script(plan)
        print("running:", script)
        code = subprocess.call(["bash", script])
        if code == 0:
            from .core.registry import Library

            Library(config.library_path).track_result(result, installed=True)
            print(tr("بسته در کتابخانهٔ ArchPack ثبت شد"))
        return code
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    config = Config.load()
    reporter = ConsoleReporter(verbose=not args.quiet)
    analysis = analyze(args.deb, config, reporter)
    _print_analysis(analysis, verbose=True)
    if args.files:
        for path in analysis.files[: args.files]:
            print("  " + path)
    cleanup(analysis)
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    try:
        from .ui.application import main as gui_main
    except Exception as exc:
        print(f"GUI dependencies are missing: {exc}", file=sys.stderr)
        print("install python-gobject, gtk4 and libadwaita", file=sys.stderr)
        return 1
    if args.view:
        os.environ["ARCHPACK_VIEW"] = args.view
    argv = [sys.argv[0]]
    if args.file:
        argv.append(os.path.abspath(args.file))
    return gui_main(argv)


def _aur_index(config: Config, reporter: Reporter | None = None):  # noqa: ANN202
    from .core.aur import AurIndex

    index = AurIndex(config.cache_dir, reporter)
    if not index.load(max_age=config.aur_max_age):
        print(f"error: {index.error or 'AUR metadata unavailable'}", file=sys.stderr)
        return None
    return index


def cmd_aur(args: argparse.Namespace) -> int:
    from .core import pkgmgr

    config = Config.load()
    reporter = ConsoleReporter(verbose=True)
    action = args.action or "update"

    if action == "update":
        from .core.aur import AurIndex

        index = AurIndex(config.cache_dir, reporter)
        if not index.refresh(reporter):
            print(f"error: {index.error or 'AUR refresh failed'}", file=sys.stderr)
            return 1
        age = index.age()
        print(tr("\n  ✓ فهرست AUR به‌روز شد"))
        print(tr(f"    {len(index.packages):,} بسته · {len(index.provides):,} provides"))
        if age is not None:
            print(tr(f"    سن کش: {age:.0f} ثانیه"))
        print()
        return 0

    index = _aur_index(config, reporter)
    if index is None:
        return 1

    if action == "search":
        if not args.query:
            print("error: a search query is required", file=sys.stderr)
            return 2
        results = pkgmgr.search_aur(index, args.query, limit=args.limit)
        if not results:
            print(tr(f"  نتیجه‌ای برای «{args.query}» پیدا نشد"))
            return 0
        print()
        for result in results:
            flags = []
            if result.out_of_date:
                flags.append("out-of-date")
            if result.installed:
                flags.append(f"installed {result.installed_version}")
            suffix = f"  [{', '.join(flags)}]" if flags else ""
            print(f"  {result.name}  {result.version}{suffix}")
            if result.description:
                print(f"    {result.description[:100]}")
        print()
        return 0

    if action == "info":
        if not args.query:
            print("error: a package name is required", file=sys.stderr)
            return 2
        record = index.get(args.query)
        if record is None:
            print(tr(f"  {args.query} در AUR پیدا نشد"))
            return 1
        print(f"\n  {record.name} {record.version}")
        print(f"  {record.description}")
        print(f"  maintainer: {record.maintainer or '—'}")
        print(f"  popularity: {record.popularity}")
        if record.out_of_date:
            print("  ⚠ Out of Date")
        if record.depends:
            print("  depends: " + " ".join(record.depends))
        if record.provides:
            print("  provides: " + " ".join(record.provides))
        print(f"  {record.url}\n")
        return 0
    return 2


def cmd_library(args: argparse.Namespace) -> int:
    from .core.registry import Library
    from .core.updates import UpdateReport, check_updates

    config = Config.load()
    library = Library(config.library_path)
    action = args.action or "list"

    if action == "list":
        if not len(library):
            print(tr("  کتابخانه خالی است. یک .deb تبدیل کنید یا از `archpack library add PATH` استفاده کنید."))
            return 0
        library.refresh_installed()
        report = UpdateReport.load(config.cache_dir)
        updates = report.by_name() if report else {}
        print()
        for entry in library.all():
            update = updates.get(entry.name)
            state = (tr(f"نصب‌شده {entry.installed_version}")
                     if entry.installed else tr("نصب‌نشده"))
            line = (f"  {entry.name:<28} {entry.format.upper():<4} "
                    f"{entry.package_version or entry.version:<18} {state}")
            if update is not None and update.has_update:
                line += f"  ⬆ {update.latest_version} ({update.source})"
            print(line)
            if entry.deb_version:
                print(f"      Debian {entry.deb_version} · {entry.deb_path or '—'}")
        print(tr(f"\n  {len(library)} بسته\n"))
        return 0

    if action == "add":
        if not args.targets:
            print("error: a package path or directory is required", file=sys.stderr)
            return 2
        added = 0
        for target in args.targets:
            target = os.path.abspath(os.path.expanduser(target))
            if os.path.isdir(target):
                added += len(library.adopt_directory(target))
            elif os.path.isfile(target):
                if library.adopt_package(target) is not None:
                    added += 1
            else:
                print(tr(f"  ! {target} پیدا نشد"))
        print(tr(f"  {added} بسته به کتابخانه اضافه شد"))
        return 0

    if action == "remove":
        if not args.targets:
            print("error: a package name is required", file=sys.stderr)
            return 2
        removed = 0
        for name in args.targets:
            if library.remove(name):
                removed += 1
            else:
                print(tr(f"  ! {name} در کتابخانه نیست"))
        print(tr(f"  {removed} بسته از کتابخانه حذف شد (فایل‌های نصب‌شده دست‌نخورده‌اند)"))
        return 0

    if action == "check":
        reporter = ConsoleReporter(verbose=True)
        report = check_updates(library, config, reporter=reporter)
        print()
        for entry in report.updates:
            print(f"  ⬆ {entry.name}: {entry.installed_version} → {entry.latest_version} "
                  f"({entry.source})")
        if not report.updates:
            print(tr("  ✓ همهٔ بسته‌ها به‌روز هستند"))
        print()
        return 0
    return 2


def cmd_updates(args: argparse.Namespace) -> int:
    from .core import system
    from .core.registry import Library
    from .core.updates import check_updates

    config = Config.load()
    library = Library(config.library_path)
    reporter = ConsoleReporter(verbose=not args.json)
    report = check_updates(library, config, reporter=reporter, deep=args.refresh)
    system_updates = system.upgradable_packages()
    if args.json:
        payload = report.to_dict()
        payload["system_update_count"] = len(system_updates)
        payload["system_updates"] = [
            {
                "name": update.name,
                "installed": update.installed_version,
                "latest": update.latest_version,
            }
            for update in system_updates
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print()
    if system_updates:
        print(tr("بسته‌های رسمی قابل به‌روزرسانی:"))
        for update in system_updates:
            print(f"  {update.name:<32} "
                  f"{update.installed_version} → {update.latest_version}")
        print()
    else:
        print(tr("  ✓ همهٔ بسته‌های رسمی به‌روز هستند"))

    if not report.entries:
        print(tr("  کتابخانه خالی است؛ بستهٔ تبدیل‌شده‌ای برای بررسی نیست"))
        print()
        print("  " + tr(f"{len(system_updates)} به‌روزرسانی سیستم موجود است"))
        print()
        return 0
    for entry in report.entries:
        if entry.has_update:
            print(f"  ⬆ {entry.name}: {entry.installed_version} → {entry.latest_version}")
            print(f"      {tr(entry.detail)}")
        elif entry.status in ("built", "unknown"):
            print(f"  · {entry.name}: {entry.detail}")
    print(tr(f"\n  {report.update_count} به‌روزرسانی از {len(report.entries)} بسته\n"))
    return 0


def cmd_service(args: argparse.Namespace) -> int:
    from .core import service

    config = Config.load()
    action = args.action or "status"

    if action == "run":
        from .ui.tray import main as tray_main

        return tray_main([])
    if action == "start":
        ok, message = service.start()
        print(("✓ " if ok else "✗ ") + tr(message))
        return 0 if ok else 1
    if action == "stop":
        ok, message = service.stop()
        print(("✓ " if ok else "✗ ") + tr(message))
        return 0 if ok else 1
    if action == "restart":
        ok, message = service.restart()
        print(("✓ " if ok else "✗ ") + tr(message))
        return 0 if ok else 1
    if action == "enable":
        service.enable_autostart()
        config.service_autostart = True
        config.save()
        ok, message = service.start()
        print(tr("✓ اجرای خودکار فعال شد") + f" — {tr(message)}")
        return 0
    if action == "disable":
        service.disable_autostart()
        config.service_autostart = False
        config.save()
        ok, message = service.stop()
        print(tr("✓ اجرای خودکار غیرفعال شد") + f" — {tr(message)}")
        return 0
    if action == "logs":
        print(service.log_tail(80) or tr("گزارشی موجود نیست"))
        return 0

    status = service.status()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0 if status["running"] else 1


def _print_system_updates() -> int:
    from .core import system

    updates = system.upgradable_packages()
    if not updates:
        print(tr("همهٔ بسته‌های رسمی به‌روز هستند"))
        return 0
    print(tr(f"{len(updates)} بسته قابل به‌روزرسانی:"))
    for update in updates:
        print(f"  {update.name:<32} "
              f"{update.installed_version} → {update.latest_version}")
    print()
    return 0


def cmd_repos(args: argparse.Namespace) -> int:
    from .core import pkgmgr

    action = args.action or "sync"
    if action == "list":
        return _print_system_updates()
    if action != "sync":
        return 2
    argv = pkgmgr.sync_repos_argv(quiet=False)
    print(tr("به‌روزرسانی فهرست مخازن رسمی…"))
    try:
        result = subprocess.run(argv, check=False)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if result.returncode != 0:
        print("✗ " + tr("به‌روزرسانی فهرست مخازن ناموفق بود"), file=sys.stderr)
        return result.returncode
    print("✓ " + tr("فهرست مخازن رسمی با موفقیت به‌روز شد"))
    return _print_system_updates()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="archpack",
        description="Convert Debian .deb packages into native Arch Linux packages.",
    )
    parser.add_argument("--version", action="version", version=f"archpack {__version__}")
    parser.add_argument("--lang", choices=("fa", "en"), default=None,
                        help="interface language for this run")
    sub = parser.add_subparsers(dest="command")

    convert = sub.add_parser("convert", help="convert a .deb into a .pkg.tar.zst")
    convert.add_argument("deb", help="path to the .deb or .rpm file")
    convert.add_argument("-o", "--output", default="~/archpack-out", help="output directory")
    convert.add_argument("-n", "--name", default=None, help="override the generated package name")
    convert.add_argument("--no-aur", action="store_true", help="do not query the AUR for missing deps")
    convert.add_argument("--vendor", action="append", metavar="PACKAGE",
                         help="vendor shared libraries from an additional .deb/.rpm (repeatable)")
    convert.add_argument("--vendor-url", action="append", metavar="URL",
                         help="download a Debian library package and vendor it")
    convert.add_argument("-l", "--level", type=int, default=3, choices=range(0, 20),
                         metavar="0-19", help="zstd compression level (default: 3)")
    convert.add_argument("--no-namcap", action="store_true", help="skip namcap validation")
    convert.add_argument("--exclude-docs", action="store_true", help="drop documentation and man pages")
    convert.add_argument("--keep-workdir", action="store_true", help="keep the staging directory")
    convert.add_argument("--inspect", action="store_true", help="analyze only, do not build")
    convert.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    convert.add_argument("-q", "--quiet", action="store_true", help="less output")
    convert.add_argument("--install", action="store_true", help="install with pacman after building")
    convert.set_defaults(func=cmd_convert)

    inspect = sub.add_parser("inspect", help="show package details without building")
    inspect.add_argument("deb", help="path to a .deb or .rpm file")
    inspect.add_argument("--files", type=int, default=0, help="also print N file paths")
    inspect.add_argument("-q", "--quiet", action="store_true")
    inspect.set_defaults(func=cmd_inspect)

    gui = sub.add_parser("gui", help="start the graphical interface")
    gui.add_argument("file", nargs="?")
    gui.add_argument("--view", choices=("convert", "library", "updates", "aur", "mirrors", "terminal", "settings"),
                     default=None, help="open a specific page")
    gui.set_defaults(func=cmd_gui)

    aur = sub.add_parser("aur", help="update/search the AUR index")
    aur.add_argument("action", nargs="?", default="update",
                     choices=("update", "search", "info"))
    aur.add_argument("query", nargs="?")
    aur.add_argument("-n", "--limit", type=int, default=25)
    aur.set_defaults(func=cmd_aur)

    library = sub.add_parser("library", help="manage converted packages")
    library.add_argument("action", nargs="?", default="list",
                         choices=("list", "add", "remove", "check"))
    library.add_argument("targets", nargs="*")
    library.set_defaults(func=cmd_library)

    repos = sub.add_parser(
        "repos", help="refresh the official Arch repository databases")
    repos.add_argument("action", nargs="?", default="sync",
                       choices=("sync", "list"))
    repos.set_defaults(func=cmd_repos)

    updates = sub.add_parser("updates", help="check the library for updates")
    updates.add_argument("--json", action="store_true", help="machine readable output")
    updates.add_argument("--refresh", action="store_true",
                         help="download fresh AUR metadata before checking")
    updates.set_defaults(func=cmd_updates)

    service = sub.add_parser("service", help="control the tray service")
    service.add_argument(
        "action", nargs="?", default="status",
        choices=("start", "stop", "restart", "status", "enable", "disable", "logs", "run"),
    )
    service.set_defaults(func=cmd_service)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    selected_language = args.lang or Config.load().language
    i18n.configure(selected_language)
    if args.lang:
        os.environ["ARCHPACK_LANG"] = args.lang
    try:
        return args.func(args)
    except (DebError, PackageError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ConversionCancelled:
        print("cancelled", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
