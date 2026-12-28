from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import role_trace  # noqa: E402
import task_metrics  # noqa: E402

MAX_ATTEMPTS = 3
STUCK_AFTER = timedelta(minutes=60)
SILENT_AFTER = timedelta(minutes=15)
LOOKBACK = timedelta(hours=24)
SCAN_INTERVAL = timedelta(minutes=10)
UNKNOWN_RESET_WAIT = timedelta(minutes=60)
LIMIT = re.compile(r"hit your\b.*?\blimit.*", re.I)
WATCH_SILENT_AFTER = timedelta(minutes=30)
WATCH_WORKFLOW = "roles-watch.yml"
HEARTBEAT_TITLE = "Roles watch is not running"
ROLES = "roles.yml"


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""
    reset: datetime = None


def _time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def reset_at(text, failed_at):
    reset = task_metrics.reset_info(text)
    if not reset:
        return None
    m, zone = reset
    hour = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0)
    at = failed_at.astimezone(zone).replace(hour=hour, minute=int(m[2] or 0), second=0, microsecond=0)
    for day in (at, at + timedelta(days=1)):
        for fold in (0, 1):
            utc = day.replace(fold=fold).astimezone(timezone.utc)
            if utc >= failed_at and utc.astimezone(zone) == day:
                return utc
    return None


def reset_clock(text):
    reset = task_metrics.reset_info(text)
    if not reset:
        return None
    m, zone = reset
    suffix = "" if zone.key == "UTC" else f" ({zone.key})"
    return f"{m[1]}:{m[2] or '00'}{m[3].lower()}{suffix}"


def _reset_clause(text):
    clock = reset_clock(text)
    return f"it resets {clock}" if clock else "reset time unknown"


def decide(run, now):
    if run["status"] != "completed":
        if now - _time(run["run_started_at"]) > STUCK_AFTER:
            return Decision("notify", f"the run looks stuck: running for over {int(STUCK_AFTER.total_seconds() // 60)} minutes")
        return Decision("none")
    if run["conclusion"] in ("success", "cancelled") or not any(j["conclusion"] in ("failure", "timed_out") for j in run["jobs"]):
        return Decision("none")
    if run["failure"] == "usage-limit":
        if run["run_attempt"] >= MAX_ATTEMPTS:
            return Decision("notify", f"the usage limit stopped the run {run['run_attempt']} times, {_reset_clause(run['result_text'])}")
        if run.get("limit_known"):
            return Decision("rerun", "the router knows the limit and names the next model", now)
        started = _time(run["run_started_at"])
        known = run.get("reset_at")
        reset = (_time(known) if known else reset_at(run["result_text"], started)) or started + UNKNOWN_RESET_WAIT
        if reset > _time(run.get("created_at") or run["run_started_at"]) + LOOKBACK - SCAN_INTERVAL:
            return Decision("notify", f"the usage limit resets at {reset:%Y-%m-%d %H:%M} UTC, after the watch stops looking at this run")
        if now >= reset:
            return Decision("rerun", "the usage limit has reset", reset)
        return Decision("wait", f"the usage limit resets at {reset:%H:%M} UTC", reset)
    if run["failure"] == "max-turns":
        return Decision("notify", "the run hit its turn limit (--max-turns) before it finished")
    if run["failure"] == "lost-subagent":
        return Decision("notify", "the run ended while a background subagent was still working, so its work was lost")
    return Decision("notify", "the run failed; open the run log")


def decide_head(pr, now):
    if pr["check_runs"] or now - _time(pr["pushed_at"]) < SILENT_AFTER:
        return Decision("none")
    return Decision("notify", f"no check or role run started for head {pr['head'][:7]} "
                              f"{int(SILENT_AFTER.total_seconds() // 60)}+ minutes after the push")


def _head_marker(pr):
    return f"<!-- roles-watch head={pr['head']} -->"


def head_notice_body(pr, decision):
    return (f"{_head_marker(pr)}\n**Watch:** {decision.reason}.\n\n"
            "Needed from the owner: push an empty commit or close and reopen the PR to start the checks.")


def head_noticed(comments, pr):
    return any(_head_marker(pr) in c["body"] for c in comments)


