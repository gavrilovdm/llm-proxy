from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import role_trace  # noqa: E402

VERDICT = re.compile(r"^Verdict:\s*(approve-for-merge|changes-needed)\s+[0-9a-f]{7,40}\s*$", re.M)
LLM_JOBS = ("planner", "implementer", "reviewer", "analyst")
TRACE_EXPORT = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z \[[A-Z]+\] \[3P telemetry\] First traces export: (.*)$", re.M)
CREDENTIAL = re.compile(r"(Basic|Bearer)(\s|%20)+\S+", re.I)
WARNING_LENGTH = 300
OUTPUT = "claude-execution-output.json"
PUBLIC_OUTPUT = "run-summary.json"
RECORD = "model-record.json"
SESSION_LOG = Path(os.environ.get("HUB_MODELS_HOME") or Path.home() / ".hub-models") / "runs.jsonl"


def run_summary(messages):
    results = [m for m in messages if m.get("type") == "result"]
    if not results:
        return None
    r = results[-1]
    stats = r.get("subagent_stats") or {}
    usage = r.get("usage") or {}
    return {
        "cost_usd": r.get("total_cost_usd") or 0,
        "turns": r.get("num_turns") or 0,
        "minutes": round((r.get("duration_ms") or 0) / 60000, 2),
        "output_tokens": usage.get("output_tokens", 0),
        "cache_read_tokens": usage.get("cache_read_input_tokens", 0),
        "permission_denials": len(r.get("permission_denials") or []),
        "lost_subagents": max(0, stats.get("started_in_background", 0) - stats.get("completed", 0)),
        "is_error": bool(r.get("is_error")),
        "failure": _failure(r),
    }


def _failure(result):
    if result.get("failure"):
        return result["failure"]
    if result.get("subtype") == "error_max_turns":
        return "max-turns"
    if not result.get("is_error"):
        return None
    text = str(result.get("result", ""))
    return "usage-limit" if role_trace.QUOTA.search(text) or "usage limit" in text.lower() else "error"


def _read_json(path):
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


def output_file(folder):
    found = {path.name: path for path in sorted(Path(folder).rglob("*.json"))}
    named = found.get(OUTPUT) or found.get(PUBLIC_OUTPUT)
    return named or next((path for name, path in found.items() if name != RECORD), None)


def role_models(output):
    messages = _read_json(output) or []
    published = next((m["role_models"] for m in reversed(messages) if m.get("role_models")), None)
    return published or _recorded_models(output, messages)


def _recorded_models(output, messages):
    record = _read_json(output.with_name(RECORD))
    if not record:
        return []
    models = list(record["entries"])
    summary = run_summary(messages)
    if summary and (not models or models[-1]["reason"]):
        models.append({**record["claude"], "minutes": summary["minutes"], "cost_usd": summary["cost_usd"],
                       "failure": summary["failure"], "reason": None})
    return models


def summary_with_models(output):
    summary = run_summary(_read_json(output) or [])
    if summary is None:
        return None
    models = role_models(output)
    if not models:
        return summary
    return {**summary, "models": models, "cost_usd": round(sum(m["cost_usd"] or 0 for m in models), 6),
            "cost_unknown": sum(m["cost_usd"] is None for m in models), "minutes": round(sum(m["minutes"] for m in models), 2)}


PUBLIC_LIMIT = re.compile(r"hit your (?:\d+-hour |session |weekly |monthly |usage )?limit\b", re.I)
RESET = re.compile(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b(?:\s*\(([^)\n]*)\))?", re.I)
FAILURES = ("usage-limit", "unusable", "network", "error", "max-turns")


def reset_info(text):
    m = RESET.search(text or "")
    if not m or not 1 <= int(m[1]) <= 12 or int(m[2] or 0) >= 60:
        return None
    if m[4] is None and text[m.end():].lstrip().startswith("("):
        return None
    zone = m[4] if m[4] is not None else "UTC"
    if len(zone) > 128 or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", zone):
        return None
    try:
        return m, ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def _numbers(data, fields):
    return {k: v for k, v in (data or {}).items() if k in fields and isinstance(v, (int, float))}


