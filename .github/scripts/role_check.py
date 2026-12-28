from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from accepted import unaccepted_artifacts  # noqa: E402
from owner_paths import BUILT_IN, owner_files, owner_patterns, short_list  # noqa: E402
from required_checks import WrongList, read_required_checks  # noqa: E402
from small_fix import MAX_FILES, MAX_LINES, NAMED_PLAN, PLAN, SMALL_FIX, Change, size  # noqa: E402

VERDICT = re.compile(r"^Verdict:\s*(approve-for-merge|changes-needed)\s+([0-9a-f]{7,40})\s*$", re.M)
CLAIMS = (re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+#(\d+)\b", re.I),
          re.compile(r"\brefs:?\s+#(\d+)\b", re.I))
FENCE = re.compile(r"^ {0,3}(`{3,}(?=[^`\n]*$)|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[`~]*[ \t]*$|\Z)", re.M | re.S)
CARD = "<!-- role-card -->"
DATA = re.compile(r"<!-- role-data (\{.*\}) -->", re.S)
CONTEXT = "release-gate"
OWN_WORKFLOW = "Roles"
PLAN_CHECK = "Plan check"
KIT_CONFIG = ".claude/kit.json"
SUCCEEDED, CANCELLED, UNFINISHED, FAILED, NO_RUN = "succeeded", "cancelled", "not finished", "failed", "has no run"
CONCLUSIONS = {"SUCCESS": SUCCEEDED, "SKIPPED": "skipped", "NEUTRAL": "neutral", "CANCELLED": CANCELLED}
CONTEXT_STATES = {"SUCCESS": SUCCEEDED, "PENDING": UNFINISHED, "EXPECTED": UNFINISHED}
BLOCKING = {UNFINISHED, CANCELLED, FAILED}
STAGES_BEFORE_CODE = ("intent", "spec", "plan")
DEFAULT_LIMIT = 3
ANALYSE_LABEL = "role:analyse"

STAGES = ("intent", "spec", "plan", "code", "review", "release")
COUNTED_STAGES = ("intent", "spec", "plan", "code")
ARTIFACT = re.compile(r"^docs/changes/[^/]+/(intent|spec|plan)\.md$")
ROLES = ("planner", "implementer", "reviewer", "analyst")
OWNER_FAILURE = ("owner", "open the run link; re-add the label to retry")
OWNER_LIMIT = ("owner", "read the analysis, then add `role:more` or finish by hand")
OWNER_UNREAD = ("owner", "add the role's label again; if it repeats, open the run link")
NEXT_STEP = {
    ("planner", "success", None): ("owner", "answer the questions in the PR, or merge it"),
    ("implementer", "success", None): ("reviewer", "the review runs on the push"),
    ("reviewer", "success", "approve-for-merge"): (
        "owner", "the owner or the session that leads the task: merge, or on a PR that holds only plan.md add `role:implement`"),
    ("reviewer", "success", "changes-needed"): (
        "owner", "the owner or the session that leads the task: add `role:implement` again, or answer the findings in the PR"),
    ("analyst", "success", None): OWNER_LIMIT,
}

PASSING_ERROR = re.compile(r"i/o timeout|timeout awaiting|timed out|deadline exceeded|connection (?:reset|refused)|TLS handshake|"
                           r"\bEOF\b|broken pipe|stream error|GOAWAY|no such host|server misbehaving|network is unreachable|error connecting to|HTTP 5\d\d", re.I)
RETRY_PAUSES = (5, 15)


class GhError(RuntimeError):
    pass


def _creates_a_comment(args):
    return args[0] == "api" and "-f" in args and "-X" not in args and any(a.endswith("/comments") for a in args)


def run_gh(*args, binary=False):
    for pause in ((None,) if _creates_a_comment(args) else (*RETRY_PAUSES, None)):
        res = subprocess.run(["gh", *args], capture_output=True, text=not binary)
        if res.returncode == 0:
            return res.stdout
        error = res.stderr.decode(errors="replace") if binary else res.stderr
        if pause is None or not PASSING_ERROR.search(error):
            raise GhError(error.strip() or f"gh {' '.join(args[:2])} exited {res.returncode}")
        time.sleep(pause)


@dataclass(frozen=True)
class Gate:
    name: str
    ok: bool
    detail: str
    note: str = ""


