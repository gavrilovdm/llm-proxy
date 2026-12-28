from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import task_metrics  # noqa: E402

CARD = "<!-- role-card -->"
WATCH_MARK = "<!-- roles-watch"
HEARTBEAT_TITLE = "Roles watch is not running"
BOARD_URL = "https://github.com/users/gavrilovdm/projects/2"
BOARD_NUMBER = 2
BOARD_STATUSES = ("Todo", "In progress")
STAGES = ("intent", "spec", "plan", "code", "review", "release")
RUN_LOOKBACK = timedelta(days=7)
STATE_KEPT = timedelta(days=14)
LINE_LIMITS = {"daily": 60, "weekly": 100}
TIME_LINE = re.compile(r"^(Updated|Generated): .*$", re.M)
CARD_DATA = re.compile(r"<!-- role-data (\{.*\}) -->", re.S)
STAGE_LINE = re.compile(r"^- \*\*(\w+)\*\*: (\w+)", re.M)
DECISION_TITLE = re.compile(r"^(Intent|Spec|Plan):")
FAILED = ("failure", "timed_out")
SOURCES = ("issues", "comments", "runs")
NO_DATA = "- No data: "
READ_ERRORS = (RuntimeError, ValueError, KeyError, TypeError, OSError)
PASSING_ERROR = re.compile(r"i/o timeout|timeout awaiting|timed out|deadline exceeded|connection (?:reset|refused)|TLS handshake|"
                           r"\bEOF\b|broken pipe|stream error|GOAWAY|no such host|server misbehaving|network is unreachable|error connecting to|HTTP 5\d\d", re.I)
NO_RECORD = re.compile(r"no (?:valid )?artifact", re.I)
RETRY_PAUSES = (5, 15)
RUN_LIST_LIMIT = 1000
JOB_READERS = 4
MAX_FAILED_READS = 3
METRICS = {
    "flow": ("lead_time_hours", "runs_per_task"),
    "cost": ("spend_per_task_usd", "spend_per_week_usd"),
    "quality": ("changes_needed_share", "failed_runs"),
}
METRIC_SOURCE = {"lead_time_hours": "issues", "changes_needed_share": "comments", "runs_per_task": "runs",
                 "spend_per_task_usd": "runs", "spend_per_week_usd": "runs", "failed_runs": "runs"}
THRESHOLDS = ("amber", "red", "amber_ratio", "red_ratio")
EDITS_QUERY = ("query($id:ID!){node(id:$id){... on IssueComment{userContentEdits(first:100){totalCount nodes{editedAt diff}}}}}")
BOARD_QUERY = ("query($login:String!,$number:Int!,$endCursor:String){user(login:$login){projectV2(number:$number){items(first:100,after:$endCursor){totalCount pageInfo{hasNextPage endCursor} nodes{"
               "fieldValueByName(name:\"Status\"){... on ProjectV2ItemFieldSingleSelectValue{name}} "
               "content{... on Issue{number title url repository{nameWithOwner}} "
               "... on PullRequest{number title url repository{nameWithOwner}}}}}}}}")


def run_gh(*args):
    for pause in (*RETRY_PAUSES, None):
        res = subprocess.run(["gh", *args], capture_output=True, text=True)
        if res.returncode == 0:
            return res.stdout
        if pause is None or not PASSING_ERROR.search(res.stderr):
            raise RuntimeError(res.stderr.strip() or f"gh {' '.join(args)} exited {res.returncode}")
        time.sleep(pause)


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_yaml(text):
    root = {}
    stack = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, _, value = raw.strip().partition(":")
        value = value.strip()
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if value:
            parent[key] = float(value) if "." in value else int(value)
        else:
            parent[key] = {}
            stack.append((indent, parent[key]))
    return root


def load_triggers(text):
    triggers = parse_yaml(text)
    if "silent_hours" not in triggers:
        raise KeyError("triggers.yaml: silent_hours is missing")
    for axis, names in METRICS.items():
        for name in names:
            for threshold in THRESHOLDS:
                if threshold not in triggers.get(axis, {}).get(name, {}):
                    raise KeyError(f"triggers.yaml: {axis}.{name}.{threshold} is missing")
    return triggers


