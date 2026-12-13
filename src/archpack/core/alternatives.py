"""Compare a Debian package with the native Arch and AUR alternatives.

The goal is to answer one question for the user: *which* version should be
installed — the package found in the official repositories, the AUR build, or
the locally converted .deb?
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .version import compare_loose, simplify
from . import system
from ..i18n import tr


@dataclass
class Alternative:
    source: str                    # repo | aur | deb
    name: str
    version: str
    repo: str = ""
    description: str = ""
    detail: str = ""
    recommended: bool = False
    installed: bool = False
    out_of_date: bool = False
    newer: bool | None = None
    url: str = ""

    @property
    def label(self) -> str:
        if self.source == "repo":
            prefix = tr("مخزن رسمی")
            return f"{prefix} ({self.repo})" if self.repo else prefix
        if self.source == "aur":
            return "AUR"
        return tr("فایل اصلی")

    def to_dict(self) -> dict:
        return {
            "source": self.source, "name": self.name, "version": self.version,
            "repo": self.repo, "detail": self.detail, "recommended": self.recommended,
            "installed": self.installed, "out_of_date": self.out_of_date,
            "newer": self.newer, "url": self.url,
        }


@dataclass
class AlternativeReport:
    name: str
    version: str
    alternatives: list[Alternative] = field(default_factory=list)
    recommended_source: str = "deb"
    summary: str = ""

    @property
    def recommended(self) -> Alternative | None:
        for item in self.alternatives:
            if item.recommended:
                return item
        return None

    def by_source(self, source: str) -> Alternative | None:
        for item in self.alternatives:
            if item.source == source:
                return item
        return None

    def to_dict(self) -> dict:
        return {
            "name": self.name, "version": self.version,
            "recommended_source": self.recommended_source, "summary": self.summary,
            "alternatives": [item.to_dict() for item in self.alternatives],
        }


def _variants(name: str) -> list[str]:
    """Names an AUR uploader may have used for the same application."""
    base = name.lower()
    candidates = [base]
    for suffix in ("-bin", "-desktop", "-appimage", "-git", "-electron"):
        if base.endswith(suffix):
            candidates.append(base[: -len(suffix)])
    candidates += [f"{base}-bin", f"{base}-desktop", f"{base}-appimage"]
    seen: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.append(candidate)
    return seen


def _similar_names(name: str, aur_index, limit: int = 4) -> list:  # noqa: ANN001
    """AUR packages whose name starts with or contains the Debian name."""
    stem = re.sub(r"[^a-z0-9]+", "", name.lower())
    if len(stem) < 4:
        return []
    scored: list[tuple[int, float, str, object]] = []
    for record in aur_index.packages.values():
        candidate = record.name.lower()
        compact = re.sub(r"[^a-z0-9]+", "", candidate)
        if compact == stem:
            score = 0
        elif compact.startswith(stem) or candidate.startswith(name.lower()):
            score = 1
        elif stem in compact:
            score = 2
        else:
            continue
        # Prefer plain, non-VCS packages.
        if candidate.endswith("-git"):
            score += 3
        scored.append((score, -record.popularity, candidate, record))
    scored.sort()
    return [item[3] for item in scored[:limit]]


def find_alternatives(name: str, deb_version: str, repo_index=None,  # noqa: ANN001
                      aur_index=None) -> AlternativeReport:  # noqa: ANN001
    report = AlternativeReport(name=name, version=deb_version)
    deb_clean = simplify(deb_version) if deb_version else ""

    # ---------------------------------------------------------------- repos
    repo_alt: Alternative | None = None
    if repo_index is not None:
        info = None
        for candidate in _variants(name):
            info = repo_index.package_info(candidate)
            if info is not None:
                break
        if info is None:
            for candidate in _variants(name):
                mapped = repo_index.resolve_name(candidate)
                mapped_name = mapped[0] if isinstance(mapped, tuple) else mapped
                if mapped_name:
                    info = repo_index.package_info(mapped_name)
                    if info is not None:
                        break
        if info is not None:
            repo_alt = Alternative(
                source="repo",
                name=info["name"],
                version=info["version"],
                repo=info.get("repo", ""),
                description=info.get("desc", ""),
                installed=repo_index.is_installed(info["name"]) if hasattr(repo_index, "is_installed") else False,
                detail=tr("نصب و به‌روزرسانی با pacman، بدون build"),
            )
            report.alternatives.append(repo_alt)

    # ------------------------------------------------------------------ AUR
    aur_alt: Alternative | None = None
    if aur_index is not None and getattr(aur_index, "loaded", False):
        record = None
        for candidate in _variants(name):
            record = aur_index.get(candidate)
            if record is not None:
                break
        if record is None:
            for similar in _similar_names(name, aur_index):
                record = similar
                break
        if record is not None:
            aur_alt = Alternative(
                source="aur",
                name=record.name,
                version=record.version,
                description=record.description,
                detail=(
                    tr("ساخت از AUR با yay/paru")
                    + (tr(" · نگه‌داری‌نشده") if not record.maintainer else "")
                    + (tr(" · قدیمی (Out of Date)") if record.out_of_date else "")
                    + (tr(f" · محبوبیت {record.popularity:.1f}")
                       if record.popularity else "")
                ),
                installed=bool(system.installed(record.name)),
                out_of_date=bool(record.out_of_date),
                url=record.url,
            )
            report.alternatives.append(aur_alt)

    # ------------------------------------------------------------------ deb
    deb_alt = Alternative(
        source="deb",
        name=name,
        version=deb_version or "?",
        detail=tr("تبدیل با ArchPack؛ به‌روزرسانی دستی از فایل اصلی"),
        description="نسخهٔ Debian که در حال حاضر بررسی می‌کنید",
    )
    report.alternatives.append(deb_alt)

    # -------------------------------------------------------- recommendation
    for alt in (repo_alt, aur_alt):
        if alt is None:
            continue
        alt.newer = compare_loose(alt.version, deb_clean) >= 0 if deb_clean else None

    repo_ok = repo_alt is not None and repo_alt.newer is not False
    aur_ok = aur_alt is not None and aur_alt.newer is not False

    if repo_alt is not None and repo_ok:
        recommendation = repo_alt
        report.summary = (
            tr(f"بستهٔ رسمی {repo_alt.repo}/{repo_alt.name} {repo_alt.version} موجود است. ")
            + tr("نصب آن ساده‌تر است و با pacman به‌روز می‌ماند.")
        )
    elif aur_alt is not None and aur_ok:
        recommendation = aur_alt
        report.summary = (
            tr(f"نسخهٔ AUR ({aur_alt.name} {aur_alt.version}) هم‌سطح یا جدیدتر از فایل اصلی است. ")
            + tr("اگر PKGBUILD آن را تأیید می‌کنید، از AUR نصب کنید.")
        )
    elif repo_alt is not None:
        recommendation = deb_alt
        report.summary = (
            tr(f"نسخهٔ مخزن ({repo_alt.version}) قدیمی‌تر از فایل اصلی ({deb_version}) است؛ ")
            + tr("تبدیل فایل نتیجهٔ جدیدتری می‌دهد.")
        )
    elif aur_alt is not None:
        recommendation = deb_alt
        report.summary = (
            tr(f"نسخهٔ AUR ({aur_alt.name} {aur_alt.version}) قدیمی‌تر از فایل اصلی است؛ ")
            + tr("تبدیل فایل را انتخاب کنید.")
        )
    else:
        recommendation = deb_alt
        report.summary = (
            tr("نسخهٔ بومی Arch یا AUR برای این برنامه پیدا نشد؛ ")
            + tr("تبدیل فایل اصلی تنها گزینه است.")
        )

    recommendation.recommended = True
    report.recommended_source = recommendation.source

    # Sort: recommended first, then repo, AUR, deb.
    order = {"repo": 0, "aur": 1, "deb": 2}
    report.alternatives.sort(key=lambda item: (not item.recommended, order.get(item.source, 9)))
    return report


def local_deb_version(path: str) -> str | None:
    from .updates import _read_deb_version  # noqa: PLC0415

    parsed = _read_deb_version(path)
    return parsed[1] if parsed else None
