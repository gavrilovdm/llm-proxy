from __future__ import annotations  # WORKAROUND: CI and macOS hooks may run python3 3.9; drop with 3.9 support

import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

LEGACY_FOLDERS = ("2026-12-04-role-agents", "2026-12-06-role-comments-structure", "2026-12-06-role-run-count")
CHANGES = "docs/changes/"
SPEC_ID = re.compile(r"^\s*\d+\.\s+R(\d+):")
TOKEN = re.compile(r"(?<![A-Za-z0-9])R(\d+)(?![A-Za-z0-9])")
DEFINITION = re.compile(r"\b(?:def|func|fn)\s+([A-Za-z_]\w*)")
TITLE_CALL = re.compile(r"(?<![.\w])(?:it|test)(?:\.(?:only|skip|todo))?\(\s*(['\"`])(.*?)\1")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)[\s#:]*$")
FENCE = re.compile(r"^\s*(```|~~~)")
CODE_FENCE = re.compile(r"(?:[\s>]|[-*+]\s|\d+[.)]\s)*(?:```|~~~)")
HTML = re.compile(r"<[/!?a-zA-Z]")
SPAN = re.compile(r"(`+)(.+?)\1")
BARE_TEST = re.compile(r"test_\w+")
QUALIFIED_TEST = re.compile(r"(?:[\w./-]+::)*(?:\w+\.)*(test_\w+)(?:\(\))?")
TEST_LIKE = re.compile(r"\btest_\w+\b(?!\.\w|/)|(?<![.\w])(?:it|test)(?:\.\w+)*\(")
LIST_ITEM = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
CRITERION = re.compile(r"[*_]*(R\d[^:`]*)")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
MARK = "No permanent test:"
MARKED_ITEM = re.compile(r"- (R\d+(?:, R\d+)*):")
MARK_BODY = re.compile(r"\s*(.+?)\.\s+Checked by:\s*(.+)\.")
SCRIPT_EXTENSIONS = "js|jsx|ts|tsx|mjs|cjs"
TEST_FILE = re.compile(
    rf"(^|/)(test_[^/]*\.py|[^/]*_test\.py|[^/]*_test\.go|[^/]*\.rs|[^/]*\.(test|spec)\.({SCRIPT_EXTENSIONS}))$"
    rf"|(^|/)__tests__/.*\.({SCRIPT_EXTENSIONS})$"
)


class UsageError(Exception):
    pass


class Mark(NamedTuple):
    reason: str
    checked_by: str


class SpecMarks(NamedTuple):
    marks: dict[int, Mark]
    faults: list[str]
    test_lines: list[str]


def git_names(base: str, *flags: str) -> list[str]:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "--name-only", *flags, f"{base}...HEAD"], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise UsageError(f"git diff failed: {result.stderr.strip()}")
    return [line for line in result.stdout.splitlines() if line]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise UsageError(f"cannot read {path}: {error}")


def touched_folders(all_changed: list[str]) -> list[str]:
    folders = set()
    for path in all_changed:
        if path.startswith(CHANGES) and path.count("/") >= 3:
            folder = path.split("/")[2]
            if folder not in LEGACY_FOLDERS and Path(CHANGES, folder).is_dir():
                folders.add(folder)
    return sorted(folders)


def spec_ids(spec: str) -> tuple[list[int], list[int]]:
    ids: list[int] = []
    in_requirements = False
    for line in spec.splitlines():
        if line.startswith("## "):
            in_requirements = line.strip().lower() == "## requirements"
        elif in_requirements:
            match = SPEC_ID.match(line)
            if match:
                ids.append(int(match.group(1)))
    duplicates = sorted({n for n in ids if ids.count(n) > 1})
    return ids, duplicates


def requirement_texts(spec: str) -> dict[int, str]:
    texts: dict[int, list[str]] = {}
    current = None
    in_requirements = False
    for line in spec.splitlines():
        if line.startswith("## "):
            in_requirements = line.strip().lower() == "## requirements"
            current = None
        elif in_requirements:
            match = SPEC_ID.match(line)
            if match:
                current = int(match.group(1))
                texts[current] = []
            if current is not None and line.strip():
                texts[current].append(line.strip())
    return {n: " ".join(lines) for n, lines in texts.items()}


