from __future__ import annotations  # CI and macOS hooks may run python3 3.9

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

PLAN_GLOB = re.compile(r"^docs/changes/[^/]+/plan\.md$")
SECTIONS = ("files", "departures")


def changed_files(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMRD", f"{base}...HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def plan_patterns(text: str) -> list[str]:
    patterns: list[str] = []
    section = ""
    for line in text.splitlines():
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            section = heading.group(1).strip().lower()
            continue
        if section in SECTIONS:
            patterns += [p.strip().removeprefix("./") for p in re.findall(r"`([^`]+)`", line)]
    return patterns


def covered(path: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/") and path.startswith(pattern):
            return True
        if path == pattern or fnmatch.fnmatchcase(path, pattern):
            return True
    return False


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: plan_check.py <base-ref>", file=sys.stderr)
        return 2
    files = changed_files(argv[1])
    plans = [f for f in files if PLAN_GLOB.match(f) and Path(f).exists()]
    if not plans:
        print("plan check: no docs/changes/*/plan.md in this PR, skipped")
        return 0
    patterns = [str(Path(p).parent) + "/" for p in plans]
    for plan in plans:
        patterns += plan_patterns(Path(plan).read_text(encoding="utf-8"))
    outside = [f for f in files if not covered(f, patterns)]
    if outside:
        print(f"plan check: {len(outside)} changed file(s) are not in {', '.join(plans)}:")
        for f in outside:
            print(f"  {f}")
        print("Add each to '## Files', or explain it under '## Departures' in the same PR.")
        return 1
    print(f"plan check: all {len(files)} changed files are covered by {', '.join(plans)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