def _public_model(entry):
    failure = entry.get("failure") if entry.get("failure") in FAILURES else None
    return {**{k: entry[k] for k in ("role", "model", "provider", "effort")},
            **_numbers(entry, ("minutes", "cost_usd")),
            "tokens": _numbers(entry.get("tokens"), ("input", "cached_input", "output")),
            "failure": failure, "reason": (failure or "fallback") if entry.get("reason") else None}


def public_summary(messages):
    # SECURITY: run artifacts of a public repo are public; only numbers and the usage-limit line leave the runner.
    results = [m for m in messages if m.get("type") == "result"]
    if not results:
        return []
    r = results[-1]
    failure = _failure(r)
    text = ""
    if failure == "usage-limit":
        result = str(r.get("result", ""))
        limit, reset = PUBLIC_LIMIT.search(result), reset_info(result)
        text = limit.group(0) if limit else "usage limit"
        if reset:
            text += " · " + reset[0].group(0)
    return [{
        "type": "result", "is_error": bool(r.get("is_error")), "failure": failure if failure in FAILURES else None,
        **_numbers(r, ("num_turns", "duration_ms", "total_cost_usd")),
        "usage": _numbers(r.get("usage"), ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
        "subagent_stats": _numbers(r.get("subagent_stats"), ("spawned", "started_in_background", "completed")),
        "permission_denials": [{} for _ in r.get("permission_denials") or []],
        "result": text,
    }]


def _write_public_summary(source, target):
    if not source.exists():
        return 0
    raw = json.loads(source.read_text())
    messages, models = public_summary(raw), _recorded_models(source, raw)
    if messages and models:
        messages[-1]["role_models"] = [_public_model(m) for m in models]
    target.write_text(json.dumps(messages))
    return 0


def is_finished(path):
    summary = run_summary(_read_json(path) or [])
    return summary is not None and summary["failure"] is None


def is_attempt(path):
    if not path.exists():
        return False
    try:
        summary = run_summary(json.loads(path.read_text()))
    except ValueError:
        return False
    return summary is not None and summary["failure"] not in ("usage-limit", "unusable", "network")


def outcome(path, status):
    try:
        summary = run_summary(json.loads(path.read_text())) if path.exists() else None
    except ValueError:
        summary = None
    return "max-turns" if summary and summary["failure"] == "max-turns" else status


def trace_health(path, env):
    if env.get("CLAUDE_CODE_ENABLE_TELEMETRY") != "1":
        return "trace-health: telemetry off"
    if not path.exists():
        return _trace_warning("no debug log")
    exports = TRACE_EXPORT.findall(path.read_text(errors="replace"))
    if not exports:
        return _trace_warning("no trace export in the debug log")
    result = exports[-1].strip()
    if result == "SUCCESS":
        return "trace-health: ok"
    failed = re.fullmatch(r"FAILED \((.*)\)", result)
    return _trace_warning(failed.group(1) if failed else result)


def _trace_warning(reason):
    reason = CREDENTIAL.sub("***", reason)[:WARNING_LENGTH].replace("%", "%25")
    return f"::warning title=No Langfuse trace::{reason}"


def llm_ran(job):
    return any(s["name"].startswith(("Run anthropics/claude-code-action", "Run the launcher", "No model started"))
               and s.get("conclusion") not in ("skipped", None) for s in job.get("steps") or [])


def _hours(start, end):
    parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
    return round((parse(end) - parse(start)).total_seconds() / 3600, 2)


def aggregate(issue, prs, runs):
    merged = [p["mergedAt"] for p in prs if p.get("mergedAt")]
    lead = _hours(issue["createdAt"], max(merged)) if merged and all(p.get("mergedAt") for p in prs) else None
    role_runs, cost, turns, minutes = {}, 0.0, 0, 0.0
    failed = lost = no_record = denials = switches = session_runs = unknown = 0
    models, by_provider, outcomes = {}, {}, {}
    for r in runs:
        if r.get("session"):
            session_runs += 1
        else:
            role_runs[r["role"]] = role_runs.get(r["role"], 0) + 1
        failed += r["conclusion"] != "success"
        s = r["summary"]
        if s is None:
            no_record += 1
            continue
        cost += s["cost_usd"]
        used = s.get("models") or [{"provider": "anthropic", "cost_usd": s["cost_usd"]}]
        switches += len(used) - 1
        unknown += s.get("cost_unknown", 0)
        for m in used:
            provider = m["provider"] or "none"
            counts = outcomes.setdefault(provider, {})
            status = m.get("failure") or ("success" if "failure" in m else "unknown")
            if m.get("reason") == "Codex is not installed":
                status = "unusable"
            counts[status] = counts.get(status, 0) + 1
            if status == "unusable" and "failure_reason" not in m:
                continue
            by_provider[provider] = by_provider.get(provider, 0) + (m["cost_usd"] or 0)
            if m.get("model") and m["model"] not in models.setdefault(r["role"], []):
                models[r["role"]].append(m["model"])
        turns += s["turns"]
        minutes += s["minutes"]
        lost += s["lost_subagents"] > 0
        denials += s["permission_denials"]
    verdicts = [w for p in prs for c in p["comments"] for w in VERDICT.findall(c["body"])]
    owner = sum(1 for p in prs for c in p["comments"] if c["author"]["login"] == p["owner"])
    return {
        "task": issue["number"],
        "prs": [p["number"] for p in prs],
        "lead_time_hours": lead,
        "role_runs": role_runs,
        "failed_runs": failed,
        "lost_subagent_runs": lost,
        "runs_without_record": no_record,
        "permission_denials": denials,
        "llm_cost_usd": round(cost, 4),
        "cost_unknown_runs": unknown,
        "cost_by_provider": {name: round(value, 4) for name, value in sorted(by_provider.items())},
        "models": models,
        "provider_outcomes": outcomes,
        "switches": switches,
        "session_runs": session_runs,
        "llm_turns": turns,
        "llm_minutes": round(minutes, 2),
        "review_rounds": len(verdicts),
        "changes_needed": verdicts.count("changes-needed"),
        "owner_comments": owner,
    }


class GitError(RuntimeError):
    pass


class MissingRunContext(RuntimeError):
    pass


def _git(repo, *args, env=None, raw=False):
    res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                         env=None if env is None else {**os.environ, **env})
    if res.returncode != 0:
        raise GitError(res.stderr.strip() or f"git {' '.join(args)} exited {res.returncode}")
    return res.stdout if raw else res.stdout.strip()