def _login(name):
    return (name or "").lower().removesuffix("[bot]")


def change_of(file):
    return Change(file["filename"], file["sha"] or file["filename"], file["changes"], file["status"] == "removed")


def _changed_files(gh, number):
    return _json_pages(gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/pulls/{number}/files?per_page=100"))


def read_pull(gh, number):
    view = _view_with_verdicts(gh, number, "body,changedFiles,commits,headRefOid,statusCheckRollup")
    view["files"] = _changed_files(gh, number)
    view["changes"] = [change_of(file) for file in view["files"]]
    if len(view["changes"]) < view["changedFiles"]:
        raise ValueError(f"GitHub returned {len(view['changes'])} of {view['changedFiles']} changed files")
    return view


def _paths(view):
    return [change.path for change in view["changes"]]


def _content(gh, path, ref=None):
    at = f"?ref={ref}" if ref else ""
    try:
        return gh("api", f"repos/{{owner}}/{{repo}}/contents/{quote(path)}{at}", "-H", "Accept: application/vnd.github.raw")
    except GhError as e:
        if _is_not_found(e):
            return None
        raise


def _artifact_content(gh, path):
    try:
        return _content(gh, path)
    except GhError:
        return None


def _artifacts_gate(gh, view):
    unaccepted = unaccepted_artifacts(_paths(view), lambda path: _artifact_content(gh, path))
    return Gate("artifacts accepted", not unaccepted, "; ".join(unaccepted) or "intent and spec accepted")


def _check_name(item):
    return item.get("context") if item.get("__typename") == "StatusContext" else item.get("name")


def _plan_gate(gh, view):
    name, changes = "plan or small fix", view["changes"]
    if not any(change.is_code for change in changes):
        return Gate(name, True, "no code")
    count, lines = size(changes)
    measured = f"{count} code files and {lines} changed lines, tests and lockfiles aside"
    if any(PLAN.fullmatch(change.path) and not change.deleted for change in changes):
        return Gate(name, True, "plan.md in the PR", measured)
    body = view["body"] or ""
    for plan in sorted(set(NAMED_PLAN.findall(body))):
        if _content(gh, plan, view["headRefOid"]) is not None:
            return Gate(name, True, f"the PR's body names {plan}", measured)
    if count > MAX_FILES or lines > MAX_LINES:
        return Gate(name, False, f"no plan, and more than {MAX_FILES} code files or {MAX_LINES} changed lines", measured)
    if SMALL_FIX.search(body):
        return Gate(name, True, "small fix", measured)
    return Gate(name, False, "no plan.md in the PR or its body, and no line `Small fix: <reason>`", measured)


def _state(item):
    if item.get("__typename") == "StatusContext":
        return CONTEXT_STATES.get(item.get("state"), FAILED)
    return CONCLUSIONS.get(item.get("conclusion"), FAILED) if item.get("status") == "COMPLETED" else UNFINISHED


def _latest_runs(items):
    by_check = {}
    for item in items:
        by_check.setdefault((item.get("workflowName"), _check_name(item)), []).append(item)
    latest = []
    for runs in by_check.values():
        unfinished = [r for r in runs if r.get("__typename") == "CheckRun" and r.get("status") != "COMPLETED"]
        latest.append(unfinished[0] if unfinished else max(runs, key=lambda r: r.get("completedAt") or ""))
    return latest


def _label(workflow, check):
    return f"{check} ({workflow})" if workflow else check


def _with_states(states):
    return ", ".join(f"{_label(*key)} {state}" for key, state in states.items())


def _all_succeeded(name, states, note=""):
    unmet = {key: state for key, state in states.items() if state != SUCCEEDED}
    return Gate(name, not unmet, _with_states(unmet or states) or "none needed for these files", note)


@dataclass(frozen=True)
class Settings:
    values: Optional[dict]
    problem: str = ""


def read_settings(gh):
    text = _content(gh, KIT_CONFIG)
    if text is None:
        return Settings(None, f"no {KIT_CONFIG} on the default branch")
    try:
        config = json.loads(text)
    except ValueError:
        return Settings(None, f"{KIT_CONFIG} on the default branch is not JSON")
    settings = config.get("settings") if isinstance(config, dict) else None
    return Settings(settings if isinstance(settings, dict) else None)


def _listed_checks(settings):
    if settings.problem:
        raise WrongList(settings.problem)
    if settings.values is None or "required_checks" not in settings.values:
        raise WrongList(f"no settings.required_checks in {KIT_CONFIG} on the default branch: name the repo's checks there")
    return read_required_checks(settings.values["required_checks"])


def _owner_paths(settings):
    if settings.values is None:
        return BUILT_IN, []
    try:
        return owner_patterns(settings.values), []
    except WrongList as e:
        return BUILT_IN, [Gate("owner's files", False, f"{KIT_CONFIG} on the default branch: {e}")]


def _required_gate(listed, runs, paths):
    states = {(c.workflow, c.check): runs.get((c.workflow, c.check), NO_RUN) for c in listed if c.applies_to(paths)}
    unneeded = ", ".join(dict.fromkeys(_label(c.workflow, c.check) for c in listed if (c.workflow, c.check) not in states))
    gate = _all_succeeded("required checks", states, f"not needed for these files: {unneeded}" if unneeded else "")
    return gate, set(states)


def _checks_gates(settings, view):
    latest = _latest_runs(c for c in view["statusCheckRollup"]
                          if c.get("workflowName") != OWN_WORKFLOW and _check_name(c) != CONTEXT)
    runs = {(c.get("workflowName"), _check_name(c)): _state(c) for c in latest}
    plan_runs = {key: state for key, state in runs.items() if key[0] == PLAN_CHECK} or {(PLAN_CHECK, "plan"): NO_RUN}
    try:
        required, needed = _required_gate(_listed_checks(settings), runs, _paths(view))
    except WrongList as e:
        required, needed = Gate("required checks", False, str(e)), set()
    red = {key: state for key, state in runs.items() if state in BLOCKING and key not in needed and key[0] != PLAN_CHECK}
    return [
        _all_succeeded("plan check", plan_runs),
        required,
        Gate("checks green", not red, _with_states(red) or "no other check is red"),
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


@dataclass(frozen=True)
class Judgement:
    gates: list
    owner_files: list


def judge(gh, view):
    settings = read_settings(gh)
    patterns, wrong_form = _owner_paths(settings)
    gates = [_artifacts_gate(gh, view), _plan_gate(gh, view), *_checks_gates(settings, view), *wrong_form, _verdict_gate(view)]
    return Judgement(gates, owner_files(view["files"], patterns))


def evaluate(gh, number):
    return judge(gh, read_pull(gh, number)).gates


def _description(stage, failed, waits):
    if failed:
        return f"{stage}: {failed[0].name}: {failed[0].detail}"
    return (f"{stage}: all gates met" + (", no code yet" if stage in STAGES_BEFORE_CODE else "")
            + (", waits for the owner" if waits else ""))


def _gate_line(gate):
    return f"- {'✅' if gate.ok else '❌'} **{gate.name}**: {gate.detail}" + (f"; {gate.note}" if gate.note else "")


def _set_status(gh, sha, state, description, run_url):
    args = ["api", f"repos/{{owner}}/{{repo}}/statuses/{sha}", "-f", f"state={state}",
            "-f", f"context={CONTEXT}", "-f", f"description={description[:140]}"]
    gh(*args, *(["-f", f"target_url={run_url}"] if run_url else []))


def gate(gh, number, run_url):
    try:
        sha = json.loads(gh("pr", "view", number, "--json", "headRefOid"))["headRefOid"]
        view = read_pull(gh, number)
        judgement = judge(gh, view)
    except (GhError, KeyError, TypeError, ValueError) as e:
        print(f"release gate: cannot read the PR: {e!r}", file=sys.stderr)
        try:
            sha = json.loads(gh("pr", "view", number, "--json", "headRefOid"))["headRefOid"]
            _set_status(gh, sha, "error", "could not read the PR; merge stays blocked", run_url)
        except GhError:
            pass
        return 1
    failed = [g for g in judgement.gates if not g.ok]
    state = "failure" if failed else "success"
    stage = work_stage(_paths(view)) or "docs"
    _set_status(gh, sha, state, _description(stage, failed, judgement.owner_files), run_url)
    waits = [f"This PR waits for the owner. The owner's files in it: {short_list(judgement.owner_files)}", ""] if judgement.owner_files else []
    body = "\n".join([f"Release gate for `{sha[:7]}`, stage **{stage}**: **{state}**", "", *map(_gate_line, judgement.gates), "", *waits, f"Run: {run_url}", "", "Role: release"])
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


def _is_no_issue(error):
    return _is_not_found(error) or "(HTTP 410)" in str(error)


def _get(gh, path):
    return json.loads(gh("api", f"repos/{{owner}}/{{repo}}/{path}"))


def _by_bot(comment):
    return (comment.get("user") or {}).get("type") == "Bot"


def _comments(gh, number):
    return _json_pages(gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{number}/comments?per_page=100"))


def work_stage(paths):
    if any(not p.startswith("docs/changes/") for p in paths):
        return "code"
    artifacts = [m.group(1) for m in map(ARTIFACT.match, paths) if m]
    return max(artifacts, key=COUNTED_STAGES.index, default=None)


def stage_of(role, paths):
    if role not in ROLES:
        raise KeyError(role)
    if role == "analyst":
        return None
    stage = work_stage(paths)
    return "review" if role == "reviewer" and stage == "code" else stage


def stage_states(current):
    at = STAGES.index(current)
    return {s: "done" if i < at else "current" if i == at else "todo" for i, s in enumerate(STAGES)}


def next_step(role, outcome, verdict):
    if outcome == "limit-reached":
        return OWNER_LIMIT
    if outcome == "count-unread":
        return OWNER_UNREAD
    return NEXT_STEP.get((role, outcome, verdict if role == "reviewer" else None), OWNER_FAILURE)


def no_attempts():
    return {"attempts": {r: 0 for r in ROLES}, "attempt_runs": {r: [] for r in ROLES}, "limit_reached": [], "told": []}


def enter_stage(data, work):
    if work is None:
        return
    if data["counted"] is None:
        data["counted"] = work
    elif COUNTED_STAGES.index(work) > COUNTED_STAGES.index(data["counted"]):
        data.update(no_attempts(), counted=work)


def new_data(task, limit):
    return {
        "v": 1, "task": str(task), "prs": [], "limit": limit, "counted": None, **no_attempts(),
        "stages": {s: {"state": "todo", "url": ""} for s in STAGES},
        "waiting": {"who": "nobody", "why": "no role run yet"},
        "next": "the first role run finishes",
        "last_run": None,
        "models": {},
        "requirements": None,
    }


NO_PERMANENT_TEST = "no permanent test"
NO_REQUIREMENTS = {"pr": 0, "commit": "", "url": "", "proved": 0, "total": 0, "left": [], "added": [], "untested": []}


def shown_id(file, folder, requirement_id):
    return f"{requirement_id} ({folder['folder'].rsplit('/', 1)[-1]})" if len(file["folders"]) > 1 else requirement_id


def requirements_entry(file):
    found = [(folder, item) for folder in file["folders"] for item in folder["requirements"]]
    untested = [shown_id(file, folder, item["id"]) for folder, item in found if item["status"] == NO_PERMANENT_TEST]
    left = [shown_id(file, folder, item["id"]) for folder, item in found if item["status"] not in ("proved", NO_PERMANENT_TEST)]
    total = len(found) - len(untested)
    return {"pr": file["pr"], "commit": file["commit"], "url": file["run_url"], "proved": total - len(left),
            "total": total, "left": left, "untested": untested,
            "added": [shown_id(file, folder, added) for folder in file["folders"] for added in folder["added"]]}


def _requirements_line(entry):
    untested = f", {NO_PERMANENT_TEST}: {', '.join(entry['untested'])}" if entry.get("untested") else ""
    left = f", left: {', '.join(entry['left'])}" if entry["left"] else ""
    added = f", added, not accepted yet: {', '.join(entry['added'])}" if entry["added"] else ""
    return (f"Requirements: {entry['proved']} of {entry['total']} proved at {entry['commit'][:7]}{untested}{left}{added} "
            f"([file]({entry['url']}))")


def _models_line(used):
    parts = []
    for m in used:
        stopped = f" stopped: {m['reason']}" if m["reason"] else ""
        if not m["model"]:
            parts.append(f"no model: {m.get('why') or 'no reason given'}")
            continue
        unknown = ", cost unknown" if m.get("cost_unknown") else ""
        parts.append(f"{m['model']} ({m['effort']}{unknown}){stopped}")
    return " → ".join(parts)


def run_models():
    output = os.environ.get("RUN_OUTPUT")
    if not output:
        return []
    import task_metrics
    safe = lambda text: re.sub(r"[<>`@]", "", text)[:200] if text else None
    return [{"model": m["model"], "effort": m["effort"], "reason": safe(m["reason"]),
             **({"why": safe(m.get("route_reason") or m.get("failure_reason"))} if not m["model"] else {}),
             **({"cost_unknown": True} if m.get("cost_usd", 0) is None else {})}
            for m in task_metrics.role_models(Path(output))]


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
                                 if r != "analyst" or data["attempts"][r])
        + (f" (stage: {data['counted']})" if data["counted"] else ""),
        *([f"Latest run: {last['role']} {last['outcome']}, {last['url']}"] if last else []),
        *([_requirements_line(data["requirements"])] if data["requirements"] else []),
        *(["Models of the latest runs:", *models] if models else []),
        "",
        f"<!-- role-data {json.dumps(data, separators=(',', ':'))} -->",
    ])


