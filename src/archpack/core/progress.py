"""Parse package-manager output into an installation progress value."""

from __future__ import annotations

import re

_APREPO = re.compile(r"^APREPO\s+(\d{1,3})\s*(.*)$")
_STEP = re.compile(r"\((\d+)/(\d+)\)\s*(.*)")
_PERCENT = re.compile(r"(\d{1,3})%")
_SYNC_DB = re.compile(
    r"^\s*(core|extra|multilib|core-testing|extra-testing|multilib-testing"
    r"|core-staging|extra-staging|multilib-staging|gnome-unstable|kde-unstable)\b")

_PRE_STEPS = (
    ("checking keys in keyring", 8),
    ("checking package integrity", 14),
    ("loading package files", 20),
    ("checking for file conflicts", 26),
    ("checking available disk space", 30),
)


class InstallProgress:
    """Monotonic progress for pacman, AUR helpers and Aprepo."""

    def __init__(self) -> None:
        self.percent = 0
        self.message = ""
        self.section = "pre"
        self.pacman = False
        self._sync_seen: set[str] = set()

    def reset(self) -> None:
        self.percent = 0
        self.message = ""
        self.section = "pre"
        self.pacman = False
        self._sync_seen.clear()

    def start(self, message: str = "starting") -> None:
        """Show immediate activity while waiting for the first output."""
        self.reset()
        self.percent = 2
        self.message = message

    def feed(self, text: str) -> bool:
        changed = False
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            match = _APREPO.match(line)
            if match:
                changed |= self._set(int(match.group(1)),
                                     match.group(2) or self.message)
                continue

            lowered = line.lower()
            if "proceed with installation" in lowered:
                changed |= self._set(2, self.message or "starting transaction")
                continue
            if "synchronizing package databases" in lowered:
                self.pacman = True
                self.section = "sync"
                self._sync_seen.clear()
                changed |= self._set(5, "synchronizing package databases")
                continue
            if self.section == "sync":
                database = _SYNC_DB.match(line)
                if database:
                    self._sync_seen.add(database.group(1))
                    changed |= self._set(
                        5 + min(55, 15 * len(self._sync_seen)),
                        line.strip()[-120:],
                    )
                    continue
            pre_match = False
            for needle, percent in _PRE_STEPS:
                if needle in lowered:
                    self.pacman = True
                    self.section = "pre"
                    changed |= self._set(percent, needle)
                    pre_match = True
                    break
            if pre_match:
                continue
            if "processing package changes" in lowered:
                self.pacman = True
                self.section = "packages"
                changed |= self._set(max(self.percent, 33),
                                     "processing package changes")
                continue
            if "running post-transaction hooks" in lowered:
                self.pacman = True
                self.section = "hooks"
                changed |= self._set(max(self.percent, 78),
                                     "running post-transaction hooks")
                continue

            match = _STEP.search(line)
            if match:
                done = int(match.group(1))
                total = max(1, int(match.group(2)))
                label = match.group(3).strip() or self.message
                if self.section == "packages":
                    base, span = 36, 39
                elif self.section == "hooks":
                    base, span = 79, 19
                else:
                    base, span = 5, 25
                fraction = min(done, total) / total
                changed |= self._set(base + int(span * fraction), label)
                continue

            if not self.pacman:
                match = _PERCENT.search(line)
                if match:
                    value = int(match.group(1))
                    if 0 <= value <= 100:
                        changed |= self._set(value, line[-120:])
        return changed

    def _set(self, percent: int, message: str) -> bool:
        percent = max(0, min(100, percent))
        changed = False
        if percent > self.percent:
            self.percent = percent
            changed = True
        if message and message != self.message:
            self.message = message
            changed = True
        return changed

    def finish(self) -> None:
        self.percent = 100
        self.message = "finished"

    def fail(self, message: str = "failed") -> None:
        """Stop at the last real step instead of claiming success."""
        self.message = message
