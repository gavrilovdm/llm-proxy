from __future__ import annotations  # WORKAROUND: macOS hooks run python3 3.9; drop with 3.9 support

from required_checks import WrongList, path_pattern, read_patterns

BUILT_IN = (".github/**", "REVIEW.md", ".claude/kit.json", ".claude/settings.json")
NAMES_SHOWN = 5
LINE_LENGTH = 80


def owner_patterns(settings: object) -> tuple[str, ...]:
    if not isinstance(settings, dict):
        raise WrongList("settings is an object")
    if "owner_paths" not in settings:
        return BUILT_IN
    return BUILT_IN + read_patterns(settings["owner_paths"], "owner_paths")


def owner_files(files: list[dict], patterns: tuple[str, ...]) -> list[str]:
    compiled = [path_pattern(pattern) for pattern in patterns]
    found = []
    for file in files:
        names = [file["filename"]]
        if file.get("status") == "renamed":
            names.append(file["previous_filename"])
        found += [name for name in names if any(pattern.fullmatch(name) for pattern in compiled)][:1]
    return found


def one_line(text: str) -> str:
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return line if len(line) <= LINE_LENGTH else line[:LINE_LENGTH - 1] + "…"


def short_list(names: list[str]) -> str:
    rest = len(names) - NAMES_SHOWN
    return ", ".join(map(one_line, names[:NAMES_SHOWN])) + (f" and {rest} more" if rest > 0 else "")
