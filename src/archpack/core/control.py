"""Deb822 control file parsing and relationship field handling."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_RELATION_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9+.\-_]*?)"
    r"(?::(?P<arch>[A-Za-z0-9\-]+))?"
    r"\s*(?:\((?P<op><<|<=|>=|>>|=|<|>)\s*(?P<version>[^)]+)\))?\s*$"
)


@dataclass
class Relation:
    """A single atom of a Debian relationship field."""

    raw: str
    name: str
    arch: str | None = None
    op: str | None = None
    version: str | None = None


@dataclass
class ControlFile:
    fields: dict[str, str] = field(default_factory=dict)
    raw: str = ""

    def get(self, name: str, default: str = "") -> str:
        return self.fields.get(name.lower(), default)

    def get_list(self, name: str) -> list[str]:
        value = self.get(name)
        return [part for part in re.split(r"[,;\s]+", value) if part]

    def relations(self, name: str) -> list[list[Relation]]:
        """Parse a relationship field into alternative groups.

        ``a (>= 1), b | c`` becomes ``[[a], [b, c]]``.
        """
        return parse_relations(self.get(name))

    @property
    def package(self) -> str:
        return self.get("package")

    @property
    def version(self) -> str:
        return self.get("version")

    @property
    def architecture(self) -> str:
        return self.get("architecture")

    @property
    def description(self) -> str:
        return self.get("description")

    @property
    def homepage(self) -> str:
        return self.get("homepage")

    @property
    def maintainer(self) -> str:
        return self.get("maintainer") or self.get("vendor")

    @property
    def synopsis(self) -> str:
        return self.description.splitlines()[0].strip() if self.description else ""

    def long_description(self) -> str:
        lines = self.description.splitlines()[1:]
        cleaned = []
        for line in lines:
            text = line.strip()
            if text == ".":
                cleaned.append("")
            elif text:
                cleaned.append(text)
        return "\n".join(cleaned).strip()


def parse_control(text: str) -> ControlFile:
    """Parse the first paragraph of a deb822 control file."""
    fields: dict[str, str] = {}
    current_key: str | None = None
    current_lines: list[str] = []
    raw_lines: list[str] = []

    def flush() -> None:
        nonlocal current_key, current_lines
        if current_key is not None:
            fields[current_key] = "\n".join(current_lines).strip()
        current_key, current_lines = None, []

    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            flush()
            if fields:
                break
            continue
        if line[0] in " \t":
            if current_key is not None:
                current_lines.append(line[1:].rstrip())
            continue
        flush()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        current_key = key.strip().lower()
        current_lines = [value.strip()]
        raw_lines.append(line)
    flush()
    return ControlFile(fields=fields, raw="\n".join(raw_lines))


def parse_relations(value: str) -> list[list[Relation]]:
    groups: list[list[Relation]] = []
    for group in value.split(","):
        alternatives: list[Relation] = []
        for atom in group.split("|"):
            atom = atom.strip()
            if not atom:
                continue
            match = _RELATION_RE.match(atom)
            if not match:
                alternatives.append(Relation(raw=atom, name=atom))
                continue
            alternatives.append(
                Relation(
                    raw=atom,
                    name=match.group("name").lower(),
                    arch=(match.group("arch") or "").lower() or None,
                    op=match.group("op"),
                    version=(match.group("version") or "").strip() or None,
                )
            )
        if alternatives:
            groups.append(alternatives)
    return groups
