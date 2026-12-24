from __future__ import annotations  # WORKAROUND: CI and macOS hooks may run python3 3.9; drop with 3.9 support

import ast
import io
import re
import subprocess
import sys
import tokenize

KINDS = {".py": "python", ".sh": "shell", ".yml": "yaml", ".yaml": "yaml", ".js": "script", ".ts": "script"}
ALLOWED = (
    "WORKAROUND:",
    "SECURITY:",
    "noqa",
    "type:",
    "pylint:",
    "ruff:",
    "mypy:",
    "pyright:",
    "nosec",
    "isort:",
    "fmt:",
    "pragma",
    "shellcheck",
    "yamllint",
    "eslint",
    "@ts-",
    "prettier-ignore",
    "istanbul",
    "SPDX-License-Identifier",
    "Copyright",
)
ALLOWED_START = re.compile("|".join(re.escape(token) + (r"\b" if token[-1].isalnum() else "") for token in ALLOWED))
BLOCK_STARTERS = ("WORKAROUND:", "SECURITY:")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")
BLOCK_SCALAR = re.compile(r"^(\s*(?:-\s+)?)([\w.-]+):\s*[|>][-+0-9]*\s*$")


class UsageError(Exception):
    pass


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=off", *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if result.returncode != 0:
        raise UsageError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def added_lines(base: str) -> dict[str, set[int]]:
    added: dict[str, set[int]] = {}
    path = None
    in_header = False
    diff = git(
        "diff", "-U0", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "--src-prefix=a/", "--dst-prefix=b/",
        "--diff-filter=AMR", f"{base}...HEAD",
    )
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path, in_header = None, True
            continue
        if in_header and line.startswith("+++ "):
            path = header_path(line[4:])
            if kind_of(path) is not None:
                added.setdefault(path, set())
            continue
        if line.startswith("@@"):
            in_header = False
        hunk = HUNK.match(line)
        if hunk and path in added:
            start, count = int(hunk.group(1)), int(hunk.group(2) or "1")
            added[path].update(range(start, start + count))
    return added


def header_path(name: str) -> str:
    name = name.rstrip("\t")
    if name.startswith('"'):
        raise UsageError(f"cannot read the quoted path {name}; rename it without tabs, quotes or backslashes")
    return name[2:] if name.startswith("b/") else name


def kind_of(path: str) -> str | None:
    for suffix, kind in KINDS.items():
        if path.endswith(suffix):
            return kind
    return None


def comment_text(source: str) -> str:
    return source.strip().lstrip("#/*").strip()


def allowed(text: str) -> bool:
    return ALLOWED_START.match(text) is not None


def marker_comments(lines: list[str], markers: tuple[str, ...]) -> dict[int, str]:
    return {n: line for n, line in enumerate(lines, 1) if line.lstrip().startswith(markers)}


def yaml_comments(lines: list[str]) -> dict[int, str]:
    found: dict[int, str] = {}
    block: tuple[int, bool] | None = None
    for n, line in enumerate(lines, 1):
        stripped = line.strip()
        if block is not None:
            if not stripped:
                continue
            if len(line) - len(line.lstrip()) > block[0]:
                if block[1] and stripped.startswith("#"):
                    found[n] = line
                continue
            block = None
        if stripped.startswith("#"):
            found[n] = line
            continue
        scalar = BLOCK_SCALAR.match(line)
        if scalar:
            block = (len(scalar.group(1)), scalar.group(2) == "run")
    return found


def python_findings(lines: list[str], text: str) -> tuple[dict[int, str], dict[int, str]] | None:
    try:
        tree = ast.parse(text)
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return None
    comments = {
        token.start[0]: lines[token.start[0] - 1]
        for token in tokens
        if token.type == tokenize.COMMENT and not token.line[: token.start[1]].strip()
    }
    docstrings: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings[first.lineno] = first.value.value.strip()
    return comments, docstrings


def block_start(comments: dict[int, str], line: int) -> int:
    while line - 1 in comments:
        line -= 1
    return line


def judge(path: str, text: str, added: set[int]) -> list[str]:
    lines = text.split("\n")
    kind = kind_of(path)
    docstrings: dict[int, str] = {}
    parsed = python_findings(lines, text) if kind == "python" else None
    if parsed is not None:
        comments, docstrings = parsed
    elif kind == "yaml":
        comments = yaml_comments(lines)
    elif kind == "script":
        comments = marker_comments(lines, ("//", "/*"))
    else:
        comments = marker_comments(lines, ("#",))
    bad: dict[int, str] = {}
    for n, source in comments.items():
        if n not in added or (n == 1 and source.startswith("#!")) or allowed(comment_text(source)):
            continue
        if comment_text(comments[block_start(comments, n)]).startswith(BLOCK_STARTERS):
            continue
        bad[n] = source
    for n, doc in docstrings.items():
        if n in added and not allowed(doc):
            bad[n] = lines[n - 1]
    return [f"{path}:{n}: {bad[n].strip()}" for n in sorted(bad)]


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: comment_check.py <base-ref>", file=sys.stderr)
        return 2
    try:
        added = added_lines(argv[1])
        problems = [line for path in sorted(added) for line in judge(path, git("show", "--no-textconv", f"HEAD:{path}"), added[path])]
    except UsageError as error:
        print(f"comment check: {error}", file=sys.stderr)
        return 2
    for line in problems:
        print(line)
    if problems:
        print(
            f"comment check: {len(problems)} added explaining comment(s); "
            "start each with WORKAROUND: or SECURITY:, or delete it (engineering/design.md)"
        )
        return 1
    print(f"comment check: {len(added)} file(s) checked, no added explaining comments")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