ROLES_BASE = ".roles-base"
WORKSPACE = ["--", ".", f":(exclude){ROLES_BASE}"]
UNPUSHED = ["HEAD", "--branches", "--not", "--remotes=origin"]


def uncommitted_changes(repo):
    changed = _git(repo, "diff", "--name-only", "--no-renames", "HEAD", *WORKSPACE).splitlines()
    untracked = _git(repo, "ls-files", "--others", "--exclude-standard", *WORKSPACE).splitlines()
    return sorted(set(changed + untracked))


def _worktree_patch(repo):
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        shutil.copyfile(Path(repo) / _git(repo, "rev-parse", "--git-path", "index"), index)
        env = {"GIT_INDEX_FILE": str(index)}
        ignored = _git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "--", ROLES_BASE)
        _git(repo, "add", "-A", *(["--", "."] if ignored else WORKSPACE), env=env)
        return _git(repo, "diff", "--cached", "--binary", "HEAD", env=env, raw=True)


DETACHED_HEAD_REF = "refs/heads/unsaved-head"


def _bundle_branches(repo, bundle):
    heads = _git(repo, "bundle", "list-heads", str(bundle)).splitlines()
    prefix = "refs/heads/"
    return sorted("unsaved/" + ref[len(prefix):] for _, ref in (h.split(" ", 1) for h in heads) if ref.startswith(prefix))


def _create_bundle(repo, bundle):
    detached = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo, capture_output=True).returncode != 0
    if detached:
        _git(repo, "update-ref", DETACHED_HEAD_REF, "HEAD")
    try:
        _git(repo, "bundle", "create", str(bundle), *UNPUSHED)
    finally:
        if detached:
            _git(repo, "update-ref", "-d", DETACHED_HEAD_REF)


