"""Compatibility score shown in the UI and the CLI."""

from __future__ import annotations

from dataclasses import dataclass, field

from .deps import DependencyPlan
from .normalize import NormalizeResult
from .pkginfo import PackageMeta
from .scripts import ScriptReport
from .validate import ValidationReport


@dataclass
class ScoreItem:
    label: str
    delta: int
    detail: str = ""


@dataclass
class Score:
    total: int
    items: list[ScoreItem] = field(default_factory=list)

    @property
    def grade(self) -> str:
        if self.total >= 90:
            return "A"
        if self.total >= 75:
            return "B"
        if self.total >= 55:
            return "C"
        return "D"

    @property
    def label(self) -> str:
        return {
            "A": "سازگاری عالی",
            "B": "سازگاری خوب",
            "C": "نیازمند بررسی",
            "D": "سازگاری پایین",
        }[self.grade]


def compute_score(meta: PackageMeta, plan: DependencyPlan, scripts: ScriptReport,
                  normalize: NormalizeResult,
                  validation: ValidationReport | None = None) -> Score:
    total = 100
    items: list[ScoreItem] = []

    if plan.unresolved:
        delta = -min(40, 12 * len(plan.unresolved))
        total += delta
        items.append(ScoreItem(
            "وابستگی‌های حل‌نشده", delta,
            ", ".join(item.raw for item in plan.unresolved[:4]),
        ))

    if validation is not None:
        if validation.symbol_issues:
            total -= 25
            items.append(ScoreItem("ناسازگاری نمادهای کتابخانه", -25,
                                   "; ".join(validation.symbol_issues[:2])))
        if validation.file_conflicts:
            delta = -min(25, 8 * len(validation.file_conflicts))
            total += delta
            items.append(ScoreItem("تداخل فایل", delta,
                                   ", ".join(path for path, _ in validation.file_conflicts[:3])))
        if validation.arch_issue:
            total -= 55
            items.append(ScoreItem("معماری ناسازگار", -55, validation.arch_issue))
        ignored = ("ELF files outside of a valid path", "Insecure RUNPATH",
                   "not a valid SPDX license")
        critical = [error for error in validation.namcap_errors
                    if not any(token in error for token in ignored)]
        if critical:
            delta = -min(15, 5 * len(critical))
            total += delta
            items.append(ScoreItem("خطاهای namcap", delta, critical[0]))

    if scripts.dangers:
        delta = -min(10, 5 * len(scripts.dangers))
        total += delta
        items.append(ScoreItem("اسکریپت خطرناک (ترجمه نشد)", delta, scripts.dangers[0]))

    if scripts.manual_count:
        delta = -min(8, scripts.manual_count)
        total += delta
        items.append(ScoreItem("عملیات دستی مورد نیاز", delta,
                               f"{scripts.manual_count} مورد ترجمه نشد"))

    leftover = [fix.message for fix in normalize.fixes if fix.kind == "warn"]
    if leftover:
        total -= min(10, 3 * len(leftover))
        items.append(ScoreItem("مسیرهای باقی‌ماندهٔ Debian", -min(10, 3 * len(leftover)),
                               leftover[0]))

    if not meta.licenses or meta.licenses[0].startswith("LicenseRef"):
        total -= 2
        items.append(ScoreItem("لایسنس نامشخص", -2, meta.licenses[0] if meta.licenses else "—"))

    leftover = [fix.message for fix in normalize.fixes if fix.kind == "warn"]
    if leftover:
        total -= min(10, 3 * len(leftover))
        items.append(ScoreItem("مسیرهای باقی‌ماندهٔ Debian", -min(10, 3 * len(leftover)),
                               leftover[0]))

    if not meta.licenses or meta.licenses == ["custom"]:
        total -= 2
        items.append(ScoreItem("لایسنس نامشخص", -2, "license = custom"))

    total = max(0, min(100, total))
    return Score(total=total, items=items)