def load_repos(text):
    return [line[2:].strip() for line in text.splitlines() if line.startswith("- ")]


def parse_card(body):
    found = CARD_DATA.search(body)
    if not found:
        return None
    try:
        data = json.loads(found.group(1))
    except ValueError:
        return None
    valid = (isinstance(data, dict) and data.get("v") == 1 and isinstance(data.get("stages"), dict)
             and isinstance(data.get("waiting"), dict) and isinstance(data.get("limit_reached", []), list))
    return data if valid else None


def _reason(error):
    return " ".join(str(error).split()) or type(error).__name__


def _lines(output):
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def _in_repo(gh, repo):
    def call(*args):
        return gh(*args, "-R", repo) if args[0] == "run" else gh(*args)
    return call


def _until_three_failures(gh):
    failures = []

    def call(*args):
        if len(failures) >= MAX_FAILED_READS:
            raise RuntimeError(failures[0])
        try:
            return gh(*args)
        except RuntimeError as error:
            failures.append(str(error))
            raise
    return call


def _stage_moves(gh, node_id, since):
    try:
        reply = json.loads(gh("api", "graphql", "-f", f"query={EDITS_QUERY}", "-f", f"id={node_id}"))
        edits = reply["data"]["node"]["userContentEdits"]
        nodes, total = edits["nodes"] or [], edits["totalCount"]
        if len(nodes) < total and all(parse_time(node["editedAt"]) >= since for node in nodes):
            raise RuntimeError(f"GitHub listed {len(nodes)} of {total} card edits")
        nodes = sorted(nodes, key=lambda node: node["editedAt"])
        before_period = sum(parse_time(node["editedAt"]) < since for node in nodes)
        nodes = nodes[max(before_period - 1, 0):]
        blank = sum(not node["diff"] for node in nodes)
        if blank:
            raise RuntimeError(f"{blank} of {len(nodes)} card versions have no text")
        if not total:
            return None, None
    except READ_ERRORS as error:
        return None, _reason(error)
    versions = [(node["editedAt"], dict(STAGE_LINE.findall(node["diff"]))) for node in nodes]
    return [{"at": at, "stage": stage, "state": state} for (_, before), (at, after) in zip(versions, versions[1:])
            for stage, state in after.items() if before.get(stage) != state], None


def _task_without_comments(repo, item):
    return {
        "repo": repo, "number": item["number"], "url": item["html_url"], "title": item["title"],
        "state": item["state"], "updated_at": item["updated_at"], "is_pr": "pull_request" in item,
        "body": item.get("body") or "", "owner": repo.split("/")[0],
        "comments": [], "comments_unread": True, "card": None, "card_unreadable": False, "moves": None, "moves_unreadable": None,
    }


def _task(gh, repo, item, since, history_gh):
    comments = _lines(gh("api", "--paginate", f"repos/{repo}/issues/{item['number']}/comments?per_page=100", "--jq", ".[]"))
    comments = [{**c, "body": c["body"] or ""} for c in comments]
    cards = [c for c in comments if c["body"].startswith(CARD)]
    card = parse_card(cards[-1]["body"]) if cards else None
    moves, moves_unreadable = _stage_moves(history_gh, cards[-1]["node_id"], since) if card and history_gh else (None, None)
    return {
        **_task_without_comments(repo, item), "comments_unread": False,
        "comments": [{"author": c["user"]["login"], "body": c["body"], "at": c["created_at"]} for c in comments],
        "card": card, "card_unreadable": bool(cards) and card is None, "moves": moves, "moves_unreadable": moves_unreadable,
    }


def _merged(item, repo):
    merged_at = (item.get("pull_request") or {}).get("merged_at")
    if not merged_at:
        return None
    return {"repo": repo, "number": item["number"], "url": item["html_url"], "title": item["title"],
            "created_at": item["created_at"], "merged_at": merged_at}


def _run_without_jobs(repo, run, titles):
    pulls = run.get("pull_requests") or []
    number = pulls[0]["number"] if pulls else titles.get(run.get("display_title"))
    return {"repo": repo, "id": run["id"], "url": run["html_url"], "number": number, "conclusion": run["conclusion"],
            "created_at": run["created_at"], "roles": [], "failure": None, "cost": None, "cost_unknown": 0}