def _restore_text(files, role, run_id, run_url, branches=()):
    steps = [f"gh run download {run_id} -n role-run-{role}-{run_id}"]
    if "unsaved.bundle" in files:
        steps.append("git fetch unsaved.bundle 'refs/heads/*:refs/heads/unsaved/*'")
    if "unsaved.diff" in files:
        steps.append("git apply unsaved.diff")
    lost = {"unsaved.bundle": "commits on no remote branch", "unsaved.diff": "uncommitted changes"}
    what = " and ".join(lost[f] for f in lost if f in files)
    commands = "\n".join(steps)
    checkout = ""
    if branches and "unsaved.diff" in files:
        checkout = f" The commits are on {', '.join(f'`{b}`' for b in branches)}: check one out before `git apply`."
    return (f"**Summary:** the {role} run ended with {what} that never reached GitHub; they are saved in the run artifact.\n"
            f"Needed from the owner: restore the work from the artifact, or ask for a new run\n"
            f"Changed: nothing on GitHub; the files are in {run_url}\n"
            f"Next: run in a clone with the repository's history (the diff applies on the bundle's branch, "
            f"or on the same HEAD when there is no bundle):{checkout}\n\n```\n{commands}\n```\n")


def save_unsaved(repo, out):
    _git(repo, "fetch", "--no-recurse-submodules", "origin")
    out = Path(out)
    written = []
    if uncommitted_changes(repo):
        out.mkdir(parents=True, exist_ok=True)
        (out / "unsaved.diff").write_text(_worktree_patch(repo))
        written.append("unsaved.diff")
    if _git(repo, "rev-list", *UNPUSHED):
        out.mkdir(parents=True, exist_ok=True)
        _create_bundle(repo, out / "unsaved.bundle")
        written.append("unsaved.bundle")
    if not written:
        return []
    names = ("ROLE", "GITHUB_RUN_ID", "GITHUB_SERVER_URL", "GITHUB_REPOSITORY")
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise MissingRunContext(missing[0])
    role, run_id, server, repository = (os.environ[n] for n in names)
    run_url = f"{server}/{repository}/actions/runs/{run_id}"
    (out / "RESTORE.md").write_text(_restore_text(
        written, role, run_id, run_url,
        _bundle_branches(repo, out / "unsaved.bundle") if "unsaved.bundle" in written else ()))
    return written + ["RESTORE.md"]


def unpublished_commits(repo):
    _git(repo, "fetch", "--no-recurse-submodules", "origin")
    current = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    tips = {(current, _git(repo, "rev-parse", "HEAD"))}
    for line in _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads").splitlines():
        name, sha = line.split()
        tips.add((name, sha))
    found = []
    for name, sha in sorted(tips):
        remotes = [b.strip().removeprefix("origin/") for b in
                   _git(repo, "branch", "-r", "--contains", sha).splitlines() if "->" not in b]
        if any(not b.startswith("wip/") for b in remotes):
            continue
        wip = [b for b in remotes if b.startswith("wip/")]
        found.append((name, sha[:7], f"saved to {wip[0]}" if wip else "on no remote branch"))
    return found