def base_text(base: str, path: Path) -> str | None:
    result = subprocess.run(["git", "show", "--no-textconv", f"{base}:{path.as_posix()}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def merge_base(base: str) -> str:
    result = subprocess.run(["git", "merge-base", base, "HEAD"], capture_output=True, text=True)
    if result.returncode != 0:
        raise UsageError(f"git merge-base failed: {result.stderr.strip()}")
    return result.stdout.strip()


def ids_needing_tests(ids: list[int], accepted_plan: str | None, before: dict[int, str], now: dict[int, str]) -> set[int]:
    if accepted_plan is None or not before or before == now:
        return set(ids)
    changed = {n for n in ids if now.get(n) != before.get(n)}
    return changed | (section_ids(accepted_plan, "## later pr") & set(ids))


def plan_tokens(plan: str) -> set[int]:
    return {int(n) for n in TOKEN.findall(plan)}


def section_ids(plan: str, *headings: str) -> set[int]:
    ids: set[int] = set()
    in_section = False
    for line in plan.splitlines():
        if line.startswith("## "):
            in_section = line.strip().lower() in headings
        elif in_section:
            ids |= {int(n) for n in TOKEN.findall(line)}
    return ids


def test_names(text: str) -> list[tuple[str, set[int]]]:
    names = []
    for definition in DEFINITION.finditer(text):
        identifier = definition.group(1)
        parts = identifier.lower().split("_")
        if len(parts) > 1 and parts[0] == "test":
            cited = {int(p[1:]) for p in parts[1:] if re.fullmatch(r"r\d+", p)}
            names.append((identifier, cited))
    for match in TITLE_CALL.finditer(text):
        title = match.group(2)
        names.append((title, {int(n) for n in TOKEN.findall(title)}))
    return names


def added_lines(base: str, path: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", "diff", "-U0", "--no-ext-diff", "--no-textconv", "--text", f"{base}...HEAD",
         "--", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        raise UsageError(f"git diff failed: {result.stderr.strip()}")
    return "\n".join(line[1:] for line in result.stdout.splitlines() if line.startswith("+") and not line.startswith("+++"))


def cited_by_changed_tests(base: str, test_files: list[str]) -> list[tuple[int, str, str]]:
    cited = []
    for path in test_files:
        for name, ids in test_names(added_lines(base, path)):
            cited += [(n, name, path) for n in sorted(ids)]
    return cited


def headings(lines: list[str]) -> list[tuple[int, int, str] | None]:
    found: list[tuple[int, int, str] | None] = []
    fenced = False
    for i, line in enumerate(lines):
        if FENCE.match(line):
            fenced = not fenced
        heading = None if fenced else HEADING.match(line)
        found.append((i, len(heading.group(1)), heading.group(2).lower()) if heading else None)
    return found


def without_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def lines_before(text: str, title: str) -> list[str]:
    lines = without_comments(text).splitlines()
    return lines[: next((i for i, line in enumerate(lines) if (m := HEADING.match(line)) and m.group(2).lower() == title), len(lines))]


def section(text: str, title: str) -> list[str] | None:
    lines = without_comments(text).splitlines()
    marks = headings(lines)
    for mark in marks:
        if mark and mark[2] == title:
            start, level = mark[0], mark[1]
            end = next((m[0] for m in marks[start + 1 :] if m and m[1] <= level), len(lines))
            return lines[start + 1 : end]
    return None


def tests_in_span(span: str) -> list[tuple[str, set[int]]]:
    text = span.strip().strip("`").strip()
    if BARE_TEST.fullmatch(text):
        return [(text, {int(p[1:]) for p in text.lower().split("_")[1:] if re.fullmatch(r"r\d+", p)})]
    return test_names(text)


def _named_tests(lines: list[str]) -> dict[int, list[str]]:
    named: dict[int, list[str]] = {}
    for line in lines:
        for _, span in SPAN.findall(line):
            for name, cited in tests_in_span(span):
                for n in cited:
                    if name not in named.setdefault(n, []):
                        named[n].append(name)
    return named


def criterion_ids(item: re.Match | None) -> list[int]:
    criterion = CRITERION.match(item.group(2)) if item else None
    return [int(n) for n in TOKEN.findall(criterion.group(1))] if criterion else []


def _uncited_tests(lines: list[str]) -> list[tuple[str, list[int]]]:
    found: list[tuple[str, list[int]]] = []
    ids: list[int] = []
    depth = 0
    for line in lines:
        item = LIST_ITEM.match(line)
        owners = criterion_ids(item)
        if owners:
            ids, depth = owners, len(item.group(1))
        elif item and len(item.group(1)) <= depth:
            ids = []
        for _, span in SPAN.findall(line):
            if TEST_LIKE.search(span) and not any(cited for _, cited in tests_in_span(span)):
                qualified = QUALIFIED_TEST.fullmatch(span.strip())
                found.append((qualified.group(1) if qualified else span.strip(), ids))
    return found


def has_open_backtick(line: str) -> bool:
    return "\\`" in line or "`" in CODE_SPAN.sub("", line)


def without_code(line: str) -> str:
    return line if has_open_backtick(line) else CODE_SPAN.sub(lambda span: "_" * len(span.group()), line)


def read_mark(text: str) -> Mark | None:
    visible = without_code(text)
    match = MARK_BODY.fullmatch(visible)
    if not match or visible.count("Checked by:") != 1:
        return None
    mark = Mark(*(text[slice(*match.span(part))].strip() for part in (1, 2)))
    return mark if all(re.search(r"\w", part) for part in mark) else None


def shows_code_or_html(line: str) -> bool:
    return bool(CODE_FENCE.match(line) or HTML.search(without_code(line)))


def read_marks(spec: str) -> SpecMarks:
    criteria = section(spec, "acceptance criteria") or []
    beside_code = any(shows_code_or_html(line) for line in lines_before(spec, "acceptance criteria") + criteria)
    lines, problems, marks, seen = [], [], {}, set()
    for line in criteria:
        offset = without_code(line).find(MARK)
        lines.append(line[:offset] if offset >= 0 else line)
        if offset < 0:
            continue
        item = MARKED_ITEM.match(line)
        if beside_code:
            problems.append(f"a {MARK} mark cannot count with a code fence or HTML tag in Acceptance criteria or above it: {line.strip()}")
            continue
        if not item:
            problems.append(f"the mark belongs to no ID under Acceptance criteria, write it as `- R1: {MARK} …`: {line.strip()}")
            continue
        mark = None if has_open_backtick(line) else read_mark(line[offset + len(MARK):].rstrip())
        for n in (int(n) for n in TOKEN.findall(item.group(1))):
            if n in seen:
                problems.append(f"R{n} has more than one {MARK} mark")
                marks.pop(n, None)
            elif not mark:
                problems.append(f"R{n} needs a whole mark on one line: {MARK} <reason>. Checked by: <how>. Its backticks come in pairs, none escaped")
            else:
                marks[n] = mark
            seen.add(n)
    if seen:
        tested = _named_tests(lines).keys() | {n for _, owners in _uncited_tests(lines) for n in owners}
        for n in sorted(seen & tested):
            problems.append(f"R{n} has both a named test and a {MARK} mark")
            marks.pop(n, None)
    return SpecMarks(marks, problems, lines)


def named_tests(spec: str) -> dict[int, list[str]]:
    return _named_tests(read_marks(spec).test_lines)


def tests_without_id(spec: str) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for name, ids in _uncited_tests(read_marks(spec).test_lines):
        for n in ids:
            found.setdefault(n, []).append(name)
    return found


def new_spec_problems(prefix: str, spec: str, ids: list[int]) -> list[str]:
    marks, faults, lines = read_marks(spec)
    problems = [f"{prefix} {fault}" for fault in faults]
    rewrites = section(spec, "tests this change rewrites")
    if rewrites is None or not any(line.strip() for line in rewrites):
        problems.append(f"{prefix} spec.md has no '## Tests this change rewrites' section with a line (write '- none')")
    if section(spec, "acceptance criteria") is None:
        return problems + [f"{prefix} spec.md has no '## Acceptance criteria' section naming a test per requirement"]
    named = _named_tests(lines)
    problems += [f"{prefix} R{n} has no test named in backticks under Acceptance criteria"
                 for n in ids if n not in named and n not in marks]
    problems += [f"{prefix} the test {name} under Acceptance criteria belongs to no ID: start its list item with one, as `- R1:`"
                 for name, owners in _uncited_tests(lines) if not owners]
    return problems


def check_folder(folder: str, tests: list[tuple[int, str, str]] | None, base: str) -> list[str]:
    prefix = f"ids check: {folder}:"
    spec_path, plan_path = Path(CHANGES, folder, "spec.md"), Path(CHANGES, folder, "plan.md")
    spec_exists, plan_exists = spec_path.exists(), plan_path.exists()
    if not spec_exists and not plan_exists:
        return []
    if not spec_exists:
        return [f"{prefix} plan.md has no spec.md next to it"]
    spec = read(spec_path)
    ids, duplicates = spec_ids(spec)
    if not ids:
        return [f"{prefix} spec.md has no ID under ## Requirements"]
    accepted_spec = base_text(base, spec_path)
    marks, faults, _ = read_marks(spec)
    problems = (new_spec_problems(prefix, spec, ids) if accepted_spec is None
                else [f"{prefix} {fault}" for fault in faults])
    before, now = requirement_texts(accepted_spec or ""), requirement_texts(spec)
    accepted_marks = read_marks(accepted_spec or "").marks
    if tests is not None:
        changed_marks = {n for n, mark in marks.items() if accepted_marks.get(n) != mark or before.get(n) != now.get(n)}
        problems += [f"{prefix} R{n} has a new or changed {MARK} mark or requirement; "
                     "merge the spec in a PR of its own first" for n in sorted(changed_marks)]
    if not plan_exists:
        return problems
    problems += [f"{prefix} R{n} appears twice in spec.md" for n in duplicates]
    plan = read(plan_path)
    in_plan = plan_tokens(plan)
    problems += [f"{prefix} R{n} is in spec.md but not in plan.md" for n in sorted(set(ids) - in_plan)]
    problems += [f"{prefix} R{n} is in plan.md but spec.md has no R{n}" for n in sorted(in_plan - set(ids))]
    if tests is not None:
        cited = {n for n, _, _ in tests}
        other = section_ids(plan, "## later pr", "## earlier pr")
        required = ids_needing_tests(ids, base_text(base, plan_path), before, now) | (accepted_marks.keys() & set(ids))
        problems += [f"{prefix} R{n} is not cited by any changed test name"
                     for n in sorted(required - cited - other - marks.keys())]
        problems += [
            f"{prefix} R{n} is cited by {name} ({path}) but spec.md has no R{n}"
            for n, name, path in tests
            if n not in ids
        ]
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: ids_check.py <base-ref>", file=sys.stderr)
        return 2
    try:
        all_changed = git_names(argv[1])
        kept = git_names(argv[1], "--diff-filter=ACMR")
        folders = touched_folders(all_changed)
        fork = merge_base(argv[1])
        tests = None
        if any(not path.startswith("docs/") for path in all_changed):
            tests = cited_by_changed_tests(argv[1], [p for p in kept if TEST_FILE.search(p)])
        problems = [line for folder in folders for line in check_folder(folder, tests, fork)]
    except UsageError as error:
        print(f"ids check: {error}", file=sys.stderr)
        return 2
    for line in problems:
        print(line)
    if problems:
        print(f"ids check: {len(problems)} problem(s) in {len(folders)} change folder(s)")
        return 1
    print(f"ids check: {len(folders)} change folder(s) checked, all consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
