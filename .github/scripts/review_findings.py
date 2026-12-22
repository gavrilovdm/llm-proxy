from __future__ import annotations

import json
import re
import subprocess
import sys

REVIEWERS = ("claude", "claude[bot]")
IMPORTANT_FIRST = re.compile(r"[*_\s]*important\b", re.I)
IMPORTANT_ANYWHERE = re.compile(r"\*\*important\b", re.I)
QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          path
          line
          comments(first: 1) { nodes { author { login } body originalCommit { oid } } }
        }
      }
    }
  }
}
"""


def open_findings(threads, head):
    found = []
    for thread in threads:
        first = (thread.get("comments", {}).get("nodes") or [None])[0]
        if thread.get("isResolved") or not first:
            continue
        author = (first.get("author") or {}).get("login", "")
        commit = (first.get("originalCommit") or {}).get("oid", "")
        if author in REVIEWERS and commit == head and IMPORTANT_FIRST.match(first["body"]):
            where = f"{thread.get('path')}:{thread.get('line') or 'outdated'}"
            found.append(f"{where}: {first['body'].splitlines()[0]}")
    return found


def top_level_findings(comments, since):
    return [f"PR comment: {c['body'].splitlines()[0]}" for c in comments
            if (c.get("user") or {}).get("login") in REVIEWERS and c["created_at"] >= since
            and IMPORTANT_ANYWHERE.search(c["body"])]


def _gh(*args):
    res = subprocess.run(["gh", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"gh {' '.join(args[:2])} failed")
    return res.stdout


def _threads(repo, number):
    owner, name = repo.split("/")
    after, threads = None, []
    while True:
        out = _gh("api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"repo={name}",
                  "-F", f"number={number}", *(["-f", f"after={after}"] if after else []))
        page = json.loads(out)["data"]["repository"]["pullRequest"]["reviewThreads"]
        threads += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return threads
        after = page["pageInfo"]["endCursor"]


def _comments(repo, number):
    out = _gh("api", "--paginate", f"repos/{repo}/issues/{number}/comments", "--jq", ".[] | {user, body, created_at}")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def main(argv, threads=_threads, comments=_comments):
    if len(argv) != 5:
        print("usage: review_findings.py <owner/repo> <pr-number> <head-sha> <review-started>", file=sys.stderr)
        return 2
    repo, number, head, since = argv[1], int(argv[2]), argv[3], argv[4]
    try:
        found = open_findings(threads(repo, number), head) + top_level_findings(comments(repo, number), since)
    except (RuntimeError, KeyError, ValueError, TypeError) as error:
        print(f"review findings: cannot read the review: {error}", file=sys.stderr)
        return 2
    for line in found:
        print(f"open Important finding: {line}")
    if found:
        print("Fix them and push. To reject an inline finding, resolve its thread and re-run only the findings job.")
        return 1
    print("review findings: no open Important finding on this head")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