def run_gh(*args):
    res = subprocess.run(["gh", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or f"gh {' '.join(args)} exited {res.returncode}")
    return res.stdout


def _role_runs(gh, issue, prs, branches):
    pages = gh("api", "--paginate", "repos/{owner}/{repo}/actions/workflows/roles.yml/runs?per_page=100",
               "--jq", ".workflow_runs[]")
    numbers = {p["number"] for p in prs}
    for line in pages.splitlines():
        run = json.loads(line)
        if run["created_at"] < issue["createdAt"]:
            continue
        ours = (run["head_branch"] in branches and run["event"] == "pull_request") or \
               any(p["number"] in numbers for p in run.get("pull_requests") or []) or \
               (run["event"] == "issues" and run.get("display_title") == issue["title"])
        if not ours:
            continue
        jobs = json.loads(gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run['id']}/jobs", "--jq", ".jobs"))
        for job in jobs:
            if job["name"] in LLM_JOBS and llm_ran(job):
                yield {"role": job["name"], "conclusion": job["conclusion"],
                       "summary": _download_summary(gh, run["id"], job["name"])}


def _download_summary(gh, run_id, role):
    with tempfile.TemporaryDirectory() as tmp:
        try:
            gh("run", "download", str(run_id), "-n", f"role-run-{role}-{run_id}", "-D", tmp)
        except RuntimeError:
            return None
        output = output_file(tmp)
        return summary_with_models(output) if output else None


def _origin(cwd):
    res = subprocess.run(["git", "remote", "get-url", "origin"], cwd=cwd, capture_output=True, text=True)
    found = re.search(r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", res.stdout.strip())
    return found.group(1) if found else ""


def session_runs(log, repo, branches):
    if not repo or not log.exists():
        return []
    found = []
    for line in log.read_text().splitlines():
        try:
            run = json.loads(line)
        except ValueError:
            continue
        if run["repo"] != repo or run["branch"] not in branches:
            continue
        entries = run["entries"]
        found.append({"role": run["role"], "session": True, "conclusion": "failure" if run["failure"] else "success",
                      "summary": {"cost_usd": sum(e["cost_usd"] or 0 for e in entries), "turns": 0,
                                  "cost_unknown": sum(e["cost_usd"] is None for e in entries),
                                  "minutes": sum(e["minutes"] for e in entries), "lost_subagents": 0,
                                  "permission_denials": 0, "models": entries}})
    return found


def collect(gh, issue_number, pr_numbers):
    issue = json.loads(gh("issue", "view", str(issue_number), "--json", "number,createdAt,title"))
    owner = json.loads(gh("repo", "view", "--json", "owner", "--jq", ".owner"))["login"]
    prs = []
    for n in pr_numbers:
        p = json.loads(gh("pr", "view", str(n), "--json", "number,createdAt,mergedAt,headRefName,comments"))
        p["owner"] = owner
        prs.append(p)
    branches = {p["headRefName"] for p in prs}
    runs = [*_role_runs(gh, issue, prs, branches), *session_runs(SESSION_LOG, _origin(Path.cwd()), branches)]
    return aggregate(issue, prs, runs)


def _model_health(path):
    if not path.exists():
        print(f"run-health: no {path}, nothing to check")
        return 0
    s = run_summary(json.loads(path.read_text()))
    if s and s["failure"]:
        print(f"run-health: the model run failed ({s['failure']})", file=sys.stderr)
        return 1
    if s and s["lost_subagents"]:
        print(f"run-health: {s['lost_subagents']} background subagent(s) never finished; "
              "the run ended before their work was used or pushed", file=sys.stderr)
        return 1
    return 0


def _git_health(repo):
    try:
        found = unpublished_commits(repo)
        dirty = uncommitted_changes(repo)
    except GitError as e:
        print(f"run-health: git failed: {e}", file=sys.stderr)
        return 1
    for name, sha, state in found:
        print(f"run-health: {name} {sha} is {state}", file=sys.stderr)
    for path in dirty:
        print(f"run-health: {path} is changed and not committed", file=sys.stderr)
    return 1 if found or dirty else 0


def _save_unsaved(repo, out):
    try:
        save_unsaved(repo, out)
    except GitError as e:
        print(f"save-unsaved: git failed: {e}", file=sys.stderr)
        return 1
    except MissingRunContext as e:
        print(f"save-unsaved: missing {e}", file=sys.stderr)
        return 1
    return 0


def main(argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("collect")
    c.add_argument("issue", type=int)
    c.add_argument("--prs", required=True)
    c.add_argument("--out")
    h = sub.add_parser("run-health")
    h.add_argument("file")
    h.add_argument("--git", action="store_true")
    u = sub.add_parser("save-unsaved")
    u.add_argument("dir")
    sub.add_parser("attempt").add_argument("file")
    sub.add_parser("finished").add_argument("file")
    sub.add_parser("trace-health").add_argument("file")
    p = sub.add_parser("public-summary")
    p.add_argument("source")
    p.add_argument("target")
    o = sub.add_parser("outcome")
    o.add_argument("file")
    o.add_argument("status")
    args = parser.parse_args(argv[1:])

    if args.command == "public-summary":
        return _write_public_summary(Path(args.source), Path(args.target))
    if args.command == "finished":
        print("yes" if is_finished(Path(args.file)) else "no")
        return 0
    if args.command == "attempt":
        print("yes" if is_attempt(Path(args.file)) else "no")
        return 0
    if args.command == "outcome":
        print(outcome(Path(args.file), args.status))
        return 0

    if args.command == "trace-health":
        print(trace_health(Path(args.file), os.environ))
        return 0

    if args.command == "save-unsaved":
        return _save_unsaved(Path.cwd(), args.dir)

    if args.command == "run-health":
        code = _model_health(Path(args.file))
        if code == 0 and args.git:
            code = _git_health(Path.cwd())
        if code == 0:
            print("run-health: ok")
        return code
    metrics = collect(run_gh, args.issue, [int(n) for n in args.prs.split(",")])
    text = json.dumps(metrics, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
