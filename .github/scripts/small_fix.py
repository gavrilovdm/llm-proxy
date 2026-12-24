from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

PLAN = re.compile(r"docs/changes/[^/]+/plan\.md")
NAMED_PLAN = re.compile(r"docs/changes/[\w.-]+/plan\.md")
SMALL_FIX = re.compile(r"^[ \t>*_-]*Small fix:[ \t*_]*[^\s*_<]", re.I | re.M)
MAX_FILES = 3
MAX_LINES = 70
DOC_ENDINGS = {".md", ".rst", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico"}
TEST_FOLDERS = {"test", "tests", "__tests__", "evals", "fixtures"}
TEST_NAME = re.compile(r"test_.*\.py|.*_test\.(?:py|go)|conftest\.py|.*\.(?:test|spec)\.[^.]+")
LOCKFILES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "uv.lock", "poetry.lock", "Cargo.lock",
             "go.sum", "Gemfile.lock"}


@dataclass(frozen=True)
class Change:
    path: str
    blob: str
    lines: int
    deleted: bool

    @property
    def is_code(self) -> bool:
        path = PurePosixPath(self.path)
        return not (path.parts[0] == "docs" or path.suffix.lower() in DOC_ENDINGS or path.name == "LICENSE")

    @property
    def counts_towards_size(self) -> bool:
        path = PurePosixPath(self.path)
        is_test = TEST_FOLDERS & set(path.parts[:-1]) or TEST_NAME.fullmatch(path.name)
        return self.is_code and not is_test and path.name not in LOCKFILES


def size(files: list[Change]) -> tuple[int, int]:
    distinct: dict[str, int] = {}
    for change in files:
        if change.counts_towards_size:
            key = change.path if change.deleted else change.blob
            distinct[key] = max(distinct.get(key, 0), change.lines)
    return len(distinct), sum(distinct.values())
