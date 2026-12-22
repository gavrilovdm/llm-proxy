from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

PLAN = re.compile(r"^docs/changes/[^/]+/plan\.md$")
STATUS = re.compile(r"^(?:- )?\**Status:?\**:?\s*(\w+)", re.M | re.I)
VERDICT = re.compile(r"^Verdict:\s*(approve-for-merge|changes-needed)\s+([0-9a-f]{7,40})\s*$", re.M)
CLAIM = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)", re.I)
FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.M | re.S)
CARD = "<!-- role-card -->"
DATA = re.compile(r"<!-- role-data (\{.*\}) -->", re.S)
CONTEXT = "release-gate"
OWN_WORKFLOW = "Roles"
PLAN_CHECK = "Plan check"
GREEN = {"SUCCESS", "SKIPPED", "NEUTRAL"}
DEFAULT_LIMIT = 3
ANALYSE_LABEL = "role:analyse"

STAGES = ("intent", "spec", "plan", "code", "review", "release")
ROLES = ("planner", "implementer", "reviewer", "analyst")
OWNER_FAILURE = ("owner", "open the run link; re-add the label to retry")
OWNER_LIMIT = ("owner", "read the analysis, then add `role:more` or finish by hand")
NEXT_STEP = {
    ("planner", "success", None): ("owner", "answer the questions in the PR, or merge it"),
    ("implementer", "success", None): ("reviewer", "the review runs on the push"),
    ("reviewer", "success", "approve-for-merge"): ("owner", "merge, or on a PR that holds only plan.md approve it with `role:implement`"),
    ("reviewer", "success", "changes-needed"): (
        "owner", 'add `role:implement` again, or answer under "Owner decision needed"'),
    ("analyst", "success", None): OWNER_LIMIT,
}


class GhError(RuntimeError):
    pass