def _has_shape(value, model):
    if isinstance(model, dict):
        return isinstance(value, dict) and all(k in value and _has_shape(value[k], m) for k, m in model.items())
    return model is None or isinstance(value, type(model))


def _is_requirements_entry(value):
    return _has_shape(value, NO_REQUIREMENTS) and all(isinstance(shown, str)
        for key in ("left", "added", "untested") for shown in value[key])


def _is_model_entry(value):
    return (_has_shape(value, {"model": None, "effort": None, "reason": None})
            and all(value[key] is None or isinstance(value[key], str) for key in ("model", "effort")))


def _is_sound(data):
    return (_has_shape(data, new_data("", DEFAULT_LIMIT)) and data["counted"] in (None, *COUNTED_STAGES)
            and all(role in ROLES for role in data["limit_reached"])
            and all(isinstance(used, list) and all(_is_model_entry(m) for m in used)
                    for used in data["models"].values())
            and (data["requirements"] is None or _is_requirements_entry(data["requirements"])))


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
    for key, empty in {**no_attempts(), "models": {}, "counted": None, "requirements": None}.items():
        data.setdefault(key, empty)
        if isinstance(empty, dict) and isinstance(data[key], dict):
            data[key] = {**empty, **data[key]}
    if isinstance(data["requirements"], dict):
        data["requirements"].setdefault("untested", [])
    return data if _is_sound(data) else None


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
    unfenced = FENCE.sub("", "\n".join(body.splitlines()))
    quoted_out = "\n".join(line for line in unfenced.splitlines() if not line.lstrip().startswith(">"))
    found = next(filter(None, (claim.search(quoted_out) for claim in CLAIMS)), None)
    return found.group(1) if found else None


