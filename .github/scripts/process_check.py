from __future__ import annotations  # WORKAROUND: CI and macOS hooks may run python3 3.9; drop with 3.9 support

import json
import re
import subprocess
import sys

ARTIFACT = re.compile(r"^docs/changes/[^/]+/(?:intent|spec)\.md$")
REFS = re.compile(r"\bRefs\s+#(\d+)\b", re.IGNORECASE)
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+#\d+", re.IGNORECASE)
QUESTION = re.compile(r"^\s*[-*]\s+Q(\d+)\b")
ASKED = re.compile(r"^\s*\*\*Q(\d+) for the owner:\*\*")
PR_URL = re.compile(r"github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/\d+")
BOARD = "Backlog"
CANNOT_CHECK = 3


class CheckError(Exception):
    pass


def gh(*args: str) -> str:
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise CheckError(f"gh {' '.join(args[:3])} failed: {(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


def gh_json(*args: str) -> dict:
    try:
        return json.loads(gh(*args))
    except ValueError as error:
        raise CheckError(f"gh {' '.join(args[:3])} returned no JSON: {error}")


def open_questions(text: str) -> list[int]:
    ids: list[int] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip().lower() == "## open questions"
        elif inside and (match := QUESTION.match(line)):
            ids.append(int(match.group(1)))
    return sorted(set(ids))


def misses(pr: str, repo: str | None) -> list[str] | None:
    where = ["--repo", repo] if repo else []
    view = gh_json("pr", "view", pr, *where, "--json", "body,files,comments,url,headRefOid")
    artifacts = [f["path"] for f in view.get("files", []) if ARTIFACT.match(f.get("path", ""))]
    if not artifacts:
        return None
    repo = repo or PR_URL.search(view.get("url", ""))["repo"]
    body = view.get("body") or ""
    found: list[str] = []

    refs = REFS.findall(body)
    if not refs:
        found.append("PR body has no `Refs #<issue>`")
    if CLOSING.search(body):
        found.append("PR body closes an issue (`Closes`/`Fixes`/`Resolves`); use `Refs #<issue>`")
    for number in refs[:1]:
        issue = gh_json("issue", "view", number, "--repo", repo, "--json", "state,projectItems")
        if issue.get("state") != "OPEN":
            found.append(f"issue #{number} is not open")
        if not any(item.get("title") == BOARD for item in issue.get("projectItems") or []):
            found.append(f"issue #{number} is not on the {BOARD} board")

    asked = {int(m.group(1)) for c in view.get("comments", []) if (m := ASKED.match(c.get("body") or ""))}
    for path in artifacts:
        text = gh("api", "-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/{path}?ref={view['headRefOid']}")
        for qid in open_questions(text):
            if qid not in asked:
                found.append(f"Q{qid} of {path} has no `**Q{qid} for the owner:**` PR comment")
    return found


def main(argv: list[str]) -> int:
    args = argv[1:]
    repo = None
    if "--repo" in args:
        at = args.index("--repo")
        repo = args[at + 1] if at + 1 < len(args) else None
        args = args[:at] + args[at + 2:]
    if len(args) != 1 or ("--repo" in argv and not repo):
        print("usage: process_check.py <pr> [--repo owner/name]", file=sys.stderr)
        return 2
    try:
        found = misses(args[0], repo)
    except CheckError as error:
        print(f"process check: cannot check PR {args[0]}: {error}")
        return CANNOT_CHECK
    if found is None:
        print("process check: no intent.md or spec.md in this PR, skipped")
        return 0
    for line in found:
        print(f"process check: {line}")
    if not found:
        print("process check: Refs, board and questions are in order")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