def run_gh(*args):
    res = subprocess.run(["gh", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise GhError(res.stderr.strip() or f"gh {' '.join(args[:2])} exited {res.returncode}")
    return res.stdout


@dataclass(frozen=True)
class Gate:
    name: str
    ok: bool
    detail: str


def _login(name):
    return (name or "").lower().removesuffix("[bot]")


def _artifact_status(gh, path):
    try:
        text = gh("api", f"repos/{{owner}}/{{repo}}/contents/{path}", "-H", "Accept: application/vnd.github.raw")
    except GhError:
        return None
    m = STATUS.search(text)
    return m.group(1).lower() if m else ""


def _artifacts_gate(gh, view):
    folders = sorted({f["path"].rsplit("/", 1)[0] for f in view["files"] if PLAN.match(f["path"])})
    unaccepted = []
    for folder in folders:
        for name in ("intent.md", "spec.md"):
            status = _artifact_status(gh, f"{folder}/{name}")
            if status != "accepted":
                unaccepted.append(f"{folder}/{name}: {status or 'missing'}")
    return Gate("artifacts accepted", not unaccepted, "; ".join(unaccepted) or "intent and spec accepted")


def _check_name(item):
    return item.get("context") if item.get("__typename") == "StatusContext" else item.get("name")


def _is_green(item):
    if item.get("__typename") == "StatusContext":
        return item.get("state") == "SUCCESS"
    return item.get("status") == "COMPLETED" and item.get("conclusion") in GREEN


def _latest_runs(items):
    by_check = {}
    for item in items:
        by_check.setdefault((item.get("workflowName"), _check_name(item)), []).append(item)
    latest = []
    for runs in by_check.values():
        unfinished = [r for r in runs if r.get("__typename") == "CheckRun" and r.get("status") != "COMPLETED"]
        latest.append(unfinished[0] if unfinished else max(runs, key=lambda r: r.get("completedAt") or ""))
    return latest


def _checks_gates(view):
    checks = _latest_runs(c for c in view["statusCheckRollup"]
                          if c.get("workflowName") != OWN_WORKFLOW and _check_name(c) != CONTEXT)
    plan_runs = [c for c in checks if c.get("workflowName") == PLAN_CHECK]
    plan_ok = bool(plan_runs) and all(_is_green(c) for c in plan_runs)
    others = [c for c in checks if c.get("workflowName") != PLAN_CHECK]
    red = [_check_name(c) for c in others if not _is_green(c)]
    return [
        Gate("plan check", plan_ok, "passed" if plan_ok else "missing or not green"),
        Gate("checks green", not red, "all green" if not red else "not green: " + ", ".join(red)),
    ]


def _by_reviewer(comment):
    # SECURITY: anyone may comment in a public repo; only a comment signed by the reviewer App is a verdict.
    app_id = os.environ.get("ROLE_REVIEWER_APP_ID")
    signed_by = (comment.get("performed_via_github_app") or {}).get("id")
    return bool(app_id) and _by_bot(comment) and str(signed_by) == app_id


def _view_with_verdicts(gh, number, fields):
    view = json.loads(gh("pr", "view", number, "--json", fields))
    view["comments"] = [
        {"author": {"login": c["user"]["login"]}, "body": c["body"], "createdAt": c["created_at"]}
        for c in _comments(gh, number) if _by_reviewer(c)
    ]
    return view


def _latest_verdict(view):
    authors = {_login(a.get("login")) for c in view["commits"] for a in c.get("authors", [])}
    latest = None
    for comment in view["comments"]:
        if _login(comment["author"]["login"]) in authors:
            continue
        found = VERDICT.findall(comment["body"])
        if found:
            latest = (comment["author"]["login"], *found[-1], comment.get("createdAt", ""))
    return latest


def verdict_is_current(gh, number):
    view = _view_with_verdicts(gh, number, "headRefOid,commits")
    latest = _latest_verdict(view)
    return latest is not None and view["headRefOid"].startswith(latest[2])


def _time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def review_needed(gh, number, since):
    view = _view_with_verdicts(gh, number, "headRefOid,commits")
    latest = _latest_verdict(view)
    if latest is None or not view["headRefOid"].startswith(latest[2]) or not latest[3]:
        return True, None
    return _time(latest[3]) <= _time(since), latest


INTENT_STATUS = re.compile(r"- \*\*Status:\*\* (?:draft|accepted)(?: \([^()]*\))?")
SPEC_STATUS = re.compile(r"Status: (?:draft|accepted)(?: \([^()]*\))?")
CARRY_PATH = re.compile(r"docs/changes/[^/]+/(intent|spec)\.md")
COMPARE_PAGE = 100


def status_only(file):
    path = CARRY_PATH.fullmatch(file.get("filename") or "")
    if path is None or file.get("status") != "modified" or not isinstance(file.get("patch"), str):
        return False
    form = INTENT_STATUS if path.group(1) == "intent" else SPEC_STATUS
    lines = file["patch"].removesuffix("\n").split("\n")
    if not lines[0].startswith("@@") or any(line.startswith("@@") for line in lines[1:]):
        return False
    body = [line for line in lines[1:] if line != "\\ No newline at end of file"]
    if any(not line.startswith((" ", "-", "+")) for line in body):
        return False
    changes = [(i, line) for i, line in enumerate(body) if line[0] in "-+"]
    if [line[0] for _, line in changes] != ["-", "+"] or changes[1][0] != changes[0][0] + 1:
        return False
    return all(form.fullmatch(line[1:]) and line[1:].isprintable() for _, line in changes)


def carry_verdict(gh, number, head):
    view = _view_with_verdicts(gh, number, "headRefOid,commits")
    if view["headRefOid"] != head:
        return None, f"the PR head is {view['headRefOid'][:7]}, not {head[:7]}"
    latest = _latest_verdict(view)
    if latest is None or latest[1] != "approve-for-merge":
        return None, "the latest verdict is not approve-for-merge"
    if head.startswith(latest[2]):
        return None, "the head already has that verdict"
    approved = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/commits/{latest[2]}"))["sha"]
    compare = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/compare/{approved}...{head}?per_page={COMPARE_PAGE}"))
    if compare.get("status") != "ahead":
        return None, f"{head[:7]} is not ahead of the approved {approved[:7]} ({compare.get('status')})"
    files = compare.get("files") or []
    if len(files) >= COMPARE_PAGE:
        return None, f"{len(files)} files changed since {approved[:7]}"
    other = [f.get("filename") for f in files if not status_only(f)]
    if other:
        return None, "more than Status lines changed: " + ", ".join(str(name) for name in other)
    return approved, ""


def _verdict_gate(view):
    latest = _latest_verdict(view)
    if latest is None:
        return Gate("review verdict", False, "no verdict from a reviewer who authored no commit")
    login, word, sha, _ = latest
    if not view["headRefOid"].startswith(sha):
        return Gate("review verdict", False, f"{login}'s verdict is for {sha}, head is {view['headRefOid'][:7]}")
    return Gate("review verdict", word == "approve-for-merge", f"{word} by {login}")


def evaluate(gh, number):
    view = _view_with_verdicts(gh, number, "files,headRefOid,commits,statusCheckRollup")
    return [_artifacts_gate(gh, view), *_checks_gates(view), _verdict_gate(view)]


def _set_status(gh, sha, state, description, run_url):
    args = ["api", f"repos/{{owner}}/{{repo}}/statuses/{sha}", "-f", f"state={state}",
            "-f", f"context={CONTEXT}", "-f", f"description={description[:140]}"]
    gh(*args, *(["-f", f"target_url={run_url}"] if run_url else []))


def gate(gh, number, run_url):
    try:
        sha = json.loads(gh("pr", "view", number, "--json", "headRefOid"))["headRefOid"]
        gates = evaluate(gh, number)
    except (GhError, KeyError, TypeError, ValueError) as e:
        print(f"release gate: cannot read the PR: {e!r}", file=sys.stderr)
        try:
            sha = json.loads(gh("pr", "view", number, "--json", "headRefOid"))["headRefOid"]
            _set_status(gh, sha, "error", "could not read the PR; merge stays blocked", run_url)
        except GhError:
            pass
        return 1
    failed = [g for g in gates if not g.ok]
    state = "failure" if failed else "success"
    description = f"{failed[0].name}: {failed[0].detail}" if failed else "all gates met"
    _set_status(gh, sha, state, description, run_url)
    lines = [f"- {'✅' if g.ok else '❌'} **{g.name}**: {g.detail}" for g in gates]
    body = "\n".join([f"Release gate for `{sha[:7]}`: **{state}**", "", *lines, "", f"Run: {run_url}", "", "Role: release"])
    print(body)
    try:
        gh("pr", "comment", number, "--edit-last", "--create-if-none", "--body", body)
    except GhError as e:
        print(f"release gate: could not write the gate comment: {e}", file=sys.stderr)
    return 1 if failed else 0


def _json_pages(text):
    decoder, items, i = json.JSONDecoder(), [], 0
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        page, i = decoder.raw_decode(text, i)
        items += page
    return items


def attempt_limit():
    try:
        return int(os.environ.get("ROLE_ATTEMPTS") or DEFAULT_LIMIT)
    except ValueError:
        print(f"ROLE_ATTEMPTS is not a number, using {DEFAULT_LIMIT}", file=sys.stderr)
        return DEFAULT_LIMIT


def _is_not_found(error):
    return "(HTTP 404)" in str(error)


def _get(gh, path):
    return json.loads(gh("api", f"repos/{{owner}}/{{repo}}/{path}"))


def _by_bot(comment):
    return (comment.get("user") or {}).get("type") == "Bot"


def _comments(gh, number):
    return _json_pages(gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{number}/comments?per_page=100"))


def stage_of(role, paths):
    if role == "reviewer":
        return "review"
    if role == "analyst":
        return None
    if role == "planner":
        return "spec" if any(re.match(r"^docs/changes/[^/]+/spec\.md$", p) for p in paths) else "intent"
    if role == "implementer":
        return "code" if any(not p.startswith("docs/changes/") for p in paths) else "plan"
    raise KeyError(role)


def stage_states(current):
    at = STAGES.index(current)
    return {s: "done" if i < at else "current" if i == at else "todo" for i, s in enumerate(STAGES)}


def next_step(role, outcome, verdict):
    if outcome == "limit-reached":
        return OWNER_LIMIT
    return NEXT_STEP.get((role, outcome, verdict if role == "reviewer" else None), OWNER_FAILURE)


def new_data(task, limit):
    return {
        "v": 1, "task": str(task), "prs": [], "limit": limit,
        "attempts": {r: 0 for r in ROLES}, "attempt_runs": {r: [] for r in ROLES}, "limit_reached": [], "told": [],
        "stages": {s: {"state": "todo", "url": ""} for s in STAGES},
        "waiting": {"who": "nobody", "why": "no role run yet"},
        "next": "the first role run finishes",
        "last_run": None,
        "models": {},
    }


def _models_line(used):
    parts = []
    for m in used:
        stopped = f" stopped: {m['reason']}" if m["reason"] else ""
        parts.append(f"{m['model']} ({m['effort']}){stopped}")
    return " → ".join(parts)


def run_models():
    output = os.environ.get("RUN_OUTPUT")
    if not output:
        return []
    sys.path.insert(0, str(Path(__file__).parent))
    import task_metrics
    safe = lambda text: re.sub(r"[<>`@]", "", text)[:200] if text else None
    return [{"model": m["model"], "effort": m["effort"], "reason": safe(m["reason"])} for m in task_metrics.role_models(Path(output))]


def render_card(data):
    stages = []
    for name in STAGES:
        item = data["stages"][name]
        link = f" ([link]({item['url']}))" if item["url"] else ""
        stages.append(f"- **{name}**: {item['state']}{link}")
    last = data["last_run"]
    models = [f"- {role}: {_models_line(used)}" for role, used in data["models"].items()]
    return "\n".join([
        CARD,
        f"**Task card** for #{data['task']}",
        "",
        *stages,
        "",
        f"Waiting for: {data['waiting']['who']}: {data['waiting']['why']}",
        f"Next: {data['next']}",
        "Attempts: " + ", ".join(f"{r} {data['attempts'][r]}/{data['limit']}" for r in ROLES
                                 if r != "analyst" or data["attempts"][r]),
        *([f"Latest run: {last['role']} {last['outcome']}, {last['url']}"] if last else []),
        *(["Models of the latest runs:", *models] if models else []),
        "",
        f"<!-- role-data {json.dumps(data, separators=(',', ':'))} -->",
    ])


def parse_data(body):
    found = DATA.search(body)
    if not found:
        return None
    try:
        data = json.loads(found.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    data.pop("runs", None)
    data.setdefault("limit", data.pop("cap", DEFAULT_LIMIT))
    for key, empty in (("attempts", 0), ("attempt_runs", None)):
        data.setdefault(key, {})
        for role in ROLES:
            data[key].setdefault(role, empty if empty is not None else [])
    data.setdefault("limit_reached", [])
    data.setdefault("told", [])
    data.setdefault("models", {})
    return data


@dataclass(frozen=True)
class Card:
    id: int
    data: Optional[dict]


@dataclass(frozen=True)
class Thread:
    number: str
    url: str
    is_pr: bool
    body: str


@dataclass(frozen=True)
class Resolution:
    task: str
    thread: Thread
    card: Optional[Card]


def _find_card(gh, number):
    for comment in _comments(gh, number):
        if comment["body"].lstrip().startswith(CARD) and _by_bot(comment):
            return Card(comment["id"], parse_data(comment["body"]))
    return None


def _read_thread(gh, number):
    try:
        pull = _get(gh, f"pulls/{number}")
    except GhError as e:
        if not _is_not_found(e):
            raise
        return Thread(str(number), _get(gh, f"issues/{number}")["html_url"], False, "")
    return Thread(str(number), pull["html_url"], True, pull.get("body") or "")


def _claimed_issue(body):
    unfenced = FENCE.sub("", body)
    quoted_out = "\n".join(line for line in unfenced.splitlines() if not line.lstrip().startswith(">"))
    found = CLAIM.search(quoted_out)
    return found.group(1) if found else None


def _refusal(gh, thread, issue):
    try:
        target = _get(gh, f"issues/{issue}")
    except GhError as e:
        if _is_not_found(e):
            return f"no issue #{issue}"
        raise
    if "pull_request" in target:
        return f"#{issue} is a PR"
    card = _find_card(gh, issue)
    if card is None:
        return f"no card on #{issue}"
    prs = (card.data or {}).get("prs", [])
    for other in prs:
        if str(other) != thread.number and _get(gh, f"pulls/{other}")["state"] == "open":
            return f"already claimed by PR #{other}"
    return None


def resolve_task(gh, number):
    thread = _read_thread(gh, number)
    task = thread.number
    issue = _claimed_issue(thread.body) if thread.is_pr else None
    if issue:
        reason = _refusal(gh, thread, issue)
        if reason:
            print(f"Closes #{issue} ignored: {reason}", file=sys.stderr)
        else:
            task = issue
    return Resolution(task, thread, _find_card(gh, task))


def _references(text):
    repo = re.escape(os.environ["GITHUB_REPOSITORY"])
    forms = rf"(?:(?<![\w/])#|\bGH-|\b{repo}#|\b{repo}/(?:issues|pull)/)(\d+)\b"
    return set(re.findall(forms, text or "", re.I))


def _thread_items(gh, number):
    try:
        issue = _get(gh, f"issues/{number}")
    except GhError as e:
        if _is_not_found(e):
            return []
        raise
    items = [issue, *_comments(gh, number)]
    if "pull_request" in issue:
        for kind in ("comments", "reviews"):
            items += _json_pages(gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{number}/{kind}?per_page=100"))
    return items


def outsiders(gh, number, owner):
    items = _thread_items(gh, number)
    linked = {n for i in items for n in _references(i.get("body"))} - {str(number)}
    for other in sorted(linked, key=int):
        items += _thread_items(gh, other)
    return sorted({(i.get("user") or {}).get("login") or "a deleted account" for i in items
                   if not _by_bot(i) and _login((i.get("user") or {}).get("login")) != _login(owner)})


def attempts_used(gh, role, number):
    card = resolve_task(gh, number).card
    return card.data["attempts"][role] if card and card.data else 0


def under_limit(gh, role, number, limit):
    return limit > 0 and attempts_used(gh, role, number) < limit


def _latest_verdict_word(gh, thread):
    if not thread.is_pr:
        return None
    words = [m[0] for c in _comments(gh, thread.number) if _by_reviewer(c) for m in VERDICT.findall(c["body"])]
    return words[-1] if words else None


def _changed_paths(gh, thread):
    if not thread.is_pr:
        return []
    files = _json_pages(gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{thread.number}/files?per_page=100"))
    return [f["filename"] for f in files]


def _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt):
    thread = resolution.thread
    who, step = next_step(role, outcome, verdict)
    why = f"{role} run {outcome}" + (f", verdict {verdict}" if verdict else "")
    data["limit"] = limit
    data["waiting"], data["next"] = {"who": who, "why": why}, step
    data["last_run"] = {"role": role, "outcome": outcome, "url": run_url}
    if outcome == "limit-reached":
        if role not in data["limit_reached"]:
            data["limit_reached"].append(role)
        return
    models = run_models()
    if models:
        data["models"][role] = models
    if attempt:
        data["attempts"][role] += 1
        data["attempt_runs"][role].append(run_url)
    if stage is None:
        return
    data["stages"][stage]["url"] = thread.url
    for name, state in stage_states(stage).items():
        data["stages"][name]["state"] = state
    if resolution.task != thread.number and int(thread.number) not in data["prs"]:
        data["prs"].append(int(thread.number))


def _limit_notice(role, data):
    runs = data["attempt_runs"][role]
    return "\n".join([
        f"**Summary:** the {role} used {data['attempts'][role]}/{data['limit']} attempts on this task and stops here.",
        "Needed from the owner: read the analysis, then add `role:more` to let it continue, or finish by hand.",
        "Changed: none",
        "Next: " + ("none: the analyst itself reached its limit, so no new analysis starts." if role == "analyst"
                    else "the analyst explains where the attempts went."),
        "",
        *[f"- {url}" for url in runs],
    ])


def _tell_owner(gh, task, role, data):
    if role in data["told"]:
        return
    gh("api", f"repos/{{owner}}/{{repo}}/issues/{task}/comments", "-f", f"body={_limit_notice(role, data)}")
    data["told"].append(role)
    if role != "analyst":
        try:
            gh("api", f"repos/{{owner}}/{{repo}}/issues/{task}/labels", "-f", f"labels[]={ANALYSE_LABEL}")
        except GhError as e:
            print(f"card: the analysis was not started on #{task}: {e}", file=sys.stderr)


def card(gh, role, number, run_url, outcome, limit, attempt=False):
    resolution = resolve_task(gh, number)
    existing = resolution.card
    data = existing.data if existing and existing.data else None
    if existing and data is None:
        print(f"card: the data of the card on #{resolution.task} is malformed, rebuilding it from this run", file=sys.stderr)
    data = data or new_data(resolution.task, limit)
    thread = resolution.thread
    stage = stage_of(role, _changed_paths(gh, thread)) if outcome != "limit-reached" else None
    verdict = _latest_verdict_word(gh, thread) if role == "reviewer" and outcome == "success" else None
    _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt)
    if outcome == "limit-reached":
        _tell_owner(gh, resolution.task, role, data)
    path = f"repos/{{owner}}/{{repo}}/issues"
    if existing:
        try:
            gh("api", "-X", "PATCH", f"{path}/comments/{existing.id}", "-f", f"body={render_card(data)}")
            return
        except GhError as e:
            if not _is_not_found(e):
                raise
            print(f"card: the card on #{resolution.task} was deleted, recreating it from this run alone", file=sys.stderr)
            data = new_data(resolution.task, limit)
            _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt)
    gh("api", f"{path}/{resolution.task}/comments", "-f", f"body={render_card(data)}")


def open_card(gh, number, limit):
    resolution = resolve_task(gh, number)
    if resolution.thread.is_pr or resolution.card:
        return
    gh("api", f"repos/{{owner}}/{{repo}}/issues/{resolution.task}/comments", "-f",
       f"body={render_card(new_data(resolution.task, limit))}")


def more(gh, number):
    resolution = resolve_task(gh, number)
    existing = resolution.card
    if not existing or not existing.data:
        return
    data = existing.data
    for role in data["limit_reached"]:
        data["attempts"][role], data["attempt_runs"][role] = 0, []
    data["limit_reached"], data["told"] = [], []
    data["waiting"], data["next"] = {"who": "nobody", "why": "the owner allowed more attempts"}, "the next role run"
    gh("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{existing.id}", "-f", f"body={render_card(data)}")


def main(argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("gate")
    g.add_argument("pr")
    g.add_argument("--run-url", default="")
    a = sub.add_parser("attempts")
    a.add_argument("role", choices=ROLES)
    a.add_argument("number")
    sub.add_parser("verdict-current").add_argument("pr")
    n = sub.add_parser("review-needed")
    n.add_argument("pr")
    n.add_argument("--since", required=True)
    v = sub.add_parser("carry-verdict")
    v.add_argument("pr")
    v.add_argument("--head", required=True)
    c = sub.add_parser("card")
    c.add_argument("role", choices=ROLES)
    c.add_argument("number")
    c.add_argument("--run-url", required=True)
    c.add_argument("--outcome", required=True)
    c.add_argument("--attempt", choices=("yes", "no"), default="no")
    sub.add_parser("trusted").add_argument("number")
    sub.add_parser("open-card").add_argument("number")
    sub.add_parser("more").add_argument("number")
    args = parser.parse_args(argv[1:])

    if args.command == "gate":
        return gate(run_gh, args.pr, args.run_url)
    if args.command == "trusted":
        try:
            found = outsiders(run_gh, args.number, os.environ["GITHUB_REPOSITORY_OWNER"])
        except (GhError, KeyError, TypeError, ValueError) as e:
            print(f"trusted: cannot read the thread, the run stops: {e!r}", file=sys.stderr)
            return 1
        print(", ".join(found))
        return 1 if found else 0
    if args.command == "attempts":
        limit = attempt_limit()
        try:
            ok = under_limit(run_gh, args.role, args.number, limit)
        except (GhError, KeyError, TypeError, ValueError) as e:
            print(f"attempts: cannot read the count, the run goes ahead: {e!r}", file=sys.stderr)
            return 0
        print(f"{args.role} attempts on #{args.number} are {'under' if ok else 'at'} the limit of {limit}")
        return 0 if ok else 1
    if args.command == "verdict-current":
        current = verdict_is_current(run_gh, args.pr)
        print(f"#{args.pr} {'has' if current else 'has no'} reviewer verdict for its head")
        return 0 if current else 1
    if args.command == "review-needed":
        try:
            needed, latest = review_needed(run_gh, args.pr, args.since)
        except Exception as e:  # noqa: BLE001
            # SECURITY: exit 1 skips the review, so any failure here must exit 0 and let the review run.
            print(f"review-needed: cannot read the PR, the review goes ahead: {e!r}", file=sys.stderr)
            return 0
        if needed:
            print(f"#{args.pr} needs a review: no reviewer verdict for its head posted after {args.since}")
            return 0
        login, word, sha, _ = latest
        print(f"#{args.pr} needs no review: {login} posted {word} {sha} after {args.since}")
        return 1
    if args.command == "carry-verdict":
        try:
            approved, why = carry_verdict(run_gh, args.pr, args.head)
        except Exception as e:  # noqa: BLE001
            approved, why = None, f"cannot read the PR or the compare: {e!r}"
        if approved is None:
            print(f"carry-verdict: no, the review runs: {why}", file=sys.stderr)
            return 1
        print(args.head)
        print(approved[:7])
        return 0
    try:
        if args.command == "card":
            card(run_gh, args.role, args.number, args.run_url, args.outcome, attempt_limit(), args.attempt == "yes")
        elif args.command == "more":
            more(run_gh, args.number)
        else:
            open_card(run_gh, args.number, attempt_limit())
    except (GhError, KeyError, TypeError, ValueError) as e:
        print(f"{args.command}: the card is not updated: {e!r}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
