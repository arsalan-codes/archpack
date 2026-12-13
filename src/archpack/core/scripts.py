"""Static analysis (and safe translation) of Debian maintainer scripts.

Debian maintainer scripts run as root under dpkg.  Arch packages must never
execute arbitrary Debian shell code, so this module classifies every line and
only performs a whitelisted set of filesystem operations inside the staging
directory.  Anything that cannot be translated is reported to the user.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field

from .job import Reporter

CATEGORY_STATIC = "static"
CATEGORY_NOOP = "noop"
CATEGORY_MANUAL = "manual"
CATEGORY_DANGEROUS = "dangerous"
CATEGORY_UNKNOWN = "unknown"

_NOOP_PATTERNS = [
    (r"^update-desktop-database\b", "desktop database is updated by a pacman hook"),
    (r"^update-mime-database\b", "MIME database is updated by a pacman hook"),
    (r"^gtk-update-icon-cache\b", "icon cache is updated by a pacman hook"),
    (r"^gtk4-update-icon-cache\b", "icon cache is updated by a pacman hook"),
    (r"^update-ca-certificates\b", "certificates are handled by ca-certificates hooks"),
    (r"^ldconfig\b", "ldconfig runs through a pacman hook"),
    (r"^systemctl\s+daemon-reload\b", "systemd reloads through a pacman hook"),
    (r"^fc-cache\b", "font cache is updated by a pacman hook"),
    (r"^mandb\b", "man database is updated by a pacman hook"),
    (r"^update-alternatives\s+--remove\b", "pacman removes the package files"),
    (r"^dpkg-trigger\b", "dpkg triggers do not exist on Arch"),
]

_DANGEROUS_PATTERNS = [
    (r"rm\s+-[a-z]*r[a-z]*f?\s+.*(/home|/root|~|\$HOME|\$USER)", "deletes user data"),
    (r"rm\s+-[a-z]*f[a-z]*r?\s+.*(/home|/root|~|\$HOME|\$USER)", "deletes user data"),
    (r"\bdd\s+.*of=/dev/", "writes raw devices"),
    (r"\bmkfs(\.\w+)?\b", "formats a filesystem"),
    (r"\b(curl|wget)\b.*\|\s*(sh|bash)\b", "pipes a download into a shell"),
    (r"\bchmod\s+777\s+/\s*$", "makes the root filesystem world-writable"),
    (r"\beval\b", "evaluates arbitrary code"),
    (r">\s*/dev/sd[a-z]", "writes a raw block device"),
    (r"\buseradd\b|\buserdel\b|\bgroupadd\b", "modifies system accounts"),
    (r"\bupdate-initramfs\b|\bupdate-grub\b|\bgrub-install\b", "modifies the boot chain"),
]

_MANUAL_PATTERNS = [
    (r"^systemctl\s+enable\b", "enable the systemd unit manually"),
    (r"^systemctl\s+(start|restart|disable|stop)\b", "manage the service with systemctl"),
    (r"^deb-systemd-helper\b", "Debian systemd helper; use a preset or systemctl"),
    (r"^invoke-rc\.d\b|^service\s+\w+\s+(start|stop|restart)\b", "SysV service management"),
    (r"^update-alternatives\s+--install\b", "alternative handled as a static symlink"),
    (r"^apparmor_parser\b", "AppArmor profile needs manual loading"),
    (r"^sed\s+-i\b", "in-place file edit; review manually"),
    (r"^update-rc\.d\b", "SysV init script management"),
    (r"^update-icon-caches\b", "icon cache is handled by a pacman hook"),
]

_SAFE_COMMANDS = {"ln", "mkdir", "chmod", "cp", "mv"}

_ALLOWED_PREFIXES = ("usr/", "opt/", "etc/", "var/", "lib", "srv/", "share/")


@dataclass
class ScriptAction:
    script: str
    line: str
    category: str
    description: str
    applied: bool = False


@dataclass
class ScriptReport:
    actions: list[ScriptAction] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    dangers: list[str] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    install_script: str | None = None

    @property
    def dangerous_count(self) -> int:
        return len(self.dangers)

    @property
    def manual_count(self) -> int:
        return sum(1 for action in self.actions if action.category in (CATEGORY_MANUAL, CATEGORY_UNKNOWN))


def _stage_path(root: str, path: str) -> str | None:
    """Map an absolute Debian path into the staging root, refusing escapes."""
    if not path.startswith("/"):
        return None
    rel = path.lstrip("/")
    if not rel.startswith(_ALLOWED_PREFIXES):
        return None
    target = os.path.join(root, rel)
    root_real = os.path.realpath(root)
    parent_real = os.path.realpath(os.path.dirname(target))
    if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
        return None
    return target


def _map_target(root: str, path: str) -> str:
    """For symlink targets: keep absolute package paths absolute."""
    return path


def _apply_action(root: str, action: ScriptAction, script: str, argv: list[str]) -> bool:
    try:
        command = argv[0]
        args = argv[1:]
        if command == "ln":
            target = None
            link = None
            for arg in args:
                if arg.startswith("-"):
                    continue
                if target is None:
                    target = arg
                elif link is None:
                    link = arg
            if not target or not link:
                return False
            staged = _stage_path(root, link)
            if not staged:
                return False
            os.makedirs(os.path.dirname(staged), exist_ok=True)
            if os.path.lexists(staged):
                os.unlink(staged)
            os.symlink(_map_target(root, target), staged)
            action.applied = True
            return True

        if command == "mkdir":
            paths = [arg for arg in args if not arg.startswith("-")]
            for path in paths:
                staged = _stage_path(root, path)
                if not staged:
                    return False
                os.makedirs(staged, exist_ok=True)
            action.applied = True
            return True

        if command == "chmod":
            plain = [arg for arg in args if not arg.startswith("-")]
            if len(plain) < 2:
                return False
            mode = plain[0]
            for path in plain[1:]:
                staged = _stage_path(root, path)
                if not staged or not os.path.lexists(staged):
                    return False
                os.chmod(staged, int(mode, 8))
            action.applied = True
            return True

        if command in ("cp", "mv"):
            plain = [arg for arg in args if not arg.startswith("-")]
            if len(plain) != 2:
                return False
            src = _stage_path(root, plain[0])
            dst = _stage_path(root, plain[1])
            if not src or not dst or not os.path.exists(src):
                return False
            os.makedirs(os.path.dirname(dst) or root, exist_ok=True)
            if command == "cp":
                import shutil

                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
            else:
                os.replace(src, dst)
            action.applied = True
            return True
    except Exception:
        return False
    return False


def _match_any(patterns: list[tuple[str, str]], line: str) -> tuple[str, str] | None:
    for pattern, description in patterns:
        if re.search(pattern, line):
            return pattern, description
    return None


def analyze_rpm_scriptlets(scripts: dict[str, str],
                           reporter: Reporter | None = None) -> ScriptReport:
    """Classify RPM scriptlets without ever executing or translating them.

    RPM scriptlets are written against rpm's own macros and filesystem
    conventions, so ArchPack reports them for review instead of guessing.
    """
    report = ScriptReport()
    for script_name, text in scripts.items():
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            danger = _match_any(_DANGEROUS_PATTERNS, line)
            if danger:
                report.dangers.append(f"{script_name}: {line}")
                report.actions.append(
                    ScriptAction(script_name, line, CATEGORY_DANGEROUS, danger[1])
                )
                continue
            noop = _match_any(_NOOP_PATTERNS, line)
            if noop:
                report.actions.append(
                    ScriptAction(script_name, line, CATEGORY_NOOP, noop[1])
                )
                continue
            manual = _match_any(_MANUAL_PATTERNS, line)
            if manual:
                report.actions.append(
                    ScriptAction(script_name, line, CATEGORY_MANUAL, manual[1])
                )
                continue
            if len(report.actions) < 120:
                report.actions.append(ScriptAction(
                    script_name, line, CATEGORY_MANUAL,
                    "اسکریپت RPM اجرا نمی‌شود؛ در صورت نیاز دستی بررسی کنید",
                ))
    if scripts:
        report.notes.append(
            "اسکریپت‌های نگهداری RPM اجرا نشدند (ایمن‌سازی عمدی)."
        )
    return report


def analyze_scripts(scripts: dict[str, str], root: str,
                    reporter: Reporter | None = None) -> ScriptReport:
    report = ScriptReport()
    for script_name in ("preinst", "postinst", "prerm", "postrm"):
        text = scripts.get(script_name)
        if not text:
            continue
        depth = 0
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            lower = line.lower()

            if re.match(r"^(if|for|while|case|until)\b", lower) or lower.endswith("; then"):
                depth += 1
            elif re.match(r"^(fi|done|esac)\b", lower):
                depth = max(0, depth - 1)

            danger = _match_any(_DANGEROUS_PATTERNS, line)
            if danger:
                report.dangers.append(f"{script_name}: {line}")
                report.actions.append(ScriptAction(script_name, line, CATEGORY_DANGEROUS, danger[1]))
                continue

            noop = _match_any(_NOOP_PATTERNS, line)
            if noop:
                report.actions.append(ScriptAction(script_name, line, CATEGORY_NOOP, noop[1]))
                continue

            manual = _match_any(_MANUAL_PATTERNS, line)
            if manual:
                report.actions.append(ScriptAction(script_name, line, CATEGORY_MANUAL, manual[1]))
                continue

            if any(token in line for token in ("$(", "`", "&&", "||", ";", "|", ">", "<")):
                report.actions.append(ScriptAction(
                    script_name, line, CATEGORY_UNKNOWN,
                    "shell constructs are not translated automatically",
                ))
                continue

            try:
                argv = shlex.split(line, comments=False)
            except ValueError:
                report.actions.append(ScriptAction(script_name, line, CATEGORY_UNKNOWN, "could not parse command"))
                continue
            if not argv:
                continue
            command = os.path.basename(argv[0])

            if command in ("sudo", "su"):
                report.dangers.append(f"{script_name}: {line}")
                report.actions.append(ScriptAction(script_name, line, CATEGORY_DANGEROUS, "executes with elevated privileges"))
                continue

            if command == "update-alternatives" and "--install" in argv:
                try:
                    index = argv.index("--install")
                    link, _name, target = argv[index + 1:index + 4]
                except (ValueError, IndexError):
                    report.actions.append(ScriptAction(script_name, line, CATEGORY_MANUAL, "could not parse update-alternatives"))
                    continue
                action = ScriptAction(script_name, line, CATEGORY_STATIC, "alternative installed as a symlink")
                # Both branches of the typical "update-alternatives or ln -s"
                # idiom point at the same target, so it is safe to materialize
                # the symlink even inside a conditional block.
                target_path = _stage_path(root, target)
                if target_path and os.path.lexists(target_path):
                    _apply_action(root, action, script_name, ["ln", "-s", target, link])
                if action.applied:
                    report.applied.append(f"{script_name}: {link} → {target}")
                report.actions.append(action)
                continue

            if command in _SAFE_COMMANDS:
                action = ScriptAction(script_name, line, CATEGORY_STATIC, "filesystem operation translated")
                if depth == 0:
                    _apply_action(root, action, script_name, argv)
                elif command == "ln":
                    # Only translate a symlink inside a conditional when its
                    # absolute target is actually shipped in the package.
                    plain = [arg for arg in argv[1:] if not arg.startswith("-")]
                    if len(plain) == 2 and plain[0].startswith("/"):
                        target_path = _stage_path(root, plain[0])
                        if target_path and os.path.lexists(target_path):
                            _apply_action(root, action, script_name, argv)
                if action.applied:
                    report.applied.append(f"{script_name}: {line}")
                else:
                    action.category = CATEGORY_MANUAL
                    action.description = "filesystem operation needs manual review"
                report.actions.append(action)
                continue

            # Anything else is unknown; never execute it.
            report.actions.append(ScriptAction(
                script_name, line, CATEGORY_UNKNOWN,
                "not translated (arbitrary shell code)",
            ))

    if report.dangers:
        report.notes.append("Debian maintainer scripts contain destructive operations; they were NOT translated.")
    if reporter:
        for danger in report.dangers:
            reporter.warning(danger)
    return report


def build_install_script(report: ScriptReport) -> str | None:
    """Reserved for future opt-in generation of .INSTALL snippets."""
    return report.install_script