def _run_record(gh, repo, run_id, role):
    def call(*args):
        try:
            return _in_repo(gh, repo)(*args)
        except RuntimeError as error:
            if NO_RECORD.search(str(error)):
                raise
            raise ConnectionError(str(error)) from error
    return task_metrics._download_summary(call, run_id, role)


def _run_entry(gh, repo, run, titles, since):
    entry = _run_without_jobs(repo, run, titles)
    with_cost = since is not None and parse_time(run["created_at"]) >= since
    if run["conclusion"] not in FAILED and (not with_cost or run["conclusion"] == "skipped"):
        return entry
    jobs = json.loads(gh("api", f"repos/{repo}/actions/runs/{run['id']}/jobs", "--jq", ".jobs"))
    llm = [j["name"] for j in jobs if j["name"] in task_metrics.LLM_JOBS and task_metrics.llm_ran(j)]
    summaries = [_run_record(gh, repo, run["id"], role) for role in llm]
    failures = [s["failure"] for s in summaries if s and s["failure"]]
    return {**entry, "roles": llm, "failure": failures[0] if failures else None,
            "cost": round(sum(s["cost_usd"] or 0 for s in summaries if s), 4) if with_cost else None,
            "cost_unknown": summaries.count(None) + sum(s.get("cost_unknown", 0) for s in summaries if s)}


def _list_runs(gh, repo, start, end):
    pages = _lines(gh("api", "--paginate", f"repos/{repo}/actions/workflows/roles.yml/runs?per_page=100&created={iso(start)}..{iso(end)}",
                      "--jq", "{total: .total_count, runs: .workflow_runs}"))
    if not pages:
        raise RuntimeError("GitHub gave an empty answer for the run list")
    total = pages[0]["total"]
    if total > RUN_LIST_LIMIT:
        if end - start < timedelta(seconds=1):
            raise RuntimeError(f"{total} runs in one second, GitHub lists {RUN_LIST_LIMIT}")
        middle = (start + (end - start) / 2).replace(microsecond=0)
        return _list_runs(gh, repo, middle + timedelta(seconds=1), end) + _list_runs(gh, repo, start, middle)
    runs = [run for page in pages for run in page["runs"]]
    if len(runs) < total:
        raise RuntimeError(f"GitHub listed {len(runs)} of {total} role runs")
    return runs


def _read_issues(gh, repo, since):
    states = [("open", "")] + ([("closed", f"&since={iso(since)}")] if since else [])
    return [i for state, extra in states
            for i in _lines(gh("api", "--paginate", f"repos/{repo}/issues?state={state}&per_page=100{extra}", "--jq", ".[]"))]


def _read_runs(gh, repo, items, now, since):
    titles = {i["title"]: i["number"] for i in items if i["state"] == "open" and "pull_request" not in i}
    run_since = min([since or now, now - RUN_LOOKBACK,
                     *[parse_time(i["created_at"]) for i in items if i["state"] == "open"]])
    found = _list_runs(gh, repo, run_since.replace(microsecond=0), now.replace(microsecond=0))
    return _read_each(found, "id", lambda run: _run_entry(gh, repo, run, titles, since),
                      lambda run: _run_without_jobs(repo, run, titles), JOB_READERS)


def _read_each(items, key, read, without_details, workers):
    failures, entries = {}, []

    def attempt(position):
        try:
            return read(items[position])
        except READ_ERRORS as error:
            failures[position] = _reason(error)
            return without_details(items[position])

    with ThreadPoolExecutor(workers) as pool:
        while len(entries) < len(items) and len(failures) < MAX_FAILED_READS:
            entries += pool.map(attempt, range(len(entries), min(len(entries) + workers, len(items))))
    if not failures:
        return entries, None
    untried = items[len(entries):]
    first = min(failures)
    stopped = f", stopped after {MAX_FAILED_READS} failures" if untried else ""
    return entries + [without_details(item) for item in untried], (
        f"{len(failures) + len(untried)} of {len(items)} not read (#{items[first][key]}){stopped}: {failures[first]}")


