"""Small runtime translation layer for the Persian/English interface.

Persian is the source language, so existing strings stay untouched and are
translated on demand.  Static phrases use an exact table; dynamic messages
(``"12 packages"``, ``"Installing foo in a terminal"``) are matched with
patterns generated from the same templates.
"""

from __future__ import annotations

import os
import re
import sys

LANGUAGES = ("fa", "en")
LANGUAGE = "fa"
_RTL = True
_cache: dict[str, str] = {}
_patterns: list[tuple[re.Pattern[str], str]] | None = None
_translations: dict[str, str] | None = None


def configure(language: str | None) -> str:
    """Set the active language; returns the normalized code."""
    global LANGUAGE, _RTL, _cache, _patterns, _translations
    value = (language or "fa").strip().lower()
    if value.startswith("en"):
        value = "en"
    elif value.startswith("fa"):
        value = "fa"
    else:
        value = "fa"
    if value != LANGUAGE:
        _cache.clear()
    LANGUAGE = value
    _RTL = value == "fa"
    if _translations is None:
        from .i18n_en import TRANSLATIONS

        _translations = TRANSLATIONS
    if _patterns is None:
        _patterns = _build_patterns(_translations)
    return LANGUAGE


def language_name(code: str | None = None) -> str:
    code = code or LANGUAGE
    return "فارسی" if code == "fa" else "English"


def is_rtl() -> bool:
    return _RTL


def direction():  # noqa: ANN201
    from gi.repository import Gtk

    return Gtk.TextDirection.RTL if is_rtl() else Gtk.TextDirection.LTR


def has_persian(text: str) -> bool:
    return any("\u0600" <= char <= "\u06ff" for char in text)


def tr(text: str) -> str:
    """Translate a runtime string to English when English is active."""
    if not text or LANGUAGE != "en" or not has_persian(text):
        return text
    cached = _cache.get(text)
    if cached is not None:
        return cached
    translations = _translations or {}
    exact = translations.get(text)
    if exact is not None:
        _cache[text] = exact
        return exact
    for pattern, template in _patterns or []:
        match = pattern.match(text)
        if not match:
            continue
        try:
            result = template.format(*match.groups())
        except (IndexError, KeyError, ValueError):
            result = template
        _cache[text] = result
        return result
    if os.environ.get("ARCHPACK_I18N_DEBUG") == "1":
        print(f"[i18n] missing: {text!r}", file=sys.stderr)
    _cache[text] = text
    return text


_PLACEHOLDER = re.compile(r"\{[^{}]*\}")


def _build_patterns(translations: dict[str, str]) -> list[tuple[re.Pattern[str], str]]:
    patterns: list[tuple[re.Pattern[str], str]] = []
    for source, target in translations.items():
        if "{" not in source:
            continue
        parts = _PLACEHOLDER.split(source)
        if len(parts) < 2:
            continue
        expression = ["^"]
        for index, part in enumerate(parts):
            if index:
                expression.append("(.+?)")
            if part:
                expression.append(re.escape(part))
        expression.append("$")
        try:
            patterns.append((re.compile("".join(expression), re.DOTALL), target))
        except re.error:
            continue
    # More literal text means a more specific pattern.
    patterns.sort(key=lambda item: len(item[0].pattern), reverse=True)
    return patterns