def open_role_prs(gh):
    prs = json.loads(gh("pr", "list", "--state", "open", "--json", "number,headRefOid,labels,files,commits"))
    for pr in prs:
        roles = any(l["name"].startswith("role:") for l in pr["labels"]) or \
                any(f["path"].startswith("docs/changes/") and f["path"].endswith("/plan.md") for f in pr["files"])
        if not roles or not pr["commits"]:
            continue
        checks = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/commits/{pr['headRefOid']}/check-runs", "--jq", ".total_count"))
        yield {"number": pr["number"], "head": pr["headRefOid"], "pushed_at": pr["commits"][-1]["committedDate"],
               "check_runs": checks}


def _comments(gh, number):
    pages = gh("api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{number}/comments", "--jq", ".[] | {body}")
    return [json.loads(line) for line in pages.splitlines() if line.strip()]


def _marker(run):
    return f"<!-- roles-watch run={run['id']} attempt={run['run_attempt']} -->"


def notice_body(run, decision):
    return (f"{_marker(run)}\n**Watch:** {decision.reason}.\n\n"
            f"Needed from the owner: look at the run, then re-run it or add the label again.\n"
            f"Run: {run.get('html_url', '')}")


def already_noticed(comments, run):
    return any(_marker(run) in c["body"] for c in comments)


def run_gh(*args):
    res = subprocess.run(["gh", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"gh {' '.join(args)} exited {res.returncode}")
    return res.stdout


def roles_failure(gh, run, jobs):
    role = next(j["name"] for j in jobs if j["name"] in task_metrics.LLM_JOBS and j["conclusion"] != "skipped")
    with tempfile.TemporaryDirectory() as tmp:
        try:
            gh("run", "download", str(run["id"]), "-n", f"role-run-{role}-{run['id']}", "-D", tmp)
        except RuntimeError:
            return None, "", {}
        output = task_metrics.output_file(tmp)
        if output is None:
            return None, "", {}
        messages = json.loads(output.read_text())
    s = task_metrics.run_summary(messages)
    result = next((m for m in reversed(messages) if m.get("type") == "result"), {})
    text = result.get("result", "")
    if s is None:
        return None, text, {}
    if s["failure"]:
        return s["failure"], text, {"reset_at": result.get("reset_at"), "limit_known": result.get("limit_known", False)}
    return ("lost-subagent" if s["lost_subagents"] else None), text, {}


def log_failure(gh, run, jobs):
    try:
        log = gh("run", "view", str(run["id"]), "--log-failed")
    except RuntimeError:
        return None, "", {}
    m = LIMIT.search(log)
    return ("usage-limit", m.group(0), {}) if m else (None, "", {})


WATCHED = {ROLES: roles_failure, "evals.yml": log_failure, "claude-code-review.yml": log_failure}


def _jobs(gh, run):
    try:
        return json.loads(gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run['id']}/jobs", "--jq", ".jobs"))
    except RuntimeError as error:
        print(f"run {run['id']}: cannot list jobs, skipped: {error}", file=sys.stderr)
        return None


def latest_runs(gh, now):
    since = (now - LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    for workflow, failure_of in WATCHED.items():
        try:
            runs = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/actions/workflows/{workflow}/runs?per_page=100&created=>{since}",
                                 "--jq", ".workflow_runs"))
        except RuntimeError as error:
            if "(HTTP 404)" not in str(error):
                raise
            print(f"{workflow}: not in this repo")
            continue
        seen = set()
        for run in runs:
            jobs = _jobs(gh, run)
            if jobs is None:
                continue
            if workflow == ROLES:
                jobs = [j for j in jobs if j["name"] in task_metrics.LLM_JOBS and j["conclusion"] != "skipped"]
                if not jobs:
                    continue
            number = (run.get("pull_requests") or [{}])[0].get("number") or (_issue_number(gh, run) if workflow == ROLES else None)
            role = jobs[0]["name"] if workflow == ROLES else workflow
            key = (workflow, number, role)
            if (workflow == ROLES and number is None) or key in seen:
                continue
            seen.add(key)
            failure, text, extra = None, "", {}
            if run["status"] == "completed" and run["conclusion"] != "success" and run["conclusion"] != "cancelled":
                failure, text, extra = failure_of(gh, run, jobs)
            yield {**run, "workflow": workflow, "role": role, "jobs": jobs, "number": number, "failure": failure, "result_text": text,
                   **extra}