def _read_repo(gh, repo, now, since, with_history):
    part, unread = {"tasks": [], "runs": [], "merged": []}, {}
    try:
        items = _read_issues(gh, repo, since)
        part["merged"] = [m for m in (_merged(i, repo) for i in items) if m]
    except READ_ERRORS as error:
        return part, {source: _reason(error) for source in SOURCES}
    history_gh = _until_three_failures(gh) if since and with_history else None
    part["tasks"], unread["comments"] = _read_each(
        items, "number", lambda item: _task(gh, repo, item, since, history_gh), lambda item: _task_without_comments(repo, item), 1)
    try:
        part["runs"], unread["runs"] = _read_runs(gh, repo, items, now, since)
    except READ_ERRORS as error:
        unread["runs"] = _reason(error)
    return part, {source: reason for source, reason in unread.items() if reason}


def collect(gh, repos, token_present, now, since=None, with_history=True):
    covered = repos if token_present else repos[:1]
    data = {"covered": [], "token_present": token_present, "tasks": [], "runs": [], "merged": [], "board": None}
    for repo in covered:
        part, unread = _read_repo(gh, repo, now, since, with_history)
        data["covered"].append({"repo": repo, "unreadable": unread or None})
        for key in ("tasks", "runs", "merged"):
            data[key].extend(part[key])
    return data


def _unread(data, source):
    return [(c["repo"], c["unreadable"][source]) for c in data["covered"] if source in (c["unreadable"] or {})]


def _no_data(data, source):
    return [f"{NO_DATA}{repo} {source}: {reason}" for repo, reason in _unread(data, source)]


def read_board(gh, owner, token_present):
    if not token_present:
        return {"items": None, "unreadable": "REPORT_READ_TOKEN missing"}
    try:
        pages = _lines(gh("api", "graphql", "--paginate", "-f", f"query={BOARD_QUERY}", "-f", f"login={owner}",
                          "-F", f"number={BOARD_NUMBER}", "--jq", ".data.user.projectV2.items"))
        nodes, total = [n for page in pages for n in page["nodes"]], max(page["totalCount"] for page in pages)
        items = [{"repo": n["content"]["repository"]["nameWithOwner"], "number": n["content"]["number"],
                 "title": n["content"]["title"], "url": n["content"]["url"],
                 "status": (n["fieldValueByName"] or {}).get("name")} for n in nodes if n.get("content")]
        hidden = len(nodes) - len(items)
        gaps = [f"GitHub listed {len(nodes)} of {total} items"] if len(nodes) < total else []
        gaps += [f"{hidden} of {len(nodes)} items are drafts or hidden"] if hidden else []
        return {"items": items, "unreadable": "; ".join(gaps) or None}
    except READ_ERRORS as error:
        return {"items": None, "unreadable": _reason(error)}


def covered_line(data):
    if not data["token_present"]:
        return "Covered: hub only (REPORT_READ_TOKEN missing)"
    names = [c["repo"] + (" (unreadable)" if c["unreadable"] else "") for c in data["covered"]]
    return "Covered: " + ", ".join(names)


def _watch_notice(task):
    thread = [{"author": "", "body": task["body"], "at": task["updated_at"]}, *task["comments"]]
    notices = [i for i, c in enumerate(thread) if WATCH_MARK in c["body"]]
    if not notices:
        return None
    last = notices[-1]
    if any(c["author"] == task["owner"] for c in thread[last + 1:]):
        return None
    return thread[last]["body"]


def _watch_cause(body):
    said = re.search(r"\*\*Watch:\*\*\s*(.+?)(?:\n|$)", body)
    asked = re.search(r"Needed from the owner:\s*(.+?)(?:\n|$)", body)
    return (said.group(1).rstrip(".") if said else "watch notice",
            asked.group(1).rstrip(".") if asked else "look at the notice")


def _last_event(task, runs):
    times = [task["updated_at"], *[c["at"] for c in task["comments"]],
             *[r["created_at"] for r in runs if r["number"] == task["number"] and r["repo"] == task["repo"]]]
    return max(parse_time(t) for t in times)


