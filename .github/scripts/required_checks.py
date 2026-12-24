from __future__ import annotations

import re
from dataclasses import dataclass

REFUSED_SIGNS = set("!?+[]")
WILDCARD = re.compile(r"((?:^|(?<=/))\*\*/|\*\*|\*)")
MEANING = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}


class WrongList(ValueError):
    pass


@dataclass(frozen=True)
class RequiredCheck:
    workflow: str
    check: str
    paths: tuple[str, ...] = ()

    def applies_to(self, files: list[str]) -> bool:
        patterns = [path_pattern(path) for path in self.paths]
        return not patterns or any(pattern.fullmatch(file) for pattern in patterns for file in files)


def path_pattern(text: str) -> re.Pattern:
    parts = WILDCARD.split(text)
    return re.compile("".join(MEANING.get(part) or re.escape(part) for part in parts), re.S)


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def read_patterns(value: object, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise WrongList(f"{what} is a list with at least one pattern: {value!r}")
    for path in value:
        if not _is_text(path) or REFUSED_SIGNS & set(path):
            raise WrongList(f"{what}: a pattern is text without ! ? + [ ]: {path!r}")
    return tuple(value)


def _read_entry(entry: object) -> RequiredCheck:
    if not isinstance(entry, dict) or not {"workflow", "check"} <= set(entry) <= {"workflow", "check", "paths"}:
        raise WrongList(f"required_checks: an entry has workflow and check, and may have paths: {entry!r}")
    if not (_is_text(entry["workflow"]) and _is_text(entry["check"])):
        raise WrongList(f"required_checks: a name is empty or no text: {entry!r}")
    paths = read_patterns(entry["paths"], "required_checks: paths") if "paths" in entry else ()
    return RequiredCheck(entry["workflow"], entry["check"], paths)


def read_required_checks(value: object) -> list[RequiredCheck]:
    if not isinstance(value, list) or not value:
        raise WrongList("required_checks is a list with at least one entry")
    return [_read_entry(entry) for entry in value]