def _issue_number(gh, run):
    if run["event"] != "issues":
        return None
    found = json.loads(gh("issue", "list", "--state", "all", "--search", f"{run['display_title']} in:title",
                          "--json", "number,title"))
    exact = [i["number"] for i in found if i["title"] == run["display_title"]]
    return exact[0] if len(exact) == 1 else None


def _open_issue(gh, title):
    found = json.loads(gh("issue", "list", "--state", "open", "--search", f"{title} in:title", "--json", "number,title,body"))
    return next((i for i in found if i["title"] == title), None)


def _comment(gh, number, body):
    gh("api", f"repos/{{owner}}/{{repo}}/issues/{number}/comments", "-f", f"body={body}")


def notify(gh, run, decision):
    body = notice_body(run, decision)
    if run["number"] is not None:
        if not already_noticed(_comments(gh, run["number"]), run):
            _comment(gh, run["number"], body)
        return
    title = f"Watch: {run['workflow']} is stuck"
    issue = _open_issue(gh, title)
    if issue is None:
        gh("issue", "create", "--title", title, "--body", body)
    elif not already_noticed([{"body": issue["body"]}, *_comments(gh, issue["number"])], run):
        _comment(gh, issue["number"], body)


def watch_age(gh, now, event=None):
    suffix = f"&event={event}" if event else ""
    runs = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/actions/workflows/{WATCH_WORKFLOW}/runs?per_page=1{suffix}",
                         "--jq", ".workflow_runs"))
    if not runs:
        return None
    return now - _time(runs[0]["created_at"])


def _minutes(age):
    return int(age.total_seconds() // 60)


def heartbeat(gh, now):
    age = watch_age(gh, now, "schedule")
    if age is not None and age <= WATCH_SILENT_AFTER:
        return 0
    if _open_issue(gh, HEARTBEAT_TITLE) is None:
        last = "no scheduled run found" if age is None else f"the last scheduled run was {_minutes(age)} minutes ago"
        gh("issue", "create", "--title", HEARTBEAT_TITLE,
           "--body", f"The scheduled `{WATCH_WORKFLOW}` has not run for over {int(WATCH_SILENT_AFTER.total_seconds() // 60)} "
                     f"minutes: {last}.\n\nClose this issue when the schedule runs again.")
    return 0


def alive(gh, now, number, run_id):
    age = watch_age(gh, now)
    if age is not None and age <= WATCH_SILENT_AFTER:
        return 0
    marker = f"<!-- roles-watch alive run={run_id} -->"
    if any(marker in c["body"] for c in _comments(gh, number)):
        return 0
    last = "no run found" if age is None else f"the last run was {_minutes(age)} minutes ago"
    _comment(gh, number, f"{marker}\n**Watch:** the watch has not run for over "
                         f"{int(WATCH_SILENT_AFTER.total_seconds() // 60)} minutes ({last}), so a failed run would not be noticed.\n\n"
                         f"Needed from the owner: check that the schedule of `{WATCH_WORKFLOW}` runs.")
    return 0


def scan(gh, now, dry_run=False):
    for run in latest_runs(gh, now):
        d = decide(run, now)
        print(f"#{run['number']} run {run['id']} attempt {run['run_attempt']}: {d.action} {d.reason}".rstrip())
        if dry_run or d.action == "none":
            continue
        if d.action in ("wait", "rerun"):
            if d.action == "rerun":
                gh("run", "rerun", str(run["id"]), "--failed")
            role_trace.watch_event(run, run["role"], "backoff" if d.action == "wait" else "rerun", d.reset)
            continue
        notify(gh, run, d)
    for pr in open_role_prs(gh):
        d = decide_head(pr, now)
        print(f"#{pr['number']} head {pr['head'][:7]}: {d.action} {d.reason}".rstrip())
        if dry_run or d.action != "notify" or head_noticed(_comments(gh, pr["number"]), pr):
            continue
        _comment(gh, pr["number"], head_notice_body(pr, d))
    return 0


def main(argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--dry-run", action="store_true")
    sub.add_parser("heartbeat")
    a = sub.add_parser("alive")
    a.add_argument("--number", type=int, required=True)
    a.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "0"))
    args = parser.parse_args(argv[1:])
    now = datetime.now(timezone.utc)
    if args.command == "heartbeat":
        return heartbeat(run_gh, now)
    if args.command == "alive":
        return alive(run_gh, now, args.number, args.run_id)
    return scan(run_gh, now, args.dry_run)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