def _task_causes(task, runs, now, triggers, judge_silence):
    causes = []
    card = task["card"]
    if task["card_unreadable"]:
        causes.append(("task card cannot be read (malformed, or role-data version is not 1)", "owner", "fix or recreate the card"))
    if card and card["waiting"].get("who") == "owner":
        causes.append((f"waiting for the owner: {card['waiting'].get('why', '')}", "owner", card.get("next") or "answer the task"))
    notice = None if task["comments_unread"] else _watch_notice(task)
    if notice:
        cause, ask = _watch_cause(notice)
        causes.append((f"watch: {cause}", "owner", ask))
    if task["title"] == HEARTBEAT_TITLE:
        causes.append(("the roles watch is not running", "owner", "check the schedule of roles-watch.yml, then close the issue"))
    mine = sorted((r for r in runs if (r["repo"], r["number"]) == (task["repo"], task["number"])), key=lambda r: r["created_at"])
    for i, run in enumerate(mine):
        if run["conclusion"] in FAILED and not any(r["conclusion"] == "success" for r in mine[i + 1:]):
            why = run["failure"] or run["conclusion"]
            causes.append((f"role run {run['id']} failed ({why})", "owner", f"re-run it: {run['url']}"))
    for role in (card or {}).get("limit_reached", []):
        causes.append((f"the {role} used all {card.get('limit')} attempts", "owner",
                       "read the analysis, then add role:more or finish by hand"))
    if judge_silence and card and card["waiting"].get("who") != "owner":
        silent = (now - _last_event(task, runs)).total_seconds() / 3600
        if silent > triggers["silent_hours"]:
            causes.append((f"no event for {silent:.0f} hours (limit {triggers['silent_hours']}, a warning)",
                           str(card["waiting"].get("who") or "owner"), "check whether the task is stuck"))
    return causes


def _unread_causes(unread):
    if len(unread) == len(SOURCES) and len(set(unread.values())) == 1:
        return [f"repo cannot be read: {unread[SOURCES[0]]}"]
    return [f"{source} cannot be read: {reason}" for source, reason in unread.items()]


def blockers(data, now, triggers):
    entries = []
    without_runs = {repo for repo, _ in _unread(data, "runs")}
    for covered in data["covered"]:
        if covered["unreadable"]:
            entries.append({"repo": covered["repo"], "number": None, "url": f"https://github.com/{covered['repo']}", "title": "",
                            "causes": _unread_causes(covered["unreadable"]), "who": ["owner"],
                            "asks": ["check that REPORT_READ_TOKEN reads the repo"]})
    for task in data["tasks"]:
        if task["state"] != "open":
            continue
        causes = _task_causes(task, data["runs"], now, triggers, task["repo"] not in without_runs)
        if causes:
            entries.append({"repo": task["repo"], "number": task["number"], "url": task["url"], "title": task["title"],
                            "causes": [c[0] for c in causes], "who": sorted({c[1] for c in causes}),
                            "asks": [c[2] for c in causes]})
    return entries


def _entry_line(entry):
    name = entry["repo"] if entry["number"] is None else f"{entry['repo']}#{entry['number']}"
    title = f" {entry['title']}" if entry["title"] else ""
    return (f"- [{name}]({entry['url']}){title}: {'; '.join(entry['causes'])}. "
            f"Who: {', '.join(entry['who'])}. Ask: {'; '.join(entry['asks'])}.")


def render_needs_you(entries, data, now):
    body = [_entry_line(e) for e in entries] or ["Nothing blocked."]
    return "\n".join(["# Needs you", "", covered_line(data), "", *body, "", f"Updated: {iso(now)}", ""])


def _without_time(text):
    return TIME_LINE.sub("", text)


def _recent(stages, now):
    return any(s["at"] and now - parse_time(s["at"]) < STATE_KEPT for s in stages.values())


def update_state(state, tasks, now, unread_repos=()):
    unread = {f"{t['repo']}#{t['number']}" for t in tasks if t["state"] == "open" and t["comments_unread"]}
    new = {key: stages for key, stages in state.items()
           if _recent(stages, now) or key in unread or key.split("#")[0] in unread_repos}
    for task in tasks:
        if task["state"] != "open" or not task["card"]:
            continue
        key = f"{task['repo']}#{task['number']}"
        stored = state.get(key, {})
        stages = {}
        for stage in STAGES:
            current = task["card"]["stages"].get(stage, {}).get("state")
            if current is None:
                continue
            old = stored.get(stage)
            stages[stage] = old if old and old["state"] == current else {"state": current, "at": iso(now) if old else None}
        new[key] = stages
    return new


