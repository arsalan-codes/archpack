"""Version comparison helpers.

``pyalpm.vercmp`` implements the real ALPM algorithm; the pure Python fallback
is only used where pyalpm is unavailable (other distributions, unit tests).
"""

from __future__ import annotations

import re

try:  # pragma: no cover - depends on the host
    import pyalpm

    _HAVE_PYALPM = True
except Exception:  # pragma: no cover
    pyalpm = None
    _HAVE_PYALPM = False


def compare(left: str, right: str) -> int:
    """Return -1, 0 or 1 like ``vercmp``."""
    left = (left or "").strip()
    right = (right or "").strip()
    if left == right:
        return 0
    if _HAVE_PYALPM:
        try:
            return int(pyalpm.vercmp(left, right))
        except Exception:
            pass
    return _fallback_compare(left, right)


def is_newer(candidate: str | None, current: str | None) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    return compare(candidate, current) > 0


def strip_epoch(version: str) -> str:
    return version.split(":", 1)[-1] if ":" in version else version


def simplify(version: str) -> str:
    """Reduce a Debian/AUR version to something comparable across formats.

    ``2:1.2.3+dfsg-1`` -> ``1.2.3+dfsg``; AUR ``1.2.3-1`` -> ``1.2.3``.
    """
    text = strip_epoch(version.strip())
    if not text:
        return "0"
    return text.rsplit("-", 1)[0] or text


_TOKEN = re.compile(r"(\d+|[A-Za-z]+|[^A-Za-z0-9]+)")


def _tokens(version: str) -> list[tuple[int, int | str]]:
    tokens: list[tuple[int, int | str]] = []
    for part in _TOKEN.findall(simplify(version)):
        if part.isdigit():
            tokens.append((0, int(part)))
        elif part == "~":
            tokens.append((1, ""))
        elif part.isalpha():
            tokens.append((2, part.lower()))
        # separators are ignored
    return tokens


def compare_loose(left: str, right: str) -> int:
    """Compare versions across Debian/AUR formatting quirks.

    Used only for user-facing "is there a newer version elsewhere?" hints, not
    for pacman dependency decisions.
    """
    if not left or not right:
        return compare(left, right)
    left_tokens = _tokens(left)
    right_tokens = _tokens(right)
    for ltok, rtok in zip(left_tokens, right_tokens):
        if ltok == rtok:
            continue
        if ltok[0] != rtok[0]:
            # a numeric component is newer than an alphabetic one
            return 1 if ltok[0] < rtok[0] else -1
        return 1 if ltok[1] > rtok[1] else -1
    if len(left_tokens) == len(right_tokens):
        return 0
    return 1 if len(left_tokens) > len(right_tokens) else -1


def loose_is_newer(candidate: str | None, current: str | None) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    return compare_loose(candidate, current) > 0


def _fallback_compare(left: str, right: str) -> int:
    """Approximation of rpmvercmp for hosts without pyalpm."""
    def split(value: str) -> list[str]:
        return re.findall(r"\d+|[A-Za-z]+", strip_epoch(value))

    one = split(left)
    two = split(right)
    for a, b in zip(one, two):
        if a == b:
            continue
        if a.isdigit() and b.isdigit():
            return 1 if int(a) > int(b) else -1
        if a.isdigit() != b.isdigit():
            return 1 if a.isdigit() else -1
        return 1 if a > b else -1
    if len(one) == len(two):
        return 0
    return 1 if len(one) > len(two) else -1