def _refusal(gh, issue):
    if issue is None:
        return "its body names no issue"
    try:
        target = _get(gh, f"issues/{issue}")
    except GhError as e:
        if _is_no_issue(e):
            return f"there is no issue #{issue}"
        raise
    return f"#{issue} is a PR" if "pull_request" in target else None


def resolve_task(gh, number):
    thread = _read_thread(gh, number)
    task = thread.number
    if thread.is_pr:
        issue = _claimed_issue(thread.body)
        reason = _refusal(gh, issue)
        if reason:
            print(f"PR #{task} has its own card: {reason}", file=sys.stderr)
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


def _sound_data(resolution):
    if resolution.card.data is None:
        raise ValueError(f"the data of the card on #{resolution.task} is damaged")
    return resolution.card.data


def attempts_used(gh, role, number):
    resolution = resolve_task(gh, number)
    if resolution.card is None:
        return 0
    data = _sound_data(resolution)
    enter_stage(data, work_stage(_changed_paths(gh, resolution.thread)))
    return data["attempts"][role]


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
    return [f["filename"] for f in _changed_files(gh, thread.number)]


def _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt):
    thread = resolution.thread
    who, step = next_step(role, outcome, verdict)
    why = f"{role} run {outcome}" + (f", verdict {verdict}" if verdict else "")
    if outcome == "count-unread":
        why = f"the {role} did not start, its count of attempts could not be read"
    data["limit"] = limit
    data["waiting"], data["next"] = {"who": who, "why": why}, step
    data["last_run"] = {"role": role, "outcome": outcome, "url": run_url}
    if outcome == "limit-reached":
        if role not in data["limit_reached"]:
            data["limit_reached"].append(role)
    if outcome in ("limit-reached", "count-unread"):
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
    where = f"at the {data['counted']} stage of this task" if data["counted"] else "on this task"
    return "\n".join([
        f"**Summary:** the {role} used {data['attempts'][role]}/{data['limit']} attempts {where} and stops here.",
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
    paths = _changed_paths(gh, thread)
    stage = stage_of(role, paths)
    enter_stage(data, work_stage(paths))
    if outcome == "limit-reached" and data["attempts"][role] < limit:
        outcome = "count-unread"
    verdict = _latest_verdict_word(gh, thread) if role == "reviewer" and outcome == "success" else None
    _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt)
    if outcome == "limit-reached":
        _tell_owner(gh, resolution.task, role, data)
    path = f"repos/{{owner}}/{{repo}}/issues"
    if existing:
        try:
            gh("api", "-X", "PATCH", f"{path}/comments/{existing.id}", "-f", f"body={render_card(data)}")
            return outcome
        except GhError as e:
            if not _is_not_found(e):
                raise
            print(f"card: the card on #{resolution.task} was deleted, recreating it from this run alone", file=sys.stderr)
            data = new_data(resolution.task, limit)
            enter_stage(data, work_stage(paths))
            _merge_run(data, resolution, role, run_url, outcome, stage, verdict, limit, attempt)
    gh("api", f"{path}/{resolution.task}/comments", "-f", f"body={render_card(data)}")
    return outcome


def open_card(gh, number, limit):
    resolution = resolve_task(gh, number)
    if resolution.thread.is_pr or resolution.card:
        return
    gh("api", f"repos/{{owner}}/{{repo}}/issues/{resolution.task}/comments", "-f",
       f"body={render_card(new_data(resolution.task, limit))}")


def more(gh, number):
    resolution = resolve_task(gh, number)
    existing = resolution.card
    if existing is None:
        return
    data = _sound_data(resolution)
    for role in data["limit_reached"]:
        data["attempts"][role], data["attempt_runs"][role] = 0, []
    data["limit_reached"], data["told"] = [], []
    data["waiting"], data["next"] = {"who": "nobody", "why": "the owner allowed more attempts"}, "the next role run"
    gh("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{existing.id}", "-f", f"body={render_card(data)}")


def _write_requirements(gh, resolution, data, entry):
    data["requirements"] = entry
    gh("api", "-X", "PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{resolution.card.id}", "-f", f"body={render_card(data)}")


def show_requirements(gh, number, file, limit):
    entry = requirements_entry(file)
    if entry["pr"] != int(number) or not _is_requirements_entry(entry):
        raise ValueError(f"the file is not one of PR #{number}")
    resolution = resolve_task(gh, number)
    if resolution.card is None:
        data = {**new_data(resolution.task, limit), "requirements": entry}
        gh("api", f"repos/{{owner}}/{{repo}}/issues/{resolution.task}/comments", "-f", f"body={render_card(data)}")
        return
    data = _sound_data(resolution)
    if data["requirements"] != entry:
        _write_requirements(gh, resolution, data, entry)


def clear_requirements(gh, number, commit):
    resolution = resolve_task(gh, number)
    if resolution.card is None:
        return
    data = _sound_data(resolution)
    entry = data["requirements"]
    if entry and (entry["pr"], entry["commit"]) == (int(number), commit):
        _write_requirements(gh, resolution, data, None)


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
    r = sub.add_parser("requirements")
    r.add_argument("number")
    source = r.add_mutually_exclusive_group(required=True)
    source.add_argument("--file")
    source.add_argument("--clear", metavar="COMMIT")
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
            print(f"attempts: cannot read the count, the run does not start: {e!r}", file=sys.stderr)
            return 1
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
            return int(card(run_gh, args.role, args.number, args.run_url, args.outcome, attempt_limit(), args.attempt == "yes") == "count-unread")
        elif args.command == "more":
            more(run_gh, args.number)
        elif args.command == "requirements" and args.file:
            show_requirements(run_gh, args.number, json.loads(Path(args.file).read_text(encoding="utf-8")), attempt_limit())
        elif args.command == "requirements":
            clear_requirements(run_gh, args.number, args.clear)
        else:
            open_card(run_gh, args.number, attempt_limit())
    except (GhError, OSError, KeyError, TypeError, ValueError) as e:
        print(f"{args.command}: the card is not updated: {e!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