def _stored_before(state, task, day):
    stages = state.get(f"{task['repo']}#{task['number']}", {})
    return any(s["at"] and parse_time(s["at"]).date() <= day for s in stages.values())


def _unread_history(data, state, day):
    unread = {}
    for task in data["tasks"]:
        if task["moves_unreadable"] and not _stored_before(state, task, day):
            unread.setdefault(task["repo"], []).append(task["moves_unreadable"])
    return [f"{NO_DATA}{repo} stage history of {len(reasons)} task{'s' if len(reasons) > 1 else ''}: {reasons[0]}" for repo, reasons in unread.items()]


def _moved(data, state, day):
    lines = _no_data(data, "comments") + _unread_history(data, state, day)
    for task in data["tasks"]:
        if task["moves"] is not None:
            moves = [(m["stage"], m["state"]) for m in task["moves"] if parse_time(m["at"]).date() == day]
        else:
            stored = state.get(f"{task['repo']}#{task['number']}", {})
            moves = [(s, v["state"]) for s, v in stored.items() if v["at"] and parse_time(v["at"]).date() == day]
        if moves:
            what = ", ".join(f"{stage} → {new}" for stage, new in moves)
            lines.append(f"- [{task['repo']}#{task['number']}]({task['url']}) {task['title']}: {what}")
    return lines


def _shipped(data, day):
    return _no_data(data, "issues") + [
            f"- [{m['repo']}#{m['number']}]({m['url']}) {m['title']}" for m in data["merged"]
            if parse_time(m["merged_at"]).date() == day]


def _spend(runs):
    if not runs:
        return []
    per_role = {}
    for run in runs:
        for role in run["roles"]:
            per_role[role] = per_role.get(role, 0) + 1
    return [f"- Role runs: {', '.join(f'{r} {n}' for r, n in sorted(per_role.items()))}", f"- Cost: {_cost_text(runs)}"]


def _cost(runs):
    return sum(run["cost"] or 0 for run in runs), sum(run["cost_unknown"] for run in runs), sum(len(run["roles"]) for run in runs)


def _cost_text(runs):
    known, unknown, total = _cost(runs)
    missing = f"no data for {unknown} of {total} role runs"
    if unknown == total:
        return missing
    return f"${known:.2f}" + (f", {missing}" if unknown else "")


def _runs_on(data, start, end):
    return [r for r in data["runs"] if r["roles"] and start <= parse_time(r["created_at"]).date() < end]


def _fit(title, data, now, sections, limit):
    caps = [len(items) for _, items, _ in sections]

    def render():
        out = [title, "", covered_line(data), ""]
        for (header, items, empty), cap in zip(sections, caps):
            out += [f"## {header}", ""]
            out += (items[:cap] + ([f"- +{len(items) - cap} more, see the [board]({BOARD_URL})"] if cap < len(items) else [])) \
                if items else [empty]
            out.append("")
        return "\n".join([*out, f"Generated: {iso(now)}", ""])

    while len(render().splitlines()) > limit:
        widest = max(range(len(caps)), key=lambda i: caps[i])
        caps[widest] -= 1
    return render()


def _needs_section(entries):
    return ("Needs you", [_entry_line(e) for e in entries], "Nothing blocked.")


def daily(data, day, now, entries, state):
    sections = [
        _needs_section(entries),
        ("Moved", _moved(data, state, day), "Nothing moved."),
        ("Shipped", _shipped(data, day), "Nothing shipped."),
        ("Spend", _no_data(data, "runs") + _spend(_runs_on(data, day, day + timedelta(days=1))), "Nothing spent."),
    ]
    return _fit(f"# Daily report {day.isoformat()}", data, now, sections, LINE_LIMITS["daily"])


def week_name(day):
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def week_start(day):
    return day - timedelta(days=day.weekday())


def _spend_gap(runs, tasks):
    known, unknown, total = _cost(runs)
    if not runs:
        return "no role run this week"
    if unknown:
        return f"no record for {unknown} of {total} role runs" + (f", the rest cost ${known:.2f}" if unknown < total else "")
    return None if tasks else "no role run is linked to a task"


def week_metrics(data, start):
    end = start + timedelta(days=7)
    all_runs = [r for r in data["runs"] if start <= parse_time(r["created_at"]).date() < end]
    runs = _runs_on(data, start, end)
    tasks = {(r["repo"], r["number"]) for r in runs if r["number"] is not None}
    cost, unknown, _ = _cost(runs)
    merged = [m for m in data["merged"] if start <= parse_time(m["merged_at"]).date() < end]
    leads = [(parse_time(m["merged_at"]) - parse_time(m["created_at"])).total_seconds() / 3600 for m in merged]
    verdicts = [(c["at"], word) for t in data["tasks"] for c in t["comments"]
                for word in task_metrics.VERDICT.findall(c["body"]) if start <= parse_time(c["at"]).date() < end]
    metrics = {
        "lead_time_hours": round(median(leads), 2) if leads else None,
        "runs_per_task": round(len(runs) / len(tasks), 2) if tasks else None,
        "spend_per_task_usd": round(cost / len(tasks), 2) if tasks and not unknown else None,
        "spend_per_week_usd": round(cost, 2) if runs and not unknown else None,
        "changes_needed_share": round(sum(1 for _, w in verdicts if w == "changes-needed") / len(verdicts), 2) if verdicts else None,
        "failed_runs": sum(1 for r in all_runs if r["conclusion"] in FAILED) if all_runs else None,
    }
    gaps = {
        "lead_time_hours": "no PR merged this week",
        "runs_per_task": "no role run is linked to a task" if runs else "no role run this week",
        "spend_per_task_usd": _spend_gap(runs, tasks),
        "spend_per_week_usd": _spend_gap(runs, tasks),
        "changes_needed_share": "no review verdict this week",
        "failed_runs": "no role run this week",
    }
    for name, source in METRIC_SOURCE.items():
        unread = _unread(data, source)
        if unread:
            metrics[name], gaps[name] = None, "; ".join(f"{repo} {source}: {reason}" for repo, reason in unread)
    return metrics, {name: gaps[name] for name, value in metrics.items() if value is None}


def baseline(data, start):
    weeks = [week_metrics(data, start - timedelta(days=7 * n))[0] for n in range(1, 5)]
    result = {}
    for names in METRICS.values():
        for name in names:
            values = [w[name] for w in weeks if w[name] is not None]
            result[name] = round(median(values), 2) if len(values) >= 2 else None
    return result


def judge(name, value, base, thresholds):
    found = [(0, f"{name} {value} is below amber {thresholds['amber']}")]
    for rank, status in ((1, "amber"), (2, "red")):
        if value >= thresholds[status]:
            found.append((rank, f"{name} {value} >= {status} {thresholds[status]}"))
        if base and value / base >= thresholds[f"{status}_ratio"]:
            found.append((rank, f"{name} {value} is {value / base:.2f}x baseline {base}, >= {status} ratio {thresholds[status + '_ratio']}"))
    return max(found, key=lambda f: f[0])


def rag(metrics, base, triggers, gaps):
    lines = []
    for axis, names in METRICS.items():
        judged = [judge(n, metrics[n], base[n], triggers[axis][n]) for n in names if metrics[n] is not None]
        missing = [n for n in names if metrics[n] is None]
        rank, why = max(judged, key=lambda j: j[0], default=(0, ""))
        if rank == 0 and missing:
            lines.append(f"- {axis}: no data ({missing[0]}: {gaps[missing[0]]})")
        else:
            lines.append(f"- {axis}: {('green', 'amber', 'red')[rank]} ({why})")
    return lines


def _metric_lines(data, metrics, base, gaps):
    def base_text(name):
        if _unread(data, METRIC_SOURCE[name]):
            return "no data"
        return "no baseline yet" if base[name] is None else base[name]

    return [f"- {name}: {f'no data ({gaps[name]})' if metrics[name] is None else metrics[name]} (baseline {base_text(name)})"
            for names in METRICS.values() for name in names]


def _outcomes(data, start):
    end = start + timedelta(days=7)
    merged = [m for m in data["merged"] if start <= parse_time(m["merged_at"]).date() < end]
    return _no_data(data, "issues") + [
            f"- {'Decision: ' if DECISION_TITLE.match(m['title']) else ''}[{m['repo']}#{m['number']}]({m['url']}) {m['title']}"
            for m in merged]


def _next_week(board):
    unread = [f"{NO_DATA}board not readable ({board['unreadable']})"] if board["unreadable"] else []
    return unread + [f"- [{b['repo']}#{b['number']}]({b['url']}) {b['title']} ({b['status']})" for b in board["items"] or []
            if b["status"] in BOARD_STATUSES]


def weekly(data, start, now, entries, triggers):
    (metrics, gaps), base = week_metrics(data, start), baseline(data, start)
    asks = [f"- {e['repo']}{'' if e['number'] is None else '#' + str(e['number'])}: {'; '.join(e['asks'])}" for e in entries]
    sections = [
        _needs_section(entries),
        ("Outcomes", _outcomes(data, start), "Nothing shipped."),
        ("Metrics against baseline", [line for source in SOURCES for line in _no_data(data, source)] + _metric_lines(data, metrics, base, gaps), "No metrics."),
        ("RAG", rag(metrics, base, triggers, gaps), "No status."),
        ("Next week", _next_week(data["board"]), "Nothing planned."),
        ("Asks", asks, "No asks."),
    ]
    return _fit(f"# Weekly report {week_name(start)}", data, now, sections, LINE_LIMITS["weekly"])


def _read(path, default):
    return path.read_text() if path.exists() else default


def _complete(path):
    return path.exists() and f"\n{NO_DATA}" not in path.read_text()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def needs_you(gh, now, repos, triggers, token_present, out):
    data = collect(gh, repos, token_present, now)
    entries = blockers(data, now, triggers)
    text = render_needs_you(entries, data, now)
    state_path = out / "state.json"
    old_state = json.loads(_read(state_path, "{}"))
    new_state = update_state(old_state, data["tasks"], now, [repo for repo, _ in _unread(data, "issues")])
    state_text = json.dumps(new_state, indent=2, sort_keys=True) + "\n"
    unchanged = (_without_time(_read(out / "needs-you.md", "")) == _without_time(text)
                 and new_state == old_state and state_path.exists())
    if unchanged:
        return
    _write(out / "needs-you.md", text)
    _write(state_path, state_text)


def daily_report(gh, now, repos, triggers, token_present, out):
    day = now.date() - timedelta(days=1)
    target = out / "daily" / f"{day.isoformat()}.md"
    if _complete(target):
        return
    since = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    data = collect(gh, repos, token_present, now, since)
    state = json.loads(_read(out / "state.json", "{}"))
    _write(target, daily(data, day, now, blockers(data, now, triggers), state))


def weekly_report(gh, now, repos, triggers, token_present, out):
    start = week_start(now.date()) - timedelta(days=7)
    target = out / "weekly" / f"{week_name(start)}.md"
    if _complete(target):
        return
    first = start - timedelta(days=28)
    since = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    data = collect(gh, repos, token_present, now, since, with_history=False)
    data["board"] = read_board(gh, repos[0].split("/")[0], token_present)
    _write(target, weekly(data, start, now, blockers(data, now, triggers), triggers))


MODES = {"needs-you": needs_you, "daily": daily_report, "weekly": weekly_report}


def main(argv, gh=run_gh, now=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=sorted(MODES))
    parser.add_argument("--repos", default="reports/repos.yaml")
    parser.add_argument("--triggers", default="reports/triggers.yaml")
    parser.add_argument("--out", default="reports")
    args = parser.parse_args(argv)
    repos = load_repos(Path(args.repos).read_text())
    triggers = load_triggers(Path(args.triggers).read_text())
    token_present = os.environ.get("REPORT_READ_TOKEN_SET") == "true"
    MODES[args.mode](gh, now or datetime.now(timezone.utc), repos, triggers, token_present, Path(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
